"""Read-only access to Hermes profile data."""

import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path

import yaml

from .config import PROFILE

FINAL = {
    "completed": "done",
    "failed": "failed",
    "unknown": "failed",
    "cancelled": "failed",
    "missed": "failed",
}

READ_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    sqlite3.Error,
    yaml.YAMLError,
    RecursionError,
    OverflowError,
)


class Profiles:
    """Profile data bound to one configuration."""

    def __init__(self, cfg):
        self.cfg = cfg

    def home(self, agent):
        return home(self.cfg, agent)

    def names(self):
        return names(self.cfg)

    def exists(self, agent):
        return exists(self.cfg, agent)

    def description(self, agent):
        path = agent if isinstance(agent, Path) else self.home(agent)
        return description(path)

    def _cron(self, agent):
        return agent if isinstance(agent, Path) else self.home(agent) / "cron"

    def jobs(self, agent):
        return jobs_in(self._cron(agent))

    def cron_running(self, agent):
        return cron_running(self._cron(agent))


def readonly(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)


MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")


def home(cfg, agent):
    root = cfg.hermes.root
    return root if agent == "default" else root / "profiles" / agent


def exists(cfg, agent):
    if not cfg.agents.allows(agent) or not re.fullmatch(PROFILE, agent):
        return False
    path = home(cfg, agent)
    try:
        if not stat.S_ISDIR(path.stat().st_mode):
            return False
        if agent != "default" and (path.parent / ".deleted" / agent).exists():
            return False
        # pathlib predicates hide permission errors on Python 3.14.
        if not os.access(path, os.R_OK | os.X_OK):
            raise PermissionError()
        return agent == "default" or live(path)
    except (FileNotFoundError, NotADirectoryError):
        return False


def available(cfg, agent):
    """Only dispatch work when the profile can be verified."""
    try:
        return exists(cfg, agent)
    except OSError:
        return False


def names(cfg):
    attention = None
    candidates = cfg.agents.allow
    if candidates == ["*"]:
        folder = cfg.hermes.root / "profiles"
        candidates = ["default"]
        try:
            candidates.extend(p.name for p in folder.iterdir())
        except FileNotFoundError:
            pass
        except OSError:
            attention = cfg.msg["profiles"]
    found = []
    for agent in sorted(set(candidates)):
        try:
            if not exists(cfg, agent):
                continue
        except OSError:
            # Keep the entry so list_agents can flag it for attention.
            pass
        found.append(agent)
    return found, attention


def live(path):
    for marker in MARKERS:
        try:
            mode = (path / marker).lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISREG(mode) or stat.S_ISLNK(mode):
            return True
    return False


def description(path):
    path = path / "profile.yaml"
    if not path.is_file() and not path.is_symlink():
        return ""
    data = yaml.safe_load(path.read_text()) or {}  # as Hermes reads an empty file
    if not isinstance(data, dict):
        raise TypeError()
    return str(data.get("description") or "").strip()[:1000]


def jobs_in(directory):
    """Enabled, unpaused jobs of one cron folder."""
    path = directory / "jobs.json"
    try:
        jobs = json.loads(path.read_text())["jobs"]
    except FileNotFoundError:
        return {}
    if not isinstance(jobs, list):
        raise TypeError()
    return {
        j["id"]: j
        for j in jobs
        if isinstance(j, dict)
        and isinstance(j.get("id"), str)
        and re.fullmatch("[a-f0-9]{12}", j["id"])
        and j.get("enabled", True)
        and j.get("state") != "paused"
        and not j.get("paused_at")
    }


def cron_running(cron_dir):
    db = cron_dir / "executions.db"
    if db.exists():
        with closing(readonly(db)) as conn:
            if conn.execute(
                "select 1 from executions where status in ('running','claimed') limit 1"
            ).fetchone():
                return True
    try:
        jobs = json.loads((cron_dir / "jobs.json").read_text())["jobs"]
    except FileNotFoundError:
        return False
    if not isinstance(jobs, list):
        raise TypeError()
    return any(
        j.get("state") in ("running", "executing")
        or j.get("fire_claim")
        or j.get("run_claim")
        for j in jobs
    )


def workdir(directory):
    """Scheduled jobs run in their project folder, where its instructions are read.
    A request starts in the same folder when all of them agree on one."""
    try:
        found = {j.get("workdir") for j in jobs_in(directory).values()} - {None, ""}
    except READ_ERRORS:
        found = set()
    if len(found) == 1 and isinstance(next(iter(found)), str):
        path = Path(found.pop())
        if path.is_absolute() and path.is_dir():
            return path
    return Path.home()


