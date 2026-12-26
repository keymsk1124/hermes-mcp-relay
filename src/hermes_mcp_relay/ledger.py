"""Every state transition and its event commit together."""

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager

SCHEMA_VERSION = 1
BUSY_TIMEOUT = 15
FINISHED = ("done", "failed", "cancelled")


def request_digest(request_id):
    return hashlib.sha256(request_id.encode()).hexdigest()


def tasks_sql(name, exists=False):
    prefix = "if not exists " if exists else ""
    return f"""
    create table {prefix}{name}(
      id text primary key, request_id text unique not null, signature text not null,
      agent text not null, title text not null, body text not null,
      queued real not null, created real not null default 0,
      changed real not null default 0, hidden integer not null default 0,
      status text not null default 'queued', turn integer not null default 0,
      answer text, cwd text, session text, result text not null default ''
    )"""


class Ledger:
    def __init__(self, root):
        self.root = root
        self.path = root / "ledger.sqlite"
        with self.connect() as db:
            version = db.execute("pragma user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError("ledger version")
        if version < SCHEMA_VERSION:
            with self.transaction() as db:
                version = db.execute("pragma user_version").fetchone()[0]
                if version < SCHEMA_VERSION:
                    self.migrate(db)
                    db.execute(f"pragma user_version = {SCHEMA_VERSION}")

    def migrate(self, db):
        # Overwrite pages freed by dropping the old table. Fragments of old
        # plaintext request_ids can still remain in unused parts of pages that
        # earlier versions reused (for example cursors pages).
        db.execute("pragma secure_delete = on")
        db.execute(
            """create table if not exists events(
              task text, turn integer, event text, occurred real, primary key(task,turn)
            )"""
        )
        db.execute(
            "create table if not exists cursors(id text primary key,kind text,hashes text)"
        )
        columns = [row[1] for row in db.execute("pragma table_info(tasks)")]
        if not columns:
            db.execute(tasks_sql("tasks", exists=True))
            return
        if {"created", "changed", "hidden"} <= set(columns):
            return
        occurrences = {
            row[0]: (row[1], row[2])
            for row in db.execute(
                "select task,min(occurred),max(occurred) from events group by task"
            )
        }
        db.execute(tasks_sql("tasks_new"))
        rows = db.execute("select rowid,* from tasks order by rowid").fetchall()
        for row in rows:
            old = dict(row)
            first, last = occurrences.get(old["id"], (None, None))
            created = old["queued"] if first is None else min(old["queued"], first)
            changed = old["queued"] if last is None else max(old["queued"], last)
            db.execute(
                """insert into tasks_new(
                   rowid,id,request_id,signature,agent,title,body,queued,created,
                   changed,hidden,status,turn,answer,cwd,session,result
                   ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    old["rowid"],
                    old["id"],
                    request_digest(old["request_id"]),
                    old["signature"],
                    old["agent"],
                    old["title"],
                    old["body"],
                    old["queued"],
                    created,
                    changed,
                    0,
                    old["status"],
                    old["turn"],
                    old["answer"],
                    old["cwd"],
                    old["session"],
                    old["result"],
                ),
            )
        db.execute("drop table tasks")
        db.execute("alter table tasks_new rename to tasks")

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=BUSY_TIMEOUT)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("begin immediate")
            yield db

    @contextmanager
    def transaction(self):
        with self.connect(write=True) as db:
            yield db

    def find(self, db, request_id):
        row = db.execute(
            "select * from tasks where request_id=?",
            (request_digest(request_id),),
        ).fetchone()
        return dict(row) if row else None

    def accept(self, db, *, request_id, signature, agent, title, body):
        now = time.time()
        key = "t_" + secrets.token_hex(8)
        db.execute(
            """insert into tasks(
               id,request_id,signature,agent,title,body,queued,created,changed,hidden
               ) values(?,?,?,?,?,?,?,?,?,0)""",
            (
                key,
                request_digest(request_id),
                signature,
                agent,
                title,
                body,
                now,
                now,
                now,
            ),
        )
        return key

    def reply(self, db, id, answer, *, turn=None):
        now = time.time()
        query = """update tasks set turn=turn+1,answer=?,queued=?,changed=?,
                   status='queued',result=''
                   where id=? and status='needs_reply' and hidden=0"""
        values = [answer, now, now, id]
        if turn is not None:
            query += " and turn=?"
            values.append(turn)
        if db.execute(query, values).rowcount == 0:
            raise ValueError("reply")

    def finish(self, db, id, status, text, *, notify=True, session=None, turn=None):
        """Finish an unfinished or needs-reply task and record its event.

        A cancelled task never produces a notification, regardless of notify.
        notify=False records the event as silent instead of sending it.
        Finishing from needs_reply records silent: the question already carries
        that turn's notification, and a pending question must not arrive later.
        """
        now = time.time()
        prior = db.execute("select status from tasks where id=?", (id,)).fetchone()
        if prior is None:
            return
        query = """update tasks set status=?,result=?,changed=?,
                   session=coalesce(?,session)
                   where id=? and status in ('queued','running','needs_reply')"""
        values = [status, text, now, session, id]
        if turn is not None:
            query += " and turn=?"
            values.append(turn)
        if db.execute(query, values).rowcount == 0:
            return
        row = db.execute("select turn from tasks where id=?", (id,)).fetchone()
        if status == "cancelled":
            event = "cancelled"
        elif notify and not (
            prior["status"] == "needs_reply" and status in ("done", "failed")
        ):
            event = "question" if status == "needs_reply" else status
        else:
            event = "silent"
        db.execute(
            "insert or replace into events values(?,?,?,?)",
            (id, row["turn"], event, now),
        )

    def hide(self, db, ids):
        if isinstance(ids, str):
            ids = [ids]
        ids = list(ids)
        if not ids:
            return
        marks = ",".join("?" * len(ids))
        db.execute(
            f"update tasks set hidden=1,changed=? where hidden=0 and id in ({marks})",
            (time.time(), *ids),
        )

    def rows(self, db, *, limit=None):
        query = """select t.* from tasks t
                   left join events e on e.task=t.id and e.turn=t.turn
                   where t.hidden=0
                   order by case when t.status in ('done','failed','cancelled')
                            then coalesce(e.occurred,t.queued) else t.queued end desc,
                            t.rowid desc"""
        if limit is not None:
            query += " limit ?"
            result = db.execute(query, (limit,))
        else:
            result = db.execute(query)
        return [dict(row) for row in result]

    def changes(self, kind, hashes, since):
        """Return changed item keys and a new cursor for kind.

        Do not call this inside transaction(): it opens its own immediate
        transaction and would wait on the caller's lock until failing with
        "database is locked" after the busy timeout.
        """
        with self.transaction() as db:
            prev = {}
            if since:
                row = db.execute(
                    "select hashes from cursors where id=? and kind=?",
                    (since, kind),
                ).fetchone()
                if not row:
                    raise ValueError("cursor")
                prev = json.loads(row[0])
            changed = {key for key, value in hashes.items() if prev.get(key) != value}
            cursor = secrets.token_hex(16)
            db.execute(
                "insert into cursors values(?,?,?)",
                (cursor, kind, json.dumps(hashes)),
            )
            db.execute(
                "delete from cursors where rowid <= (select max(rowid)-1000 from cursors)"
            )
            return changed, cursor

    def active(self):
        with self.connect() as db:
            return db.execute(
                "select * from tasks where status in ('queued','running') order by queued,rowid"
            ).fetchall()

    def start(self, row, cwd, stop_event=None):
        # Commit before Popen, even if a crash between the two costs the turn.
        with self.transaction() as db:
            # Shutdown may have begun while this waited for the write lock.
            if stop_event is not None and stop_event.is_set():
                return 0
            return db.execute(
                """update tasks set status='running',cwd=?,changed=?
                where id=? and turn=? and status='queued'""",
                (str(cwd), time.time(), row["id"], row["turn"]),
            ).rowcount
