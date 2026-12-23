"""Every state transition and its event commit together."""

import sqlite3
import time
from contextlib import closing, contextmanager


class Ledger:
    def __init__(self, root):
        self.root = root
        self.path = root / "ledger.sqlite"
        with self.connect() as db:
            db.executescript("""
            create table if not exists tasks(
              id text primary key, request_id text unique not null, signature text not null,
              agent text not null, title text not null, body text not null,
              queued real not null, status text not null default 'queued',
              turn integer not null default 0, answer text, cwd text, session text,
              result text not null default ''
            );
            create table if not exists events(
              task text, turn integer, event text, occurred real, primary key(task,turn)
            );
            create table if not exists cursors(id text primary key,kind text,hashes text);
            """)

    @contextmanager
    def connect(self, write=False):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("begin immediate")
            yield db

    def active(self):
        with self.connect() as db:
            return db.execute(
                "select * from tasks where status in ('queued','running') order by queued,rowid"
            ).fetchall()

    def start(self, row, cwd):
        # Commit before Popen, even if a crash between the two costs the turn.
        with self.connect(True) as db:
            return db.execute(
                """update tasks set status='running',cwd=?
                where id=? and turn=? and status='queued'""",
                (str(cwd), row["id"], row["turn"]),
            ).rowcount

    def finish(self, row, status, text, session=None):
        event = "question" if status == "needs_reply" else status
        with self.connect(True) as db:
            if db.execute(
                """update tasks set status=?, result=?,session=coalesce(?,session)
                where id=? and turn=? and status='running'""",
                (status, text, session, row["id"], row["turn"]),
            ).rowcount:
                db.execute(
                    "insert into events values(?,?,?,?)",
                    (row["id"], row["turn"], event, time.time()),
                )
