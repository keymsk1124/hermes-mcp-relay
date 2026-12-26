import asyncio
import json
import secrets
import socket
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import closing
from typing import Any

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

from hermes_mcp_relay import cli, config, lane, notify, plugins, profiles, tools
from hermes_mcp_relay.ledger import SCHEMA_VERSION, Ledger
from hermes_mcp_relay.messages import EN, Refuse
from hermes_mcp_relay.plugins import Extensions, Plugin, Question, Worker
from hermes_mcp_relay.server import app
from hermes_mcp_relay.service import Service


def module(isolated, monkeypatch, source):
    name = "sample_" + secrets.token_hex(4)
    (isolated / f"{name}.py").write_text(textwrap.dedent(source))
    monkeypatch.syspath_prepend(str(isolated))
    return name


def write_config(isolated, text):
    path = isolated / "config.toml"
    if not path.exists():
        config.init(path)
    path.write_text(text)
    return path


def write_secrets(isolated, extra=""):
    env = isolated / "secrets.env"
    if not env.exists():
        path = write_config(isolated, "")
        env = path.with_name("secrets.env")
    if extra:
        env.write_text(env.read_text() + extra)
    env.chmod(0o600)
    return env


def test_plugin_order_and_lifecycle(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            log = Path(ctx.settings["log"])
            label = ctx.settings["label"]
            with log.open("a") as f:
                f.write(f"create {label} {ctx.settings['value']}\\n")

            def start():
                mode = oct(ctx.data_dir.stat().st_mode & 0o777)
                with log.open("a") as f:
                    f.write(
                        f"start {label} {ctx.data_dir.parent.parent.name} "
                        f"{ctx.data_dir.name} {mode} "
                        f"{ctx.profiles.home('default') == Path(ctx.settings['home'])}\\n"
                    )

            def stop():
                with log.open("a") as f:
                    f.write(f"stop {label}\\n")

            return Plugin(name=ctx.settings["name"], start=start, stop=stop)
        """,
    )
    log = isolated / "lifecycle.log"
    home = isolated / ".hermes"
    path = write_config(
        isolated,
        f"""
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_alpha"
        label = "a"
        value = "one"
        log = {json.dumps(str(log))}
        home = {json.dumps(str(home))}

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_beta"
        label = "b"
        value = "two"
        log = {json.dumps(str(log))}
        home = {json.dumps(str(home))}
        """,
    )
    write_secrets(isolated)
    cfg = config.load(path)
    root = isolated / "state"
    extensions = Extensions(cfg, path=path, root=root)
    assert log.read_text().splitlines() == ["create a one", "create b two"]
    assert not root.exists()
    extensions.prepare()
    extensions.start()
    extensions.stop()
    assert log.read_text().splitlines() == [
        "create a one",
        "create b two",
        "start a state sample_alpha 0o700 True",
        "start b state sample_beta 0o700 True",
        "stop b",
        "stop a",
    ]
    for name in ("sample_alpha", "sample_beta"):
        directory = root / "plugins" / name
        assert directory.is_dir() and directory.stat().st_mode & 0o777 == 0o700
    assert (root / "plugins").stat().st_mode & 0o777 == 0o700


def test_context_values(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def start():
                out = ctx.data_dir / "result.txt"
                with ctx.tasks.transaction() as db:
                    value = db.execute("select 1").fetchone()[0]
                try:
                    ctx.check_secrets("token: abc")
                    refused = "no"
                except Exception as error:
                    refused = type(error).__name__
                ctx.check_secrets("clean text")
                try:
                    secret = ctx.secret("SAMPLE_TOKEN")
                except Exception as error:
                    secret = type(error).__name__
                try:
                    ctx.secret("UNDECLARED")
                    undeclared = "yes"
                except Exception as error:
                    undeclared = type(error).__name__
                try:
                    ctx.secret("API_KEY")
                    api = "yes"
                except Exception as error:
                    api = type(error).__name__
                out.write_text(
                    "\\n".join(
                        [
                            str(ctx.settings["value"]),
                            str(ctx.profiles.home("default")),
                            str(value),
                            refused,
                            secret,
                            undeclared,
                            api,
                        ]
                    )
                )

            return Plugin(name="sample_context", start=start)
        """,
    )
    path = write_config(
        isolated,
        f"""
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "{mod}:create"
        secrets = ["SAMPLE_TOKEN"]
        [plugins.settings]
        value = "hello"
        """,
    )
    env = isolated / "secrets.env"
    config.init(path) if not env.exists() else None
    env.write_text(env.read_text() + "SAMPLE_TOKEN=one\n")
    env.chmod(0o600)
    cfg = config.load(path)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    extensions = Extensions(cfg, path=path, root=root)
    assert not (root / "plugins").exists()
    extensions.prepare()
    ledger = Ledger(root)
    extensions.bind(ledger)
    extensions.start()
    lines = (root / "plugins/sample_context/result.txt").read_text().splitlines()
    assert lines == [
        "hello",
        str(isolated / ".hermes"),
        "1",
        "Refuse",
        "one",
        "ValueError",
        "ValueError",
    ]
    assert (root / "plugins/sample_context").stat().st_mode & 0o777 == 0o700


def test_profiles_facade(isolated):
    cfg = config.Config(agents={"allow": ["default"]})
    facade = profiles.Profiles(cfg)
    assert facade.home("default") == cfg.hermes.root
    assert facade.names() == (["default"], None)
    assert facade.exists("default")
    assert facade.description("default") == ""
    assert facade.description(cfg.hermes.root) == ""
    assert facade.jobs("default") == {}
    assert facade.cron_running("default") is False
    cron = cfg.hermes.root / "cron"
    cron.mkdir()
    (cron / "jobs.json").write_text('{"jobs":[{"id":"123456abcdef"}]}')
    assert "123456abcdef" in facade.jobs("default")
    assert facade.jobs(cron) == facade.jobs("default")


def test_secret_reload_and_api_key_declaration(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(name="sample_secret")
        """,
    )
    path = write_config(
        isolated,
        f"""
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "{mod}:create"
        secrets = ["SAMPLE_TOKEN"]
        """,
    )
    env = write_secrets(isolated, "SAMPLE_TOKEN=one\n")
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ctx = extensions.contexts[0]
    assert ctx.secret("SAMPLE_TOKEN") == "one"
    env.write_text(env.read_text().replace("SAMPLE_TOKEN=one", "SAMPLE_TOKEN=two"))
    assert ctx.secret("SAMPLE_TOKEN") == "two"
    with pytest.raises(ValueError):
        ctx.secret("UNDECLARED")
    with pytest.raises(ValueError):
        ctx.secret("API_KEY")
    bad = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        secrets = ["API_KEY"]
        """,
    )
    with pytest.raises(ValueError, match="plugins"):
        config.load(bad)


