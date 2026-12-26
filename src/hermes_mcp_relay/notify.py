"""Detect transitions and deliver from a durable per-destination queue."""

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import profiles
from .plugins import Extensions, Notice
from .profiles import READ_ERRORS, readonly

LOG = logging.getLogger(__name__)
DAY = 86400
BUSY_TIMEOUT = 15
RETRY = {"busy", "network"}
SCHEMA_VERSION = 1
KNOWN_RESULTS = {
    "sent",
    "busy",
    "network",
    "paused",
    "format",
    "rejected",
    "redirect",
    "key",
    "limit",
    "expired",
    "inactive",
    "baseline",
    "silent",
    "error",
    "other",
}
NOTICE_COLUMNS = {
    "destination",
    "once_key",
    "item",
    "event",
    "occurred",
    "result",
    "attempts",
    "first_try",
    "due",
}
OLD_NOTICE_COLUMNS = NOTICE_COLUMNS - {"destination"}
OLD_WINDOW_COLUMNS = {"start", "enabled"}


def timestamp(value):
    return datetime.fromisoformat(value).timestamp()


def silent(directory, job, started, finished, zone, silent_texts=()):
    # Archives are named when output is saved, before delivery and finish_execution.
    # Never use a later run's result to decide silence for a missed notification.
    if job.get("last_run_silent") and job.get("last_run_at"):
        last = timestamp(job["last_run_at"])
        if started <= last <= finished:
            return True
    file = profiles.execution_output(directory, job["id"], started, finished, zone)
    try:
        if file is None:
            return False
        text = profiles.response(file.read_text(), job)
        return text is None or text.strip() in silent_texts
    except (ValueError, OSError):
        # A missing, unreadable or invalid archive must not hide a completion.
        return False


def once_for(identity):
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]


def routine_events(cfg, profile, cutoff, seen=()):
    folder = profiles.home(cfg, profile) / "cron"
    jobs = profiles.jobs_in(folder)
    path = folder / "executions.db"
    if not jobs or not path.is_file():
        return
    with closing(readonly(path)) as db:
        rows = db.execute(
            """select id,job_id,status,coalesce(started_at,claimed_at,finished_at),finished_at
            from executions where finished_at is not null and unixepoch(finished_at)>=?
            order by finished_at,id""",
            (int(cutoff),),
        ).fetchall()
    for execution, jid, status, start, finish in rows:
        if jid not in jobs or status not in profiles.FINAL:
            continue
        when = timestamp(finish)
        identity = ("cron", profile, jid, execution)
        if when < cutoff or once_for(identity) in seen:
            continue
        event = profiles.FINAL[status]
        if status == "completed":
            try:
                if silent(
                    folder,
                    jobs[jid],
                    timestamp(start),
                    when,
                    datetime.fromisoformat(finish).tzinfo,
                    cfg.cron.silent_texts,
                ):
                    event = "silent"
            except READ_ERRORS:
                LOG.warning("notify cron_unavailable")
        yield "job-" + jid, event, when, identity


