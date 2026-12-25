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
from contextlib import closing
from pathlib import Path

from . import profiles

RUNNER = Path(__file__).with_name("runner.py")
WAIT_LIMIT = 6 * 3600
ORPHAN = 180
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


def judge(cfg, row, result):
    """(outcome, visible answer) for one finished turn."""
    text = result["text"].strip()
    blocked, asked = flags(
        cfg, row["agent"], result["session"] or row["session"], row["queued"]
    )
    note = cfg.msg["note"] if blocked else ""
    reason = result["ended"] or ("exit" if result["exit"] else None)
    if reason:
        return "failed", note + cfg.msg[reason] + (f"\n\n{text}" if text else "")
    lines = text.splitlines()
    outcome = "done"
    if lines and lines[-1].strip() == cfg.msg["marker"]:
        outcome = "needs_reply"
        text = "\n".join(lines[:-1]).strip() or cfg.msg["question"]
    elif asked and text.endswith(("?", "？")):
        outcome = "needs_reply"
    if not text:
        return "failed", note + cfg.msg["empty"]
    if outcome == "needs_reply" and not (result["session"] or row["session"]):
        # A reply would reach a new conversation that knows nothing of this one.
        return "failed", f"{note}{cfg.msg['no_session']}\n\n{text}"
    return outcome, note + text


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
    def __init__(self, cfg, ledger, stop_event=None):
        self.cfg = cfg
        self.stop_event = stop_event or threading.Event()
        self.ledger = ledger
        self.work = ledger.root / "runs"
        self.work.mkdir(mode=0o700, exist_ok=True)
        self.jobs = {}
        self.held = {}
        self.command = cfg.hermes.executable()
        self.env = {"HOME": str(Path.home()), "LANG": "en_US.UTF-8"}
        if cfg.hermes.root != Path.home() / ".hermes":
            self.env["HERMES_HOME"] = str(cfg.hermes.root)

    def prompt(self, row):
        msg = self.cfg.msg
        rules = msg["rules"].format(marker=msg["marker"])
        if row["turn"]:
            return msg["resume"].format(rules=rules, answer=row["answer"])
        return msg["initial"].format(rules=rules, title=row["title"], body=row["body"])

    def spawn(self, row, cwd):
        key = row["id"]
        argv = [self.command, "-p", row["agent"], "chat", "-Q", "--query-file", "-"]
        argv += ["--resume", row["session"]] if row["turn"] else ["--source", "tool"]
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
                "prompt": self.prompt(row),
                "lock": handle,
                "result": str(self.work / f"{key}.json"),
                "budget": self.cfg.agents.turn_timeout_minutes * 60,
                "turn": row["turn"],
            }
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
                process.stdin.write(json.dumps(job).encode() + b"\n")
                process.stdin.flush()
            except OSError:
                # Losing the pipe is not evidence that the CLI never started.
                process.stdin.close()

    def begin(self, row):
        agent = row["agent"]
        directory = profiles.home(self.cfg, agent) / "cron"
        reason = None
        if not profiles.available(self.cfg, agent):
            reason = "missing"
        elif agent in self.cfg.agents.wait_for_own_cron:
            try:
                busy = profiles.cron_running(directory)
            except profiles.READ_ERRORS:
                busy = True
            if busy:
                if time.time() - row["queued"] < WAIT_LIMIT:
                    return
                reason = "waited"
        cwd = row["cwd"]
        if not cwd or not Path(cwd).is_dir():
            cwd = profiles.workdir(directory) if not reason else Path.home()
        if not self.ledger.start(row, cwd, self.stop_event):
            return
        if not reason:
            try:
                return self.spawn(row, cwd)
            except (OSError, ValueError):
                if row["id"] in self.jobs:
                    return
                reason = "startup"
        with self.ledger.transaction() as db:
            self.ledger.finish(
                db,
                row["id"],
                "failed",
                self.cfg.msg[reason],
                turn=row["turn"],
            )

    def recover(self, row):
        key = row["id"]
        lock = self.work / f"{key}.lock"
        path = self.work / f"{key}.json"
        if alive(lock):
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
            return
        self.held.pop(key, None)
        try:
            result = json.loads(path.read_text())
            if result["turn"] != row["turn"]:
                raise ValueError()
            status, text = judge(self.cfg, row, result)
            session = result["session"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            status, text, session = "failed", self.cfg.msg["interrupted"], None
        with self.ledger.transaction() as db:
            self.ledger.finish(
                db,
                row["id"],
                status,
                text,
                session=session,
                turn=row["turn"],
            )
        lock.unlink(missing_ok=True)
        path.unlink(missing_ok=True)

    def cycle(self):
        for key, (process, _) in list(self.jobs.items()):
            if process.poll() is not None:
                process.stdin.close()
                del self.jobs[key]
        rows = self.ledger.active()
        busy = {agent for _, agent in self.jobs.values()}
        busy |= {r["agent"] for r in rows if r["status"] == "running"}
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
