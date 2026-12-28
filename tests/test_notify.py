import base64
import json
import os
import secrets
import sqlite3
import sys
import textwrap
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest

from hermes_mcp_relay import cli, config, destinations, notify, profiles
from hermes_mcp_relay.ledger import Ledger
from hermes_mcp_relay.plugins import Extensions

URL = "https://script.google.com/macros/s/preview/exec"
LOCAL_URL = "http://127.0.0.1:9/events"
TASK = "t_" + "f" * 16
ONCE = "0" * 32
JOB = "123456abcdef"
KEY = "whsec_" + base64.b64encode(b"k" * 32).decode()
NEW_KEY = "whsec_" + base64.b64encode(b"n" * 32).decode()


def module(isolated, monkeypatch, source):
    name = "sample_notify_" + secrets.token_hex(4)
    (isolated / f"{name}.py").write_text(textwrap.dedent(source))
    monkeypatch.syspath_prepend(str(isolated))
    return name


FAKE = """
from pathlib import Path
from hermes_mcp_relay.plugins import Plugin

def create(ctx):
    log = Path(ctx.settings["log"])
    mode = ctx.settings.get("mode", "ok")
    result = ctx.settings.get("result", "sent")
    dest_names = ctx.settings.get("dest_names", [ctx.settings["name"]])

    class Dest:
        give_up_after = ctx.settings.get("give_up_after", 3600)

        def __init__(self, name):
            self.name = name

        def target(self):
            if mode == "bad_target":
                raise ValueError("https://secret.invalid/token=supersecret")
            return ctx.settings.get("target", "local")

        def send(self, notice):
            if mode == "raise":
                raise RuntimeError("https://secret.invalid/token=supersecret")
            with log.open("a") as f:
                f.write(
                    f"{self.name} {notice.id} {notice.event} {notice.once}\\n"
                )
            if mode == "busy":
                return "busy"
            return result

    return Plugin(
        name=ctx.settings["name"],
        destinations=[Dest(name) for name in dest_names],
    )
"""


def setup_config(isolated, plugins):
    path = isolated / "config.toml"
    config.init(path)
    path.write_text(
        f"""
[agents]
allow = ["default"]

{plugins}
"""
    )
    env = isolated / "secrets.env"
    env.chmod(0o600)
    return path, env


def set_values(env, api_key, values, stamp):
    lines = [f"API_KEY={api_key}", *(f"{k}={v}" for k, v in values.items())]
    env.write_text("\n".join(lines) + "\n")
    env.chmod(0o600)
    os.utime(env, (stamp, stamp))


def set_env(env, api_key, url, key, stamp):
    set_values(env, api_key, {"NOTIFY_URL": url, "NOTIFY_KEY": key}, stamp)


def write_webhook_plugins():
    return """
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
"""


def write_webhook(
    name="webhook",
    url_secret="NOTIFY_URL",
    key_secret="NOTIFY_KEY",
):
    return f"""
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = [{json.dumps(url_secret)}, {json.dumps(key_secret)}]
[plugins.settings]
name = {json.dumps(name)}
url_secret = {json.dumps(url_secret)}
key_secret = {json.dumps(key_secret)}
"""


def write_apps_script(
    name="apps_script",
    url_secret="NOTIFY_URL",
    key_secret="NOTIFY_KEY",
):
    return f"""
[[plugins]]
use = "hermes_mcp_relay.destinations:apps_script"
secrets = [{json.dumps(url_secret)}, {json.dumps(key_secret)}]
[plugins.settings]
name = {json.dumps(name)}
url_secret = {json.dumps(url_secret)}
key_secret = {json.dumps(key_secret)}
"""


def write_fake_plugin(mod, log, name="sample_a", **settings):
    lines = [
        "[[plugins]]",
        f'use = "{mod}:create"',
        "[plugins.settings]",
        f'name = "{name}"',
        f"log = {json.dumps(str(log))}",
    ]
    for key, value in settings.items():
        lines.append(f"{key} = {json.dumps(value)}")
    return "\n".join(lines) + "\n"


def record(ledger, task, turn, event, when):
    with ledger.transaction() as db:
        db.execute(
            """insert or ignore into tasks(
               id,request_id,signature,agent,title,body,queued
               ) values(?,?,?,?,?,?,?)""",
            (task, "req-" + task, "sig", "default", "title", "body", when),
        )
        db.execute(
            "insert or replace into events values(?,?,?,?)",
            (task, turn, event, when),
        )


def old_store(ledger, notices=(), window=None, windows=None):
    path = ledger.root / "notify.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("create table window(start real not null, enabled integer not null)")
        db.execute(
            """create table notices(
               once_key text primary key, item text not null, event text not null,
               occurred real not null, result text not null, attempts integer default 0,
               first_try real, due real not null)"""
        )
        for row in (
            windows if windows is not None else ([window] if window is not None else [])
        ):
            db.execute("insert into window values(?,?)", row)
        for row in notices:
            db.execute(
                """insert into notices(
                   once_key,item,event,occurred,result,attempts,first_try,due
                   ) values(?,?,?,?,?,?,?,?)""",
                row,
            )


def test_apps_script(monkeypatch):
    received = []

    def request(*args):
        received.append(args)
        if len(received) == 1:
            return 302, "https://script.googleusercontent.com/output?ok", b""
        return 200, None, b'{"ok":true}'

    monkeypatch.setattr(destinations, "request", request)
    assert destinations.send_apps_script(URL, "value", TASK, "question", ONCE) == "sent"
    assert received[0][:3] == ("script.google.com", "POST", "/macros/s/preview/exec")
    assert json.loads(received[0][3]) == {
        "id": TASK,
        "key": "value",
        "event": "question",
        "once": ONCE,
    }
    assert received[1] == ("script.googleusercontent.com", "GET", "/output?ok")
    monkeypatch.setattr(
        destinations, "request", lambda *_: (302, "https://invalid/", b"")
    )
    assert destinations.send_apps_script(URL, "value", TASK, "done", ONCE) == "redirect"
    assert (
        destinations.send_apps_script(URL + "?", "value", TASK, "done", ONCE)
        == "format"
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (201, "sent"),
        (301, "rejected"),
        (400, "rejected"),
        (408, "network"),
        (429, "network"),
        (500, "network"),
    ],
)
def test_webhook(monkeypatch, code, expected):
    class Connection:
        status = code

        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, *args):
            assert method == "POST" and path == "/notify?q=1"

        def getresponse(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(destinations.http.client, "HTTPSConnection", Connection)
    key = "whsec_" + base64.b64encode(os.urandom(32)).decode()
    assert (
        destinations.send_webhook(
            "https://localhost/notify?q=1", key, TASK, "failed", ONCE
        )
        == expected
    )
    with pytest.raises(ValueError, match="NOTIFY_URL"):
        destinations.endpoint("http://invalid/")
    with pytest.raises(ValueError, match="NOTIFY_KEY"):
        destinations.secret("whsec_short")


def test_queue(isolated, monkeypatch):
    path, env = setup_config(
        isolated,
        """
[[plugins]]
use = "hermes_mcp_relay.destinations:apps_script"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
""",
    )
    api = config.credentials(env)[0]["API_KEY"]

    def set_url(url, stamp):
        set_env(env, api, url, "value", stamp)

    now = int(time.time()) + 10
    set_url(URL, now)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)

    calls = []

    def send(url, key, identifier, event, once):
        calls.append(once)
        return "busy"

    monkeypatch.setattr(destinations, "send_apps_script", send)
    record(ledger, TASK, 0, "question", now)
    worker.tick(now)
    record(ledger, TASK, 1, "question", now + 1)
    worker.tick(now + 1)
    worker.tick(now + 30)
    assert len(calls) == 1
    worker.tick(now + 31)
    assert calls == [calls[0]] * 2
    worker.tick(now + 18001)
    assert len(calls) == 2
    record(ledger, TASK, 2, "question", now + 18002)
    worker.tick(now + 18002)
    set_url("", now + 18003)
    worker.tick(now + 18003)
    record(ledger, TASK, 3, "question", now + 18004)
    set_url(URL, now + 18010)
    worker.tick(now + 18100)
    assert len(calls) == 3
    record(ledger, TASK, 4, "question", now + 18101)
    worker.tick(now + 18101)
    assert len(calls) == 4
    worker.tick(now + 18102 + notify.DAY)
    with closing(sqlite3.connect(worker.store)) as db:
        assert not db.execute("select * from notices").fetchall()
    assert len(calls) == 4


