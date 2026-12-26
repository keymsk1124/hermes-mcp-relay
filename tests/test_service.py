import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from string import Formatter

import pytest

from hermes_mcp_relay import cli, config, destinations, lane, notify
from hermes_mcp_relay.ledger import Ledger
from hermes_mcp_relay.messages import EN, JA, Refuse
from hermes_mcp_relay.plugins import Extensions, Plugin, Question
from hermes_mcp_relay.service import Service


def test_messages():
    def fields(msg):
        return {field for _, field, _, _ in Formatter().parse(msg) if field}

    assert EN.keys() == JA.keys()
    assert EN["unknown"] == EN["invalid"]
    assert JA["unknown"] == JA["invalid"]
    for key in EN:
        assert fields(EN[key]) == fields(JA[key])


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("[server]\nport=true", "server.port"),
        ('[agents]\nallow="*"', "agents.allow"),
        ('[agents]\nallow=["*", "a"]', "agents.allow"),
        ('[server]\npublic_url="https://localhost/mcp"', "server.public_url"),
        ('[checks]\nsecrets="false"', "checks.secrets"),
        ("[hermes]\ncmd=1", "hermes.cmd"),
        ('[notify]\nmethod="webhook"', "notify"),
        ("[inbox]\nplugins=[]", "inbox"),
        ("[checks]\nplugins=[]", "checks.plugins"),
        ('[server]\nname=""', "server.name"),
        ("[log]\nfile=1", "log.file"),
        ("[agents]\nturn_timeout_minutes=0", "agents.turn_timeout_minutes"),
        ('[cron]\nsilent_texts="no"', "cron.silent_texts"),
        ('[cron]\nsilent_texts=[""]', "cron.silent_texts"),
        ('[cron]\nsilent_texts=["   "]', "cron.silent_texts"),
        ('[tools]\nbuiltin="false"', "tools.builtin"),
    ],
)
def test_invalid_config(isolated, text, key):
    path = isolated / "config.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match=key):
        config.load(path)


def test_commands(isolated, monkeypatch, capsys):
    path = isolated / "custom.toml"
    env = isolated / "secrets.env"

    def command(name):
        monkeypatch.setattr(sys, "argv", ["relay", "--config", str(path), name])
        cli.main()

    command("init")
    assert env.stat().st_mode & 0o777 == 0o600
    expected = Path(__file__).parents[1] / "config.example.toml"
    assert path.read_bytes() == expected.read_bytes()
    key = config.credentials(env)[0]["API_KEY"]
    with pytest.raises(SystemExit):
        command("init")
    assert key == config.credentials(env)[0]["API_KEY"]
    command("check")
    assert "agents.allow" in capsys.readouterr().err
    assert not (isolated / "calls").exists()
    command("rotate-key")
    assert env.stat().st_mode & 0o777 == 0o600
    assert key != config.credentials(env)[0]["API_KEY"]
    env.chmod(0o644)
    with pytest.raises(SystemExit, match="secrets.env"):
        command("serve")
    env.chmod(0o600)
    env.rename(isolated / "target")
    env.symlink_to(isolated / "target")
    with pytest.raises(SystemExit, match="secrets.env"):
        command("check")


@pytest.fixture
def service(isolated):
    cfg = config.Config(agents={"allow": ["default", "broken", "second", "missing"]})
    for name in ("broken", "second", "hidden"):
        folder = cfg.hermes.root / "profiles" / name
        folder.mkdir(parents=True)
        (folder / "profile.yaml").write_text(
            "[" if name == "broken" else "description: available"
        )
    return Service(cfg, Ledger(isolated), Extensions(cfg))


def test_visibility(service):
    agents = service.agents()["agents"]
    assert [a["id"] for a in agents] == ["broken", "default", "second"]
    assert agents[0]["attention"]
    assert agents[2]["description"] == "available"
    for name in ("hidden", "missing"):
        with pytest.raises(Refuse, match=EN["missing"]):
            service.submit("title", "text", "req", name)
    service.submit("title", "text", "req")
    service.cfg.agents.allow = []
    assert service.agents()["agents"] == []
    assert service.listing()["items"] == []
    with pytest.raises(Refuse):
        service.submit("title", "text", "req")


def test_cursor_and_reply_recovery(service, monkeypatch):
    key = service.submit("title", "text", "req")["id"]
    prior = service.listing("task")["cursor"]
    assert service.listing("task", prior)["items"] == []
    with pytest.raises(Refuse):
        service.listing("all", prior)
    db = service.ledger
    row = db.active()[0]
    db.start(row, Path.home())
    with db.transaction() as conn:
        db.finish(conn, row["id"], "needs_reply", "Which?", session="session")

    with pytest.raises(Refuse):
        service.reply(key, "token: abc")
    assert service.listing("task", prior)["items"][0]["status"] == "needs_reply"
    service.reply(key, "blue")
    with pytest.raises(Refuse):
        service.reply(key, "blue")
    worker = lane.Lane(service.cfg, Ledger(db.root))
    started = []
    monkeypatch.setattr(worker, "spawn", lambda r, cwd: started.append(r["answer"]))
    worker.cycle()
    # Crash after the start commit but before the runner or result exists.
    restarted = lane.Lane(service.cfg, db)
    restarted.cycle()
    assert started == ["blue"]
    assert service.result(key)["status"] == "failed"
    assert not db.start(row, Path.home())


def test_lanes_and_cron_wait(service, monkeypatch):
    worker = lane.Lane(service.cfg, service.ledger)
    launched = []
    monkeypatch.setattr(worker, "spawn", lambda r, cwd: launched.append(r["agent"]))
    for i, agent in enumerate(("default", "default", "second")):
        service.submit("title", "text", str(i), agent)
    worker.cycle()
    assert launched == ["default", "second"]
    worker.cycle()
    service.cfg.agents.wait_for_own_cron = ["default"]
    cron = service.cfg.hermes.root / "cron"
    cron.mkdir()
    (cron / "jobs.json").write_text("{")
    worker.cycle()
    assert service.ledger.active()[0]["status"] == "queued"
    with service.ledger.connect(True) as db:
        db.execute("update tasks set queued=0 where status='queued'")
    worker.cycle()
    assert not service.ledger.active()
    assert launched == ["default", "second"]