def test_duplicate_plugin_name(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(name=ctx.settings["name"])
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_same"

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_same"
        """,
    )
    write_secrets(isolated)
    with pytest.raises(ValueError, match="plugins.name"):
        Extensions(config.load(path), path=path, root=isolated / "state")
    for bad in ("Bad-Name", "sample.too_long_name_that_is_over_thirty_two_chars_x"):
        path.write_text(
            f"""
            [[plugins]]
            use = "{mod}:create"
            [plugins.settings]
            name = "{bad}"
            """
        )
        with pytest.raises(ValueError, match="plugins.name"):
            Extensions(config.load(path), path=path, root=isolated / "state")


def test_duplicate_message_keys_and_override(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(
                name=ctx.settings["name"],
                messages={ctx.settings["key"]: ctx.settings["value"]},
            )
        """,
    )
    path = write_config(
        isolated,
        f"""
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_one"
        key = "secret"
        value = "Custom secret refusal."
        """,
    )
    write_secrets(isolated)
    cfg = config.load(path)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    extensions = Extensions(cfg, path=path, root=root)
    service = Service(cfg, Ledger(root), extensions)
    assert cfg.msg["secret"] == "Custom secret refusal."
    with pytest.raises(Refuse, match="Custom secret refusal"):
        service.submit("title", "token: abc", "custom-message")
    path.write_text(
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_one"
        key = "secret"
        value = "First."

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_two"
        key = "secret"
        value = "Second."
        """
    )
    with pytest.raises(ValueError, match="plugins.messages"):
        Extensions(config.load(path), path=path, root=root)
    path.write_text(
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_unknown"
        key = "not_a_key"
        value = "x"
        """
    )
    with pytest.raises(ValueError, match="plugins.messages"):
        Extensions(config.load(path), path=path, root=root)