def test_url_empty_stops_notifications(isolated, monkeypatch):
    path, env = setup_config(isolated, write_webhook_plugins())
    api = config.credentials(env)[0]["API_KEY"]
    now = int(time.time()) + 100
    set_env(env, api, LOCAL_URL, KEY, now)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    calls = []
    monkeypatch.setattr(
        destinations,
        "send_webhook",
        lambda url, key, identifier, event, once: calls.append(identifier) or "sent",
    )
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    set_env(env, api, "", KEY, now + 0.5)
    worker.tick(now + 1)
    record(ledger, TASK, 1, "done", now + 2)
    worker.tick(now + 2)
    assert calls == []
    with closing(sqlite3.connect(worker.store)) as db:
        assert db.execute("select enabled from window").fetchone()[0] == 0
    set_env(env, api, LOCAL_URL, KEY, now + 3.5)
    worker.tick(now + 4)
    assert calls == []
    record(ledger, TASK, 2, "done", now + 5)
    worker.tick(now + 5)
    assert calls == [TASK]


def test_key_rotation_without_restart(isolated, monkeypatch):
    path, env = setup_config(isolated, write_webhook_plugins())
    api = config.credentials(env)[0]["API_KEY"]
    now = int(time.time()) + 100
    set_env(env, api, LOCAL_URL, KEY, now)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    calls = []

    def send(url, key, identifier, event, once):
        calls.append((url, key, identifier, event))
        return "sent"

    monkeypatch.setattr(destinations, "send_webhook", send)
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    assert calls == [(LOCAL_URL, KEY, TASK, "done")]
    new_url = "http://127.0.0.1:10/events"
    set_env(env, api, new_url, NEW_KEY, now + 2)
    record(ledger, TASK, 1, "failed", now + 2)
    worker.tick(now + 2)
    assert calls == [
        (LOCAL_URL, KEY, TASK, "done"),
        (new_url, NEW_KEY, TASK, "failed"),
    ]


def test_webhook_and_apps_script_with_separate_secrets(isolated, monkeypatch):
    path, env = setup_config(
        isolated,
        write_webhook("ops_webhook", "WEBHOOK_URL", "WEBHOOK_KEY")
        + "\n"
        + write_apps_script("ops_apps_script", "APPS_URL", "APPS_KEY"),
    )
    api = config.credentials(env)[0]["API_KEY"]
    now = int(time.time()) + 100
    set_values(
        env,
        api,
        {
            "WEBHOOK_URL": LOCAL_URL,
            "WEBHOOK_KEY": KEY,
            "APPS_URL": URL,
            "APPS_KEY": "value",
        },
        now,
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    assert list(extensions.destinations) == ["ops_webhook", "ops_apps_script"]
    assert extensions.destinations["ops_webhook"].target() == LOCAL_URL
    assert extensions.destinations["ops_apps_script"].target() == URL
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    calls = []
    monkeypatch.setattr(
        destinations,
        "send_webhook",
        lambda url, key, identifier, event, once: (
            calls.append(("webhook", url, key, identifier, event)) or "sent"
        ),
    )
    monkeypatch.setattr(
        destinations,
        "send_apps_script",
        lambda url, key, identifier, event, once: (
            calls.append(("apps", url, key, identifier, event)) or "sent"
        ),
    )
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    assert sorted(calls) == sorted(
        [
            ("webhook", LOCAL_URL, KEY, TASK, "done"),
            ("apps", URL, "value", TASK, "done"),
        ]
    )
    with closing(sqlite3.connect(worker.store)) as db:
        rows = dict(db.execute("select destination,result from notices").fetchall())
    assert rows == {"ops_webhook": "sent", "ops_apps_script": "sent"}


def test_check_webhook_and_apps_script_with_separate_secrets(
    isolated, monkeypatch, capsys
):
    path, env = setup_config(
        isolated,
        write_webhook("ops_webhook", "WEBHOOK_URL", "WEBHOOK_KEY")
        + "\n"
        + write_apps_script("ops_apps_script", "APPS_URL", "APPS_KEY"),
    )
    api = config.credentials(env)[0]["API_KEY"]
    set_values(
        env,
        api,
        {
            "WEBHOOK_URL": LOCAL_URL,
            "WEBHOOK_KEY": KEY,
            "APPS_URL": URL,
            "APPS_KEY": "value",
        },
        int(time.time()) + 100,
    )
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), "check"])
    cli.main()
    output = capsys.readouterr()
    text = output.out + output.err
    assert "Configuration checked." in text
    assert LOCAL_URL not in text and URL not in text and KEY not in text


