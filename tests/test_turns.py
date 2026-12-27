"""TurnPolicy, Guard, and ending a run through the task API."""

import asyncio
import fcntl
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from test_http import call, post_tool, running, setup, wait_file

from hermes_mcp_relay import config, lane, notify, runner
from hermes_mcp_relay.ledger import Ledger
from hermes_mcp_relay.messages import EN
from hermes_mcp_relay.plugins import (
    Extensions,
    Fail,
    Guard,
    Launch,
    Plugin,
    Turn,
    Verdict,
    Wait,
)
from hermes_mcp_relay.service import Service

ANSWER = "PRIVATE-ANSWER"  # what fake_cli prints when asked to "reveal"
PATIENCE = 30  # seconds; reached only when something is broken

SCRIPT = """
import json, os, subprocess, sys, time
from pathlib import Path

question = json.load(sys.stdin)
home = Path.home()
here = {
    "pid": os.getpid(),
    "isolated": sys.flags.isolated,
    "cwd": os.getcwd(),
    "env": dict(os.environ),
}
with (home / "guard.log").open("a") as out:
    print(json.dumps(question | here), file=out)
mode = question["data"].get(question["stage"], "pass")
if mode == "stop":
    print(json.dumps({"ended": "signed_out", "detail": {"lost": ["mail"]}}))
elif mode == "allow":
    print(json.dumps({"ended": None}))
elif mode == "exit":
    raise SystemExit(3)
elif mode == "raise":
    raise RuntimeError()
elif mode == "text":
    print("all good")
elif mode == "unknown":
    print(json.dumps({"end": "signed_out"}))
elif mode == "large":
    print(json.dumps({"ended": "x", "detail": {"x": "x" * 100000}}))
elif mode in ("hang", "leave"):
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(120)"]
    )
    (home / "guard.child").write_text(str(child.pid))
    (home / "guard.waiting").touch()
    if mode == "hang":
        time.sleep(120)
"""


class Policy:
    """Launches unchanged unless a test replaces one of the steps."""

    def __init__(self, plan=None):
        self.plan = plan or Launch()
        self.seen = []

    @contextmanager
    def prepare(self, turn):
        self.seen.append(("enter", turn))
        try:
            yield self.plan
        finally:
            self.seen.append(("exit", turn))

    def prompt(self, turn, text):
        self.seen.append(("prompt", text))
        return text

    def judge(self, turn, result, verdict):
        self.seen.append(("judge", result))
        self.verdict = verdict
        return verdict

    def steps(self):
        return [step for step, _ in self.seen]


@pytest.fixture
def service(isolated):
    cfg = config.Config(agents={"allow": ["default", "second"]})
    folder = cfg.hermes.root / "profiles/second"
    folder.mkdir(parents=True)
    (folder / "profile.yaml").write_text("description: available")
    return Service(cfg, Ledger(isolated), Extensions(cfg))


@pytest.fixture
def lanes(service, isolated):
    """Makes lanes and leaves none of their processes behind."""
    made = []

    def make(turns=None, stop=None):
        worker = lane.Lane(service.cfg, service.ledger, stop, turns)
        service.occupied = worker.occupied
        made.append(worker)
        return worker

    processes = []
    original = subprocess.Popen

    def record(*args, **kwargs):
        processes.append(original(*args, **kwargs))
        return processes[-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lane.subprocess, "Popen", record)
        yield make
    (isolated / "release").touch()
    for process in processes:
        process.stdin.close()
    for process in processes:
        process.wait(PATIENCE)


def until(condition, step=lambda: None):
    deadline = time.monotonic() + PATIENCE
    while time.monotonic() < deadline:
        step()
        if value := condition():
            return value
        time.sleep(0.02)
    raise AssertionError("nothing happened")


def row_of(service, key):
    with service.ledger.connect() as db:
        return dict(db.execute("select * from tasks where id=?", (key,)).fetchone())


def event_of(service, key):
    with service.ledger.connect() as db:
        row = db.execute("select event from events where task=?", (key,)).fetchone()
        return row and row[0]


def finish(worker, service, key):
    until(
        lambda: row_of(service, key)["status"] not in ("queued", "running"),
        worker.cycle,
    )
    return row_of(service, key)


def cancel(service, key):
    with service.ledger.transaction() as db:
        service.ledger.finish(db, key, "cancelled", "cancelled")