def test_marker_message_override(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(
                name="sample_marker",
                messages={"marker": "[[CUSTOM_REPLY]]"},
            )
        """,
    )
    path = write_config(
        isolated,
        f"""
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    cfg = config.load(path)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    extensions = Extensions(cfg, path=path, root=root)
    assert cfg.msg["marker"] == "[[CUSTOM_REPLY]]"
    worker = lane.Lane(cfg, Ledger(root))
    row = {"agent": "default", "turn": 0, "title": "T", "body": "B", "queued": 0}
    assert "[[CUSTOM_REPLY]]" in worker.prompt(row)
    status, text = lane.judge(
        cfg,
        row,
        {
            "session": "s",
            "text": "Question?\n[[CUSTOM_REPLY]]",
            "ended": None,
            "exit": 0,
        },
    )
    assert (status, text) == ("needs_reply", "Question?")
    assert extensions.plugins[0].name == "sample_marker"


def test_duplicate_inbox_prefix(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        class Box:
            def __init__(self, prefix):
                self.prefix = prefix
                self.checked = True

            def questions(self):
                return []

            def answer(self, id, answer):
                pass

        def create(ctx):
            return Plugin(
                name=ctx.settings["name"],
                inboxes=[Box(x) for x in ctx.settings["prefixes"]],
            )
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_one"
        prefixes = ["ask-"]

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_two"
        prefixes = ["ask-more-"]
        """,
    )
    write_secrets(isolated)
    with pytest.raises(ValueError, match="prefix"):
        Extensions(config.load(path), path=path, root=isolated / "state")


@pytest.mark.parametrize(
    ("field", "key"),
    [
        ("turns", "plugins.turns"),
    ],
)
def test_reject_unimplemented_fields(isolated, monkeypatch, field, key):
    mod = module(
        isolated,
        monkeypatch,
        f"""
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(name="sample_field", {field}=[object()])
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    with pytest.raises(ValueError, match=key):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_schema_creates_prefixed_objects(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def schema(db):
                for statement in ctx.settings["sql"]:
                    db.execute(statement)

            return Plugin(name=ctx.settings["name"], schema=schema)
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_schema"
        sql = [
          "create table sample_schema_items(id text)",
          "create index sample_schema_items_idx on sample_schema_items(id)",
          "create view sample_schema_items_view as select id from sample_schema_items",
          "create trigger sample_schema_items_trigger after insert on sample_schema_items begin select 1; end",
        ]
        """,
    )
    write_secrets(isolated)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    extensions = Extensions(config.load(path), path=path, root=root)
    extensions.apply_schema(Ledger(root))
    with closing(sqlite3.connect(root / "ledger.sqlite")) as db:
        names = {
            row[0]
            for row in db.execute(
                "select name from sqlite_master where name like 'sample_schema%'"
            )
        }
    assert names == {
        "sample_schema_items",
        "sample_schema_items_idx",
        "sample_schema_items_view",
        "sample_schema_items_trigger",
    }


@pytest.mark.parametrize(
    "sql",
    [
        [
            "create table sample_bad_items(id text)",
            "create table other_table(id text)",
        ],
        [
            "create table sample_bad_items(id text)",
            "create index wrong_index on sample_bad_items(id)",
        ],
        ["alter table tasks add column extra text"],
    ],
)
def test_schema_rejects_and_rolls_back(isolated, monkeypatch, sql):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def schema(db):
                for statement in ctx.settings["sql"]:
                    db.execute(statement)

            return Plugin(name=ctx.settings["name"], schema=schema)
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_bad"
        sql = {json.dumps(sql)}
        """,
    )
    write_secrets(isolated)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    extensions = Extensions(config.load(path), path=path, root=root)
    with pytest.raises(ValueError, match="plugins.schema"):
        extensions.apply_schema(Ledger(root))
    with closing(sqlite3.connect(root / "ledger.sqlite")) as db:
        names = {
            row[0]
            for row in db.execute(
                """select name from sqlite_master
                   where name in ('sample_bad_items','other_table','wrong_index')"""
            )
        }
        columns = [row[1] for row in db.execute("pragma table_info(tasks)")]
    assert names == set() and "extra" not in columns


def test_start_failure_stops_started_plugins(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            log = Path(ctx.settings["log"])
            label = ctx.settings["label"]

            def start():
                with log.open("a") as f:
                    f.write(f"start {label}\\n")
                if ctx.settings.get("fail"):
                    raise RuntimeError("failed")

            def stop():
                with log.open("a") as f:
                    f.write(f"stop {label}\\n")

            return Plugin(name=ctx.settings["name"], start=start, stop=stop)
        """,
    )
    log = isolated / "start.log"
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_a"
        label = "a"
        log = {json.dumps(str(log))}

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_b"
        label = "b"
        log = {json.dumps(str(log))}

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_c"
        label = "c"
        fail = true
        log = {json.dumps(str(log))}
        """,
    )
    write_secrets(isolated)
    extensions = Extensions(config.load(path), path=path, root=isolated / "state")
    with pytest.raises(ValueError, match="plugins.start"):
        extensions.start()
    assert log.read_text().splitlines() == [
        "start a",
        "start b",
        "start c",
        "stop b",
        "stop a",
    ]


def test_start_stop_after_last_plugin_stops_all(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            log = Path(ctx.settings["log"])
            label = ctx.settings["label"]

            def start():
                with log.open("a") as f:
                    f.write(f"start {label}\\n")

            def stop():
                with log.open("a") as f:
                    f.write(f"stop {label}\\n")

            return Plugin(name=ctx.settings["name"], start=start, stop=stop)
        """,
    )
    log = isolated / "stop-after-start.log"
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_one"
        label = "a"
        log = {json.dumps(str(log))}

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_two"
        label = "b"
        log = {json.dumps(str(log))}
        """,
    )
    write_secrets(isolated)
    extensions = Extensions(config.load(path), path=path, root=isolated / "state")

    def stop():
        return log.exists() and len(log.read_text().splitlines()) == 2

    assert extensions.start(stop=stop) is False
    assert log.read_text().splitlines() == [
        "start a",
        "start b",
        "stop b",
        "stop a",
    ]


def test_stop_failure_is_logged_and_continues(isolated, monkeypatch, caplog):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            log = Path(ctx.settings["log"])
            label = ctx.settings["label"]

            def stop():
                with log.open("a") as f:
                    f.write(f"stop {label}\\n")
                if ctx.settings.get("fail"):
                    raise RuntimeError("private stop detail")

            return Plugin(name=ctx.settings["name"], stop=stop)
        """,
    )
    log = isolated / "stop.log"
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_a"
        label = "a"
        log = {json.dumps(str(log))}

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_b"
        label = "b"
        fail = true
        log = {json.dumps(str(log))}
        """,
    )
    write_secrets(isolated)
    extensions = Extensions(config.load(path), path=path, root=isolated / "state")
    caplog.set_level("WARNING", logger="hermes_mcp_relay.plugins")
    extensions.stop()
    assert log.read_text().splitlines() == ["stop b", "stop a"]
    assert "plugin stop failed sample_b RuntimeError" in caplog.text
    assert "private stop detail" not in caplog.text


def test_serve_stops_lane_notify_and_workers(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin, Worker

        def create(ctx):
            log = Path(ctx.settings["log"])
            ticks = Path(ctx.settings["ticks"])
            ticks2 = Path(ctx.settings["ticks2"])

            def tick():
                with ticks.open("a") as f:
                    f.write("tick\\n")

            def tick2():
                with ticks2.open("a") as f:
                    f.write("tick\\n")

            def stop():
                with log.open("a") as f:
                    f.write("stop\\n")

            def schema(db):
                log.write_text(
                    f"schema {ctx.data_dir.is_dir()} "
                    f"{oct(ctx.data_dir.stat().st_mode & 0o777)}\\n"
                )

            return Plugin(
                name="sample_background",
                schema=schema,
                stop=stop,
                workers=[
                    Worker(every=0.01, fn=tick),
                    Worker(every=0.01, fn=tick2),
                ],
            )
        """,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    log = isolated / "background.log"
    ticks = isolated / "ticks.txt"
    ticks2 = isolated / "ticks2.txt"
    path = write_config(
        isolated,
        f"""
        [server]
        port = {port}

        [agents]
        allow = ["default"]

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        log = {json.dumps(str(log))}
        ticks = {json.dumps(str(ticks))}
        ticks2 = {json.dumps(str(ticks2))}
        """,
    )
    env = write_secrets(isolated)
    cfg = config.load(path)
    root = isolated / "state"
    extensions = Extensions(cfg, path=path, root=root)
    lane_cycles = []
    notify_ticks = []
    monkeypatch.setattr(cli, "setup_logging", lambda _cfg: None)
    monkeypatch.setattr(cli.Lane, "cycle", lambda self: lane_cycles.append(1))
    monkeypatch.setattr(
        cli.Notifier,
        "tick",
        lambda self, now, baseline_only=False: notify_ticks.append(baseline_only),
    )
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, sockets=None: None)
    key = config.credentials(env)[0]["API_KEY"]
    cli.serve(cfg, path, key, extensions, root)
    assert log.read_text().splitlines() == ["schema True 0o700", "stop"]
    assert lane_cycles and notify_ticks
    assert ticks.exists()
    assert ticks2.exists()
    snapshot = (
        len(lane_cycles),
        len(notify_ticks),
        ticks.read_text(),
    )
    time.sleep(0.15)
    assert (
        len(lane_cycles),
        len(notify_ticks),
        ticks.read_text(),
    ) == snapshot


def test_workers_have_own_threads_and_wait_after_finish():
    background = cli.Background()
    events = []

    def slow():
        events.append("slow-start")
        time.sleep(0.15)
        events.append("slow-end")

    def fast():
        time.sleep(0.02)
        events.append("fast")

    background.worker("slow", Worker(every=10, fn=slow))
    background.worker("fast", Worker(every=10, fn=fast))
    time.sleep(0.06)
    assert "slow-start" in events and "fast" in events
    assert "slow-end" not in events
    background.stop()

    stamps = []
    enough = threading.Event()

    def timed():
        stamps.append(time.monotonic())
        time.sleep(0.08)
        if len(stamps) >= 2:
            enough.set()

    background = cli.Background()
    background.worker("timed", Worker(every=0.05, fn=timed))
    assert enough.wait(1)
    background.stop()
    assert stamps[1] - stamps[0] >= 0.11


def test_each_plugin_reads_only_its_declared_secret(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(name=ctx.settings["name"])
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        secrets = ["ALPHA_TOKEN"]
        [plugins.settings]
        name = "sample_alpha_secret"

        [[plugins]]
        use = "{mod}:create"
        secrets = ["BETA_TOKEN"]
        [plugins.settings]
        name = "sample_beta_secret"
        """,
    )
    write_secrets(isolated, "ALPHA_TOKEN=alpha\nBETA_TOKEN=beta\n")
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    first, second = extensions.contexts
    assert first.secret("ALPHA_TOKEN") == "alpha"
    assert second.secret("BETA_TOKEN") == "beta"
    with pytest.raises(ValueError):
        first.secret("BETA_TOKEN")
    with pytest.raises(ValueError):
        second.secret("ALPHA_TOKEN")


@pytest.mark.parametrize(
    "mode", ["data_dir", "str", "path", "tasks", "inbox"], ids=lambda m: m
)
def test_create_cannot_use_data_dir_or_tasks(isolated, monkeypatch, mode):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            mode = ctx.settings["mode"]
            if mode == "data_dir":
                (ctx.data_dir / "leaked.txt").write_text("x")
            elif mode == "str":
                str(ctx.data_dir)
            elif mode == "path":
                Path(ctx.data_dir)
            elif mode == "tasks":
                ctx.tasks.transaction()
            elif mode == "inbox":
                ctx.inbox.questions({})
            return Plugin(name="sample_context_use")
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        mode = "{mode}"
        """,
    )
    write_secrets(isolated)
    root = isolated / "state"
    with pytest.raises(ValueError, match="plugins.use"):
        Extensions(config.load(path), path=path, root=root)
    assert not root.exists()
    assert not (root / "plugins/leaked.txt").exists()


@pytest.mark.parametrize(
    ("label", "body", "forbidden"),
    [
        (
            "executescript",
            'db.executescript("create table outside_script(id text)")',
            {"outside_script"},
        ),
        (
            "executescript-prefixed",
            'db.executescript("create table sample_escape_ok(id text)")',
            {"sample_escape_ok"},
        ),
        (
            "commit-alter",
            (
                'db.execute("create table sample_escape_new(id text)")\n'
                "db.commit()\n"
                'db.execute("alter table tasks add column extra text")'
            ),
            {"sample_escape_new"},
        ),
        (
            "alter-core",
            'db.execute("alter table tasks add column extra text")',
            set(),
        ),
        (
            "view",
            'db.execute("create view outside_view as select 1")',
            {"outside_view"},
        ),
        (
            "trigger",
            (
                'db.execute("create trigger sample_escape_trig after insert '
                'on tasks begin select 1; end")'
            ),
            {"sample_escape_trig"},
        ),
        (
            "like-wildcard",
            'db.execute("create table sqliteXhidden(id text)")',
            {"sqliteXhidden"},
        ),
        (
            "unique-index",
            'db.execute("create unique index sample_escape_idx on tasks(id)")',
            {"sample_escape_idx"},
        ),
        ("user-version", 'db.execute("pragma user_version = 3")', set()),
        ("user-version-call", 'db.execute("PRAGMA main.User_Version(3)")', set()),
        (
            "user-version-swallowed",
            """db.set_authorizer(None)
db.execute("pragma user_version = 3")""",
            set(),
        ),
        ("writable-schema", 'db.execute("pragma writable_schema = on")', set()),
        ("writable-schema-case", 'db.execute("PRAGMA Writable_Schema=ON")', set()),
        ("row-factory", "db.row_factory = lambda c, r: {}", set()),
        ("row-factory-tuple", "db.row_factory = None", set()),
        ("text-factory", "db.text_factory = bytes", set()),
        ("text-factory-same", "db.text_factory = lambda b: b.decode()", set()),
        (
            "close",
            'db.execute("create table sample_escape_gone(id text)")\ndb.close()',
            {"sample_escape_gone"},
        ),
    ],
)
def test_schema_escape_rejected(isolated, monkeypatch, label, body, forbidden):
    mod = module(
        isolated,
        monkeypatch,
        f"""
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def schema(db):
{textwrap.indent(body, "                ")}
            return Plugin(name="sample_escape", schema=schema)
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    extensions = Extensions(config.load(path), path=path, root=root)
    with pytest.raises(ValueError, match="plugins.schema"):
        extensions.apply_schema(Ledger(root))
    with closing(sqlite3.connect(root / "ledger.sqlite")) as db:
        names = {row[0] for row in db.execute("select name from sqlite_master")}
        columns = {row[1] for row in db.execute("pragma table_info(tasks)")}
        version = db.execute("pragma user_version").fetchone()[0]
    assert not forbidden & names
    assert "extra" not in columns
    assert version == SCHEMA_VERSION


def test_schema_may_read_pragmas(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def schema(db):
                db.execute("create table if not exists sample_read_item(id text)")
                columns = {r[1] for r in db.execute("pragma table_info(sample_read_item)")}
                assert db.execute("pragma user_version").fetchone()[0] == 1
                if "extra" not in columns:
                    db.execute("alter table sample_read_item add column extra text")
            return Plugin(name="sample_read", schema=schema)
        """,
    )
    path = write_config(isolated, f'[[plugins]]\nuse = "{mod}:create"\n')
    write_secrets(isolated)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    for _ in range(2):
        ledger = Ledger(root)
        Extensions(config.load(path), path=path, root=root).apply_schema(ledger)
    with ledger.connect() as db:
        columns = [r[1] for r in db.execute("pragma table_info(sample_read_item)")]
    assert columns == ["id", "extra"]


def test_schema_escape_rejected_on_second_start(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def schema(db):
                db.executescript(
                    "create table if not exists other(id text)"
                )
            return Plugin(name="sample_retry", schema=schema)
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    for _ in range(2):
        extensions = Extensions(config.load(path), path=path, root=root)
        with pytest.raises(ValueError, match="plugins.schema"):
            extensions.apply_schema(Ledger(root))
        with closing(sqlite3.connect(root / "ledger.sqlite")) as db:
            names = {row[0] for row in db.execute("select name from sqlite_master")}
        assert "other" not in names


@pytest.mark.parametrize(
    "source",
    [
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            int(ctx.secret("SAMPLE_TOKEN"))
            return Plugin(name="sample_leak")
        """,
        """
        from hermes_mcp_relay.config import Config
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            Config.model_validate(
                {"server": {"port": ctx.secret("SAMPLE_TOKEN")}}
            )
            return Plugin(name="sample_leak")
        """,
    ],
    ids=["int", "pydantic"],
)
def test_create_error_does_not_expose_secret(isolated, monkeypatch, source):
    mod = module(isolated, monkeypatch, source)
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        secrets = ["SAMPLE_TOKEN"]
        """,
    )
    secret = "secret-value-for-create-error"
    write_secrets(isolated, f"SAMPLE_TOKEN={secret}\n")
    with pytest.raises(ValueError) as error:
        Extensions(config.load(path), path=path, root=isolated / "state")
    assert str(error.value) == "plugins.settings"
    assert secret not in str(error.value)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ('ctx.secret("SAMPLE_TOKEN")', "plugins.settings"),
        ('"plugins." + ctx.secret("SAMPLE_TOKEN") + ".x"', "plugins.settings"),
        ('ctx.settings["other"]', "plugins.settings"),
        ('"plugins.settings.port"', "plugins.settings.port"),
    ],
)
def test_create_error_with_key_shaped_secret(
    isolated, monkeypatch, expression, expected
):
    mod = module(
        isolated, monkeypatch, f"def create(ctx):\n    raise ValueError({expression})\n"
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        secrets = ["SAMPLE_TOKEN", "EMPTY_TOKEN", "OTHER_TOKEN"]
        [plugins.settings]
        other = "other.key-shaped_value"
        """,
    )
    write_secrets(
        isolated,
        "SAMPLE_TOKEN=key-shaped.secret_1\nEMPTY_TOKEN=\n"
        "OTHER_TOKEN=other.key-shaped_value\n",
    )
    with pytest.raises(ValueError) as error:
        Extensions(config.load(path), path=path, root=isolated / "state")
    assert str(error.value) == expected