def test_two_webhooks_with_different_names_and_secrets(isolated, monkeypatch):
    second_url = "http://127.0.0.1:10/events"
    path, env = setup_config(
        isolated,
        write_webhook("ops_one", "ONE_URL", "ONE_KEY")
        + "\n"
        + write_webhook("ops_two", "TWO_URL", "TWO_KEY"),
    )
    api = config.credentials(env)[0]["API_KEY"]
    now = int(time.time()) + 100
    set_values(
        env,
        api,
        {
            "ONE_URL": LOCAL_URL,
            "ONE_KEY": KEY,
            "TWO_URL": second_url,
            "TWO_KEY": NEW_KEY,
        },
        now,
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    assert list(extensions.destinations) == ["ops_one", "ops_two"]
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    calls = []
    monkeypatch.setattr(
        destinations,
        "send_webhook",
        lambda url, key, identifier, event, once: (
            calls.append((url, key, identifier)) or "sent"
        ),
    )
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    assert sorted(calls) == sorted(
        [
            (LOCAL_URL, KEY, TASK),
            (second_url, NEW_KEY, TASK),
        ]
    )


def test_builtin_destination_rejects_unknown_settings(isolated):
    path, _ = setup_config(
        isolated,
        """
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
[plugins.settings]
unknown = "value"
""",
    )
    with pytest.raises(ValueError, match="plugins.settings"):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_builtin_destination_errors_use_configured_secret_names(isolated):
    path, env = setup_config(
        isolated, write_webhook("ops_webhook", "WEBHOOK_URL", "WEBHOOK_KEY")
    )
    api = config.credentials(env)[0]["API_KEY"]
    now = int(time.time()) + 100
    set_values(
        env,
        api,
        {
            "WEBHOOK_URL": "http://secret-host.invalid/private",
            "WEBHOOK_KEY": KEY,
        },
        now,
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    with pytest.raises(ValueError, match="^WEBHOOK_URL$"):
        extensions.destinations["ops_webhook"].target()
    set_values(
        env,
        api,
        {"WEBHOOK_URL": LOCAL_URL, "WEBHOOK_KEY": "invalid"},
        now,
    )
    with pytest.raises(ValueError, match="^WEBHOOK_KEY$"):
        extensions.destinations["ops_webhook"].target()


def test_apps_script_errors_use_configured_secret_names(isolated):
    path, env = setup_config(
        isolated, write_apps_script("ops_apps_script", "APPS_URL", "APPS_KEY")
    )
    api = config.credentials(env)[0]["API_KEY"]
    now = int(time.time()) + 100
    set_values(
        env,
        api,
        {
            "APPS_URL": "http://secret-host.invalid/private",
            "APPS_KEY": "value",
        },
        now,
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    with pytest.raises(ValueError, match="^APPS_URL$"):
        extensions.destinations["ops_apps_script"].target()
    set_values(env, api, {"APPS_URL": URL, "APPS_KEY": ""}, now)
    with pytest.raises(ValueError, match="^APPS_KEY$"):
        extensions.destinations["ops_apps_script"].target()


@pytest.mark.parametrize(
    "setting",
    ["name = 123", "url_secret = true", "key_secret = []"],
)
def test_builtin_destination_rejects_invalid_setting_types(isolated, setting):
    path, _ = setup_config(
        isolated,
        f"""
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
[plugins.settings]
{setting}
""",
    )
    with pytest.raises(ValueError, match="plugins.settings"):
        Extensions(config.load(path), path=path, root=isolated / "state")


@pytest.mark.parametrize("use", ["webhook", "apps_script"])
def test_empty_url_still_checks_key_declaration(isolated, use):
    path, _ = setup_config(
        isolated,
        f"""
[[plugins]]
use = "hermes_mcp_relay.destinations:{use}"
secrets = ["NOTIFY_URL"]
""",
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    with pytest.raises(ValueError, match="plugins.secrets"):
        extensions.destinations[use].target()


@pytest.mark.parametrize("use", ["webhook", "apps_script"])
def test_check_empty_url_rejects_undeclared_key(isolated, monkeypatch, use):
    path, _ = setup_config(
        isolated,
        f"""
[[plugins]]
use = "hermes_mcp_relay.destinations:{use}"
secrets = ["NOTIFY_URL"]
""",
    )
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), "check"])
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert "plugins.secrets" in str(caught.value)


@pytest.mark.parametrize("use", ["webhook", "apps_script"])
def test_empty_url_skips_key_format_validation(isolated, use):
    path, env = setup_config(
        isolated,
        f"""
[[plugins]]
use = "hermes_mcp_relay.destinations:{use}"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
""",
    )
    api = config.credentials(env)[0]["API_KEY"]
    set_values(
        env,
        api,
        {"NOTIFY_URL": "", "NOTIFY_KEY": "not-a-key"},
        int(time.time()) + 100,
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    assert extensions.destinations[use].target() is None


@pytest.mark.parametrize("failure", ["raise", "bad_target"])
def test_one_destination_failure_does_not_affect_other(
    isolated, monkeypatch, caplog, failure
):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha")
        + "\n"
        + write_fake_plugin(mod, log, "beta", mode=failure)
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    caplog.set_level("WARNING", logger=notify.__name__)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and lines[0].startswith("alpha ")
    with closing(sqlite3.connect(worker.store)) as db:
        rows = dict(db.execute("select destination,result from notices").fetchall())
    assert rows["alpha"] == "sent"
    if failure == "raise":
        assert rows["beta"] == "pending"
    else:
        assert "beta" not in rows
    assert "supersecret" not in caplog.text
    assert "secret.invalid" not in caplog.text


def test_destinations_retry_and_send_independently(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha")
        + "\n"
        + write_fake_plugin(mod, log, "beta", mode="busy")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    with closing(sqlite3.connect(worker.store)) as db:
        rows = dict(db.execute("select destination,result from notices").fetchall())
        tries = dict(db.execute("select destination,attempts from notices").fetchall())
    assert rows == {"alpha": "sent", "beta": "pending"}
    assert tries == {"alpha": 1, "beta": 1}
    before = log.read_text().splitlines()
    worker.tick(now + 31)
    after = log.read_text().splitlines()
    assert len(before) == 2
    assert after[:2] == before
    assert len(after) == 3 and after[2].startswith("beta ")


def test_give_up_is_per_destination(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha", mode="busy", give_up_after=10)
        + "\n"
        + write_fake_plugin(mod, log, "beta", mode="busy", give_up_after=100)
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    worker.tick(now + 31)
    with closing(sqlite3.connect(worker.store)) as db:
        rows = dict(
            db.execute(
                "select destination,result from notices order by destination"
            ).fetchall()
        )
        tries = dict(
            db.execute(
                "select destination,attempts from notices order by destination"
            ).fetchall()
        )
    assert rows == {"alpha": "expired", "beta": "pending"}
    assert tries == {"alpha": 2, "beta": 2}


def test_slow_send_uses_completion_time_for_backoff(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    clock = [now + 1]
    calls = []
    original_target = worker.destinations["alpha"].target

    def target():
        return original_target()

    def send(notice):
        calls.append(notice.id)
        clock[0] = now + 20
        return "busy"

    worker.destinations["alpha"].target = target
    worker.destinations["alpha"].send = send
    monkeypatch.setattr(notify.time, "time", lambda: clock[0])
    worker.tick(now + 1)
    assert calls == [TASK]
    with closing(sqlite3.connect(worker.store)) as db:
        due = db.execute("select due from notices where item=?", (TASK,)).fetchone()[0]
    assert due == now + 50
    clock[0] = now + 31
    worker.tick(now + 31)
    assert calls == [TASK]
    clock[0] = now + 51
    worker.tick(now + 51)
    assert calls == [TASK, TASK]


def test_resume_cutoff_uses_actual_time_after_slow_destination(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha")
        + "\n"
        + write_fake_plugin(mod, log, "beta")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    base = int(time.time()) + 1000
    clock = [base]
    monkeypatch.setattr(notify.time, "time", lambda: clock[0])
    worker.tick(base)
    active = [False]
    original_beta = worker.destinations["beta"].target
    worker.destinations["beta"].target = lambda: original_beta() if active[0] else None
    clock[0] = base + 10
    worker.tick(base + 10)
    active[0] = True
    record(ledger, TASK, 0, "done", base + 1)
    other_task = "t_" + "e" * 16
    record(ledger, other_task, 0, "done", base + 24)
    original_alpha_send = worker.destinations["alpha"].send

    def alpha_send(notice):
        result = original_alpha_send(notice)
        clock[0] = base + 28
        return result

    worker.destinations["alpha"].send = alpha_send
    clock[0] = base + 20
    worker.tick(base + 20)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and lines[0].startswith("alpha ")
    clock[0] = base + 40
    worker.tick(base + 40)
    assert not [
        line for line in log.read_text().splitlines() if line.startswith("beta ")
    ]
    record(ledger, other_task, 1, "done", base + 41)
    clock[0] = base + 41
    worker.tick(base + 41)
    beta_lines = [
        line for line in log.read_text().splitlines() if line.startswith("beta ")
    ]
    assert len(beta_lines) == 1 and other_task in beta_lines[0]


def test_target_none_pauses_only_that_destination(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha")
        + "\n"
        + write_fake_plugin(mod, log, "beta")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    paused = [True]
    worker.destinations["beta"].target = lambda: None if paused[0] else "local"
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    record(ledger, TASK, 1, "done", now + 2)
    worker.tick(now + 2)
    lines = log.read_text().splitlines()
    assert len(lines) == 2 and all(line.startswith("alpha ") for line in lines)
    with closing(sqlite3.connect(worker.store)) as db:
        windows = dict(db.execute("select destination,enabled from window").fetchall())
    assert windows == {"alpha": 1, "beta": 0}
    paused[0] = False
    worker.tick(now + 30)
    assert not [
        line for line in log.read_text().splitlines() if line.startswith("beta ")
    ]
    record(ledger, TASK, 2, "done", now + 31)
    worker.tick(now + 31)
    beta_lines = [
        line for line in log.read_text().splitlines() if line.startswith("beta ")
    ]
    assert len(beta_lines) == 1 and " done " in beta_lines[0]


def test_resume_skips_paused_events_without_secrets_change(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    active = [False]
    original = worker.destinations["alpha"].target
    worker.destinations["alpha"].target = lambda: original() if active[0] else None
    worker.tick(now + 10)
    record(ledger, TASK, 0, "done", now + 20)
    worker.tick(now + 20)
    worker.tick(now + 30)
    active[0] = True
    worker.tick(now + 40)
    assert not log.exists()
    record(ledger, TASK, 1, "done", now + 41)
    worker.tick(now + 41)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and " done " in lines[0]


def test_one_plugin_can_expose_multiple_destinations(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(
        isolated,
        write_fake_plugin(mod, log, "sample_multi", dest_names=["alpha", "beta"]),
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    assert list(extensions.destinations) == ["alpha", "beta"]
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    assert sorted(log.read_text().splitlines()) == [
        f"alpha {TASK} done {notify.once_for(('task', TASK, 0))}",
        f"beta {TASK} done {notify.once_for(('task', TASK, 0))}",
    ]
    with closing(sqlite3.connect(worker.store)) as db:
        rows = dict(db.execute("select destination,result from notices").fetchall())
    assert rows == {"alpha": "sent", "beta": "sent"}


def test_duplicate_destination_name_rejected(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(
        isolated,
        write_fake_plugin(mod, log, "sample_a", dest_names=["dup", "dup"]),
    )
    with pytest.raises(ValueError, match="plugins.destinations"):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_duplicate_destination_name_across_plugins_rejected(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "sample_a", dest_names=["dup"])
        + "\n"
        + write_fake_plugin(mod, log, "sample_b", dest_names=["dup"])
    )
    path, _ = setup_config(isolated, plugins)
    with pytest.raises(ValueError, match="plugins.destinations"):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_invalid_destination_name_rejected(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(
        isolated,
        write_fake_plugin(mod, log, "sample_a", dest_names=["Bad-Name"]),
    )
    with pytest.raises(ValueError, match="plugins.destinations"):
        Extensions(config.load(path), path=path, root=isolated / "state")


@pytest.mark.parametrize(
    ("settings", "match"),
    [
        ("give_up_after = 0", "plugins.destinations"),
        ("give_up_after = true", "plugins.destinations"),
    ],
)
def test_invalid_destination_rejected(isolated, monkeypatch, settings, match):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(
        isolated,
        f"""
[[plugins]]
use = "{mod}:create"
[plugins.settings]
name = "sample_a"
log = {json.dumps(str(log))}
{settings}
""",
    )
    with pytest.raises(ValueError, match=match):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_migrated_notices_do_not_resend_sent(isolated, monkeypatch):
    path, env = setup_config(isolated, write_webhook_plugins())
    api = config.credentials(env)[0]["API_KEY"]
    now = int(time.time()) + 100
    set_env(env, api, LOCAL_URL, KEY, now)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    sent_task = "t_" + "a" * 16
    pending_task = "t_" + "b" * 16
    record(ledger, sent_task, 0, "done", now)
    record(ledger, pending_task, 0, "done", now)
    sent_once = notify.once_for(("task", sent_task, 0))
    pending_once = notify.once_for(("task", pending_task, 0))
    old_store(
        ledger,
        [
            (sent_once, sent_task, "done", now, "sent", 1, now, now),
            (pending_once, pending_task, "done", now, "pending", 0, None, now),
        ],
        window=(now - 100, 1),
    )
    calls = []
    monkeypatch.setattr(
        destinations,
        "send_webhook",
        lambda url, key, identifier, event, once: (
            calls.append((identifier, event, once)) or "sent"
        ),
    )
    worker = notify.Notifier(cfg, path, ledger, extensions)
    with closing(sqlite3.connect(worker.store)) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 1
        rows = db.execute(
            "select destination,once_key,result from notices order by once_key"
        ).fetchall()
    assert {(destination, once): result for destination, once, result in rows} == {
        ("webhook", sent_once): "sent",
        ("webhook", pending_once): "pending",
    }
    worker.tick(now)
    assert calls == [(pending_task, "done", pending_once)]
    worker.tick(now + 10)
    assert calls == [(pending_task, "done", pending_once)]


def test_migration_failure_rolls_back(isolated):
    path, _ = setup_config(isolated, write_webhook_plugins())
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    now = int(time.time())
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db, db:
        db.execute("create table window(unknown text)")
        db.execute(
            """create table notices(
               once_key text primary key, item text not null, event text not null,
               occurred real not null, result text not null, attempts integer default 0,
               first_try real, due real not null)"""
        )
        db.execute(
            "insert into notices values(?,?,?,?,?,?,?,?)",
            ("once", TASK, "done", now, "sent", 1, now, now),
        )
    with pytest.raises(ValueError, match="notify.schema|notify schema"):
        notify.Notifier(cfg, path, ledger, extensions)
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 0
        tables = {
            row[0]
            for row in db.execute("select name from sqlite_master where type='table'")
        }
        assert "notices" in tables and "notices_v0" not in tables
        columns = {row[1] for row in db.execute("pragma table_info(notices)")}
        assert "destination" not in columns
        assert db.execute("select count(*) from notices").fetchone()[0] == 1


def test_migration_runs_once_with_concurrent_openers(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha")
        + "\n"
        + write_fake_plugin(mod, log, "beta")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    now = int(time.time())
    once = notify.once_for(("task", TASK, 0))
    old_store(
        ledger,
        [(once, TASK, "done", now, "sent", 1, now, now)],
        window=(now - 100, 1),
    )
    errors = []
    barrier = threading.Barrier(6)

    def open_worker():
        try:
            barrier.wait(timeout=5)
            notify.Notifier(cfg, path, Ledger(isolated), extensions)
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=open_worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 1
        rows = db.execute(
            "select destination,once_key from notices order by destination"
        ).fetchall()
    assert rows == [("alpha", once), ("beta", once)]


def test_migration_uses_first_old_window_row(isolated):
    path, _ = setup_config(isolated, write_webhook_plugins())
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    now = int(time.time())
    old_store(
        ledger,
        windows=[(now - 100, 1), (now - 200, 0)],
    )
    notify.Notifier(cfg, path, ledger, extensions)
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 1
        rows = db.execute("select destination,start,enabled from window").fetchall()
    assert rows == [("webhook", now - 100, 1)]


def test_no_destinations_leaves_store_untouched_until_configured(isolated):
    path, _ = setup_config(isolated, "")
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    now = int(time.time())
    once = notify.once_for(("task", TASK, 0))
    old_store(
        ledger,
        notices=[(once, TASK, "done", now, "sent", 1, now, now)],
        window=(now - 100, 1),
    )
    worker = notify.Notifier(cfg, path, ledger, extensions)
    assert worker.destinations == {}
    worker.tick(now)
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 0
        columns = {row[1] for row in db.execute("pragma table_info(notices)")}
        assert "destination" not in columns
        assert db.execute("select count(*) from notices").fetchone()[0] == 1
    path.write_text(
        f"""
[agents]
allow = ["default"]

{write_webhook_plugins()}
"""
    )
    configured = Extensions(config.load(path), path=path, root=isolated / "state")
    notify.Notifier(config.load(path), path, ledger, configured)
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 1
        rows = db.execute("select destination,once_key,result from notices").fetchall()
    assert rows == [("webhook", once, "sent")]


def test_no_destinations_does_not_create_notify_store(isolated):
    path, _ = setup_config(isolated, "")
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    assert not (ledger.root / "notify.sqlite").exists()
    worker.tick(time.time())
    assert not (ledger.root / "notify.sqlite").exists()


def test_stale_destination_rows_removed_and_return_starts_fresh(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha")
        + "\n"
        + write_fake_plugin(mod, log, "beta")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    alpha_only = notify.Notifier(
        cfg, path, ledger, {"alpha": worker.destinations["alpha"]}
    )
    with closing(sqlite3.connect(worker.store)) as db:
        assert db.execute("select destination from window").fetchall() == [("alpha",)]
        assert db.execute("select destination from notices").fetchall() == [("alpha",)]
    record(ledger, TASK, 1, "done", now + 5)
    alpha_only.tick(now + 5)
    returned = notify.Notifier(cfg, path, ledger, worker.destinations)
    returned.tick(now + 10)
    beta_before = [
        line for line in log.read_text().splitlines() if line.startswith("beta ")
    ]
    assert len(beta_before) == 1 and " done " in beta_before[0]
    assert notify.once_for(("task", TASK, 1)) not in beta_before[0]
    record(ledger, TASK, 2, "done", now + 11)
    returned.tick(now + 11)
    beta_after = [
        line for line in log.read_text().splitlines() if line.startswith("beta ")
    ]
    assert len(beta_after) == 2
    assert notify.once_for(("task", TASK, 2)) in beta_after[1]
    assert notify.once_for(("task", TASK, 1)) not in beta_after[1]


def test_removed_only_destination_clears_rows_and_starts_fresh(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    assert len(log.read_text().splitlines()) == 1
    removed = notify.Notifier(cfg, path, ledger, {})
    with closing(sqlite3.connect(worker.store)) as db:
        assert db.execute("select count(*) from window").fetchone()[0] == 0
        assert db.execute("select count(*) from notices").fetchone()[0] == 0
    record(ledger, TASK, 1, "done", now + 5)
    record(ledger, TASK, 2, "done", now + 6)
    removed.tick(now + 10)
    assert len(log.read_text().splitlines()) == 1
    returned = notify.Notifier(cfg, path, ledger, extensions)
    returned.tick(now + 20)
    lines = log.read_text().splitlines()
    assert len(lines) == 1
    record(ledger, TASK, 3, "done", now + 21)
    returned.tick(now + 21)
    lines = log.read_text().splitlines()
    assert len(lines) == 2
    assert notify.once_for(("task", TASK, 1)) not in lines[1]
    assert notify.once_for(("task", TASK, 2)) not in lines[1]
    assert notify.once_for(("task", TASK, 3)) in lines[1]


def test_pausing_beta_preserves_alpha_pending_and_window(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha", mode="busy")
        + "\n"
        + write_fake_plugin(mod, log, "beta")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    worker.destinations["beta"].target = lambda: None
    record(ledger, TASK, 1, "done", now + 5)
    worker.tick(now + 10)
    with closing(sqlite3.connect(worker.store)) as db:
        windows = dict(db.execute("select destination,enabled from window").fetchall())
        rows = db.execute(
            "select destination,result from notices order by destination,once_key"
        ).fetchall()
    assert windows == {"alpha": 1, "beta": 0}
    assert rows == [
        ("alpha", "pending"),
        ("alpha", "pending"),
        ("beta", "sent"),
    ]
    alpha_lines = [
        line for line in log.read_text().splitlines() if line.startswith("alpha ")
    ]
    assert len(alpha_lines) == 2


def test_resuming_beta_preserves_alpha_window(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha")
        + "\n"
        + write_fake_plugin(mod, log, "beta")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    base = int(time.time()) + 1000
    worker.tick(base)
    active = [False]
    original_beta = worker.destinations["beta"].target
    worker.destinations["beta"].target = lambda: original_beta() if active[0] else None
    worker.tick(base + 10)
    active[0] = True
    worker.tick(base + 30)
    with closing(sqlite3.connect(worker.store)) as db:
        windows = dict(db.execute("select destination,start from window").fetchall())
        enabled = dict(db.execute("select destination,enabled from window").fetchall())
    assert windows["alpha"] == int(base)
    assert enabled == {"alpha": 1, "beta": 1}


def test_retry_defer_preserves_alpha_due(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha", mode="busy")
        + "\n"
        + write_fake_plugin(mod, log, "beta", mode="busy")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    base = int(time.time()) + 100
    worker.tick(base)
    record(ledger, TASK, 0, "done", base + 1)
    worker.tick(base + 1)
    with closing(sqlite3.connect(worker.store)) as db, db:
        db.execute("update notices set due=? where destination='alpha'", (base + 100,))

    def broken(item, event=None):
        raise ValueError("read error")

    monkeypatch.setattr(worker, "active", broken)
    worker.tick(base + 31)
    with closing(sqlite3.connect(worker.store)) as db:
        due = dict(db.execute("select destination,due from notices").fetchall())
    assert due["alpha"] == base + 100
    assert due["beta"] == base + 61


def test_inactive_result_preserves_alpha_row(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha", mode="busy")
        + "\n"
        + write_fake_plugin(mod, log, "beta", mode="busy")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    base = int(time.time()) + 100
    worker.tick(base)
    record(ledger, TASK, 0, "done", base + 1)
    worker.tick(base + 1)
    with closing(sqlite3.connect(worker.store)) as db, db:
        db.execute("update notices set due=? where destination='alpha'", (base + 100,))
    monkeypatch.setattr(worker, "active", lambda item, event=None: False)
    worker.tick(base + 31)
    with closing(sqlite3.connect(worker.store)) as db:
        results = dict(db.execute("select destination,result from notices").fetchall())
    assert results == {"alpha": "pending", "beta": "inactive"}


def test_first_try_preserves_alpha_row(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "alpha", mode="busy")
        + "\n"
        + write_fake_plugin(mod, log, "beta", mode="busy")
    )
    path, _ = setup_config(isolated, plugins)
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    base = int(time.time()) + 100
    worker.tick(base)
    record(ledger, TASK, 0, "done", base + 1)
    worker.tick(base + 1)
    with closing(sqlite3.connect(worker.store)) as db, db:
        db.execute("update notices set due=? where destination='alpha'", (base + 100,))
        db.execute(
            """update notices set first_try=null,due=?
               where destination='beta'""",
            (base + 10,),
        )
    worker.tick(base + 10)
    with closing(sqlite3.connect(worker.store)) as db:
        first = dict(db.execute("select destination,first_try from notices").fetchall())
    assert first == {"alpha": base + 1, "beta": base + 10}


def test_rejects_newer_notify_store_version(isolated):
    path, _ = setup_config(isolated, write_webhook_plugins())
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db, db:
        db.execute("pragma user_version = 2")
    with pytest.raises(ValueError, match="notify version"):
        notify.Notifier(cfg, path, ledger, extensions)


def test_no_destinations_rejects_newer_notify_store_version(isolated):
    path, _ = setup_config(isolated, "")
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    now = int(time.time())
    old_store(
        ledger,
        notices=[("once", TASK, "done", now, "sent", 1, now, now)],
        window=(now - 100, 1),
    )
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db, db:
        db.execute("pragma user_version = 2")
    with pytest.raises(ValueError, match="notify version"):
        notify.Notifier(cfg, path, ledger, extensions)
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 2
        assert db.execute("select count(*) from notices").fetchone()[0] == 1
        assert db.execute("select count(*) from window").fetchone()[0] == 1


def test_notify_false_is_not_sent(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    now = time.time()
    worker.tick(now)
    with ledger.transaction() as db:
        key = ledger.accept(
            db,
            request_id="quiet",
            signature="sig",
            agent="default",
            title="title",
            body="body",
        )
        ledger.finish(db, key, "done", "finished", notify=False)
    worker.tick(time.time() + 1)
    assert not log.exists()
    with closing(sqlite3.connect(worker.store)) as db:
        result = db.execute(
            "select result from notices where item=?", (key,)
        ).fetchone()
    assert result is not None and result[0] == "silent"


def test_finish_from_needs_reply_does_not_notify_done(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    worker.tick(time.time())
    with ledger.transaction() as db:
        key = ledger.accept(
            db,
            request_id="ask-done",
            signature="sig",
            agent="default",
            title="title",
            body="body",
        )
        ledger.finish(db, key, "needs_reply", "Which?")
    worker.tick(time.time() + 1)
    assert len(log.read_text().splitlines()) == 1
    with ledger.transaction() as db:
        ledger.finish(db, key, "done", "finished")
    worker.tick(time.time() + 2)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and " question " in lines[0]
    with ledger.connect() as db:
        event = db.execute(
            "select event from events where task=? and turn=0", (key,)
        ).fetchone()[0]
    assert event == "silent"


@pytest.mark.parametrize("notify_value", [True, False])
def test_finish_from_needs_reply_drops_pending_question(
    isolated, monkeypatch, notify_value
):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha", mode="busy"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    worker.tick(time.time())
    with ledger.transaction() as db:
        key = ledger.accept(
            db,
            request_id=f"ask-pending-{notify_value}",
            signature="sig",
            agent="default",
            title="title",
            body="body",
        )
        ledger.finish(db, key, "needs_reply", "Which?")
    worker.tick(time.time() + 1)
    assert len(log.read_text().splitlines()) == 1
    with ledger.transaction() as db:
        ledger.finish(db, key, "done", "finished", notify=notify_value)
    worker.tick(time.time() + 40)
    assert len(log.read_text().splitlines()) == 1
    with closing(sqlite3.connect(worker.store)) as db:
        row = db.execute("select result from notices where item=?", (key,)).fetchone()
    assert row is not None and row[0] == "inactive"


def test_finish_from_running_still_notifies(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    worker.tick(time.time())
    with ledger.transaction() as db:
        key = ledger.accept(
            db,
            request_id="running-done",
            signature="sig",
            agent="default",
            title="title",
            body="body",
        )
        ledger.finish(db, key, "done", "finished")
    worker.tick(time.time() + 1)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and " done " in lines[0]


def test_stop_event_is_checked_immediately_before_send(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    stop = threading.Event()
    worker = notify.Notifier(cfg, path, ledger, extensions, stop_event=stop)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    destination = worker.destinations["alpha"]
    original_target = destination.target
    calls = []

    def target():
        value = original_target()
        calls.append("target")
        if len(calls) == 2:
            stop.set()
        return value

    def send(notice):
        calls.append(("send", notice.id))
        return "sent"

    destination.target = target
    destination.send = send
    worker.tick(now + 1)
    assert calls == ["target", "target"]
    assert not log.exists()
    assert stop.is_set()


def test_stop_event_already_set_skips_send(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    stop = threading.Event()
    worker = notify.Notifier(cfg, path, ledger, extensions, stop_event=stop)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    stop.set()
    worker.tick(now + 1)
    assert not log.exists()


def test_stop_deadline_with_hanging_send(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(isolated, write_fake_plugin(mod, log, "alpha"))
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    stop = threading.Event()
    worker = notify.Notifier(cfg, path, ledger, extensions, stop_event=stop)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    started = threading.Event()
    release = threading.Event()
    calls = []

    def send(notice):
        calls.append(notice.id)
        started.set()
        release.wait(5)
        return "sent"

    worker.destinations["alpha"].send = send
    background = cli.Background(stop)
    background.repeat(lambda: worker.tick(now + 1), 0.01)
    assert started.wait(2)
    begin = time.monotonic()
    background.stop(timeout=0.2)
    assert time.monotonic() - begin < 1.0
    release.set()
    for thread in background.threads:
        thread.join(timeout=2)
    assert calls == [TASK]
    assert not log.exists()


def test_check_destination_error_hides_url_and_key(isolated, monkeypatch, capsys):
    path, env = setup_config(isolated, write_webhook_plugins())
    api = config.credentials(env)[0]["API_KEY"]
    secret_url = "http://secret-host.invalid/private-path?token=supersecret"
    secret_key = "whsec_private_key_should_not_appear"
    now = int(time.time())
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), "check"])
    set_env(env, api, secret_url, KEY, now)
    with pytest.raises(SystemExit) as caught:
        cli.main()
    output = capsys.readouterr()
    text = str(caught.value) + output.out + output.err
    assert "NOTIFY_URL" in text
    assert secret_url not in text and "supersecret" not in text and KEY not in text
    set_env(env, api, LOCAL_URL, secret_key, now)
    with pytest.raises(SystemExit) as caught:
        cli.main()
    output = capsys.readouterr()
    text = str(caught.value) + output.out + output.err
    assert "NOTIFY_KEY" in text
    assert secret_key not in text and LOCAL_URL not in text and KEY not in text


def test_check_custom_destination_hides_declared_secret(isolated, monkeypatch, capsys):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            class Dest:
                name = "sample_bad_target"
                give_up_after = 60

                def target(self):
                    raise ValueError(ctx.secret("SAMPLE_TOKEN"))

                def send(self, notice):
                    return "sent"

            return Plugin(name="sample_bad_target", destinations=[Dest()])
        """,
    )
    path, env = setup_config(
        isolated,
        f"""
[[plugins]]
use = "{mod}:create"
secrets = ["SAMPLE_TOKEN"]
""",
    )
    api = config.credentials(env)[0]["API_KEY"]
    token = "sample.secret-value_123"
    set_env(env, api, LOCAL_URL, KEY, int(time.time()))
    with env.open("a") as f:
        f.write(f"SAMPLE_TOKEN={token}\n")
    env.chmod(0o600)
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), "check"])
    with pytest.raises(SystemExit) as caught:
        cli.main()
    output = capsys.readouterr()
    text = str(caught.value) + output.out + output.err
    assert "plugins.destinations" in text
    assert token not in text


def test_invalid_target_logs_no_secret(isolated, monkeypatch, caplog):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(
        isolated, write_fake_plugin(mod, log, "alpha", mode="bad_target")
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    caplog.set_level("WARNING", logger=notify.__name__)
    worker.tick(int(time.time()) + 100)
    assert "notify config_invalid alpha" in caplog.text
    assert "supersecret" not in caplog.text
    assert "secret.invalid" not in caplog.text


def test_unknown_send_result_is_logged_as_other(isolated, monkeypatch, caplog):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(
        isolated,
        write_fake_plugin(mod, log, "alpha", result="SECRET-RESPONSE-BODY"),
    )
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    worker = notify.Notifier(cfg, path, ledger, extensions)
    caplog.set_level("INFO", logger=notify.__name__)
    now = int(time.time()) + 100
    worker.tick(now)
    record(ledger, TASK, 0, "done", now + 1)
    worker.tick(now + 1)
    assert "SECRET-RESPONSE-BODY" not in caplog.text
    assert f"notify alpha {TASK} done other" in caplog.text
    with closing(sqlite3.connect(worker.store)) as db:
        result = db.execute(
            "select result from notices where destination='alpha'"
        ).fetchone()[0]
    assert result == "other"


def test_check_destination_systemexit_is_config_error(isolated, monkeypatch, capsys):
    mod = module(
        isolated,
        monkeypatch,
        """
        from hermes_mcp_relay.plugins import Plugin

        def create(ctx):
            class Dest:
                name = "sample_exit"
                give_up_after = 60

                def target(self):
                    raise SystemExit("private target detail")

                def send(self, notice):
                    return "sent"

            return Plugin(name="sample_exit", destinations=[Dest()])
        """,
    )
    path, _ = setup_config(
        isolated,
        f"""
[[plugins]]
use = "{mod}:create"
""",
    )
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), "check"])
    with pytest.raises(SystemExit) as caught:
        cli.main()
    output = capsys.readouterr()
    text = str(caught.value) + output.out + output.err
    assert "plugins.destinations" in text
    assert "private target detail" not in text


def test_paused_warning_names_destination(isolated, monkeypatch, capsys):
    path, env = setup_config(
        isolated,
        """
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
[plugins.settings]
name = "ops_webhook"
""",
    )
    api = config.credentials(env)[0]["API_KEY"]
    set_values(
        env,
        api,
        {"NOTIFY_URL": "", "NOTIFY_KEY": KEY},
        int(time.time()) + 100,
    )
    monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), "check"])
    cli.main()
    output = capsys.readouterr()
    text = output.out + output.err
    assert "ops_webhook" in text and "paused" in text
    assert "NOTIFY_URL is empty" not in text


def archive(body):
    return f"**Prompt Characters:** 6\n## Prompt\n\nhidden\n\n**Response Characters:** {len(body)}\n## Response\n\n{body}\n"


def framed(prompt, body, *, prompt_chars=None, response_chars=None, terminator="\n"):
    prompt_chars = len(prompt) if prompt_chars is None else prompt_chars
    response_chars = len(body) if response_chars is None else response_chars
    return (
        f"**Prompt Characters:** {prompt_chars}\n## Prompt\n\n{prompt}"
        f"\n\n**Response Characters:** {response_chars}\n## Response\n\n"
        f"{body}{terminator}"
    )


def test_cron(isolated):
    cfg = config.Config(agents={"allow": ["default"]}, cron={"agents": ["default"]})
    cron = cfg.hermes.root / "cron"
    output = cron / "output" / JOB
    output.mkdir(parents=True)
    (cron / "jobs.json").write_text(
        json.dumps({"jobs": [{"id": JOB}, {"id": "a" * 12, "state": "paused"}]})
    )
    stamp = datetime.now(timezone(timedelta(hours=3))).replace(microsecond=0)
    with closing(sqlite3.connect(cron / "executions.db")) as db, db:
        db.execute(
            "create table executions(id,job_id,status,started_at,claimed_at,finished_at)"
        )
        for i, body in enumerate(["[SILENT]", "answer"]):
            start = stamp + timedelta(minutes=i)
            end = start + timedelta(seconds=5)
            db.execute(
                "insert into executions values(?,?,?,?,?,?)",
                (i, JOB, "completed", start.isoformat(), None, end.isoformat()),
            )
            path = output / start.strftime("%Y-%m-%d_%H-%M-%S.md")
            path.write_text(archive(body))
    assert [
        r[1] for r in notify.routine_events(cfg, "default", stamp.timestamp() - 1)
    ] == ["silent", "done"]
    items = list(profiles.cron(cfg, "default"))
    assert len(items) == 1 and items[0]["body"] == "answer"
    path.write_text(archive("answer").replace("6\n", "4\n"))
    assert next(profiles.cron(cfg, "default"))["body"] == cfg.msg["archive"]
    assert not profiles.cron_running(cron)


MASKED = "API_KEY=abcdef...xyz"


def test_shortened_prompt_archive():
    text = framed(f"masked {MASKED}", "answer", prompt_chars=40)
    assert profiles.framed_answer(text) == "answer"


def test_shortened_prompt_silent_output(scheduled):
    cfg, _ = scheduled(framed(f"masked {MASKED}", "[SILENT]", prompt_chars=40))
    item = next(profiles.cron(cfg, "default"))
    assert item["body"] == cfg.msg["silent"]
    assert [r[1] for r in notify.routine_events(cfg, "default", 0)] == ["silent"]


@pytest.mark.parametrize(
    "text",
    [
        framed(f"masked {MASKED}", "answer", prompt_chars=40, response_chars=5),
        framed(f"masked {MASKED}", "answer", prompt_chars=40, terminator=""),
        framed(f"masked {MASKED}", "answer", prompt_chars=40, terminator="\n\n"),
        framed(f"masked {MASKED}", "answer", prompt_chars=3),
        framed(f"masked {MASKED}", "answer", prompt_chars=40)[:-3],
        framed("masked", "answer", prompt_chars=40),
        framed("masked", "answer", prompt_chars=3),
        framed("masked", f"answer {MASKED}", prompt_chars=40),
        framed(f"masked {MASKED}", "private prompt tail", prompt_chars=99999),
        framed("masked", "private prompt tail", prompt_chars=99999),
    ],
)
def test_shortened_prompt_rejects_bad_frame(text):
    with pytest.raises(ValueError):
        profiles.framed_answer(text)


def test_shortened_prompt_rejects_forged_frame(scheduled):
    tail = "tail\n\n**Response Characters:** 4\n## Response\n\ndone\n"
    fake = f"\n\n**Response Characters:** {len(tail) - 1}\n## Response\n\n"
    prompt = f"prefix {MASKED}" + fake + "tail"
    text = framed(prompt, "done", prompt_chars=len(prompt) + 10)
    with pytest.raises(ValueError):
        profiles.framed_answer(text)
    cfg, _ = scheduled(text)
    item = next(profiles.cron(cfg, "default"))
    assert item["body"] == cfg.msg["archive"]


@pytest.mark.parametrize("order", [["broken", "good"], ["good", "broken"]])
def test_active_with_broken_profile(isolated, order):
    cfg = config.Config(agents={"allow": ["*"]}, cron={"agents": order})
    for name in order:
        folder = cfg.hermes.root / "profiles" / name
        (folder / "cron").mkdir(parents=True)
        (folder / "profile.yaml").touch()
        (folder / "cron/jobs.json").write_text(
            "{" if name == "broken" else json.dumps({"jobs": [{"id": JOB}]})
        )
    worker = notify.Notifier(cfg, isolated / "config.toml", Ledger(isolated))
    assert worker.active("job-" + JOB)
    with pytest.raises(ValueError):
        worker.active("job-" + "0" * 12)


@pytest.fixture
def scheduled(isolated):
    cfg = config.Config(agents={"allow": ["default"]}, cron={"agents": ["default"]})
    folder = cfg.hermes.root / "cron"
    output = folder / "output" / JOB
    output.mkdir(parents=True)
    stamp = datetime.now(UTC).replace(microsecond=0)

    def create(body, last="ok", execution="completed", script=False):
        job = {
            "id": JOB,
            "last_status": last,
            "last_run_at": stamp.isoformat(),
            "no_agent": script,
        }
        (folder / "jobs.json").write_text(json.dumps({"jobs": [job]}))
        if execution:
            with closing(sqlite3.connect(folder / "executions.db")) as db, db:
                db.execute(
                    "create table executions(id,job_id,status,started_at,claimed_at,finished_at)"
                )
                db.execute(
                    "insert into executions values(1,?,?,?,null,?)",
                    (JOB, execution, stamp.isoformat(), stamp.isoformat()),
                )
        path = output / stamp.strftime("%Y-%m-%d_%H-%M-%S.md")
        path.write_text(body)
        return cfg, path

    return create


@pytest.mark.parametrize("last", ["delivery_failed", "delivery_queued"])
def test_delivery_status(scheduled, last):
    cfg, _ = scheduled(archive("result"), last, execution=None)
    item = next(profiles.cron(cfg, "default"))
    assert item["status"] == "done" and item["body"] == "result"


@pytest.mark.parametrize(
    ("last", "execution", "status"),
    [("ok", "failed", "failed"), ("error", "completed", "done")],
)
def test_execution_status(scheduled, last, execution, status):
    cfg, _ = scheduled(archive("result"), last, execution)
    assert (
        next(profiles.cron(cfg, "default"))["status"]
        == next(notify.routine_events(cfg, "default", 0))[1]
        == status
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("\n---\n\nreport\n", "report"),
        ("\n---\n\n[SILENT]\n", None),
        ("**Status:** silent (empty output)\n", None),
        ("**Status:** silent (wakeAgent=false)\n", None),
    ],
)
def test_script_output(scheduled, content, expected):
    header = f"# Cron Job: demo\n\n**Job ID:** {JOB}\n**Run Time:** 2026-01-01 12:00:00\n**Mode:** no_agent (script)\n"
    cfg, _ = scheduled(header + content, script=True)
    item = next(profiles.cron(cfg, "default"))
    assert item["body"] == (expected or cfg.msg["silent"])
    assert item["status"] == "done"
    assert next(notify.routine_events(cfg, "default", 0))[1] == (
        "done" if expected else "silent"
    )


@pytest.mark.parametrize("unreadable", [True, False])
def test_bad_archive(scheduled, unreadable):
    cfg, path = scheduled("invalid")
    if unreadable:
        path.chmod(0)
    try:
        assert [r[1] for r in notify.routine_events(cfg, "default", 0)] == ["done"]
        item = next(profiles.cron(cfg, "default"))
        assert item["status"] == "done" and item["body"] == cfg.msg["archive"]
    finally:
        path.chmod(0o600)


@pytest.mark.parametrize(
    ("execution", "lang", "message"),
    [
        ("missed", "en", "No output for this run."),
        ("unknown", "ja", "この実行の結果はありません。"),
    ],
)
def test_no_stale_report(scheduled, execution, lang, message):
    cfg, path = scheduled(archive("previous report"))
    cfg.server.language = lang
    later = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with closing(sqlite3.connect(cfg.hermes.root / "cron/executions.db")) as db, db:
        db.execute(
            "insert into executions values(2,?,?,null,?,?)",
            (JOB, execution, later, later),
        )
    item = next(profiles.cron(cfg, "default"))
    assert item["status"] == "failed"
    assert item["body"] == message
    assert path.exists()


def test_profile_log_transitions(isolated, caplog):
    cfg = config.Config(agents={"allow": ["default"]}, cron={"agents": ["default"]})
    folder = cfg.hermes.root / "cron"
    folder.mkdir()
    worker = notify.Notifier(cfg, isolated / "config.toml", Ledger(isolated))
    caplog.set_level("INFO", logger=notify.__name__)
    for data in ('{"jobs":[]}', "{", "{", '{"jobs":[]}', '{"jobs":[]}'):
        (folder / "jobs.json").write_text(data)
        list(worker.events(0, set()))
    assert caplog.messages == [
        "notify cron_unavailable default",
        "notify cron_recovered default",
    ]


def test_cron_silent_texts_are_not_notified(scheduled, isolated):
    cfg, _ = scheduled(archive("変化なし"))
    cfg.cron.silent_texts = ["変化なし"]
    events = list(notify.routine_events(cfg, "default", 0))
    assert [(item, event) for item, event, _, _ in events] == [("job-" + JOB, "silent")]
    path = isolated / "config.toml"
    config.init(path)
    sent = []

    class Sink:
        name = "local_sink"
        give_up_after = 60

        def target(self):
            return "local"

        def send(self, notice):
            sent.append(notice)
            return "sent"

    worker = notify.Notifier(cfg, path, Ledger(isolated), {"local_sink": Sink()})
    now = time.time() + 30
    with closing(sqlite3.connect(worker.store)) as db:
        worker.collect(db, 0, now)
        db.commit()
        rows = db.execute(
            "select destination,item,event,result from notices"
        ).fetchall()
    assert rows == [("local_sink", "job-" + JOB, "silent", "silent")]
    worker.tick(now)
    assert sent == []


def test_cron_silent_texts_do_not_silence_other_output(scheduled):
    cfg, _ = scheduled(archive("different report"))
    cfg.cron.silent_texts = ["変化なし"]
    events = list(notify.routine_events(cfg, "default", 0))
    assert [(item, event) for item, event, _, _ in events] == [("job-" + JOB, "done")]


def test_cron_silent_texts_trim_output_and_config(scheduled):
    cfg, _ = scheduled(archive("  変化なし \n"))
    assert config.Config(cron={"silent_texts": ["  変化なし  "]}).cron.silent_texts == [
        "変化なし"
    ]
    cfg.cron.silent_texts = ["変化なし"]
    events = list(notify.routine_events(cfg, "default", 0))
    assert [(item, event) for item, event, _, _ in events] == [("job-" + JOB, "silent")]