def framed_answer(s):
    p = re.search(r"(?m)^\*\*Prompt Characters:\*\* (\d+)\n## Prompt\n\n", s)
    if not p or s.find("## Prompt") != p.end() - len("## Prompt\n\n"):
        raise ValueError()
    cut = p.end() + int(p[1])
    pattern = re.compile(r"\n\n\*\*Response Characters:\*\* (\d+)\n## Response\n\n")
    h = pattern.match(s, cut)
    if h is not None:
        if not s.endswith("\n") or len(s) - h.end() - 1 != int(h[1]):
            raise ValueError()
        return s[h.end() : -1]
    # Redaction can shorten the persisted prompt after Hermes counted it.
    # Accept that only with masked evidence and one complete response frame.
    masked = re.compile(
        r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*=\S{6}\.\.\.\S{3}"
        r"(?![A-Za-z0-9_./-])"
    )
    frames = list(pattern.finditer(s, p.end()))
    if len(frames) != 1:
        raise ValueError()
    h = frames[0]
    if (
        cut >= len(s)
        or h.start() >= cut
        or not masked.search(s[p.end() : h.start()])
        or not s.endswith("\n")
        or len(s) - h.end() - 1 != int(h[1])
    ):
        raise ValueError()
    return s[h.end() : -1]


def script_answer(s, job_id):
    # Script jobs have no prompt frame. Only strip a verified script header
    # for this job, never guess a boundary inside a regular agent archive.
    header = re.match(
        r"# Cron Job: [^\n]*\n\n\*\*Job ID:\*\* "
        + re.escape(job_id)
        + r"\n\*\*Run Time:\*\* [^\n]+\n\*\*Mode:\*\* no_agent \(script\)\n",
        s,
    )
    if not header or not s.endswith("\n"):
        raise ValueError()
    body = s[header.end() : -1]
    if body in (
        "**Status:** silent (empty output)",
        "**Status:** silent (wakeAgent=false)",
    ):
        return None
    if body.startswith("**Status:** script failed\n\n"):
        return body
    if not body.startswith("\n---\n\n"):
        raise ValueError()
    return body.removeprefix("\n---\n\n")


def response(s, job=None):
    if job and job.get("no_agent"):
        answer = script_answer(s, job["id"])
        if answer is None:
            return None
    else:
        answer = framed_answer(s)
    lines = answer.strip().upper().splitlines()
    if lines and (
        lines[0].startswith("[SILENT]")
        or any(
            x.strip().strip(chr(96)) in {"[SILENT]", "SILENT", "NO_REPLY", "NO REPLY"}
            for x in (lines[0], lines[-1])
        )
    ):
        return None
    return answer


def execution_output(directory, jid, started, finished, zone):
    # Hermes names each archive when saving it, before delivery and completion.
    def stamp(t):
        return datetime.fromtimestamp(t, zone).strftime("%Y-%m-%d_%H-%M-%S.md")

    low, high = stamp(started), stamp(finished)
    folder = directory / "output" / jid
    return max((p for p in folder.glob("*.md") if low <= p.name <= high), default=None)


def latest_executions(directory):
    path = directory / "executions.db"
    try:
        if path.is_file():
            with closing(readonly(path)) as db:
                return {
                    jid: (FINAL[status], started, finished)
                    for jid, status, started, finished in db.execute("""
                    select job_id,status,coalesce(started_at,claimed_at,finished_at),finished_at from (
                      select job_id,status,started_at,claimed_at,finished_at,row_number() over (
                        partition by job_id order by julianday(finished_at) desc, finished_at desc, id desc
                      ) as rank from executions where finished_at is not null
                    ) where rank=1""")
                    if status in FINAL
                }
    except (OSError, sqlite3.Error):
        pass
    return {}


def current_execution(job, latest):
    # jobs.json can reflect a newer run while Hermes records its completion.
    if latest and job.get("last_run_at"):
        try:
            if (
                datetime.fromisoformat(job["last_run_at"]).timestamp()
                > datetime.fromisoformat(latest[2]).timestamp()
            ):
                return None
        except (ValueError, TypeError):
            pass
    return latest


def run_status(job, latest, has_output):
    if (
        job.get("state") in ("running", "executing")
        or job.get("fire_claim")
        or job.get("run_claim")
    ):
        return "running"
    if latest:
        return latest[0]
    last = job.get("last_run_at")
    if not last and not has_output and not job.get("last_status"):
        return "queued"
    if job.get("last_status") in (
        None,
        "ok",
        "success",
        "completed",
        "delivery_queued",
        "delivery_failed",
    ):
        return "done"
    return "failed"


def cron(cfg, agent):
    directory = home(cfg, agent) / "cron"
    latest = latest_executions(directory)
    for jid, j in jobs_in(directory).items():
        path = None
        execution = current_execution(j, latest.get(jid))
        body = cfg.msg["no_output"] if execution else cfg.msg["never"]
        try:
            if execution:
                _, start, finish = execution
                end = datetime.fromisoformat(finish)
                path = execution_output(
                    directory,
                    jid,
                    datetime.fromisoformat(start).timestamp(),
                    end.timestamp(),
                    end.tzinfo,
                )
            else:
                path = max((directory / "output" / jid).glob("*.md"), default=None)
            if path:
                text = response(path.read_text(), j)
                body = cfg.msg["silent"] if text is None else text
        except READ_ERRORS:
            body = cfg.msg["archive"]
        status = run_status(j, execution, path is not None)
        yield {
            "id": "job-" + jid,
            "kind": "cron",
            "agent_id": agent,
            "title": str(j.get("name") or jid)[:200],
            "status": status,
            "body": body,
            "last_run": j.get("last_run_at"),
            "next_run": j.get("next_run_at"),
        }
