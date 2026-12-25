"""Single scheduler per ledger. Each running turn has a separate supervisor."""

import fcntl
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, suppress
from dataclasses import fields, replace
from pathlib import Path

from . import profiles
from .plugins import Fail, Launch, Turn, TurnResult, Verdict, Wait

RUNNER = Path(__file__).with_name("runner.py")
WAIT_LIMIT = 6 * 3600
ORPHAN = 180
GUARD_LIMIT = 60  # seconds for one Guard check
LOG = logging.getLogger(__name__)


def flags(cfg, agent, session, since):
    """(an action was blocked, it tried to ask) by the tool results of this turn."""
    path = profiles.home(cfg, agent) / "state.db"
    try:
        if not session or not path.is_file():
            return False, False
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        ) as db:
            rows = db.execute(
                """select tool_name,content from messages
                   where session_id=? and role='tool' and timestamp>=?""",
                (session, since),
            ).fetchall()
    except (OSError, sqlite3.Error):
        LOG.warning("lane transcript_unavailable")
        return False, False
    blocked = any(re.search(r'"error":\s*"BLOCKED', text or "") for _, text in rows)
    asked = any(
        name == "clarify" and '"undelivered"' in (text or "") for name, text in rows
    )
    return blocked, asked


def assess(cfg, row, result):
    """The relay's own verdict on one finished turn."""
    text = result["text"].strip()
    blocked, asked = flags(
        cfg, row["agent"], result["session"] or row["session"], row["queued"]
    )
    note = cfg.msg["note"] if blocked else ""
    if result.get("guard"):
        # The reason is the plugin's own code, so only the stage has a message.
        return Verdict("failed", cfg.msg["guard_" + result["guard"]], note)
    reason = result["ended"] or ("exit" if result["exit"] else None)
    if reason:
        return Verdict(
            "failed", cfg.msg[reason] + (f"\n\n{text}" if text else ""), note
        )
    lines = text.splitlines()
    outcome = "done"
    if lines and lines[-1].strip() == cfg.msg["marker"]:
        outcome = "needs_reply"
        text = "\n".join(lines[:-1]).strip() or cfg.msg["question"]
    elif asked and text.endswith(("?", "？")):
        outcome = "needs_reply"
    if not text:
        return Verdict("failed", cfg.msg["empty"], note)
    return resumable(
        cfg, result["session"] or row["session"], Verdict(outcome, text, note)
    )


def resumable(cfg, session, verdict):
    if verdict.status != "needs_reply" or session:
        return verdict
    # A reply would reach a new conversation that knows nothing of this one.
    return replace(
        verdict, status="failed", text=f"{cfg.msg['no_session']}\n\n{verdict.text}"
    )


def shown(verdict):
    return verdict.status, verdict.note + verdict.text


def judge(cfg, row, result):
    """(outcome, visible answer) for one finished turn."""
    return shown(assess(cfg, row, result))


def turn_of(row):
    return Turn(**{f.name: row[f.name] for f in fields(Turn)})


def alive(lock):
    try:
        with lock.open("rb") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


