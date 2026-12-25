import json
import secrets
import socket
import sqlite3
import textwrap
import threading
import time
from contextlib import closing

import pytest
import uvicorn

from hermes_mcp_relay import cli, config, lane, profiles
from hermes_mcp_relay.ledger import Ledger
from hermes_mcp_relay.messages import Refuse
from hermes_mcp_relay.plugins import Extensions, Worker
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
            out = ctx.data_dir / "result.txt"

            def start():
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
        ("tools", "plugins.tools"),
        ("turns", "plugins.turns"),
        ("destinations", "plugins.destinations"),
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
    assert names == {"sample_schema_items", "sample_schema_items_idx"}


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

            return Plugin(
                name="sample_background",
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
    assert log.read_text().splitlines() == ["stop"]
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
