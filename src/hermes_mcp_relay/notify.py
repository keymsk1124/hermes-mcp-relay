"""Detect transitions and deliver from a durable single-sender queue."""

import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime

from . import config, delivery, profiles
from .profiles import READ_ERRORS, readonly

LOG = logging.getLogger(__name__)
DAY = 86400
RETRY = {"busy", "network"}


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
    def __init__(self, cfg, path, ledger):
        self.cfg = cfg
        self.unavailable = set()
        self.path = path
        self.ledger = ledger
        self.store = ledger.root / "notify.sqlite"
        with closing(sqlite3.connect(self.store)) as db:
            db.executescript("""
            create table if not exists window(start real not null, enabled integer not null);
            create table if not exists notices(
               once_key text primary key, item text not null, event text not null,
               occurred real not null, result text not null, attempts integer default 0,
               first_try real, due real not null);
            """)

    def destination(self):
        fresh = config.load(self.path)
        method = fresh.notify.method
        values, changed = config.credentials(
            self.path.with_name("secrets.env"), fresh.secret_names()
        )
        return delivery.destination(method, values), max(
            self.path.stat().st_mtime, changed
        )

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

    def active(self, item):
        if item.startswith("t_"):
            with self.ledger.connect() as db:
                row = db.execute(
                    "select agent,hidden,status from tasks where id=?", (item,)
                ).fetchone()
            return bool(
                row
                and not row["hidden"]
                and row["status"] != "cancelled"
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

    def collect(self, db, cutoff, now, baseline=False):
        seen = {r[0] for r in db.execute("select once_key from notices")}
        for item, event, when, identity in self.events(cutoff, seen):
            if not cutoff <= when <= now:
                continue
            once = once_for(identity)
            if once in seen:
                continue
            result = (
                "baseline" if baseline else "silent" if event == "silent" else "pending"
            )
            db.execute(
                "insert or ignore into notices(once_key,item,event,occurred,result,due) values(?,?,?,?,?,?)",
                (once, item, event, when, result, now),
            )

    def tick(self, now, baseline_only=False):
        try:
            destination, changed = self.destination()
            method, url, key = destination
        except (OSError, ValueError):
            LOG.warning("notify config_invalid")
            return
        with closing(sqlite3.connect(self.store)) as db:
            prior = db.execute("select start,enabled from window").fetchone()
            if not prior:
                # Some execution times are whole seconds. Mark the already-visible
                # rows in this second so subsequent ones are not missed.
                db.execute("insert into window values(?,?)", (int(now), bool(url)))
                if url:
                    self.collect(db, int(now), now, baseline=True)
                db.commit()
                return
            if baseline_only:
                return
            start, enabled = prior
            if not url:
                if enabled:
                    db.execute(
                        "update notices set result='paused' where result='pending'"
                    )
                    db.execute("update window set enabled=0,start=?", (now,))
                    db.commit()
                return
            if not enabled:
                start = max(start, min(now, changed))
                db.execute("update window set enabled=1,start=?", (start,))
                db.commit()
            cutoff = max(start, now - DAY)
            db.execute("delete from notices where occurred<?", (now - DAY,))
            self.collect(db, cutoff, now)
            db.commit()
            due = db.execute(
                """select once_key,item,event,attempts,first_try from notices
                where result='pending' and due<=? order by due,occurred,rowid limit 10""",
                (now,),
            ).fetchall()
            for once, item, event, attempts, first in due:
                # Do not hold a transaction over the network. One thread is the sole sender.
                if self.destination()[0] != destination:
                    return
                try:
                    active = self.active(item)
                except READ_ERRORS:
                    db.execute(
                        "update notices set due=? where once_key=?", (now + 30, once)
                    )
                    db.commit()
                    continue
                if not active:
                    db.execute(
                        "update notices set result='inactive' where once_key=?", (once,)
                    )
                    db.commit()
                    continue
                if first is None:
                    first = now
                    db.execute(
                        "update notices set first_try=? where once_key=?", (first, once)
                    )
                    db.commit()
                # Apps Script's replay cache lasts at most six hours.
                result = (
                    delivery.send(method, url, key, item, event, once)
                    if method != "apps_script" or now - first < 5 * 3600
                    else "expired"
                )
                LOG.info("notify %s %s %s", item, event, result)
                delay = min(1800, 30 * 2 ** min(attempts, 6))
                db.execute(
                    """update notices set result=?,attempts=attempts+1,due=? where once_key=?""",
                    ("pending" if result in RETRY else result, now + delay, once),
                )
                db.commit()