def test_ledger_does_not_start_after_stop(service):
    key = service.submit("title", "text", "stop-start")["id"]
    row = service.ledger.active()[0]
    stop = threading.Event()
    stop.set()
    assert service.ledger.start(row, Path.home(), stop) == 0
    assert service.result(key)["status"] == "queued"
    stop.clear()
    assert service.ledger.start(row, Path.home(), stop) == 1


def test_lane_stops_between_rows(service, monkeypatch):
    for i, agent in enumerate(("default", "second")):
        service.submit("title", "text", str(i), agent)
    stop = threading.Event()
    worker = lane.Lane(service.cfg, service.ledger, stop)
    begun = []

    def begin(row):
        begun.append(row["agent"])
        stop.set()

    monkeypatch.setattr(worker, "begin", begin)
    worker.cycle()
    assert begun == ["default"]


def test_held_lock(service, monkeypatch):
    key = service.submit("title", "text", "req")["id"]
    worker = lane.Lane(service.cfg, service.ledger)
    service.ledger.start(service.ledger.active()[0], Path.home())
    calls = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: calls.append(pid))
    with (worker.work / f"{key}.lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write("12345")
        f.flush()
        worker.cycle()
        assert service.result(key)["status"] == "running" and not calls
        worker.held[key] -= lane.ORPHAN + 1
        worker.cycle()
        assert calls == [12345]
    worker.cycle()
    assert service.result(key)["status"] == "failed"


def test_blocked_action(service):
    with closing(sqlite3.connect(service.cfg.hermes.root / "state.db")) as db, db:
        db.execute("create table messages(tool_name,content,session_id,role,timestamp)")
        db.execute(
            "insert into messages values(?,?,?,?,?)",
            ("tool", json.dumps({"error": "BLOCKED"}), "s", "tool", time.time()),
        )
    result = {"session": "s", "text": "answer", "ended": None, "exit": 0}
    assert lane.judge(service.cfg, {"agent": "default", "queued": 0}, result) == (
        "done",
        EN["note"] + "answer",
    )


@pytest.mark.parametrize(
    "text",
    [
        "ＡＰＩ＿ＫＥＹ：abc",
        "bearer abc",
        "token=abc",
        "-----BEGIN PRIVATE KEY-----",
        "1234 5678 1234 1234",
    ],
)
def test_secret(service, text):
    with pytest.raises(Refuse, match=EN["secret"]):
        service.submit("title", text, "req")
    assert not service.ledger.active()


class Source:
    prefix = "ask-"
    checked = True
    saved = None

    def questions(self):
        if self.saved is None:
            yield Question("ask-1", "color", "Which?")

    def answer(self, id, answer):
        self.saved = answer


class Broken(Source):
    prefix = "bad-"

    def questions(self):
        raise OSError()


class UncheckedSource(Source):
    prefix = "open-"
    checked = False
    status = "saved"

    def questions(self):
        if self.saved is None:
            yield Question("open-1", "color", "Which?")

    def answer(self, id, answer):
        self.saved = answer
        return self.status


def policy():
    return lambda agent, text: "refused" if "deny" in text else None


def source_plugin(ctx):
    return Plugin(name="sample_one", inboxes=[Source()])


def source_plugin_again(ctx):
    return Plugin(name="sample_two", inboxes=[Source()])


def broken_plugin(ctx):
    return Plugin(name="sample_broken", inboxes=[Broken()])


def policy_plugin(ctx):
    return Plugin(name="sample_policy", checks=[policy()])


def unchecked_plugin(ctx):
    return Plugin(name="sample_unchecked", inboxes=[UncheckedSource()])


def test_plugins(service):
    cfg = service.cfg
    cfg.plugins = [
        config.PluginEntry(use=f"{__name__}:source_plugin"),
        config.PluginEntry(use=f"{__name__}:broken_plugin"),
        config.PluginEntry(use=f"{__name__}:policy_plugin"),
    ]
    service.extensions = Extensions(cfg)
    service.submit("test", "text", "req")
    with pytest.raises(Refuse, match="refused"):
        service.submit("test", "deny", "another")
    listing = service.listing()
    assert len(listing["items"]) == 2 and "bad-" in listing["attention"]
    assert service.result("ask-1")["body"] == "Which?"
    service.reply("ask-1", "red")
    assert service.extensions.sources["ask-"].saved == "red"
    assert not service.listing("inbox")["items"]
    cfg.plugins.append(config.PluginEntry(use=f"{__name__}:source_plugin_again"))
    with pytest.raises(ValueError, match="prefix"):
        Extensions(cfg)


def test_inbox_checked_and_answer_status(service):
    service.cfg.plugins = [
        config.PluginEntry(use=f"{__name__}:unchecked_plugin"),
        config.PluginEntry(use=f"{__name__}:source_plugin"),
        config.PluginEntry(use=f"{__name__}:policy_plugin"),
    ]
    service.extensions = Extensions(service.cfg)
    assert service.reply("open-1", "token: abc") == {
        "id": "open-1",
        "status": "saved",
    }
    assert service.extensions.sources["open-"].saved == "token: abc"
    with pytest.raises(Refuse, match="refused"):
        service.reply("open-1", "deny")
    with pytest.raises(Refuse, match=EN["secret"]):
        service.reply("ask-1", "token: abc")
    UncheckedSource.status = None
    try:
        service.cfg.plugins = [config.PluginEntry(use=f"{__name__}:unchecked_plugin")]
        service.extensions = Extensions(service.cfg)
        assert service.reply("open-1", "plain") == {"id": "open-1", "status": "done"}
    finally:
        UncheckedSource.status = "saved"
    UncheckedSource.status = 123
    try:
        service.cfg.plugins = [config.PluginEntry(use=f"{__name__}:unchecked_plugin")]
        service.extensions = Extensions(service.cfg)
        with pytest.raises(Refuse, match=EN["unconfirmed"]):
            service.reply("open-1", "plain")
    finally:
        UncheckedSource.status = "saved"


def test_reserved_prefix(monkeypatch):
    for prefix in ("t", "t_x", "job-", "job-a"):
        monkeypatch.setattr(Source, "prefix", prefix)
        cfg = config.Config(plugins=[{"use": f"{__name__}:source_plugin"}])
        with pytest.raises(ValueError, match="prefix"):
            Extensions(cfg)


def test_retry_after_removal(service):
    item = service.submit("title", "text", "retry", "second")
    (service.cfg.hermes.root / "profiles/second/profile.yaml").unlink()
    assert service.submit("title", "text", "retry", "second") == item
    with pytest.raises(Refuse, match=EN["missing"]):
        service.submit("title", "text", "new", "second")


def test_environment(service, isolated):
    worker = lane.Lane(service.cfg, service.ledger)
    assert worker.env == {"HOME": str(isolated), "LANG": "en_US.UTF-8"}
    service.cfg.hermes.home = str(isolated / "alternative")
    custom = lane.Lane(service.cfg, service.ledger)
    assert custom.env == {**worker.env, "HERMES_HOME": service.cfg.hermes.home}


def ask(service, key):
    row = next(row for row in service.ledger.active() if row["id"] == key)
    service.ledger.start(row, Path.home())
    with service.ledger.transaction() as db:
        service.ledger.finish(db, row["id"], "needs_reply", "Which?", session="session")
    return service.result(key)["turn"]


def test_pending_limit(service):
    service.cfg.agents.max_pending = 1
    key = service.submit("title", "text", "first", "second")["id"]
    ask(service, key)
    (service.cfg.hermes.root / "profiles/second/profile.yaml").unlink()
    service.submit("title", "text", "new")
    with pytest.raises(Refuse, match=EN["capacity"]):
        service.submit("title", "text", "extra")
    service.ledger.start(service.ledger.active()[0], Path.home())
    with pytest.raises(Refuse, match=EN["capacity"]):
        service.submit("title", "text", "extra")


@pytest.mark.parametrize("allow", [["*"], ["second", "default"]])
def test_unreadable_profile(service, allow):
    service.cfg.agents.allow = allow
    folder = service.cfg.hermes.root / "profiles/second"
    folder.chmod(0)
    try:
        agents = {a["id"]: a for a in service.agents()["agents"]}
        assert agents["second"]["attention"] and "default" in agents
        assert ("hidden" in agents) == (allow == ["*"])
        with pytest.raises(Refuse):
            service.submit("title", "text", "first", "second")
    finally:
        folder.chmod(0o700)


def test_reply_turn(service):
    key = service.submit("title", "text", "first")["id"]
    turn = ask(service, key)
    service.reply(key, "first", turn=turn)
    new = ask(service, key)
    with pytest.raises(Refuse):
        service.reply(key, "first", turn=turn)
    assert service.result(key)["turn"] == new
    assert service.reply(key, "second", turn=new)["status"] == "queued"


def test_history(service):
    key = service.submit("pending", "text", "pending")["id"]
    ask(service, key)
    with service.ledger.connect(True) as db:
        db.executemany(
            """insert into tasks(id,request_id,signature,agent,title,body,queued,status,result)
            values(?,?,'sig',?,'title','body',?,?,?)""",
            [
                (
                    f"t_{i:016x}",
                    str(i),
                    "hidden" if i == 201 else "default",
                    time.time() + i,
                    "done" if i % 2 else "failed",
                    str(i),
                )
                for i in range(202)
            ],
        )
    visible = {item["id"] for item in service.listing()["items"]}
    assert visible == {key} | {f"t_{i:016x}" for i in range(1, 201)}
    assert service.result("t_" + "0" * 16)["body"] == "0"


def test_check_warnings(isolated, monkeypatch, capsys):
    path = isolated / "config.toml"
    config.init(path)
    path.write_text('[agents]\nallow=["second"]\n[cron]\nagents=["second","hidden"]')
    monkeypatch.setattr(sys, "argv", ["relay", "check", "--config", str(path)])
    cli.main()
    err = capsys.readouterr().err
    assert "agents.default" in err and "cron.agents" in err and "hidden" in err
    assert "second" not in err


def test_transcript_permission_error(service, monkeypatch):
    key = service.submit("title", "body", "first")["id"]
    worker = lane.Lane(service.cfg, service.ledger)
    service.ledger.start(service.ledger.active()[0], Path.home())
    (worker.work / f"{key}.json").write_text(
        json.dumps(
            {"turn": 0, "session": "s", "ended": None, "exit": 0, "text": "finished"}
        )
    )
    original = Path.is_file

    def unreadable(path):
        if path.name == "state.db":
            raise PermissionError()
        return original(path)

    monkeypatch.setattr(Path, "is_file", unreadable)
    worker.cycle()
    assert service.result(key)["status"] == "done"


def test_late_finish_in_delta(service):
    key = service.submit("slow", "body", "slow")["id"]
    row = service.ledger.active()[0]
    service.ledger.start(row, Path.home())
    with service.ledger.connect(True) as db:
        db.executemany(
            """insert into tasks(id,request_id,signature,agent,title,body,queued,status)
            values(?,?,'sig','default','fast','body',?,'done')""",
            [(f"t_{i:016x}", str(i), row["queued"] + i + 1) for i in range(200)],
        )
        db.execute(
            "insert into events select id,turn,status,queued+1 from tasks where status='done'"
        )
    cursor = service.listing("task")["cursor"]
    with service.ledger.transaction() as db:
        service.ledger.finish(db, row["id"], "done", "finished")
    with service.ledger.connect(True) as db:
        db.execute(
            "update events set occurred=? where task=?", (row["queued"] + 300, key)
        )
    delta = service.listing("task", cursor)["items"]
    assert [(item["id"], item["status"]) for item in delta] == [(key, "done")]
    assert service.listing("task")["items"][0]["id"] == key


def test_unreadable_profiles_directory(service):
    service.cfg.agents.allow = ["*"]
    folder = service.cfg.hermes.root / "profiles"
    folder.chmod(0)
    try:
        result = service.agents()
        assert [a["id"] for a in result["agents"]] == ["default"]
        assert result["attention"]
    finally:
        folder.chmod(0o700)
    assert not service.agents().get("attention")


def test_request_id_and_timestamps(service):
    key = service.submit("title", "text", "raw-request")["id"]
    with service.ledger.connect() as db:
        row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
        assert row["request_id"] == hashlib.sha256(b"raw-request").hexdigest()
        assert row["request_id"] != "raw-request"
        assert row["created"] == row["queued"] == row["changed"]
        assert row["hidden"] == 0
        db.execute(
            "update tasks set created=10,queued=10,changed=10 where id=?", (key,)
        )
        db.commit()
    ask(service, key)
    service.reply(key, "blue")
    with service.ledger.connect() as db:
        row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
        assert row["created"] == 10
        assert row["queued"] > 10 and row["changed"] > 10
        assert row["status"] == "queued" and row["turn"] == 1
        assert row["answer"] == "blue" and row["result"] == ""
        assert service.ledger.find(db, "raw-request")["id"] == key


def test_ledger_api_rows_changes_and_hide(service):
    first = service.submit("first", "text", "row-1")["id"]
    second = service.submit("second", "text", "row-2")["id"]
    third = service.submit("third", "text", "row-3")["id"]
    ask(service, first)
    with service.ledger.connect() as db:
        rows = service.ledger.rows(db)
        assert {row["id"] for row in rows} == {first, second, third}
        assert len(service.ledger.rows(db, limit=2)) == 2
    changed, cursor = service.ledger.changes("task", {"a": "1", "b": "2"}, None)
    assert changed == {"a", "b"} and len(cursor) == 32
    changed, next_cursor = service.ledger.changes("task", {"a": "1", "b": "3"}, cursor)
    assert changed == {"b"} and next_cursor != cursor
    assert service.ledger.changes("task", {"a": "1", "b": "3"}, next_cursor)[0] == set()
    with pytest.raises(ValueError):
        service.ledger.changes("task", {}, "missing")
    prior = service.listing("task")["cursor"]
    with service.ledger.transaction() as db:
        service.ledger.hide(db, [first, second])
    with service.ledger.connect() as db:
        assert service.ledger.find(db, "row-1")["hidden"] == 1
        assert {row["id"] for row in service.ledger.rows(db)} == {third}
    visible = {item["id"] for item in service.listing("task")["items"]}
    assert visible == {third}
    assert service.listing("task", prior)["items"] == []
    with pytest.raises(Refuse, match=EN["result"]):
        service.result(first)
    agents = {agent["id"]: agent for agent in service.agents()["agents"]}
    assert agents["default"]["last_request"]["id"] == third
    with pytest.raises(Refuse, match=EN["reply"]):
        service.reply(third, "answer")
    with pytest.raises(Refuse, match=EN["reply"]):
        service.reply(first, "answer")
    with service.ledger.transaction() as db:
        with pytest.raises(ValueError):
            service.ledger.reply(db, first, "answer")
        service.ledger.hide(db, [])


def test_hidden_requests_not_notified(service, isolated):
    path = isolated / "config.toml"
    config.init(path)

    class DummyDestination:
        name = "dummy"
        give_up_after = 60

        def target(self):
            return "dummy"

        def send(self, notice):
            return "sent"

    worker = notify.Notifier(
        service.cfg, path, service.ledger, {"dummy": DummyDestination()}
    )
    key = service.submit("title", "text", "notify-1")["id"]
    ask(service, key)
    assert any(item == key for item, *_ in worker.events(0, set()))
    with service.ledger.transaction() as db:
        service.ledger.hide(db, [key])
    assert not any(item == key for item, *_ in worker.events(0, set()))
    assert worker.active(key) is False

    other = service.submit("other", "text", "notify-2")["id"]
    ask(service, other)
    with closing(sqlite3.connect(worker.store)) as db:
        worker.collect(db, 0, time.time() + 10)
        db.commit()
        pending = db.execute(
            "select result from notices where item=?", (other,)
        ).fetchone()
        assert pending and pending[0] == "pending"
    with service.ledger.transaction() as db:
        service.ledger.hide(db, [other])
    assert worker.active(other) is False
    assert not any(item == other for item, *_ in worker.events(0, set()))


def test_finish_reply_race(service):
    errors = []
    for index in range(10):
        key = service.submit("race", "text", f"race-{index}")["id"]
        ask(service, key)
        barrier = threading.Barrier(2)

        def finishing(key=key, barrier=barrier):
            try:
                barrier.wait(timeout=5)
                with service.ledger.transaction() as db:
                    service.ledger.finish(db, key, "done", "finished")
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        def replying(key=key, barrier=barrier):
            try:
                barrier.wait(timeout=5)
                service.reply(key, "blue")
            except Refuse:
                pass
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [
            threading.Thread(target=finishing),
            threading.Thread(target=replying),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        assert not errors
        with service.ledger.connect() as db:
            row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
        if row["status"] == "queued":
            assert row["answer"] == "blue" and row["turn"] == 1
            assert row["result"] == ""
        else:
            assert row["status"] == "done" and row["result"] == "finished"
        assert row["created"] <= row["changed"]


def test_migrate_v0_ledger(isolated):
    db_path = isolated / "ledger.sqlite"
    plaintext_token = "PLAINTEXT_REQUEST_TOKEN_9f3a"
    old = sqlite3.connect(db_path)
    old.executescript(
        """
        create table tasks(
          id text primary key, request_id text unique not null, signature text not null,
          agent text not null, title text not null, body text not null,
          queued real not null, status text not null default 'queued',
          turn integer not null default 0, answer text, cwd text, session text,
          result text not null default ''
        );
        create table events(task text, turn integer, event text, occurred real, primary key(task,turn));
        create table cursors(id text primary key, kind text, hashes text);
        """
    )
    from hermes_mcp_relay.service import digest

    sig = digest(["default", "old title", "old body"])
    old.execute(
        """insert into tasks(id,request_id,signature,agent,title,body,queued,status,
           turn,answer,cwd,session,result) values(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "t_12345678",
            "old-request",
            sig,
            "default",
            "old title",
            "old body",
            100.0,
            "done",
            0,
            None,
            "/tmp",
            "session-1",
            "old result",
        ),
    )
    old.execute(
        """insert into tasks(id,request_id,signature,agent,title,body,queued,status,
           turn,answer,cwd,session,result) values(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "t_abcdef0123456789",
            "other-request",
            "other-sig",
            "default",
            "other",
            "body",
            200.0,
            "needs_reply",
            0,
            None,
            None,
            "session-2",
            "Which?",
        ),
    )
    old.execute("insert into events values(?,?,?,?)", ("t_12345678", 0, "done", 150.0))
    old.execute(
        "insert into events values(?,?,?,?)",
        ("t_abcdef0123456789", 0, "question", 205.0),
    )
    old.execute(
        """insert into tasks(id,request_id,signature,agent,title,body,queued,status,
           turn,answer,cwd,session,result) values(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "t_1111222233334444",
            plaintext_token,
            "replied-sig",
            "default",
            "replied",
            "body",
            400.0,
            "done",
            1,
            "blue",
            None,
            "session-3",
            "done after reply",
        ),
    )
    old.execute(
        "insert into events values(?,?,?,?)",
        ("t_1111222233334444", 0, "question", 150.0),
    )
    old.execute(
        "insert into events values(?,?,?,?)",
        ("t_1111222233334444", 1, "done", 450.0),
    )
    old.execute("insert into cursors values(?,?,?)", ("cursor-1", "task", "{}"))
    old.commit()
    old.close()
    assert plaintext_token.encode() in db_path.read_bytes()

    ledger = Ledger(isolated)
    assert plaintext_token.encode() not in db_path.read_bytes()
    with ledger.connect() as db:
        assert db.execute("pragma user_version").fetchone()[0] == 1
        first = dict(db.execute("select * from tasks where id='t_12345678'").fetchone())
        assert first["request_id"] == hashlib.sha256(b"old-request").hexdigest()
        assert first["signature"] == sig
        assert first["created"] == 100.0 and first["changed"] == 150.0
        assert first["hidden"] == 0 and first["result"] == "old result"
        assert first["cwd"] == "/tmp" and first["session"] == "session-1"
        second = dict(
            db.execute("select * from tasks where id='t_abcdef0123456789'").fetchone()
        )
        assert second["request_id"] == hashlib.sha256(b"other-request").hexdigest()
        assert second["created"] == 200.0 and second["changed"] == 205.0
        assert second["status"] == "needs_reply" and second["result"] == "Which?"
        replied = dict(
            db.execute("select * from tasks where id='t_1111222233334444'").fetchone()
        )
        assert (
            replied["request_id"]
            == hashlib.sha256(plaintext_token.encode()).hexdigest()
        )
        assert replied["created"] == 150.0 and replied["changed"] == 450.0
        assert replied["status"] == "done" and replied["turn"] == 1
        assert db.execute("select id from cursors").fetchall()[0][0] == "cursor-1"
        assert ledger.find(db, "old-request")["id"] == "t_12345678"

    again = Ledger(isolated)
    with again.connect() as db:
        assert db.execute("pragma user_version").fetchone()[0] == 1
        stored = db.execute(
            "select request_id from tasks where id='t_12345678'"
        ).fetchone()[0]
        assert stored == hashlib.sha256(b"old-request").hexdigest()
        assert stored != hashlib.sha256(stored.encode()).hexdigest()

    cfg = config.Config(agents={"allow": ["default"]})
    restored = Service(cfg, again, Extensions(cfg))
    assert restored.result("t_12345678")["body"] == "old result"
    assert restored.submit("old title", "old body", "old-request") == {
        "id": "t_12345678"
    }
    with pytest.raises(Refuse, match=EN["conflict"]):
        restored.submit("changed title", "old body", "old-request")


def test_identifier_lengths(monkeypatch):
    monkeypatch.setattr(
        destinations, "request", lambda *args: (200, None, b'{"ok":true}')
    )
    url = "https://script.google.com/macros/s/demo/exec"
    once = "0" * 32
    for identifier in (
        "t_123456",
        "t_12345678",
        "t_" + "a" * 32,
        "job-123456abcdef",
    ):
        assert (
            destinations.send_apps_script(url, "key", identifier, "done", once)
            == "sent"
        )
    for identifier in (
        "t_12345",
        "t_" + "a" * 33,
        "T_" + "a" * 16,
        "t_xyz123",
        "job-123456abcde",
    ):
        assert (
            destinations.send_apps_script(url, "key", identifier, "done", once)
            == "format"
        )
    script = (Path(__file__).parents[1] / "examples/apps-script/notify.gs").read_text()
    assert "t_[a-f0-9]{6,32}" in script


def test_changes_inside_transaction_locks(service, monkeypatch):
    import hermes_mcp_relay.ledger as ledger_module

    monkeypatch.setattr(ledger_module, "BUSY_TIMEOUT", 0)
    with (
        service.ledger.transaction(),
        pytest.raises(sqlite3.OperationalError, match="locked"),
    ):
        service.ledger.changes("task", {}, None)


def test_ledger_reply_turn_guard(service):
    key = service.submit("title", "text", "ledger-reply-turn")["id"]
    turn = ask(service, key)
    with service.ledger.transaction() as db, pytest.raises(ValueError):
        service.ledger.reply(db, key, "stale", turn=turn + 1)
    with service.ledger.connect() as db:
        row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
    assert row["status"] == "needs_reply" and row["turn"] == turn
    assert row["answer"] is None
    with service.ledger.transaction() as db:
        service.ledger.reply(db, key, "fresh", turn=turn)
    with service.ledger.connect() as db:
        row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
    assert row["status"] == "queued" and row["turn"] == turn + 1
    assert row["answer"] == "fresh"


def test_lane_start_failure_passes_turn(service, monkeypatch):
    key = service.submit("title", "text", "lane-start-turn", "second")["id"]
    row = dict(service.ledger.active()[0])
    (service.cfg.hermes.root / "profiles/second/profile.yaml").unlink()
    original = service.ledger.start

    def start_then_advance(current, cwd, stop_event=None):
        result = original(current, cwd)
        with service.ledger.transaction() as db:
            db.execute("update tasks set turn=1 where id=?", (key,))
        return result

    monkeypatch.setattr(service.ledger, "start", start_then_advance)
    worker = lane.Lane(service.cfg, service.ledger)
    worker.begin(row)
    with service.ledger.connect() as db:
        current = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
    assert current["status"] == "running" and current["turn"] == 1
    assert current["result"] == ""


def test_lane_recover_passes_turn(service):
    key = service.submit("title", "text", "lane-recover-turn")["id"]
    row = dict(service.ledger.active()[0])
    service.ledger.start(row, Path.home())
    runs = service.ledger.root / "runs"
    runs.mkdir(mode=0o700, exist_ok=True)
    (runs / f"{key}.json").write_text(
        json.dumps(
            {
                "turn": row["turn"],
                "session": "s",
                "ended": None,
                "exit": 0,
                "text": "ok",
            }
        )
    )
    with service.ledger.transaction() as db:
        db.execute("update tasks set turn=1 where id=?", (key,))
    worker = lane.Lane(service.cfg, service.ledger)
    worker.recover(row)
    with service.ledger.connect() as db:
        current = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
    assert current["status"] == "running" and current["turn"] == 1
    assert current["result"] == ""


def test_rows_joins_event_of_current_turn(service):
    first = service.submit("A", "text", "rows-turn-a")["id"]
    second = service.submit("B", "text", "rows-turn-b")["id"]
    with service.ledger.transaction() as db:
        db.execute(
            """update tasks set status='done',queued=100,created=100,changed=250,
               turn=1,result='' where id=?""",
            (first,),
        )
        db.execute(
            """update tasks set status='done',queued=100,created=100,changed=300,
               turn=0,result='' where id=?""",
            (second,),
        )
        db.executemany(
            "insert into events values(?,?,?,?)",
            [
                (first, 0, "done", 500.0),
                (first, 1, "done", 250.0),
                (second, 0, "done", 300.0),
            ],
        )
    with service.ledger.connect() as db:
        rows = service.ledger.rows(db)
    assert [row["id"] for row in rows] == [second, first]
    assert [item["id"] for item in service.listing("task")["items"]] == [
        second,
        first,
    ]


def test_migrate_preserves_rowid(isolated):
    db_path = isolated / "ledger.sqlite"
    old = sqlite3.connect(db_path)
    old.executescript(
        """
        create table tasks(
          id text primary key, request_id text unique not null, signature text not null,
          agent text not null, title text not null, body text not null,
          queued real not null, status text not null default 'queued',
          turn integer not null default 0, answer text, cwd text, session text,
          result text not null default ''
        );
        create table events(task text, turn integer, event text, occurred real, primary key(task,turn));
        create table cursors(id text primary key, kind text, hashes text);
        """
    )
    for rowid, key in ((9, "t_0000000000000009"), (3, "t_0000000000000003")):
        old.execute(
            """insert into tasks(rowid,id,request_id,signature,agent,title,body,queued,
               status,turn,result) values(?,?,?,'sig','default','title','body',100.0,
               'done',0,'')""",
            (rowid, key, f"req-{rowid}"),
        )
    old.commit()
    old.close()
    ledger = Ledger(isolated)
    with ledger.connect() as db:
        got = {
            row["id"]: row["rowid"]
            for row in db.execute("select rowid,* from tasks").fetchall()
        }
        rows = [row["id"] for row in ledger.rows(db)]
    assert got == {
        "t_0000000000000009": 9,
        "t_0000000000000003": 3,
    }
    assert rows == ["t_0000000000000009", "t_0000000000000003"]


def test_listing_order_same_timestamp(service):
    first = service.submit("A", "text", "tie-a")["id"]
    second = service.submit("B", "text", "tie-b")["id"]
    with service.ledger.transaction() as db:
        db.execute(
            "update tasks set queued=100,created=100,changed=100 where id in (?,?)",
            (first, second),
        )
    assert [item["id"] for item in service.listing("task")["items"]] == [
        second,
        first,
    ]
    with service.ledger.transaction() as db:
        db.execute(
            "update tasks set status='done',result='' where id in (?,?)",
            (first, second),
        )
        db.executemany(
            "insert into events values(?,?,?,?)",
            [(first, 0, "done", 200.0), (second, 0, "done", 200.0)],
        )
    assert [item["id"] for item in service.listing("task")["items"]] == [
        second,
        first,
    ]


def test_active_order_same_timestamp(service):
    first = service.submit("A", "text", "active-tie-a")["id"]
    second = service.submit("B", "text", "active-tie-b")["id"]
    with service.ledger.transaction() as db:
        db.execute("update tasks set queued=100 where id in (?,?)", (first, second))
    assert [row["id"] for row in service.ledger.active()] == [first, second]


def test_reject_newer_ledger(isolated):
    root = isolated / "state"
    root.mkdir(mode=0o700)
    with closing(sqlite3.connect(root / "ledger.sqlite")) as db, db:
        db.execute("pragma user_version=2")
        db.execute("create table marker(value text)")
    with pytest.raises(ValueError, match="ledger version"):
        Ledger(root)
    with closing(sqlite3.connect(root / "ledger.sqlite")) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 2


def test_listing_order(service):
    first = service.submit("A", "text", "order-a")["id"]
    second = service.submit("B", "text", "order-b")["id"]
    with service.ledger.transaction() as db:
        db.execute(
            "update tasks set queued=100,created=100,changed=100 where id=?",
            (first,),
        )
        db.execute(
            "update tasks set queued=200,created=200,changed=200 where id=?",
            (second,),
        )
    ask(service, first)
    assert [item["id"] for item in service.listing("task")["items"]] == [second, first]
    assert [item["id"] for item in service.listing("all")["items"]] == [second, first]


def test_listing_order_mixed_statuses(service):
    mixed = [
        ("t_000000000000000a", "needs_reply", 100.0, 500.0, "question"),
        ("t_000000000000000b", "done", 150.0, 300.0, "done"),
        ("t_000000000000000c", "failed", 200.0, 400.0, "failed"),
        ("t_000000000000000d", "queued", 250.0, None, None),
        ("t_000000000000000e", "cancelled", 180.0, 350.0, "cancelled"),
        ("t_000000000000000f", "done", 400.0, 450.0, "done"),
    ]
    with service.ledger.transaction() as db:
        for key, status, queued, occurred, event in mixed:
            db.execute(
                """insert into tasks(id,request_id,signature,agent,title,body,queued,
                   created,changed,hidden,status,turn,result)
                   values(?,?,'sig','default','title','body',?,?,?,0,?,0,?)""",
                (key, key, queued, queued, queued, status, status),
            )
            if occurred is not None:
                db.execute(
                    "insert into events values(?,?,?,?)", (key, 0, event, occurred)
                )
    expected = [
        "t_000000000000000f",
        "t_000000000000000c",
        "t_000000000000000e",
        "t_000000000000000b",
        "t_000000000000000d",
        "t_000000000000000a",
    ]
    assert [item["id"] for item in service.listing("task")["items"]] == expected
    assert [item["id"] for item in service.listing("all")["items"]] == expected


def test_cancelled_counts_as_finished(service):
    cancelled = "t_ffffffffffffffff"
    with service.ledger.transaction() as db:
        db.execute(
            """insert into tasks(id,request_id,signature,agent,title,body,queued,
               created,changed,hidden,status,turn,result)
               values(?,?,'sig','default','cancelled','body',1,1,1,0,'cancelled',0,'')""",
            (cancelled, "cap-cancelled"),
        )
        db.execute(
            "insert into events values(?,?,?,?)", (cancelled, 0, "cancelled", 2.0)
        )
        for index in range(200):
            key = f"t_{index + 1:016x}"
            queued = 1000.0 + index
            occurred = 2000.0 + index
            db.execute(
                """insert into tasks(id,request_id,signature,agent,title,body,queued,
                   created,changed,hidden,status,turn,result)
                   values(?,?,'sig','default','done','body',?,?,?,0,'done',0,'ok')""",
                (key, f"cap-{index}", queued, queued, queued),
            )
            db.execute("insert into events values(?,?,?,?)", (key, 0, "done", occurred))
    items = service.listing("task")["items"]
    assert len(items) == 200
    assert cancelled not in {item["id"] for item in items}


def test_finish_notify_false_records_silent(service):
    key = service.submit("title", "text", "quiet")["id"]
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "done", "finished", notify=False)
    with service.ledger.connect() as db:
        row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
        event = db.execute("select event from events where task=?", (key,)).fetchone()[
            0
        ]
    assert row["status"] == "done" and row["result"] == "finished"
    assert event == "silent"


def test_finish_turn_guard(service):
    key = service.submit("title", "text", "turn-guard")["id"]
    turn = ask(service, key)
    service.reply(key, "blue", turn=turn)
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "done", "stale", turn=turn)
    with service.ledger.connect() as db:
        row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
    assert row["status"] == "queued" and row["result"] == ""
    assert row["turn"] == turn + 1
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "done", "fresh", turn=turn + 1)
    assert service.result(key)["status"] == "done"


def test_finish_keeps_terminal_status(service):
    key = service.submit("title", "text", "terminal")["id"]
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "done", "first")
    with service.ledger.connect() as db:
        changed = db.execute("select changed from tasks where id=?", (key,)).fetchone()[
            0
        ]
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "failed", "second")
    with service.ledger.connect() as db:
        row = dict(db.execute("select * from tasks where id=?", (key,)).fetchone())
        event = db.execute("select event from events where task=?", (key,)).fetchone()[
            0
        ]
    assert row["status"] == "done" and row["result"] == "first"
    assert row["changed"] == changed
    assert event == "done"


def test_busy_timeout(service):
    with service.ledger.transaction() as db:
        assert db.execute("pragma busy_timeout").fetchone()[0] == 15000
    with service.ledger.connect() as db:
        assert db.execute("pragma busy_timeout").fetchone()[0] == 15000


def test_cancelled_task_not_notified(service, isolated):
    path = isolated / "config.toml"
    config.init(path)
    worker = notify.Notifier(service.cfg, path, service.ledger)
    keys = []
    for index, notify_value in enumerate((True, False)):
        key = service.submit("title", "text", f"cancel-{index}")["id"]
        ask(service, key)
        with service.ledger.transaction() as db:
            service.ledger.finish(db, key, "cancelled", "stopped", notify=notify_value)
        keys.append(key)
    with service.ledger.connect() as db:
        for key in keys:
            row = db.execute("select status from tasks where id=?", (key,)).fetchone()
            event = db.execute(
                "select event from events where task=?", (key,)
            ).fetchone()[0]
            assert row[0] == "cancelled" and event == "cancelled"
    for key in keys:
        assert worker.active(key) is False
        assert not any(item == key for item, *_ in worker.events(0, set()))


def test_result_queries_by_id(service, monkeypatch):
    key = service.submit("title", "text", "by-id")["id"]
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "done", "answer")

    def fail(*args, **kwargs):
        raise AssertionError("rows called")

    monkeypatch.setattr(service.ledger, "rows", fail)
    result = service.result(key)
    assert result["id"] == key and result["body"] == "answer"


def test_agents_hides_last_request_and_hidden_running(service):
    visible = service.submit("visible", "text", "agents-1")["id"]
    hidden = service.submit("hidden", "text", "agents-2")["id"]
    row = next(row for row in service.ledger.active() if row["id"] == hidden)
    service.ledger.start(row, Path.home())
    with service.ledger.transaction() as db:
        service.ledger.hide(db, [hidden])
    agents = {agent["id"]: agent for agent in service.agents()["agents"]}
    assert agents["default"]["last_request"]["id"] == visible
    assert agents["default"]["status"] == "idle"
    with service.ledger.transaction() as db:
        service.ledger.hide(db, [visible])
    agents = {agent["id"]: agent for agent in service.agents()["agents"]}
    assert agents["default"]["last_request"] is None


def test_hidden_queued_counts_and_runs(service, monkeypatch):
    service.cfg.agents.max_pending = 1
    key = service.submit("hidden", "text", "hidden-count")["id"]
    with service.ledger.transaction() as db:
        service.ledger.hide(db, [key])
    with pytest.raises(Refuse, match=EN["capacity"]):
        service.submit("another", "text", "hidden-count-2")
    worker = lane.Lane(service.cfg, service.ledger)
    launched = []
    monkeypatch.setattr(worker, "spawn", lambda row, cwd: launched.append(row["id"]))
    worker.cycle()
    assert launched == [key]


def test_start_finish_hide_update_changed(service):
    key = service.submit("title", "text", "changed-updates")["id"]
    with service.ledger.transaction() as db:
        db.execute("update tasks set changed=1 where id=?", (key,))
    row = next(row for row in service.ledger.active() if row["id"] == key)
    assert service.ledger.start(row, Path.home()) == 1
    with service.ledger.connect() as db:
        after_start = dict(
            db.execute("select status,changed from tasks where id=?", (key,)).fetchone()
        )
    assert after_start["status"] == "running" and after_start["changed"] > 1
    with service.ledger.transaction() as db:
        db.execute("update tasks set changed=2 where id=?", (key,))
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "done", "finished")
    with service.ledger.connect() as db:
        after_finish = dict(
            db.execute("select status,changed from tasks where id=?", (key,)).fetchone()
        )
    assert after_finish["status"] == "done" and after_finish["changed"] > 2
    with service.ledger.transaction() as db:
        db.execute("update tasks set changed=3 where id=?", (key,))
    with service.ledger.transaction() as db:
        service.ledger.hide(db, [key])
    with service.ledger.connect() as db:
        after_hide = dict(
            db.execute("select hidden,changed from tasks where id=?", (key,)).fetchone()
        )
    assert after_hide["hidden"] == 1 and after_hide["changed"] > 3


def test_cancelled_running_task_blocks_same_agent(service, isolated):
    first = service.submit("slow", "stubborn", "lane-cancel-1")["id"]
    second = service.submit("quick", "normal", "lane-cancel-2")["id"]
    worker = lane.Lane(service.cfg, service.ledger)
    try:
        worker.cycle()
        deadline = time.monotonic() + 5
        while not (isolated / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (isolated / "started").exists()
        assert (isolated / "calls").read_text().splitlines() == ["default --source"]
        assert first in worker.jobs and second not in worker.jobs
        with service.ledger.transaction() as db:
            service.ledger.finish(db, first, "cancelled", "cancelled")
        worker.cycle()
        time.sleep(0.2)
        worker.cycle()
        assert (isolated / "calls").read_text().splitlines() == ["default --source"]
        assert second not in worker.jobs
        with service.ledger.connect() as db:
            status = db.execute(
                "select status from tasks where id=?", (first,)
            ).fetchone()[0]
            assert status == "cancelled"
        # Cancelling interrupts the CLI, which this one ignores until released.
        first_process, _ = worker.jobs[first]
        deadline = time.monotonic() + 5
        while not (isolated / "stopping").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (isolated / "stopping").exists()
        assert first_process.poll() is None
        (isolated / "release").touch()
        deadline = time.monotonic() + 5
        while first_process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert first_process.poll() is not None
        deadline = time.monotonic() + 5
        while (
            service.result(second)["status"] != "done" and time.monotonic() < deadline
        ):
            worker.cycle()
            time.sleep(0.02)
        assert service.result(second)["status"] == "done"
        assert service.result(second)["body"] == "complete"
        assert (isolated / "calls").read_text().splitlines() == [
            "default --source",
            "default --source",
        ]
    finally:
        (isolated / "release").touch()
        processes = [process for process, _ in worker.jobs.values()]
        for process in processes:
            if process.poll() is None:
                process.stdin.close()
        for process in processes:
            try:
                process.wait(timeout=5)
            except Exception:  # noqa: BLE001
                process.kill()
                process.wait()