def make_extensions(isolated, monkeypatch, *items):
    """Extensions for Plugin objects built by the test itself."""
    entries = []
    for index, plugin in enumerate(items):
        name = f"make_{index}"
        monkeypatch.setitem(globals(), name, lambda ctx, plugin=plugin: plugin)
        entries.append({"use": f"{__name__}:{name}"})
    cfg = config.Config(agents={"allow": ["default"]}, plugins=entries)
    return Extensions(cfg, root=isolated / "state")


def test_start_has_no_limit_without_signal(isolated, monkeypatch):
    monkeypatch.setattr(plugins, "PLUGIN_TIMEOUT", 0.1)
    done = []

    def start():
        time.sleep(0.5)
        done.append(True)

    extensions = make_extensions(
        isolated, monkeypatch, Plugin(name="sample_slow", start=start)
    )
    assert extensions.start(stop=lambda: False) is True
    assert done == [True]


def test_start_and_stop_share_one_thread_per_plugin(isolated, monkeypatch, caplog):
    threads = {}

    def make(name):
        def start():
            threads[name] = [threading.get_ident(), sqlite3.connect(":memory:")]

        def stop():
            threads[name][1].close()
            threads[name].append(threading.get_ident())

        return Plugin(name=name, start=start, stop=stop)

    extensions = make_extensions(
        isolated, monkeypatch, make("sample_a"), make("sample_b")
    )
    assert extensions.start()
    extensions.stop()
    assert "plugin stop failed" not in caplog.text
    for first, _, last in threads.values():
        assert first == last != threading.get_ident()
    assert threads["sample_a"][0] != threads["sample_b"][0]


def test_start_abandoned_after_signal(isolated, monkeypatch, caplog):
    monkeypatch.setattr(plugins, "PLUGIN_TIMEOUT", 0.2)
    release = threading.Event()
    stops = []
    extensions = make_extensions(
        isolated,
        monkeypatch,
        Plugin(name="sample_a", stop=lambda: stops.append("a")),
        Plugin(
            name="sample_b",
            start=lambda: release.wait(5),
            stop=lambda: stops.append("b"),
        ),
        Plugin(name="sample_c", stop=lambda: stops.append("c")),
    )
    signalled = threading.Event()
    threading.Timer(0.1, signalled.set).start()
    try:
        assert extensions.start(stop=signalled.is_set) is False
    finally:
        release.set()
    assert stops == ["a"]
    assert "plugin start failed sample_b CallTimeout" in caplog.text


def test_start_failing_after_signal_is_a_normal_shutdown(isolated, monkeypatch, caplog):
    signalled = threading.Event()
    stops = []

    def start():
        signalled.set()
        raise RuntimeError("private start detail")

    extensions = make_extensions(
        isolated,
        monkeypatch,
        Plugin(name="sample_a", stop=lambda: stops.append("a")),
        Plugin(name="sample_b", start=start, stop=lambda: stops.append("b")),
    )
    assert extensions.start(stop=signalled.is_set) is False
    assert stops == ["a"]
    assert "plugin start failed sample_b RuntimeError" in caplog.text
    assert "private start detail" not in caplog.text


class Box:
    def __init__(self, prefix, questions=None, answer=None):
        self.prefix = prefix
        self.checked = True
        self._questions = questions
        self._answer = answer

    def questions(self):
        if self._questions:
            self._questions()
        yield Question(self.prefix + "1", "color", "Which?")

    def answer(self, id, answer):
        if self._answer:
            self._answer()