class Notifier:
    def __init__(
        self, cfg, path, ledger, destinations=None, stop_event=None, extensions=None
    ):
        self.cfg = cfg
        self.unavailable = set()
        self.path = Path(path)
        self.ledger = ledger
        self.store = ledger.root / "notify.sqlite"
        self.stop_event = stop_event or threading.Event()
        if extensions is not None:
            destinations = extensions
        if destinations is None:
            if self.cfg.plugins:
                destinations = Extensions(
                    self.cfg, path=self.path, root=self.ledger.root
                ).destinations
            else:
                destinations = {}
        if hasattr(destinations, "destinations"):
            destinations = destinations.destinations
        if not isinstance(destinations, Mapping):
            destinations = dict(destinations)
        self.destinations = dict(destinations)
        self._init_store()

    def _init_store(self):
        if not self.destinations:
            if not self.store.exists():
                with closing(
                    sqlite3.connect(
                        self.store, timeout=BUSY_TIMEOUT, isolation_level=None
                    )
                ) as db:
                    db.execute("begin immediate")
                    try:
                        self._create_tables(db)
                        db.execute(f"pragma user_version = {SCHEMA_VERSION}")
                        db.execute("commit")
                    except BaseException:
                        if db.in_transaction:
                            db.execute("rollback")
                        raise
                return
            with closing(
                sqlite3.connect(self.store, timeout=BUSY_TIMEOUT, isolation_level=None)
            ) as db:
                db.execute("begin immediate")
                try:
                    version = db.execute("pragma user_version").fetchone()[0]
                    if version > SCHEMA_VERSION:
                        raise ValueError("notify version")
                    if version == SCHEMA_VERSION:
                        db.execute("delete from notices")
                        db.execute("delete from window")
                    db.execute("commit")
                except BaseException:
                    if db.in_transaction:
                        db.execute("rollback")
                    raise
            return
        with closing(
            sqlite3.connect(self.store, timeout=BUSY_TIMEOUT, isolation_level=None)
        ) as db:
            version = db.execute("pragma user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError("notify version")
            db.execute("begin immediate")
            try:
                if version < SCHEMA_VERSION:
                    version = db.execute("pragma user_version").fetchone()[0]
                    if version < SCHEMA_VERSION:
                        self._migrate(db)
                        db.execute(f"pragma user_version = {SCHEMA_VERSION}")
                self._prune(db)
                db.execute("commit")
            except BaseException:
                if db.in_transaction:
                    db.execute("rollback")
                raise

    def _migrate(self, db):
        tables = {
            row[0]
            for row in db.execute("select name from sqlite_master where type='table'")
        }
        old_notices = "notices" in tables
        old_window = "window" in tables
        if old_notices:
            columns = [row[1] for row in db.execute("pragma table_info(notices)")]
            if len(columns) != len(OLD_NOTICE_COLUMNS) or set(columns) != (
                OLD_NOTICE_COLUMNS
            ):
                raise ValueError("notify schema")
            db.execute("alter table notices rename to notices_v0")
        if old_window:
            columns = [row[1] for row in db.execute("pragma table_info(window)")]
            if set(columns) != OLD_WINDOW_COLUMNS:
                raise ValueError("notify schema")
            db.execute("alter table window rename to window_v0")
        self._create_tables(db)
        names = list(self.destinations)
        if old_notices:
            for name in names:
                db.execute(
                    """insert into notices(
                       destination,once_key,item,event,occurred,result,attempts,
                       first_try,due
                       ) select ?,once_key,item,event,occurred,result,attempts,
                       first_try,due from notices_v0""",
                    (name,),
                )
            db.execute("drop table notices_v0")
        if old_window:
            for name in names:
                db.execute(
                    """insert into window(destination,start,enabled)
                       select ?,start,enabled from window_v0 limit 1""",
                    (name,),
                )
            db.execute("drop table window_v0")

    @staticmethod
    def _create_tables(db):
        db.execute(
            """create table notices(
               destination text not null, once_key text not null, item text not null,
               event text not null, occurred real not null, result text not null,
               attempts integer default 0, first_try real, due real not null,
               primary key(destination,once_key))"""
        )
        db.execute(
            """create table window(
               destination text primary key, start real not null,
               enabled integer not null)"""
        )

    def _prune(self, db):
        names = list(self.destinations)
        if not names:
            return
        marks = ",".join("?" * len(names))
        db.execute(f"delete from notices where destination not in ({marks})", names)
        db.execute(f"delete from window where destination not in ({marks})", names)

    def events(self, cutoff, seen):
        for profile in self.cfg.scheduled:
            try:
                if not profiles.exists(self.cfg, profile):
                    continue
                yield from routine_events(self.cfg, profile, cutoff, seen)
            except READ_ERRORS:
                if profile not in self.unavailable:
                    self.unavailable.add(profile)
                    LOG.warning("notify cron_unavailable %s", profile)
            else:
                if profile in self.unavailable:
                    self.unavailable.remove(profile)
                    LOG.info("notify cron_recovered %s", profile)
        with self.ledger.connect() as db:
            for task, turn, event, when, agent in db.execute(
                """
                select task,e.turn,event,occurred,agent from events e join tasks t on t.id=e.task
                where occurred>=? and t.hidden=0
                  and e.event in ('done','failed','question','silent')
                order by occurred""",
                (cutoff,),
            ):
                if self.cfg.agents.allows(agent):
                    yield task, event, when, ("task", task, turn)

    def active(self, item, event=None):
        if item.startswith("t_"):
            with self.ledger.connect() as db:
                row = db.execute(
                    "select agent,hidden,status from tasks where id=?", (item,)
                ).fetchone()
            return bool(
                row
                and not row["hidden"]
                and row["status"] != "cancelled"
                and not (
                    event == "question"
                    and row["status"] in ("done", "failed", "cancelled")
                )
                and self.cfg.agents.allows(row["agent"])
            )
        failure = None
        for agent in self.cfg.scheduled:
            try:
                if profiles.exists(self.cfg, agent) and item[4:] in profiles.jobs_in(
                    profiles.home(self.cfg, agent) / "cron"
                ):
                    return True
            except READ_ERRORS as error:
                failure = error
        if failure is not None:
            raise failure
        return False

    def collect(self, db, cutoff, now, baseline=False, destinations=None):
        names = (
            list(destinations)
            if destinations is not None
            else (list(self.destinations) or [""])
        )
        for destination in names:
            seen = {
                row[0]
                for row in db.execute(
                    "select once_key from notices where destination=?",
                    (destination,),
                )
            }
            for item, event, when, identity in self.events(cutoff, seen):
                if not cutoff <= when <= now:
                    continue
                once = once_for(identity)
                if once in seen:
                    continue
                result = (
                    "baseline"
                    if baseline
                    else "silent"
                    if event == "silent"
                    else "pending"
                )
                db.execute(
                    """insert or ignore into notices(
                       destination,once_key,item,event,occurred,result,due
                       ) values(?,?,?,?,?,?,?)""",
                    (destination, once, item, event, when, result, now),
                )
                seen.add(once)

    def tick(self, now, baseline_only=False, stop_event=None):
        stop = self.stop_event if stop_event is None else stop_event
        if not self.destinations:
            return
        if stop.is_set():
            return
        with closing(
            sqlite3.connect(self.store, timeout=BUSY_TIMEOUT, isolation_level=None)
        ) as db:
            if not baseline_only:
                db.execute("delete from notices where occurred<?", (now - DAY,))
                db.commit()
            for name, destination in self.destinations.items():
                if stop.is_set():
                    return
                self._tick_one(db, name, destination, now, baseline_only, stop)

    def _tick_one(self, db, name, destination, now, baseline_only, stop):
        try:
            target = destination.target()
        except ValueError:
            LOG.warning("notify config_invalid %s", name)
            return
        except BaseException as error:
            if isinstance(error, KeyboardInterrupt):
                raise
            LOG.warning("notify destination_failed %s %s", name, type(error).__name__)
            return
        if target is not None and not isinstance(target, str):
            LOG.warning("notify config_invalid %s", name)
            return
        prior = db.execute(
            "select start,enabled from window where destination=?", (name,)
        ).fetchone()
        if not prior:
            db.execute(
                "insert into window(destination,start,enabled) values(?,?,?)",
                (name, int(now), bool(target)),
            )
            if target:
                self.collect(db, int(now), now, baseline=True, destinations=[name])
            db.commit()
            if baseline_only or not target:
                return
            start, enabled = int(now), True
        else:
            if baseline_only:
                return
            start, enabled = prior
            if not target:
                if enabled:
                    db.execute(
                        """update notices set result='paused'
                           where destination=? and result='pending'""",
                        (name,),
                    )
                    db.execute(
                        "update window set enabled=0,start=? where destination=?",
                        (now, name),
                    )
                    db.commit()
                return
            if not enabled:
                start = max(now, time.time())
                db.execute(
                    "update window set enabled=1,start=? where destination=?",
                    (start, name),
                )
                db.commit()
        cutoff = max(start, now - DAY)
        self.collect(db, cutoff, now, destinations=[name])
        db.commit()
        due = db.execute(
            """select once_key,item,event,attempts,first_try from notices
               where destination=? and result='pending' and due<=?
               order by due,occurred,rowid limit 10""",
            (name, now),
        ).fetchall()
        for once, item, event, attempts, first in due:
            if stop.is_set():
                return
            try:
                current = destination.target()
            except ValueError:
                LOG.warning("notify config_invalid %s", name)
                return
            except BaseException as error:
                if isinstance(error, KeyboardInterrupt):
                    raise
                LOG.warning(
                    "notify destination_failed %s %s", name, type(error).__name__
                )
                return
            if current != target:
                return
            try:
                active = self.active(item, event)
            except READ_ERRORS:
                db.execute(
                    """update notices set due=?
                       where destination=? and once_key=?""",
                    (now + 30, name, once),
                )
                db.commit()
                continue
            if not active:
                db.execute(
                    """update notices set result='inactive'
                       where destination=? and once_key=?""",
                    (name, once),
                )
                db.commit()
                continue
            if first is None:
                first = now
                db.execute(
                    """update notices set first_try=?
                       where destination=? and once_key=?""",
                    (first, name, once),
                )
                db.commit()
            if now - first >= destination.give_up_after:
                result = "expired"
            else:
                if stop.is_set():
                    return
                try:
                    result = destination.send(Notice(item, event, once))
                except BaseException as error:
                    if isinstance(error, KeyboardInterrupt):
                        raise
                    LOG.warning(
                        "notify send_failed %s %s %s",
                        name,
                        item,
                        type(error).__name__,
                    )
                    result = "network"
                if not isinstance(result, str):
                    LOG.warning(
                        "notify send_invalid %s %s", name, type(result).__name__
                    )
                    result = "error"
                if result not in KNOWN_RESULTS:
                    result = "other"
            LOG.info("notify %s %s %s %s", name, item, event, result)
            delay = min(1800, 30 * 2 ** min(attempts, 6))
            due_at = max(now, time.time()) + delay
            db.execute(
                """update notices set result=?,attempts=attempts+1,due=?
                   where destination=? and once_key=?""",
                ("pending" if result in RETRY else result, due_at, name, once),
            )
            db.commit()
