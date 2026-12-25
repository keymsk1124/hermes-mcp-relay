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

    class Dest:
        give_up_after = ctx.settings.get("give_up_after", 3600)

        def target(self):
            if mode == "bad_target":
                raise ValueError("https://secret.invalid/token=supersecret")
            return ctx.settings.get("target", "local")

        def send(self, notice):
            if mode == "raise":
                raise RuntimeError("https://secret.invalid/token=supersecret")
            with log.open("a") as f:
                f.write(
                    f"{ctx.settings['name']} {notice.id} {notice.event} {notice.once}\\n"
                )
            if mode == "busy":
                return "busy"
            return result

    count = ctx.settings.get("count", 1)
    return Plugin(
        name=ctx.settings["name"],
        destinations=[Dest() for _ in range(count)],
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


def set_env(env, api_key, url, key, stamp):
    env.write_text(f"API_KEY={api_key}\nNOTIFY_URL={url}\nNOTIFY_KEY={key}\n")
    env.chmod(0o600)
    os.utime(env, (stamp, stamp))


def write_webhook_plugins():
    return """
[[plugins]]
use = "hermes_mcp_relay.destinations:webhook"
secrets = ["NOTIFY_URL", "NOTIFY_KEY"]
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


def old_store(ledger, notices=(), window=None):
    path = ledger.root / "notify.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("create table window(start real not null, enabled integer not null)")
        db.execute(
            """create table notices(
               once_key text primary key, item text not null, event text not null,
               occurred real not null, result text not null, attempts integer default 0,
               first_try real, due real not null)"""
        )
        if window is not None:
            db.execute("insert into window values(?,?)", window)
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
    record(ledger, TASK, 0, "done", now + 1)
    worker.destinations["beta"].target = lambda: None
    worker.tick(now + 1)
    lines = log.read_text().splitlines()
    assert len(lines) == 1 and lines[0].startswith("alpha ")
    with closing(sqlite3.connect(worker.store)) as db:
        windows = dict(db.execute("select destination,enabled from window").fetchall())
    assert windows == {"alpha": 1, "beta": 0}


@pytest.mark.parametrize("count", [2])
def test_duplicate_destination_name_rejected(isolated, monkeypatch, count):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    path, _ = setup_config(
        isolated, write_fake_plugin(mod, log, "sample_a", count=count)
    )
    with pytest.raises(ValueError, match="plugins.destinations"):
        Extensions(config.load(path), path=path, root=isolated / "state")


def test_duplicate_destination_plugin_name_rejected(isolated, monkeypatch):
    mod = module(isolated, monkeypatch, FAKE)
    log = isolated / "sent.log"
    plugins = (
        write_fake_plugin(mod, log, "sample_a")
        + "\n"
        + write_fake_plugin(mod, log, "sample_a")
    )
    path, _ = setup_config(isolated, plugins)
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
    path, _ = setup_config(isolated, "")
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


def test_rejects_newer_notify_store_version(isolated):
    path, _ = setup_config(isolated, "")
    cfg = config.load(path)
    extensions = Extensions(cfg, path=path, root=isolated / "state")
    ledger = Ledger(isolated)
    with closing(sqlite3.connect(ledger.root / "notify.sqlite")) as db, db:
        db.execute("pragma user_version = 2")
    with pytest.raises(ValueError, match="notify version"):
        notify.Notifier(cfg, path, ledger, extensions)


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


def archive(body):
    return f"**Prompt Characters:** 6\n## Prompt\n\nhidden\n\n**Response Characters:** {len(body)}\n## Response\n\n{body}\n"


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