def fail(error):
    raise error


def test_inbox_limits_and_failures(isolated, monkeypatch):
    monkeypatch.setattr(plugins, "PLUGIN_TIMEOUT", 0.2)
    release = threading.Event()
    extensions = make_extensions(
        isolated,
        monkeypatch,
        Plugin(
            name="sample_inbox",
            inboxes=[
                Box("hang-", questions=lambda: release.wait(5)),
                Box("exit-", questions=lambda: fail(SystemExit("private"))),
                Box("ok-"),
                Box("slow-", answer=lambda: release.wait(5)),
                Box("quit-", answer=lambda: fail(SystemExit("private"))),
                Box("late-", answer=lambda: fail(TimeoutError("private"))),
            ],
        ),
    )
    root = isolated / "state"
    root.mkdir(mode=0o700)
    service = Service(extensions.cfg, Ledger(root), extensions)
    try:
        listing = service.listing("inbox")
        assert [item["id"] for item in listing["items"]] == [
            "ok-1",
            "slow-1",
            "quit-1",
            "late-1",
        ]
        assert listing["attention"] == {"hang-": EN["source"], "exit-": EN["source"]}
        assert service.reply("ok-1", "red") == {"id": "ok-1", "status": "done"}
        for key, message in (
            ("hang-1", "source"),
            ("exit-1", "source"),
            ("slow-1", "unconfirmed"),
            ("quit-1", "source"),
            ("late-1", "source"),
        ):
            with pytest.raises(Refuse) as error:
                service.reply(key, "red")
            assert str(error.value) == EN[message]
    finally:
        release.set()


def test_calls_share_the_shutdown_deadline(isolated, monkeypatch):
    calls = []
    extensions = make_extensions(
        isolated,
        monkeypatch,
        Plugin(name="sample_deadline", checks=[lambda agent, text: calls.append(text)]),
    )
    extensions.deadline = time.monotonic() + 5
    extensions.check("default", "before")
    extensions.deadline = time.monotonic() - 1
    with pytest.raises(plugins.CallTimeout):
        extensions.check("default", "after")
    assert calls == ["before"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("unknown_key", "x"),
        ("excluded", "Only {agent}"),
        ("excluded", "{key} {agent} {extra}"),
        ("excluded", "{key}"),
        ("marker", ""),
        ("marker", " [[CUSTOM]]"),
        ("marker", "[[CUSTOM]] "),
        ("marker", "a\nb"),
        ("init", "x"),
        ("rotate-key", "x"),
        ("paused", "x"),
        ("disabled", "x"),
        ("config", "x"),
    ],
)
def test_invalid_message_override(isolated, monkeypatch, key, value):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(
                name="sample_message",
                messages={ctx.settings["key"]: ctx.settings["value"]},
            )
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        key = {json.dumps(key)}
        value = {json.dumps(value)}
        """,
    )
    write_secrets(isolated)
    with pytest.raises(ValueError, match="plugins.messages"):
        Extensions(config.load(path), path=path, root=isolated / "state")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("secret", "Literal {braces} and }"),
        ("excluded", "{agent} is outside {key}"),
        ("marker", "[[CUSTOM]]"),
        ("ok", "Checked normally."),
        ("unknown", "Unknown argument."),
    ],
)
def test_valid_message_override(isolated, monkeypatch, key, value):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(
                name="sample_message",
                messages={ctx.settings["key"]: ctx.settings["value"]},
            )
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        key = {json.dumps(key)}
        value = {json.dumps(value)}
        """,
    )
    write_secrets(isolated)
    cfg = config.load(path)
    Extensions(cfg, path=path, root=isolated / "state")
    assert cfg.msg[key] == value


def test_start_systemexit_is_config_error_and_stops_prior(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            log = Path(ctx.settings["log"])
            label = ctx.settings["label"]

            def start():
                with log.open("a") as f:
                    f.write(f"start {label}\\n")
                if ctx.settings.get("fail"):
                    raise SystemExit("private start detail")

            def stop():
                with log.open("a") as f:
                    f.write(f"stop {label}\\n")

            return Plugin(name=ctx.settings["name"], start=start, stop=stop)
        """,
    )
    log = isolated / "sysstart.log"
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_one"
        label = "a"
        log = {json.dumps(str(log))}

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_two"
        label = "b"
        fail = true
        log = {json.dumps(str(log))}
        """,
    )
    write_secrets(isolated)
    extensions = Extensions(config.load(path), path=path, root=isolated / "state")
    with pytest.raises(ValueError, match="plugins.start") as error:
        extensions.start()
    assert "private start detail" not in str(error.value)
    assert log.read_text().splitlines() == ["start a", "start b", "stop a"]


def test_stop_systemexit_continues(isolated, monkeypatch, caplog):
    mod = module(
        isolated,
        monkeypatch,
        """
        from pathlib import Path
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            log = Path(ctx.settings["log"])
            label = ctx.settings["label"]

            def stop():
                with log.open("a") as f:
                    f.write(f"stop {label}\\n")
                if ctx.settings.get("fail"):
                    raise SystemExit("private stop detail")

            return Plugin(name=ctx.settings["name"], stop=stop)
        """,
    )
    log = isolated / "sysstop.log"
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_one"
        label = "a"
        log = {json.dumps(str(log))}

        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "sample_two"
        label = "b"
        fail = true
        log = {json.dumps(str(log))}
        """,
    )
    write_secrets(isolated)
    extensions = Extensions(config.load(path), path=path, root=isolated / "state")
    caplog.set_level("WARNING", logger="hermes_mcp_relay.plugins")
    extensions.stop()
    assert log.read_text().splitlines() == ["stop b", "stop a"]
    assert "plugin stop failed sample_two SystemExit" in caplog.text
    assert "private stop detail" not in caplog.text


def test_worker_systemexit_continues():
    background = cli.Background()
    calls = []
    done = threading.Event()

    def work():
        calls.append(1)
        if len(calls) == 1:
            raise SystemExit("private worker detail")
        done.set()

    background.worker("sample", Worker(every=0.01, fn=work))
    assert done.wait(2)
    background.stop()
    assert len(calls) >= 2


@pytest.mark.parametrize(
    ("mode", "key"),
    [("answer", "plugins.inboxes"), ("workers", "plugins.workers")],
)
def test_malformed_plugin_fields_are_config_errors(isolated, monkeypatch, mode, key):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            if ctx.settings["mode"] == "answer":
                class Box:
                    prefix = "ask-"
                    checked = True

                    def questions(self):
                        return []

                return Plugin(name="sample_bad", inboxes=[Box()])
            return Plugin(name="sample_bad", workers=None)
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        mode = "{mode}"
        """,
    )
    write_secrets(isolated)
    with pytest.raises(ValueError, match=key):
        Extensions(config.load(path), path=path, root=isolated / "state")


