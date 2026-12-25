import base64
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest

from hermes_mcp_relay import config, delivery, notify, profiles
from hermes_mcp_relay.ledger import Ledger

URL = "https://script.google.com/macros/s/preview/exec"
TASK = "t_" + "f" * 16
ONCE = "0" * 32
JOB = "123456abcdef"


def test_apps_script(monkeypatch):
    received = []

    def request(*args):
        received.append(args)
        if len(received) == 1:
            return 302, "https://script.googleusercontent.com/output?ok", b""
        return 200, None, b'{"ok":true}'

    monkeypatch.setattr(delivery, "request", request)
    assert delivery.apps_script(URL, "value", TASK, "question", ONCE) == "sent"
    assert received[0][:3] == ("script.google.com", "POST", "/macros/s/preview/exec")
    assert json.loads(received[0][3]) == {
        "id": TASK,
        "key": "value",
        "event": "question",
        "once": ONCE,
    }
    assert received[1] == ("script.googleusercontent.com", "GET", "/output?ok")
    monkeypatch.setattr(delivery, "request", lambda *_: (302, "https://invalid/", b""))
    assert delivery.apps_script(URL, "value", TASK, "done", ONCE) == "redirect"
    assert delivery.apps_script(URL + "?", "value", TASK, "done", ONCE) == "format"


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

    monkeypatch.setattr(delivery.http.client, "HTTPSConnection", Connection)
    key = "whsec_" + base64.b64encode(os.urandom(32)).decode()
    assert (
        delivery.send(
            "webhook", "https://localhost/notify?q=1", key, TASK, "failed", ONCE
        )
        == expected
    )
    with pytest.raises(ValueError):
        delivery.endpoint("http://invalid/")
    with pytest.raises(ValueError):
        delivery.secret("whsec_short")


def test_queue(isolated, monkeypatch):
    path = isolated / "config.toml"
    config.init(path)
    env = isolated / "secrets.env"
    env.write_text(
        env.read_text()
        .replace("NOTIFY_URL=", "NOTIFY_URL=" + URL)
        .replace("NOTIFY_KEY=", "NOTIFY_KEY=value")
    )

    def set_method(method, stamp):
        path.write_text(f'[notify]\nmethod="{method}"\n[agents]\nallow=["default"]\n')
        os.utime(path, (stamp, stamp))

    now = int(time.time()) + 10
    set_method("apps_script", now)
    ledger = Ledger(isolated)
    worker = notify.Notifier(config.load(path), path, ledger)

    def record(turn, stamp):
        with ledger.connect(True) as db:
            db.execute(
                "insert or ignore into tasks(id,request_id,signature,agent,title,body,queued) values(?,?,?,?,?,?,?)",
                (TASK, "id", "sig", "default", "title", "body", now),
            )
            db.execute(
                "insert into events values(?,?,?,?)",
                (TASK, turn, "question", now + stamp),
            )

    calls = []

    def send(*args):
        calls.append(args[-1])
        return "busy"

    monkeypatch.setattr(delivery, "send", send)
    record(0, 0)
    worker.tick(now)
    record(1, 1)
    worker.tick(now + 1)
    worker.tick(now + 30)
    assert len(calls) == 1
    worker.tick(now + 31)
    assert calls == [calls[0]] * 2
    worker.tick(now + 18001)
    assert len(calls) == 2
    record(2, 18002)
    worker.tick(now + 18002)
    set_method("none", now + 18003)
    worker.tick(now + 18003)
    record(3, 18004)
    set_method("apps_script", now + 18010)
    worker.tick(now + 18100)
    assert len(calls) == 3
    record(4, 18101)
    worker.tick(now + 18101)
    assert len(calls) == 4
    worker.tick(now + 18102 + notify.DAY)
    with closing(sqlite3.connect(worker.store)) as db:
        assert not db.execute("select * from notices").fetchall()
    assert len(calls) == 4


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


def test_cron_silent_texts_are_not_notified(scheduled, isolated):
    cfg, _ = scheduled(archive("変化なし"))
    cfg.cron.silent_texts = ["変化なし"]
    events = list(notify.routine_events(cfg, "default", 0))
    assert [(item, event) for item, event, _, _ in events] == [("job-" + JOB, "silent")]
    path = isolated / "config.toml"
    config.init(path)
    worker = notify.Notifier(cfg, path, Ledger(isolated))
    with closing(sqlite3.connect(worker.store)) as db:
        worker.collect(db, 0, time.time() + 30)
        db.commit()
        rows = db.execute("select item,event,result from notices").fetchall()
    assert rows == [("job-" + JOB, "silent", "silent")]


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