def lines(path):
    return (
        [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    )


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def guard(isolated, **data):
    script = isolated / "check.py"
    script.write_text(SCRIPT)
    return Guard(script, data)


def copies(isolated):
    """Files that contain the answer, the ledger and its journal included."""
    return [
        path.name
        for path in isolated.rglob("*")
        if path.is_file() and ANSWER.encode() in path.read_bytes()
    ]


def runs(service):
    return sorted(p.name for p in (service.ledger.root / "runs").iterdir())


# --- launching ---------------------------------------------------------------


@pytest.mark.parametrize("turns", [None, Policy()], ids=["none", "default launch"])
def test_default_launch_is_unchanged(service, lanes, isolated, turns):
    """Literal values, taken from the relay before it had turn policies."""
    worker = lanes(turns)
    key = service.submit("Color", "Please choose one", "same-1")["id"]
    assert finish(worker, service, key)["status"] == "needs_reply"
    service.reply(key, "blue", 0)
    assert finish(worker, service, key)["status"] == "done"
    rules = (
        "The relay shows your full answer to the user. This run is non-interactive. "
        "Do not use clarify. If you need a reply, stop safely, ask your question and "
        "put [[NEEDS_REPLY]] alone on the last line. Otherwise omit that line. Mention "
        "any actions blocked by approval requirements or other limits."
    )
    command = [str(isolated / "hermes"), "-p", "default", "chat", "-Q"]
    command += ["--query-file", "-"]
    first, second = lines(isolated / "launches")
    assert first["argv"] == [*command, "--source", "tool"]
    assert first["prompt"] == f"{rules}\n\nTitle: Color\n\nPlease choose one"
    assert second["argv"] == [*command, "--resume", "test-session"]
    assert second["prompt"] == f"User reply:\nblue\n\n{rules}"
    for launch in (first, second):
        assert launch["cwd"] == str(isolated.resolve())
        env = launch["env"]
        for name in ("LC_CTYPE", "__CF_USER_TEXT_ENCODING"):  # set by the system
            env.pop(name, None)
        assert env == {"HOME": str(isolated), "LANG": "en_US.UTF-8"}
    assert row_of(service, key)["cwd"] == str(isolated)


def test_launch_options(service, lanes, isolated):
    folder = isolated / "project"
    folder.mkdir()
    policy = Policy(Launch(args=("--accept-hooks",), source_tool=False, cwd=folder))
    worker = lanes(policy)
    key = service.submit("Color", "choose", "options")["id"]
    assert finish(worker, service, key)["status"] == "needs_reply"
    service.reply(key, "blue", 0)
    # A later turn stays in the folder even if the policy no longer names it.
    policy.plan = Launch(args=("--accept-hooks",))
    assert finish(worker, service, key)["status"] == "done"
    first, second = lines(isolated / "launches")
    assert first["argv"][7:] == ["--accept-hooks"]
    assert second["argv"][7:] == ["--accept-hooks", "--resume", "test-session"]
    assert first["cwd"] == second["cwd"] == str(folder.resolve())
    turns = [turn for step, turn in policy.seen if step == "enter"]
    assert [(t.id, t.agent, t.title, t.body) for t in turns] == [
        (key, "default", "Color", "choose")
    ] * 2
    assert [(t.turn, t.answer, t.session) for t in turns] == [
        (0, None, None),
        (1, "blue", "test-session"),
    ]


def test_args_come_before_the_conversation(service, lanes, isolated):
    """hermes-relay's order, which its contract tests compare literally."""
    worker = lanes(Policy(Launch(args=("--accept-hooks",))))
    key = service.submit("Color", "choose", "args-order")["id"]
    finish(worker, service, key)
    service.reply(key, "blue", 0)
    finish(worker, service, key)
    command = [str(isolated / "hermes"), "-p", "default", "chat", "-Q"]
    command += ["--query-file", "-", "--accept-hooks"]
    assert [launch["argv"] for launch in lines(isolated / "launches")] == [
        [*command, "--source", "tool"],
        [*command, "--resume", "test-session"],
    ]


def test_launch_in_missing_folder_fails(service, lanes, isolated):
    worker = lanes(Policy(Launch(cwd=isolated / "nowhere")))
    key = service.submit("title", "body", "nowhere")["id"]
    worker.cycle()
    row = row_of(service, key)
    assert (row["status"], row["result"]) == ("failed", EN["startup"])
    assert not (isolated / "launches").exists()


def test_wait_then_launch(service, lanes, isolated):
    policy = Policy(Wait())
    worker = lanes(policy)
    first = service.submit("title", "body", "wait-1")["id"]
    second = service.submit("title", "body", "wait-2")["id"]
    for _ in range(3):
        worker.cycle()
    assert row_of(service, first)["status"] == "queued"
    # One question per cycle: a later request of the agent does not overtake.
    assert [turn.id for _, turn in policy.seen] == [first] * 6
    policy.plan = Launch()
    assert finish(worker, service, first)["status"] == "done"
    assert finish(worker, service, second)["status"] == "done"
    assert len(lines(isolated / "launches")) == 2


def test_fail_uses_the_text(service, lanes, isolated):
    policy = Policy(Fail("Reconnect the account first."))
    worker = lanes(policy)
    key = service.submit("title", "body", "fail")["id"]
    worker.cycle()
    row = row_of(service, key)
    assert (row["status"], row["result"]) == ("failed", "Reconnect the account first.")
    assert event_of(service, key) == "failed"
    assert policy.steps() == ["enter", "exit"]
    assert not (isolated / "launches").exists() and not runs(service)


def test_prepare_comes_before_the_relay_checks(service, lanes, isolated):
    policy = Policy(Wait())
    worker = lanes(policy)
    key = service.submit("title", "body", "order", "second")["id"]
    (service.cfg.hermes.root / "profiles/second/profile.yaml").unlink()
    worker.cycle()
    assert row_of(service, key)["status"] == "queued"
    policy.plan = Launch()
    worker.cycle()
    assert row_of(service, key)["result"] == EN["missing"]
    assert "prompt" not in policy.steps()
    # The wait for the agent's own scheduled job applies to a Launch too.
    service.cfg.agents.wait_for_own_cron = ["default"]
    cron = service.cfg.hermes.root / "cron"
    cron.mkdir()
    (cron / "jobs.json").write_text('{"jobs": [{"state": "running"}]}')
    key = service.submit("title", "body", "order-cron")["id"]
    worker.cycle()
    assert row_of(service, key)["status"] == "queued"
    assert not (isolated / "launches").exists()


def test_with_lasts_until_the_launch(service, lanes):
    held = []

    class Holding(Policy):
        @contextmanager
        def prepare(self, turn):
            yield Launch()
            lock = service.ledger.root / f"runs/{turn.id}.lock"
            process, _ = worker.jobs[turn.id]
            held.append((lane.alive(lock), process.poll()))

    worker = lanes(Holding())
    key = service.submit("title", "stubborn", "with")["id"]
    worker.cycle()
    assert held == [(True, None)]
    assert row_of(service, key)["status"] == "running"


@pytest.mark.parametrize("fault", ["call", "enter", "exit-code", "value"])
def test_prepare_failure_is_retried(service, lanes, isolated, caplog, fault):
    caplog.set_level(logging.INFO, logger="hermes_mcp_relay")

    class Faulty(Policy):
        broken = True

        def prepare(self, turn):
            if self.broken and fault == "call":
                raise RuntimeError("private detail")
            return self.hold(turn)

        @contextmanager
        def hold(self, turn):
            if self.broken and fault == "enter":
                raise RuntimeError("private detail")
            if self.broken and fault == "exit-code":
                raise SystemExit("private detail")
            try:
                yield None if self.broken else Launch()
            finally:
                self.seen.append(("exit", turn))

    policy = Faulty()
    worker = lanes(policy)
    key = service.submit("title", "body", "faulty")["id"]
    for _ in range(3):
        worker.cycle()
    row = row_of(service, key)
    assert (row["status"], row["turn"]) == ("queued", 0)
    assert not (isolated / "launches").exists()
    assert policy.steps() == (["exit"] * 3 if fault == "value" else [])
    logged = [r.getMessage() for r in caplog.records]
    assert len(logged) == 1 and logged[0].startswith("turn policy failed " + key)
    assert "private" not in caplog.text
    policy.broken = False
    assert finish(worker, service, key)["status"] == "done"


def test_release_failure_keeps_the_launch(service, lanes, caplog):
    class Faulty(Policy):
        @contextmanager
        def prepare(self, turn):
            yield Launch()
            raise RuntimeError()

    worker = lanes(Faulty())
    key = service.submit("title", "body", "release")["id"]
    assert finish(worker, service, key)["status"] == "done"


def test_with_is_released_when_the_relay_fails(service, lanes, monkeypatch):
    policy = Policy()
    worker = lanes(policy)
    service.submit("title", "body", "relay-fails")

    def broken(*_):
        raise sqlite3.OperationalError()

    monkeypatch.setattr(service.ledger, "start", broken)
    worker.cycle()
    assert policy.steps() == ["enter", "prompt", "exit"]


def test_prompt_gets_and_replaces_the_whole_text(service, lanes, isolated):
    class Prefix(Policy):
        def prompt(self, turn, text):
            super().prompt(turn, text)
            return text.replace("@", "(at)") + "\n\nend"

    policy = Prefix()
    worker = lanes(policy)
    key = service.submit("Title", "read @file", "prompt")["id"]
    assert finish(worker, service, key)["status"] == "done"
    original = dict(policy.seen)["prompt"]
    assert original == worker.prompt(row_of(service, key))
    (launch,) = lines(isolated / "launches")
    assert launch["prompt"] == original.replace("@", "(at)") + "\n\nend"


class Encodable:
    """Not a string, although it can be encoded like one."""

    def encode(self):
        return b""


@pytest.mark.parametrize(
    "result", ["raise", "exit", None, "\ud800", Path("x"), Encodable()]
)
def test_prompt_failure_does_not_launch(service, lanes, isolated, caplog, result):
    class Faulty(Policy):
        def prompt(self, turn, text):
            if result == "raise":
                raise RuntimeError(text)
            if result == "exit":
                raise SystemExit(text)
            return result

    policy = Faulty()
    worker = lanes(policy)
    key = service.submit("title", "confidential", "prompt-fails")["id"]
    worker.cycle()
    row = row_of(service, key)
    assert (row["status"], row["result"]) == ("failed", EN["startup"])
    assert policy.steps() == ["enter", "exit"]
    assert not (isolated / "launches").exists() and not runs(service)
    assert f"turn policy failed {key} prompt" in caplog.text
    assert "confidential" not in caplog.text


# --- Guard -------------------------------------------------------------------


def test_guard_passes(service, lanes, isolated):
    policy = Policy(Launch(guard=guard(isolated, before="allow", note={"x": 1})))
    worker = lanes(policy)
    started = time.time()
    key = service.submit("title", "reveal", "guard-pass")["id"]
    row = finish(worker, service, key)
    assert (row["status"], row["result"]) == ("done", ANSWER)
    before, after = lines(isolated / "guard.log")
    for question, stage in ((before, "before"), (after, "after")):
        assert question["stage"] == stage and question["isolated"] == 1
        assert question["data"] == {"before": "allow", "note": {"x": 1}}
        assert question["command"] == str(isolated / "hermes")
        assert question["cwd"] == str(isolated.resolve())
        assert set(question["env"]) <= {
            "HOME",
            "LANG",
            "LC_CTYPE",
            "__CF_USER_TEXT_ENCODING",
        }
    assert before["session"] is None and before["started"] is None
    assert after["session"] == "test-session"
    assert started <= after["started"] <= time.time()
    assert not runs(service)


FAULTS = ["stop", "exit", "raise", "text", "unknown", "large", "hang"]


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("stage", ["before", "after"])
def test_guard_ends_the_turn(
    service, lanes, isolated, monkeypatch, caplog, stage, fault
):
    if fault == "hang":
        monkeypatch.setattr(lane, "GUARD_LIMIT", 5)
    policy = Policy(Launch(guard=guard(isolated, **{stage: fault})))
    worker = lanes(policy)
    key = service.submit("title", "reveal", "guard-ends")["id"]
    until(lambda: worker.jobs, worker.cycle)
    path = service.ledger.root / f"runs/{key}.json"
    result = json.loads(until(lambda: path.exists() and path.read_text()))
    assert result["text"] == "" and result["guard"] == stage
    assert result["ended"] == ("signed_out" if fault == "stop" else "guard")
    row = finish(worker, service, key)
    assert (row["status"], row["result"]) == ("failed", EN["guard_" + stage])
    seen = dict(policy.seen)["judge"]
    assert (seen.text, seen.guard, seen.ended) == ("", stage, result["ended"])
    assert seen.detail == ({"lost": ["mail"]} if fault == "stop" else {})
    assert (seen.exit is None) == (stage == "before")
    assert (isolated / "launches").exists() == (stage == "after")
    assert not copies(isolated) and ANSWER not in caplog.text
    assert not runs(service)
    if fault == "hang":
        until(lambda: gone(int((isolated / "guard.child").read_text())))
        assert all(gone(q["pid"]) for q in lines(isolated / "guard.log"))


@pytest.mark.parametrize(
    ("reply", "answer"),
    [
        (b"", None),
        (b" \n", None),
        (b"null", None),
        (b"{}", None),
        (b'{"ended": null}', None),
        (b'{"ended": "x"}', ("x", {})),
        (b'{"ended": "x", "detail": []}', ("x", {})),
        (b'{"ended": "x", "detail": false}', ("x", {})),
        (b'{"ended": "x", "detail": {"y": 1}}', ("x", {"y": 1})),
    ],
)
def test_guard_replies(reply, answer):
    assert runner.verdict(reply) == answer


@pytest.mark.parametrize(
    "reply",
    [
        b"[]",
        b'{"ended": ""}',
        b'{"ended": 1}',
        b'{"ended": "x", "detail": [1]}',
        b'{"ended": null}'.ljust(65537),
    ],
)
def test_invalid_guard_replies(reply):
    with pytest.raises((TypeError, ValueError)):
        runner.verdict(reply)


def test_guard_leaves_no_children(service, lanes, isolated):
    worker = lanes(Policy(Launch(guard=guard(isolated, before="leave"))))
    key = service.submit("title", "body", "guard-child")["id"]
    assert finish(worker, service, key)["status"] == "done"
    until(lambda: gone(int((isolated / "guard.child").read_text())))


def test_missing_guard_script_ends_the_turn(service, lanes, isolated):
    worker = lanes(Policy(Launch(guard=Guard(isolated / "absent.py"))))
    key = service.submit("title", "body", "guard-absent")["id"]
    assert finish(worker, service, key)["result"] == EN["guard_before"]
    assert not (isolated / "launches").exists()


def test_guard_limit_is_one_minute():
    assert lane.GUARD_LIMIT == 60


def test_answer_is_held_back_during_the_check(service, lanes, isolated):
    policy = Policy(Launch(guard=guard(isolated, after="hang")))
    worker = lanes(policy)
    key = service.submit("title", "reveal", "guard-held")["id"]
    until((isolated / "guard.waiting").exists, worker.cycle)
    worker.cycle()
    assert row_of(service, key)["status"] == "running"
    assert runs(service) == [f"{key}.lock"]
    assert not copies(isolated)
    # The lock names the check, for a relay that has to stop an orphan.
    pid = int((service.ledger.root / f"runs/{key}.lock").read_text())
    assert os.getpgid(int((isolated / "guard.child").read_text())) == pid


@pytest.mark.parametrize(
    ("body", "minutes", "reason"),
    [("reveal crash", 60, "exit"), ("stubborn", 0.05, "timeout")],
)
def test_guard_discards_answer_of_failed_run(
    service, lanes, isolated, body, minutes, reason
):
    """The check after the run is for complete answers. Others are never kept."""
    service.cfg.agents.turn_timeout_minutes = minutes
    worker = lanes(Policy(Launch(guard=guard(isolated))))
    key = service.submit("title", body, "guard-failed-run")["id"]
    if reason == "timeout":
        until((isolated / "stopping").exists, worker.cycle)
        (isolated / "release").touch()
    row = finish(worker, service, key)
    assert (row["status"], row["result"]) == ("failed", EN[reason])
    assert [q["stage"] for q in lines(isolated / "guard.log")] == ["before"]
    assert not copies(isolated)


@pytest.mark.parametrize("stage", ["before", "after"])
def test_guard_dies_with_its_runner(service, lanes, isolated, stage):
    """Even a killed runner leaves no check behind: its stdin is the lifeline."""
    policy = Policy(Launch(guard=guard(isolated, **{stage: "hang"})))
    worker = lanes(policy)
    key = service.submit("title", "reveal", "guard-orphan")["id"]
    until((isolated / "guard.waiting").exists, worker.cycle)
    process, _ = worker.jobs[key]
    process.kill()
    until(lambda: gone(int((isolated / "guard.child").read_text())))
    assert finish(worker, service, key)["result"] == EN["interrupted"]
    assert not copies(isolated) and not runs(service)


def test_stop_survives_an_exit_in_between(monkeypatch):
    """The command exits after stop() has looked and before it sends the signal."""
    process = subprocess.Popen(["/usr/bin/true"], start_new_session=True)
    status = ["/bin/ps", "-o", "stat=", "-p", str(process.pid)]
    until(lambda: subprocess.check_output(status).startswith(b"Z"))
    polls = []
    original = process.poll

    def poll():
        polls.append(True)
        return None if len(polls) == 1 else original()

    monkeypatch.setattr(process, "poll", poll)
    runner.stop(process)
    assert process.returncode == 0


def test_runner_starts_nothing_for_a_stopped_relay(isolated):
    """The relay has closed the pipe before the runner looks at it."""
    result = isolated / "result.json"
    with (isolated / "run.lock").open("a+b") as lock:
        job = {
            "argv": ["/usr/bin/touch", str(isolated / "launched")],
            "env": {"HOME": str(isolated)},
            "cwd": str(isolated),
            "prompt": "",
            "lock": lock.fileno(),
            "result": str(result),
            "budget": 60,
            "turn": 0,
        }
        subprocess.run(
            [sys.executable, "-I", str(lane.RUNNER)],
            input=json.dumps(job).encode() + b"\n",
            pass_fds=(lock.fileno(),),
            check=True,
            timeout=PATIENCE,
        )
    # An exit status would mean that the command was started and then stopped.
    outcome = json.loads(result.read_text())
    assert (outcome["ended"], outcome["exit"]) == ("interrupted", None)
    assert not (isolated / "launched").exists()


@pytest.mark.parametrize("owner", [None, 12345])
def test_lock_names_the_agent_again_after_a_check(isolated, owner):
    """An ended check must not stay in the lock as the process group to kill."""
    check = guard(isolated)
    with (isolated / "run.lock").open("a+b") as lock:
        job = {
            "argv": ["hermes"],
            "env": {"HOME": str(isolated)},
            "cwd": str(isolated),
            "lock": lock.fileno(),
            "guard": {"script": str(check.script), "data": {}, "limit": PATIENCE},
        }
        assert runner.inspect(job, "after", lambda _: False, owner=owner) == {}
    assert (isolated / "run.lock").read_text() == str(owner or "")


# --- judge -------------------------------------------------------------------


def test_judge_changes_the_verdict(service, lanes):
    class Strict(Policy):
        def judge(self, turn, result, verdict):
            super().judge(turn, result, verdict)
            assert (turn.id, result.text.strip()) == (key, ANSWER)
            return Verdict("needs_reply", verdict.text.lower(), note="Check this. ")

    policy = Strict()
    worker = lanes(policy)
    key = service.submit("title", "reveal", "judge")["id"]
    row = finish(worker, service, key)
    assert policy.verdict == Verdict("done", ANSWER)
    assert row["status"] == "needs_reply" and row["session"] == "test-session"
    assert row["result"] == "Check this. " + ANSWER.lower()
    assert event_of(service, key) == "question"


@pytest.mark.parametrize("fault", ["raise", "exit", "none", "tuple", "status"])
def test_judge_failure_drops_the_answer(service, lanes, isolated, caplog, fault):
    class Faulty(Policy):
        def judge(self, turn, result, verdict):
            assert ANSWER in result.text and copies(isolated) == [f"{key}.json"]
            if fault == "raise":
                raise RuntimeError(result.text)
            if fault == "exit":
                raise SystemExit(result.text)
            if fault == "tuple":
                return "done", result.text
            if fault == "status":
                return Verdict("finished", result.text)

    caplog.set_level(logging.DEBUG)
    worker = lanes(Faulty())
    key = service.submit("title", "reveal", "judge-fails")["id"]
    row = finish(worker, service, key)
    assert (row["status"], row["result"]) == ("failed", EN["judge"])
    assert event_of(service, key) == "failed"
    assert not runs(service) and not copies(isolated)
    assert "turn policy failed" in caplog.text
    assert ANSWER not in caplog.text


def test_judge_cannot_ask_without_a_session(service, lanes):
    class Asking(Policy):
        def judge(self, turn, result, verdict):
            return Verdict("needs_reply", "Which one?")

    worker = lanes(Asking())
    key = service.submit("title", "anonymous", "judge-session")["id"]
    row = finish(worker, service, key)
    assert row["status"] == "failed"
    assert row["result"] == EN["no_session"] + "\n\nWhich one?"


def test_notify_false_is_silent(service, lanes):
    class Quiet(Policy):
        def judge(self, turn, result, verdict):
            return Verdict(verdict.status, verdict.text, notify=False)

    worker = lanes(Quiet())
    key = service.submit("title", "body", "quiet")["id"]
    assert finish(worker, service, key)["status"] == "done"
    assert event_of(service, key) == "silent"


# --- stopping ----------------------------------------------------------------


@pytest.mark.parametrize("step", ["prepare", "prompt"])
def test_stop_before_launch_keeps_the_request(service, lanes, isolated, step):
    stop = threading.Event()

    class Stopping(Policy):
        @contextmanager
        def prepare(self, turn):
            with super().prepare(turn) as plan:
                if step == "prepare":
                    stop.set()
                yield plan

        def prompt(self, turn, text):
            stop.set()
            return super().prompt(turn, text)

    policy = Stopping()
    worker = lanes(policy, stop)
    key = service.submit("title", "body", "stop-" + step)["id"]
    worker.cycle()
    assert row_of(service, key)["status"] == "queued"
    # The plugin may already be stopped, so it is asked nothing more. What it
    # holds is still released.
    assert policy.steps() == [
        "enter",
        *(["prompt"] if step == "prompt" else []),
        "exit",
    ]
    assert not (isolated / "launches").exists() and not runs(service)
    assert finish(lanes(), service, key)["status"] == "done"


def test_stop_before_judge_leaves_the_result(service, lanes):
    stop = threading.Event()
    policy = Policy()
    worker = lanes(policy, stop)
    key = service.submit("title", "reveal", "stop-judge")["id"]
    until(lambda: worker.jobs, worker.cycle)
    worker.jobs[key][0].wait(PATIENCE)
    original = lane.assess

    def slow(*args):
        # Shutdown begins while the relay reads the transcript.
        stop.set()
        return original(*args)

    # Restore assess without undoing the isolated HOME and PATH on restart.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lane, "assess", slow)
        worker.cycle()
    assert "judge" not in policy.steps()
    assert row_of(service, key)["status"] == "running"
    assert f"{key}.json" in runs(service)
    later = Policy()
    restarted = lanes(later)
    assert restarted.command == worker.command
    assert finish(restarted, service, key)["result"] == ANSWER
    assert later.steps() == ["judge"]


# --- ending a run through the task API -----------------------------------------


def status_of(service, agent="default"):
    return {a["id"]: a["status"] for a in service.agents()["agents"]}[agent]


def test_cancel_stops_the_run(service, lanes, isolated):
    worker = lanes()
    key = service.submit("title", "stubborn", "cancel")["id"]
    until((isolated / "started").exists, worker.cycle)
    following = service.submit("title", "body", "cancel-next")["id"]
    cancel(service, key)
    assert status_of(service) == "running"
    until((isolated / "stopping").exists, worker.cycle)
    worker.cycle()
    assert status_of(service) == "running"
    assert row_of(service, following)["status"] == "queued"
    process, _ = worker.jobs[key]
    (isolated / "release").touch()
    process.wait(PATIENCE)
    # The interrupted run has left its partial answer.
    assert copies(isolated) == [f"{key}.json"]
    assert finish(worker, service, following)["status"] == "done"
    assert row_of(service, key)["result"] == "cancelled"
    assert event_of(service, key) == "cancelled"
    assert not runs(service) and not copies(isolated)
    worker.cycle()
    assert status_of(service) == "idle"


def test_cancel_after_the_run_removes_the_answer(service, lanes, isolated):
    policy = Policy()
    worker = lanes(policy)
    key = service.submit("title", "reveal", "cancel-late")["id"]
    worker.cycle()
    worker.jobs[key][0].wait(PATIENCE)
    assert copies(isolated) == [f"{key}.json"]
    cancel(service, key)
    worker.cycle()
    assert not runs(service) and not copies(isolated)
    assert "judge" not in policy.steps()


def test_cancel_during_prepare_does_not_launch(service, lanes, isolated):
    class Cancelling(Policy):
        @contextmanager
        def prepare(self, turn):
            cancel(service, turn.id)
            yield Launch()

    worker = lanes(Cancelling())
    key = service.submit("title", "body", "cancel-prepare")["id"]
    worker.cycle()
    assert row_of(service, key)["status"] == "cancelled"
    assert not worker.jobs and not runs(service)


def test_cancel_during_guard(service, lanes, isolated):
    worker = lanes(Policy(Launch(guard=guard(isolated, before="hang"))))
    key = service.submit("title", "body", "cancel-guard")["id"]
    until((isolated / "guard.waiting").exists, worker.cycle)
    cancel(service, key)
    until(lambda: not worker.jobs and not runs(service), worker.cycle)
    until(lambda: gone(int((isolated / "guard.child").read_text())))
    assert not (isolated / "launches").exists()


def test_restart_after_cancel_waits_for_the_run(service, lanes, isolated):
    old = lanes()
    key = service.submit("title", "stubborn", "restart")["id"]
    until((isolated / "started").exists, old.cycle)
    cancel(service, key)
    following = service.submit("title", "body", "restart-next")["id"]
    other = service.submit("title", "body", "restart-other", "second")["id"]
    process, _ = old.jobs[key]
    process.stdin.close()  # what the end of the old relay does
    new = lanes()
    # Known before the first cycle, because MCP requests may come earlier.
    assert status_of(service) == "running"
    assert finish(new, service, other)["status"] == "done"
    until((isolated / "stopping").exists)
    new.cycle()
    assert row_of(service, following)["status"] == "queued"
    assert status_of(service) == "running"
    assert f"{key}.lock" in runs(service)
    (isolated / "release").touch()
    process.wait(PATIENCE)
    assert finish(new, service, following)["status"] == "done"
    assert not runs(service) and not copies(isolated)
    assert row_of(service, key)["status"] == "cancelled"


def test_cancelled_orphan_is_killed_in_the_end(service, monkeypatch):
    key = service.submit("title", "body", "orphan")["id"]
    service.ledger.start(service.ledger.active()[0], Path.home())
    cancel(service, key)
    calls = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    worker = lane.Lane(service.cfg, service.ledger)
    with (worker.work / f"{key}.lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write("12345")
        f.flush()
        worker.cycle()
        assert not calls
        worker.held[key] -= lane.ORPHAN + 1
        worker.cycle()
        worker.held[key] -= lane.ORPHAN
        worker.cycle()
        assert calls == [(12345, signal.SIGTERM), (12345, signal.SIGKILL)]
        assert runs(service) == [f"{key}.lock"]
    worker.cycle()
    assert not runs(service)


def test_sweep_leaves_unknown_files(service):
    worker = lane.Lane(service.cfg, service.ledger)
    (worker.work / "notes.json").write_text("{}")
    worker.cycle()
    assert runs(service) == ["notes.json"]


# --- the real process --------------------------------------------------------


def plugin(isolated, path, **data):
    """A plugin that runs a Guard, and cancels the task named in a file."""
    script = guard(isolated).script
    (isolated / "sample_turns.py").write_text(
        textwrap.dedent(
            f"""
            from contextlib import contextmanager
            from pathlib import Path
            from hermes_mcp_relay.plugins import Guard, Launch, Plugin, Worker

            HOME = Path({str(isolated)!r})

            class Turns:
                @contextmanager
                def prepare(self, turn):
                    yield Launch(guard=Guard(Path({str(script)!r}), {data!r}))

                def prompt(self, turn, text):
                    return text

                def judge(self, turn, result, verdict):
                    with (HOME / "judged").open("a") as out:
                        print(result.ended, result.guard, file=out)
                    return verdict

            def create(ctx):
                def cancel():
                    path = HOME / "cancel"
                    if path.exists():
                        with ctx.tasks.transaction() as db:
                            ctx.tasks.finish(db, path.read_text(), "cancelled", "")
                        path.unlink()

                return Plugin(
                    name="sample_turns", turns=Turns(), workers=[Worker(0.05, cancel)]
                )
            """
        )
    )
    path.write_text(path.read_text() + '\n[[plugins]]\nuse = "sample_turns:create"\n')


STATE = ".local/state/hermes-mcp-relay"


@pytest.mark.parametrize("stage", ["before", "after"])
@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
def test_relay_stops_during_guard(isolated, stage, sig):
    async def scenario():
        path, url, key, _ = setup(isolated)
        plugin(isolated, path, **{stage: "hang"})
        async with running(path, url, key) as (process, session):
            task = await call(
                session, "submit_task", title="t", body="reveal", request_id="one"
            )
            await asyncio.wait_for(wait_file(isolated / "guard.waiting"), PATIENCE)
            process.send_signal(sig)
            await asyncio.wait_for(process.wait(), PATIENCE)
        child = int((isolated / "guard.child").read_text())
        await asyncio.to_thread(until, lambda: gone(child))
        async with running(path, url, key) as (_, session):
            for _ in range(200):
                result = await call(session, "get_result", **task)
                if result["status"] == "failed":
                    break
                await asyncio.sleep(0.1)
            assert result["body"] == EN["interrupted"]
        assert (isolated / "judged").read_text() == "interrupted None\n"
        assert len(lines(isolated / "launches")) == (1 if stage == "after" else 0)
        assert not list((isolated / STATE / "runs").iterdir())
        assert not copies(isolated)

    asyncio.run(scenario())


def test_cancel_and_kill_the_relay(isolated):
    """The next request waits for the cancelled run although the relay restarted."""

    async def agent(session):
        return (await call(session, "list_agents"))["agents"][0]["status"]

    async def scenario():
        path, url, key, _ = setup(isolated)
        plugin(isolated, path)
        ledger = isolated / STATE / "ledger.sqlite"

        def status(task):
            with closing(sqlite3.connect(ledger)) as db:
                return db.execute(
                    "select status from tasks where id=?", (task["id"],)
                ).fetchone()[0]

        async with running(path, url, key) as (process, session):
            first = await call(
                session, "submit_task", title="t", body="stubborn", request_id="one"
            )
            await asyncio.wait_for(wait_file(isolated / "started"), PATIENCE)
            second = await call(
                session, "submit_task", title="t", body="body", request_id="two"
            )
            (isolated / "cancel.new").write_text(first["id"])
            (isolated / "cancel.new").rename(isolated / "cancel")
            await asyncio.to_thread(until, lambda: status(first) == "cancelled")
            assert await agent(session) == "running"
            process.kill()
            await asyncio.wait_for(process.wait(), PATIENCE)
        async with running(path, url, key) as (_, session):
            await asyncio.wait_for(wait_file(isolated / "stopping"), PATIENCE)
            await asyncio.sleep(1.5)  # three cycles
            assert await agent(session) == "running"
            assert status(second) == "queued"
            assert len(lines(isolated / "launches")) == 1
            (isolated / "release").touch()
            await asyncio.to_thread(until, lambda: status(second) == "done")
            assert status(first) == "cancelled"
            assert not list((isolated / STATE / "runs").iterdir())
            assert not copies(isolated)

    asyncio.run(scenario())


def test_one_plugin_provides_tools_and_turns(isolated):
    """The plugin's tools queue and read work that its own turns change."""

    async def scenario():
        path, url, key, _ = setup(isolated)
        log = isolated / "relay.log"
        (isolated / "sample_both.py").write_text(
            textwrap.dedent(
                """
                import time
                from contextlib import contextmanager
                from dataclasses import replace
                from pathlib import Path
                from typing import Any
                from hermes_mcp_relay.plugins import Launch, Plugin

                EVENTS = Path.home() / "events"

                def note(text):
                    with EVENTS.open("a") as out:
                        print(text, file=out)

                class Turns:
                    @contextmanager
                    def prepare(self, turn):
                        yield Launch()
                        note("launched " + turn.title)

                    def prompt(self, turn, text):
                        return text

                    def judge(self, turn, result, verdict):
                        return replace(verdict, text="judged " + verdict.text)

                def create(ctx):
                    def accept(title, body):
                        with ctx.tasks.transaction() as db:
                            return {"id": ctx.tasks.accept(
                                db, request_id=title, signature=title,
                                agent="default", title=title, body=body,
                            )}

                    async def submit_task(title: str, body: str) -> dict[str, Any]:
                        return await ctx.run("accept", accept, title, body)

                    def get_result(id: str) -> dict[str, Any]:
                        with ctx.tasks.connect() as db:
                            row = db.execute(
                                "select id,status,result from tasks where id=?", (id,)
                            ).fetchone()
                        return dict(row)

                    def slow() -> dict[str, Any]:
                        note("slow")
                        time.sleep(30)
                        return {}

                    return Plugin(
                        name="sample_both",
                        tools=[submit_task, get_result, slow],
                        turns=Turns(),
                        stop=lambda: note("stop"),
                    )
                """
            )
        )
        path.write_text(
            path.read_text()
            + f"""
[tools]
builtin = false
[log]
file = {json.dumps(str(log))}
[[plugins]]
use = "sample_both:create"
"""
        )
        events = isolated / "events"
        async with running(path, url, key) as (process, session):
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert names == {"submit_task", "get_result", "slow"}
            task = await call(session, "submit_task", title="one", body="body")
            for _ in range(200):
                result = await call(session, "get_result", **task)
                if result["status"] == "done":
                    break
                await asyncio.sleep(0.05)
            assert result["result"] == "judged complete"

            # Stop while the lane runs an agent and a request runs a tool.
            await call(session, "submit_task", title="two", body="long-running")
            await asyncio.wait_for(wait_file(isolated / "started"), PATIENCE)
            request = asyncio.create_task(post_tool(url, key, "slow"))
            await asyncio.to_thread(until, lambda: "slow" in events.read_text())
            process.send_signal(signal.SIGTERM)
            began = time.monotonic()
            await asyncio.wait_for(process.wait(), PATIENCE)
            # Requests and background work have 3 seconds each.
            assert time.monotonic() - began < 8
            assert process.returncode == 0
            await asyncio.gather(request, return_exceptions=True)
        assert events.read_text().splitlines() == [
            "launched one",
            "launched two",
            "slow",
            "stop",
        ]
        assert f"tool submit_task ok {task['id']}" in log.read_text()

    asyncio.run(scenario())


def test_one_plugin_provides_tools_and_destinations(isolated):
    """A plugin tool creates an event and the same plugin's destination receives it."""

    async def scenario():
        path, url, key, _ = setup(isolated)
        delivered = isolated / "delivered"
        (isolated / "sample_tools_destination.py").write_text(
            textwrap.dedent(
                """
                from pathlib import Path
                from typing import Any
                from hermes_mcp_relay.plugins import Plugin

                DELIVERED = Path.home() / "delivered"

                class Sink:
                    name = "local_sink"
                    give_up_after = 60

                    def target(self):
                        return "local"

                    def send(self, notice):
                        with DELIVERED.open("a") as out:
                            out.write(
                                f"{notice.id} {notice.event} {notice.once}\\n"
                            )
                        return "sent"

                def create(ctx):
                    def emit(request_id: str) -> dict[str, Any]:
                        with ctx.tasks.transaction() as db:
                            item = ctx.tasks.accept(
                                db,
                                request_id=request_id,
                                signature=request_id,
                                agent="default",
                                title="emit",
                                body="body",
                            )
                            ctx.tasks.finish(db, item, "done", "ok")
                        return {"id": item}

                    return Plugin(
                        name="sample_tools_destination",
                        tools=[emit],
                        destinations=[Sink()],
                    )
                """
            )
        )
        path.write_text(
            path.read_text()
            + """
[tools]
builtin = false

[[plugins]]
use = "sample_tools_destination:create"
"""
        )
        async with running(path, url, key) as (process, session):
            listed = (await session.list_tools()).tools
            assert [tool.name for tool in listed] == ["emit"]
            task = await call(session, "emit", request_id="emit-1")
            assert set(task) == {"id"}
            for _ in range(200):
                if delivered.exists():
                    break
                await asyncio.sleep(0.05)
            assert delivered.exists()
            assert delivered.read_text().splitlines() == [
                f"{task['id']} done {notify.once_for(('task', task['id'], 0))}"
            ]
            process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0

    asyncio.run(scenario())


# --- declaring ---------------------------------------------------------------


def extensions(isolated, monkeypatch, *plugins):
    cfg = config.Config(
        agents={"allow": ["default"]},
        plugins=[{"use": f"sample_declared:p{i}"} for i in range(len(plugins))],
    )
    module = type(sys)("sample_declared")
    for i, item in enumerate(plugins):
        setattr(module, f"p{i}", lambda ctx, item=item: item)
    monkeypatch.setitem(sys.modules, "sample_declared", module)
    return Extensions(cfg, root=isolated / "state")


def test_one_plugin_provides_turns(isolated, monkeypatch):
    policy = Policy()
    plugins = [Plugin(name="alpha"), Plugin(name="beta", turns=policy)]
    assert extensions(isolated, monkeypatch, *plugins).turns is policy
    with pytest.raises(ValueError, match=r"^plugins\.turns$"):
        extensions(isolated, monkeypatch, *plugins, Plugin(name="c", turns=Policy()))


@pytest.mark.parametrize("method", ["prepare", "prompt", "judge"])
def test_incomplete_turns(isolated, monkeypatch, method):
    for value in (None, lambda: None):
        policy = Policy()
        setattr(policy, method, value)
        with pytest.raises(ValueError, match=r"^plugins\.turns$"):
            extensions(isolated, monkeypatch, Plugin(name="sample", turns=policy))


@pytest.mark.parametrize(
    "make",
    [
        lambda: Launch(args="--flag"),
        lambda: Launch(args=(1,)),
        lambda: Launch(args=("a\0b",)),
        lambda: Launch(source_tool=None),
        lambda: Launch(cwd="/"),
        lambda: Launch(cwd=Path("relative")),
        lambda: Launch(guard=Path("/check.py")),
        lambda: Guard(Path("check.py")),
        lambda: Guard(Path("/check.py"), []),
        lambda: Guard(Path("/check.py"), {"x": object()}),
        lambda: Fail(None),
        lambda: Verdict("queued", "text"),
        lambda: Verdict("done", None),
        lambda: Verdict("done", "\ud800"),
        lambda: Verdict("done", "text", notify=None),
    ],
)
def test_invalid_values(make):
    with pytest.raises((TypeError, ValueError)):
        make()


def test_turn_has_the_ledger_values(service):
    key = service.submit("title", "body", "turn")["id"]
    row = row_of(service, key)
    assert lane.turn_of(row) == Turn(
        id=key,
        agent="default",
        title="title",
        body="body",
        turn=0,
        answer=None,
        session=None,
        cwd=None,
        queued=row["queued"],
        created=row["created"],
    )