@pytest.mark.parametrize("names", [("sample", "sample_b"), ("sample_b", "sample")])
def test_plugin_name_prefix_conflict(isolated, monkeypatch, names):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(name=ctx.settings["name"])
        """,
    )
    entries = ""
    for name in names:
        entries += f"""
        [[plugins]]
        use = "{mod}:create"
        [plugins.settings]
        name = "{name}"
        """
    path = write_config(isolated, entries)
    write_secrets(isolated)
    with pytest.raises(ValueError, match="plugins.name"):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_notify_reads_declared_plugin_secret_names(isolated):
    path = write_config(
        isolated,
        """
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "hermes_mcp_relay.destinations:webhook"
        secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
        """,
    )
    write_secrets(isolated)
    cfg = config.load(path)
    root = isolated / "state"
    root.mkdir(mode=0o700)
    extensions = Extensions(cfg, path=path, root=root)
    worker = notify.Notifier(cfg, path, Ledger(root), extensions)
    assert list(worker.destinations) == ["webhook"]
    assert worker.destinations["webhook"].target() is None


def run_cli(isolated, *args):
    return subprocess.run(
        [sys.executable, "-m", "hermes_mcp_relay.cli", *args],
        env={
            "HOME": str(isolated),
            "PATH": str(isolated),
            "LANG": "en_US.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_rotate_key_with_declared_secret(isolated):
    path = write_config(
        isolated,
        """
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "sample_missing:create"
        secrets = ["SAMPLE_TOKEN"]
        """,
    )
    env = write_secrets(isolated, "SAMPLE_TOKEN=keep-me\n")
    old = config.credentials(env, ("SAMPLE_TOKEN",))[0]["API_KEY"]
    result = run_cli(isolated, "rotate-key", "--config", str(path))
    assert result.returncode == 0, result.stderr
    values = config.credentials(env, ("SAMPLE_TOKEN",))[0]
    assert values["API_KEY"] != old and values["SAMPLE_TOKEN"] == "keep-me"


def make_secret_check_config(isolated, monkeypatch, secrets):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(name="sample_check_secret")
        """,
    )
    declared = ", ".join(json.dumps(s) for s in secrets)
    return write_config(
        isolated,
        f"""
        [agents]
        allow = ["default"]

        [log]
        file = {json.dumps(str(isolated / "logs/relay.log"))}

        [[plugins]]
        use = "{mod}:create"
        secrets = [{declared}]
        """,
    )


def test_check_with_declared_secret_present(isolated, monkeypatch):
    path = make_secret_check_config(isolated, monkeypatch, ["SAMPLE_TOKEN"])
    secret = "present-secret-value"
    write_secrets(isolated, f"SAMPLE_TOKEN={secret}\n")
    before = {str(p.relative_to(isolated)) for p in isolated.rglob("*")}
    result = run_cli(isolated, "check", "--config", str(path))
    after = {str(p.relative_to(isolated)) for p in isolated.rglob("*")}
    assert result.returncode == 0, result.stderr
    assert "Configuration checked." in result.stdout
    assert secret not in result.stdout + result.stderr
    assert before == after


def test_check_missing_secret_warns_name_only_and_creates_nothing(
    isolated, monkeypatch
):
    path = make_secret_check_config(
        isolated, monkeypatch, ["MISSING_TOKEN", "PRESENT_TOKEN"]
    )
    value = "present-secret-value"
    write_secrets(isolated, f"PRESENT_TOKEN={value}\n")
    before = {str(p.relative_to(isolated)) for p in isolated.rglob("*")}
    result = run_cli(isolated, "check", "--config", str(path))
    after = {str(p.relative_to(isolated)) for p in isolated.rglob("*")}
    assert result.returncode == 0, result.stderr
    assert "MISSING_TOKEN" in result.stderr
    assert "PRESENT_TOKEN" not in result.stderr
    assert value not in result.stdout + result.stderr
    assert before == after
    assert not (isolated / "logs/relay.log").exists()