class Lane:
    def __init__(self, cfg, ledger, stop_event=None, turns=None):
        self.cfg = cfg
        self.stop_event = stop_event or threading.Event()
        self.ledger = ledger
        self.turns = turns
        self.work = ledger.root / "runs"
        self.work.mkdir(mode=0o700, exist_ok=True)
        self.jobs = {}
        # Turns of an earlier relay that still live, and since when they are watched.
        now = time.monotonic()
        self.held = {p.stem: now for p in self.work.glob("*.lock") if alive(p)}
        self.reported = {}
        self.command = cfg.hermes.executable()
        self.env = {"HOME": str(Path.home()), "LANG": "en_US.UTF-8"}
        if cfg.hermes.root != Path.home() / ".hermes":
            self.env["HERMES_HOME"] = str(cfg.hermes.root)

    def occupied(self):
        """IDs of tasks whose processes may still be alive, for other threads."""
        return [*list(self.jobs), *list(self.held)]

    def report(self, row, step, error):
        """Log the kind of a plugin's failure, once while a retry repeats it."""
        failure = (step, type(error).__name__)
        if self.reported.get(row["id"]) != failure:
            self.reported[row["id"]] = failure
            LOG.warning("turn policy failed %s %s %s", row["id"], *failure)

    def prompt(self, row):
        msg = self.cfg.msg
        rules = msg["rules"].format(marker=msg["marker"])
        if row["turn"]:
            return msg["resume"].format(rules=rules, answer=row["answer"])
        return msg["initial"].format(rules=rules, title=row["title"], body=row["body"])

    def spawn(self, row, cwd, plan=None, prompt=None):
        key = row["id"]
        plan = plan or Launch()
        argv = [self.command, "-p", row["agent"], "chat", "-Q", "--query-file", "-"]
        argv += plan.args
        if row["turn"]:
            argv += ["--resume", row["session"]]
        elif plan.source_tool:
            argv += ["--source", "tool"]
        guard = plan.guard and {
            "script": str(plan.guard.script),
            "data": dict(plan.guard.data),
            "limit": GUARD_LIMIT,
        }
        # Hold the lock before the runner exists. It and the CLI inherit the
        # same open file description, even if this process is killed.
        with (self.work / f"{key}.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.truncate(0)
            handle = lock.fileno()
            job = {
                "argv": argv,
                "env": self.env,
                "cwd": str(cwd),
                "prompt": self.prompt(row) if prompt is None else prompt,
                "lock": handle,
                "result": str(self.work / f"{key}.json"),
                "budget": self.cfg.agents.turn_timeout_minutes * 60,
                "turn": row["turn"],
                "guard": guard,
            }
            # Built first: a value that is not JSON must not leave a runner behind.
            line = json.dumps(job).encode() + b"\n"
            process = subprocess.Popen(
                [sys.executable, "-I", str(RUNNER)],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self.env,
                start_new_session=True,
                pass_fds=(handle,),
            )
            self.jobs[key] = (process, row["agent"])
            try:
                process.stdin.write(line)
                process.stdin.flush()
            except OSError:
                # Losing the pipe is not evidence that the CLI never started.
                process.stdin.close()

    def begin(self, row):
        if self.turns is None:
            return self.launch(row)
        turn = turn_of(row)
        try:
            manager = self.turns.prepare(turn)
            plan = manager.__enter__()
        except BaseException as error:  # noqa: BLE001
            return self.report(row, "prepare", error)
        raised = (None, None, None)
        try:
            if isinstance(plan, (Launch, Fail)):
                self.reported.pop(row["id"], None)
                self.launch(row, plan, turn)
            elif not isinstance(plan, Wait):
                self.report(row, "prepare", TypeError())
        except BaseException as error:
            raised = (type(error), error, error.__traceback__)
            raise
        finally:
            # Whatever happened, the plugin must be able to release what it holds.
            try:
                manager.__exit__(*raised)
            except BaseException as error:  # noqa: BLE001
                if error is not raised[1]:
                    self.report(row, "release", error)

    def launch(self, row, plan=None, turn=None):
        agent = row["agent"]
        directory = profiles.home(self.cfg, agent) / "cron"
        failure = None
        if isinstance(plan, Fail):
            failure = plan.text
        elif not profiles.available(self.cfg, agent):
            failure = self.cfg.msg["missing"]
        elif agent in self.cfg.agents.wait_for_own_cron:
            try:
                busy = profiles.cron_running(directory)
            except profiles.READ_ERRORS:
                busy = True
            if busy:
                if time.time() - row["queued"] < WAIT_LIMIT:
                    return
                failure = self.cfg.msg["waited"]
        prompt = None
        if plan is not None and failure is None:
            # The plugin may have been stopped while this waited in prepare.
            if self.stop_event.is_set():
                return
            try:
                prompt = self.turns.prompt(turn, self.prompt(row))
                if not isinstance(prompt, str):
                    raise TypeError()
                prompt.encode()
            except BaseException as error:  # noqa: BLE001
                self.report(row, "prompt", error)
                failure = self.cfg.msg["startup"]
        cwd = row["cwd"]
        if failure is None and plan is not None and plan.cwd is not None:
            cwd = plan.cwd
            if not cwd.is_dir():
                failure = self.cfg.msg["startup"]
        if not cwd or not Path(cwd).is_dir():
            cwd = profiles.workdir(directory) if failure is None else Path.home()
        if not self.ledger.start(row, cwd, self.stop_event):
            return
        if failure is None:
            try:
                if plan is None:
                    return self.spawn(row, cwd)
                return self.spawn(row, cwd, plan, prompt)
            except (OSError, TypeError, ValueError):
                if row["id"] in self.jobs:
                    return
                failure = self.cfg.msg["startup"]
        with self.ledger.transaction() as db:
            self.ledger.finish(db, row["id"], "failed", failure, turn=row["turn"])

    def released(self, key):
        """True once nothing of the task's last run is alive."""
        lock = self.work / f"{key}.lock"
        if not alive(lock):
            self.held.pop(key, None)
            return True
        # A previous runner normally stops on EOF. If only the CLI remains,
        # let it interrupt the gateway before escalating to a group kill.
        waited = time.monotonic() - self.held.setdefault(key, time.monotonic())
        if waited >= ORPHAN:
            try:
                pid = int(lock.read_text())
                if pid > 1 and alive(lock):
                    os.killpg(
                        pid,
                        signal.SIGTERM if waited < 2 * ORPHAN else signal.SIGKILL,
                    )
            except (OSError, ValueError):
                pass
        return False

    def discard(self, key):
        # The lock goes last: until then a crash leaves the same work to do again.
        for suffix in (".new", ".json", ".lock"):
            (self.work / (key + suffix)).unlink(missing_ok=True)

    def recover(self, row):
        key = row["id"]
        if not self.released(key):
            return
        try:
            result = json.loads((self.work / f"{key}.json").read_text())
            if result["turn"] != row["turn"]:
                raise ValueError()
            verdict = assess(self.cfg, row, result)
            session = result["session"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            result = {"text": "", "session": None, "exit": None, "ended": "interrupted"}
            verdict = Verdict("failed", self.cfg.msg["interrupted"])
            session = None
        if self.turns is not None:
            # Its plugin may be stopped by now. The next start judges this result.
            if self.stop_event.is_set():
                return
            verdict = self.review(row, result, verdict)
        status, text = shown(verdict)
        with self.ledger.transaction() as db:
            self.ledger.finish(
                db,
                row["id"],
                status,
                text,
                notify=verdict.notify,
                session=session,
                turn=row["turn"],
            )
        self.discard(key)

    def review(self, row, result, verdict):
        """The plugin's verdict. If it fails, nothing of the answer is kept."""
        try:
            verdict = self.turns.judge(
                turn_of(row),
                TurnResult(
                    text=result["text"],
                    session=result["session"],
                    exit=result["exit"],
                    ended=result["ended"],
                    guard=result.get("guard"),
                    detail=result.get("detail") or {},
                ),
                verdict,
            )
            if not isinstance(verdict, Verdict):
                raise TypeError()
        except BaseException as error:  # noqa: BLE001
            self.report(row, "judge", error)
            return Verdict("failed", self.cfg.msg["judge"])
        return resumable(self.cfg, result["session"] or row["session"], verdict)

    def sweep(self, running):
        """Clean up after turns the ledger no longer shows as running, such as
        cancelled ones. Returns the agents whose processes are still alive."""
        keys = {
            p.stem
            for p in self.work.iterdir()
            if p.suffix in (".new", ".json", ".lock")
        }
        keys -= running | self.jobs.keys()
        if not keys:
            return set()
        with self.ledger.connect() as db:
            tasks = db.execute(
                f"select id,agent from tasks where id in ({','.join('?' * len(keys))})",
                (*keys,),
            ).fetchall()
        busy = set()
        for key, agent in tasks:
            try:
                if self.released(key):
                    self.discard(key)
                    continue
            except OSError:
                LOG.warning("lane cleanup_unavailable %s", key)
            busy.add(agent)
        return busy

    def cycle(self):
        for key, (process, _) in list(self.jobs.items()):
            if process.poll() is not None:
                process.stdin.close()
                del self.jobs[key]
        rows = self.ledger.active()
        running = {r["id"] for r in rows if r["status"] == "running"}
        for key, (process, _) in self.jobs.items():
            if key not in running:
                # Cancelled or ended through the task API: interrupt the run, as
                # when the relay stops.
                with suppress(OSError):
                    process.stdin.close()
        busy = {agent for _, agent in self.jobs.values()}
        busy |= {r["agent"] for r in rows if r["status"] == "running"}
        busy |= self.sweep(running)
        self.reported = {
            r["id"]: self.reported[r["id"]] for r in rows if r["id"] in self.reported
        }
        for row in rows:
            if self.stop_event.is_set():
                return
            try:
                if row["status"] == "running":
                    if row["id"] not in self.jobs:
                        self.recover(row)
                elif row["agent"] not in busy:
                    busy.add(row["agent"])
                    self.begin(row)
            except Exception:  # noqa: BLE001
                LOG.warning("Turn unavailable")