def test_malformed_plugin_is_cli_config_error(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            return Plugin(name="sample_bad_cli", workers=None)
        """,
    )
    path = write_config(
        isolated,
        f"""
        [agents]
        allow = ["default"]

        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    result = run_cli(isolated, "check", "--config", str(path))
    assert result.returncode != 0
    assert "plugins.workers" in result.stderr
    assert "Traceback" not in result.stderr


def sample_tool(name):
    def tool(value: str = "") -> dict[str, Any]:
        """Sample tool."""
        return {"value": value}

    tool.__name__ = name
    return tool


def test_plugin_tools_validation_and_duplicates(isolated, monkeypatch):
    first = sample_tool("sample_tool")
    second = sample_tool("sample_tool")
    with pytest.raises(ValueError, match="plugins.tools"):
        make_extensions(
            isolated,
            monkeypatch,
            Plugin(name="sample_first", tools=[first]),
            Plugin(name="sample_second", tools=[second]),
        )
    with pytest.raises(ValueError, match="plugins.tools"):
        make_extensions(
            isolated,
            monkeypatch,
            Plugin(name="sample_same", tools=[first, second]),
        )
    get_result = sample_tool("get_result")
    monkeypatch.setitem(
        globals(),
        "sample_tool_plugin",
        lambda ctx: Plugin(name="sample_tool", tools=[get_result]),
    )
    with pytest.raises(ValueError, match="plugins.tools"):
        Extensions(
            config.Config(plugins=[{"use": f"{__name__}:sample_tool_plugin"}]),
            root=isolated / "state",
        )
    cfg = config.Config(
        tools={"builtin": False},
        plugins=[{"use": f"{__name__}:sample_tool_plugin"}],
    )
    extensions = Extensions(cfg, root=isolated / "state")
    assert list(extensions.tool_fns) == ["get_result"]
    monkeypatch.setitem(
        globals(),
        "sample_bad_tool_plugin",
        lambda ctx: Plugin(name="sample_bad_tool", tools=[object()]),
    )
    with pytest.raises(ValueError, match="plugins.tools"):
        Extensions(
            config.Config(plugins=[{"use": f"{__name__}:sample_bad_tool_plugin"}]),
            root=isolated / "state",
        )
    monkeypatch.setitem(
        globals(),
        "sample_bad_tools_plugin",
        lambda ctx: Plugin(name="sample_bad_tools", tools=None),
    )
    with pytest.raises(ValueError, match="plugins.tools"):
        Extensions(
            config.Config(plugins=[{"use": f"{__name__}:sample_bad_tools_plugin"}]),
            root=isolated / "state",
        )


def test_context_inbox_and_cron(isolated, monkeypatch):
    class Box:
        prefix = "note-"
        checked = True

        def questions(self):
            return [
                Question("note-1", "title", "body"),
                Question("note-2", "second", "other"),
            ]

        def answer(self, id, answer):
            return "saved"

    monkeypatch.setitem(
        globals(),
        "sample_context_plugin",
        lambda ctx: Plugin(name="sample_context", inboxes=[Box()]),
    )
    cfg = config.Config(
        agents={"allow": ["default"]},
        cron={"agents": ["default"]},
        plugins=[{"use": f"{__name__}:sample_context_plugin"}],
    )
    cron = cfg.hermes.root / "cron"
    cron.mkdir()
    (cron / "jobs.json").write_text(
        json.dumps({"jobs": [{"id": "123456abcdef", "name": "Job"}]})
    )
    extensions = Extensions(cfg, root=isolated / "state")
    ctx = extensions.contexts[0]
    issues = {}
    questions = ctx.inbox.questions(issues)
    assert isinstance(questions, list)
    assert [q["id"] for q in questions] == ["note-1", "note-2"]
    assert [q["id"] for q in ctx.inbox.questions(issues, only="note-1")] == ["note-1"]
    assert issues == {}
    assert ctx.inbox.answer("note-1", "value") == "saved"
    items = list(ctx.cron())
    assert [(item["id"], item["title"]) for item in items] == [
        ("job-123456abcdef", "Job")
    ]


def test_inbox_questions_releases_lock_before_iteration(isolated, monkeypatch):
    class Box:
        prefix = "note-"
        checked = True

        def questions(self):
            return [
                Question("note-1", "first", "body"),
                Question("note-2", "second", "body"),
            ]

        def answer(self, id, answer):
            return "saved"

    extensions = make_extensions(
        isolated, monkeypatch, Plugin(name="sample_lock", inboxes=[Box()])
    )
    ctx = extensions.contexts[0]

    async def scenario():
        def answer(item_id):
            return {"status": ctx.inbox.answer(item_id, "value")}

        async with asyncio.timeout(1):
            for item in ctx.inbox.questions({}):
                assert await ctx.run("answer", answer, item["id"]) == {
                    "status": "saved"
                }

    asyncio.run(scenario())


def test_context_cron_records_issues(isolated, monkeypatch, caplog):
    monkeypatch.setitem(
        globals(),
        "sample_cron_plugin",
        lambda ctx: Plugin(name="sample_cron"),
    )
    cfg = config.Config(
        agents={"allow": ["default"]},
        cron={"agents": ["default"]},
        plugins=[{"use": f"{__name__}:sample_cron_plugin"}],
    )
    cron = cfg.hermes.root / "cron"
    cron.mkdir()
    (cron / "jobs.json").write_text("{")
    extensions = Extensions(cfg, root=isolated / "state")
    ctx = extensions.contexts[0]
    issues = {}
    assert list(ctx.cron(issues)) == []
    assert issues == {"cron/default": EN["profile"]}
    with caplog.at_level("WARNING", logger="hermes_mcp_relay.plugins"):
        assert list(ctx.cron()) == []
    assert "cron unavailable default" in caplog.text


def test_context_run_results_thread_and_audit(isolated, monkeypatch, caplog):
    extensions = make_extensions(isolated, monkeypatch, Plugin(name="sample_run"))
    ctx = extensions.contexts[0]
    main_thread = threading.get_ident()
    threads = []

    def success(value):
        threads.append(threading.get_ident())
        return {
            "id": "t_" + "a" * 16,
            "status": "done",
            "value": value,
        }

    def refuse(value):
        raise Refuse("safe refusal")

    def fail(value):
        raise RuntimeError("private_failure_detail")

    with caplog.at_level("INFO", logger="hermes_mcp_relay.tools"):
        result = asyncio.run(ctx.run("sample_ok", success, "private-argument"))
        refused = asyncio.run(ctx.run("sample_refuse", refuse, "private-argument"))
        failed = asyncio.run(ctx.run("sample_fail", fail, "private-argument"))
    assert result["value"] == "private-argument"
    assert result["id"] == "t_" + "a" * 16
    assert refused == {"error": "safe refusal"}
    assert failed == {"error": EN["unavailable"]}
    assert threads and threads[0] != main_thread
    log = caplog.text
    assert "tool sample_ok done t_aaaaaaaaaaaaaaaa" in log
    assert "tool sample_refuse error -" in log
    assert "tool sample_fail RuntimeError -" in log
    for secret in ("private_failure_detail", "private-argument", "safe refusal"):
        assert secret not in log


def test_context_run_respects_deadline(isolated, monkeypatch):
    extensions = make_extensions(isolated, monkeypatch, Plugin(name="sample_run"))
    ctx = extensions.contexts[0]
    called = []

    def work():
        called.append(True)
        return {"id": "t_" + "a" * 16}

    extensions.deadline = time.monotonic() - 1
    assert asyncio.run(ctx.run("sample_deadline", work)) == {"error": EN["unavailable"]}
    assert called == []
    started = time.monotonic()
    extensions.deadline = time.monotonic() + 0.1

    def slow():
        time.sleep(2)
        return {"id": "t_" + "a" * 16}

    assert asyncio.run(ctx.run("sample_slow", slow)) == {"error": EN["unavailable"]}
    assert time.monotonic() - started < 1


def test_inbox_requires_checked(isolated, monkeypatch):
    class Box:
        prefix = "ask-"

        def questions(self):
            return []

        def answer(self, id, answer):
            return None

    with pytest.raises(ValueError, match="plugins.inboxes"):
        make_extensions(
            isolated,
            monkeypatch,
            Plugin(name="sample_checked", inboxes=[Box()]),
        )


def test_context_run_async_cancellation_and_stopiteration(isolated, monkeypatch):
    extensions = make_extensions(isolated, monkeypatch, Plugin(name="sample_run"))
    ctx = extensions.contexts[0]

    async def scenario():
        async def ok():
            return {"id": "t_" + "a" * 16, "status": "done"}

        assert await ctx.run("sample_async", ok) == {
            "id": "t_" + "a" * 16,
            "status": "done",
        }

        def stop():
            raise StopIteration()

        async with asyncio.timeout(1):
            assert await ctx.run("sample_stop", stop) == {"error": EN["unavailable"]}

        async def quit_():
            raise SystemExit(3)

        assert await ctx.run("sample_quit", quit_) == {"error": EN["unavailable"]}

        def slow():
            time.sleep(0.5)
            return {"status": "done"}

        try:
            async with asyncio.timeout(0.05):
                await ctx.run("sample_cancel", slow)
        except TimeoutError:
            pass
        else:
            raise AssertionError("cancellation was swallowed")

    asyncio.run(scenario())


def test_async_tool_respects_running_deadline(isolated, monkeypatch):
    extensions = make_extensions(isolated, monkeypatch, Plugin(name="sample_run"))
    ctx = extensions.contexts[0]

    async def slow():
        await asyncio.sleep(0.4)
        return {"status": "done"}

    extensions.deadline = time.monotonic() + 0.1
    started = time.monotonic()
    assert asyncio.run(ctx.run("sample_async_deadline", slow)) == {
        "error": EN["unavailable"]
    }
    assert time.monotonic() - started < 0.3


def test_builtin_safe_records_exception_type():
    class FakeService:
        msg = EN

        def agents(self):
            raise sqlite3.OperationalError("private db detail")

    async def scenario():
        list_agents = tools.builtin_tools(FakeService())[0]
        token = tools.begin_audit()
        try:
            assert await list_agents() == {"error": EN["unavailable"]}
            assert tools.audit_state().kind == "OperationalError"
        finally:
            tools.end_audit(token)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "body",
    [
        "def bad(value: str) -> str:\n    return value",
        "def bad() -> dict:\n    return {}",
        "def bad() -> dict[Any, Any]:\n    return {}",
        "def bad() -> dict[str, int]:\n    return {}",
        "def bad() -> dict[str, Any] | None:\n    return {}",
        "def bad() -> Any:\n    return {}",
        "from typing import Dict\ndef bad() -> Dict[str, Any]:\n    return {}",
        "from typing import Mapping\ndef bad() -> Mapping[str, Any]:\n    return {}",
        "from collections.abc import Mapping\ndef bad() -> Mapping:\n    return {}",
        "def bad() -> list[dict]:\n    return []",
        (
            "from typing import TypedDict\n"
            "class Result(TypedDict):\n"
            "    value: str\n"
            "def bad() -> Result:\n"
            "    return {'value': 'x'}"
        ),
        (
            "from enum import Enum\n"
            "class Color(Enum):\n"
            "    RED = 'red'\n"
            "def bad(color: Color) -> dict[str, Any]:\n"
            "    return {}"
        ),
        (
            "from datetime import date\n"
            "def bad(day: date) -> dict[str, Any]:\n"
            "    return {}"
        ),
        "def bad(pair: tuple[int, int]) -> dict[str, Any]:\n    return {}",
    ],
)
def test_plugin_tool_unsupported_annotations_rejected(isolated, monkeypatch, body):
    mod = module(
        isolated,
        monkeypatch,
        f"""
        from typing import Any
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            {textwrap.indent(textwrap.dedent(body), "            ").strip()}
            return Plugin(name="sample_bad_tool", tools=[bad])
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    with pytest.raises(ValueError, match="plugins.tools"):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_plugin_tool_supported_annotations_accepted(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from typing import Any, Literal, Optional
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def sample(
                name: str,
                count: int = 0,
                tags: list[str] | None = None,
                kind: Literal["a", "b"] = "a",
                extra: Optional[dict[str, Any]] = None,
            ) -> dict[str, Any]:
                \"\"\"Sample tool.\"\"\"
                return {"name": name}

            return Plugin(name="sample_good_tool", tools=[sample])
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    extensions = Extensions(config.load(path), path=path, root=isolated / "state")
    assert list(extensions.tool_fns) == ["sample"]


def test_check_rejects_invalid_tool_definition(isolated, monkeypatch):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            def bad(value: str) -> str:
                return value

            return Plugin(name="sample_bad_check_tool", tools=[bad])
        """,
    )
    path = write_config(
        isolated,
        f"""
        [[plugins]]
        use = "{mod}:create"
        """,
    )
    write_secrets(isolated)
    before = {str(p.relative_to(isolated)) for p in isolated.rglob("*")}
    result = run_cli(isolated, "check", "--config", str(path))
    after = {str(p.relative_to(isolated)) for p in isolated.rglob("*")}
    assert result.returncode != 0
    assert "plugins.tools" in result.stderr
    assert "Traceback" not in result.stderr
    assert before == after


@pytest.fixture
def call_tool(isolated, monkeypatch, caplog):
    """Call tools of the given plugins as MCP does and read the audit lines."""
    monkeypatch.setattr(FastMCP, "streamable_http_app", lambda self: self)
    caplog.set_level("INFO", logger="hermes_mcp_relay.tools")

    class Caller:
        def load(self, *items):
            self.extensions = make_extensions(isolated, monkeypatch, *items)
            self.ctx = self.extensions.contexts[0]
            root = isolated / "state"
            root.mkdir(mode=0o700)
            service = Service(self.extensions.cfg, Ledger(root), self.extensions)
            self.server = app(service, "key").inner

        async def __call__(self, name, **arguments):
            return (await self.server.call_tool(name, arguments))[1]

        @property
        def lines(self):
            return [
                record.getMessage()
                for record in caplog.records
                if record.name == "hermes_mcp_relay.tools"
            ]

    return Caller()


def test_plugin_tool_refusal_has_one_shape(call_tool):
    def refuse_any() -> dict[str, Any]:
        raise Refuse("why")

    def refuse_str() -> dict[str, str]:
        raise Refuse("why")

    call_tool.load(Plugin(name="sample_shape", tools=[refuse_any, refuse_str]))
    for name in ("refuse_any", "refuse_str"):
        assert asyncio.run(call_tool(name)) == {"error": "why"}


def test_audit_kind_belongs_to_the_final_result(call_tool):
    def ok():
        return {"status": "done"}

    def crash():
        raise ZeroDivisionError()

    def refuse():
        raise Refuse("no")

    async def recovered() -> dict[str, Any]:
        await call_tool.ctx.run("crash", crash)
        await call_tool.ctx.run("ok", ok)
        return {"error": "own error"}

    async def refused_later() -> dict[str, Any]:
        await call_tool.ctx.run("crash", crash)
        result = await call_tool.ctx.run("refuse", refuse)
        return {"error": result["error"]}

    async def copied() -> dict[str, Any]:
        result = await call_tool.ctx.run("crash", crash)
        return {"error": result["error"]}

    async def first_of_two() -> dict[str, Any]:
        first = await call_tool.ctx.run("crash", crash)
        await call_tool.ctx.run("ok", ok)
        return first

    async def refused_first() -> dict[str, Any]:
        first = await call_tool.ctx.run("refuse", refuse)
        await call_tool.ctx.run("crash", crash)
        return first

    names = [recovered, refused_later, copied, first_of_two, refused_first]
    call_tool.load(Plugin(name="sample_final", tools=names))
    for fn in names:
        assert "error" in asyncio.run(call_tool(fn.__name__))
    assert call_tool.lines == [
        "tool recovered error -",
        "tool refused_later error -",
        "tool copied ZeroDivisionError -",
        "tool first_of_two ZeroDivisionError -",
        "tool refused_first error -",
    ]


def test_work_left_behind_writes_its_own_audit_line(call_tool):
    tasks = []

    async def later() -> dict[str, Any]:
        released = asyncio.Event()

        async def work():
            await released.wait()
            return await call_tool.ctx.run("left_behind", lambda: {"status": "sent"})

        async def slow():
            await released.wait()
            return {"status": "late"}

        tasks.append(asyncio.create_task(work()))
        tasks.append(asyncio.create_task(call_tool.ctx.run("still_running", slow)))
        await asyncio.sleep(0)
        tasks.append(released)
        return {"status": "done"}

    call_tool.load(Plugin(name="sample_later", tools=[later]))

    async def scenario():
        assert await call_tool("later") == {"status": "done"}
        assert call_tool.lines == ["tool later done -"]
        tasks.pop().set()
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    assert call_tool.lines[0] == "tool later done -"
    assert sorted(call_tool.lines[1:]) == [
        "tool left_behind sent -",
        "tool still_running late -",
    ]


def test_ctx_run_in_a_synchronous_tool_writes_one_line(call_tool):
    def crash():
        raise ZeroDivisionError()

    def nested() -> dict[str, Any]:
        return asyncio.run(call_tool.ctx.run("inner", crash))

    call_tool.load(Plugin(name="sample_nested", tools=[nested]))
    assert asyncio.run(call_tool("nested")) == {"error": EN["unavailable"]}
    assert call_tool.lines == ["tool nested ZeroDivisionError -"]


@pytest.mark.parametrize("sync", [False, True])
def test_cancelled_tool_call_propagates_and_is_audited(call_tool, sync):
    started = threading.Event()
    release = threading.Event()

    async def wait() -> dict[str, Any]:
        started.set()
        await asyncio.sleep(10)

    def wait_sync() -> dict[str, Any]:
        started.set()
        release.wait(10)

    fn = wait_sync if sync else wait
    call_tool.load(Plugin(name="sample_wait", tools=[fn]))

    async def scenario():
        task = asyncio.create_task(call_tool(fn.__name__))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert call_tool.lines == [f"tool {fn.__name__} CancelledError -"]


@pytest.mark.parametrize(
    "error", [RuntimeError, StopIteration, SystemExit, KeyboardInterrupt]
)
def test_inbox_answer_with_a_failing_check(call_tool, error):
    """ctx.inbox.answer treats a raising check like the built-in reply does."""
    raised = []

    def answer(id: str) -> dict[str, Any]:
        try:
            call_tool.ctx.inbox.answer(id, "red")
        except Refuse as refusal:
            raised.append(str(refusal))
            raise

    call_tool.load(
        Plugin(
            name="sample_check",
            tools=[answer],
            inboxes=[Box("ask-", answer=lambda: raised.append("stored"))],
            checks=[lambda agent, text: fail(error("private"))],
        )
    )
    assert asyncio.run(call_tool("answer", id="ask-1")) == {"error": EN["unavailable"]}
    assert raised == [EN["unavailable"]]
    assert asyncio.run(call_tool("reply", id="ask-1", answer="red")) == {
        "error": EN["unavailable"]
    }
    assert raised == [EN["unavailable"]]

    async def submit():
        async with asyncio.timeout(5):
            return await call_tool(
                "submit_task", title="title", body="body", request_id="r-1"
            )

    assert asyncio.run(submit()) == {"error": EN["unavailable"]}
    assert call_tool.lines == [
        f"tool answer {error.__name__} -",
        f"tool reply {error.__name__} -",
        f"tool submit_task {error.__name__} -",
    ]
