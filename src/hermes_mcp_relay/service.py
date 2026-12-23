import hashlib
import json
import secrets
import time
from threading import Lock

from . import profiles
from .messages import Refuse


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class Service:
    def __init__(self, cfg, ledger, extensions):
        self.cfg = cfg
        self.msg = cfg.msg
        self.ledger = ledger
        self.extensions = extensions
        self.inbox_lock = Lock()

    def agents(self):
        agents = []
        names, attention = profiles.names(self.cfg)
        with self.ledger.connect() as db:
            for agent in names:
                last = db.execute(
                    "select id,title,status,queued from tasks where agent=? order by queued desc,rowid desc limit 1",
                    (agent,),
                ).fetchone()
                busy = db.execute(
                    "select 1 from tasks where agent=? and status='running'", (agent,)
                ).fetchone()
                info = {
                    "id": agent,
                    "description": "",
                    "last_request": dict(last) if last else None,
                    "cron": [],
                    "status": "running" if busy else "idle",
                }
                path = profiles.home(self.cfg, agent)
                if not profiles.available(self.cfg, agent):
                    info["attention"] = self.msg["profile"]
                    agents.append(info)
                    continue
                try:
                    info["description"] = profiles.description(path)
                except profiles.READ_ERRORS:
                    info["attention"] = self.msg["profile"]
                try:
                    directory = path / "cron"
                    info["cron"] = [
                        {
                            "id": "job-" + jid,
                            "name": str(j.get("name") or jid)[:200],
                            "last_run": j.get("last_run_at"),
                            "next_run": j.get("next_run_at"),
                        }
                        for jid, j in profiles.jobs_in(directory).items()
                    ]
                    if profiles.cron_running(directory):
                        info["status"] = "running"
                except profiles.READ_ERRORS:
                    info["attention"] = self.msg["profile"]
                agents.append(info)
        result = {"agents": agents}
        if attention:
            result["attention"] = attention
        return result

    def submit(self, title, body, request_id, agent_id=None):
        agent = agent_id or self.cfg.agents.default
        if not self.cfg.agents.allows(agent):
            raise Refuse(self.msg["missing"])
        if title.splitlines() != [title] or not title.strip() or not body.strip():
            raise Refuse(self.msg["invalid"])
        signature = digest([agent, title, body])
        with self.ledger.connect(True) as db:
            prior = db.execute(
                "select * from tasks where request_id=?", (request_id,)
            ).fetchone()
            if prior and prior["signature"] == signature:
                return {"id": prior["id"]}
            if not profiles.available(self.cfg, agent):
                raise Refuse(self.msg["missing"])
            if prior:
                raise Refuse(self.msg["conflict"])
            self.extensions.check(agent, title + "\n" + body)
            pending = db.execute(
                "select agent from tasks where status in ('running','queued')"
            )
            if (
                sum(self.cfg.agents.allows(r[0]) for r in pending)
                >= self.cfg.agents.max_pending
            ):
                raise Refuse(self.msg["capacity"])
            key = "t_" + secrets.token_hex(8)
            db.execute(
                "insert into tasks(id,request_id,signature,agent,title,body,queued) values(?,?,?,?,?,?,?)",
                (key, request_id, signature, agent, title, body, time.time()),
            )
        return {"id": key}

    def items(self, kind, issues, only=None):
        if kind in ("all", "task"):
            with self.ledger.connect() as db:
                db.create_function("allowed", 1, self.cfg.agents.allows)
                query = """select id,'task' as kind,agent as agent_id,title,status,result as body,turn,queued
                    from tasks """
                if only is not None:
                    rows = db.execute(query + "where id=? and allowed(agent)", (only,))
                else:
                    # A long-running task enters the latest 200 when it finishes.
                    rows = db.execute(
                        """with recent as (
                            select t.id as task,coalesce(e.occurred,t.queued) as finished
                            from tasks t left join events e on e.task=t.id and e.turn=t.turn
                            where allowed(t.agent) and t.status in ('done','failed')
                            order by finished desc,t.rowid desc limit 200
                        ) """
                        + query
                        + """left join recent on recent.task=id
                        where recent.task is not null or
                            (allowed(agent) and status not in ('done','failed'))
                        order by coalesce(finished,queued) desc,tasks.rowid desc"""
                    )
                for row in rows:
                    yield dict(row)
        if kind in ("all", "cron"):
            for agent in self.cfg.scheduled:
                try:
                    if profiles.exists(self.cfg, agent):
                        yield from profiles.cron(self.cfg, agent)
                except profiles.READ_ERRORS:
                    issues["cron/" + agent] = self.msg["profile"]
        if kind in ("all", "inbox"):
            with self.inbox_lock:
                yield from self.extensions.questions(issues, only)

    def listing(self, kind="all", since=None):
        prev = {}
        if since:
            with self.ledger.connect() as db:
                prior = db.execute(
                    "select hashes from cursors where id=? and kind=?", (since, kind)
                ).fetchone()
                if not prior:
                    raise Refuse(self.msg["cursor"])
                prev = json.loads(prior[0])
        issues = {}
        items = []
        hashes = {}
        for item in self.items(kind, issues):
            key = item["id"]
            hashes[key] = digest(item)
            if prev.get(key) != hashes[key]:
                item.pop("body")
                items.append(item)
        cursor = secrets.token_hex(16)
        with self.ledger.connect(True) as db:
            db.execute(
                "insert into cursors values(?,?,?)", (cursor, kind, json.dumps(hashes))
            )
            db.execute(
                "delete from cursors where rowid <= (select max(rowid)-1000 from cursors)"
            )
        return {"items": items, "cursor": cursor, "attention": issues}

    def result(self, key, offset=0):
        kind = (
            "task"
            if key.startswith("t_")
            else "cron"
            if key.startswith("job-")
            else "inbox"
        )
        issues = {}
        for item in self.items(kind, issues, key):
            if item["id"] == key and offset <= len(item["body"]):
                end = offset + 4000
                text = item["body"]
                return {
                    **item,
                    "body": text[offset:end],
                    "next_offset": end if end < len(text) else None,
                }
        raise Refuse(next(iter(issues.values()), self.msg["result"]))

    def reply(self, key, answer, turn=None):
        for prefix, source in self.extensions.sources.items():
            if key.startswith(prefix):
                with self.inbox_lock:
                    self.extensions.check("", answer)
                    try:
                        issues = {}
                        questions = list(self.extensions.questions(issues, key))
                        if issues:
                            raise Refuse(self.msg["source"])
                        if not any(q["id"] == key for q in questions):
                            raise Refuse(self.msg["reply"])
                        source.answer(key, answer)
                    except Refuse:
                        raise
                    except Exception:  # noqa: BLE001
                        raise Refuse(self.msg["source"]) from None
                return {"id": key, "status": "done"}
        with self.ledger.connect(True) as db:
            row = db.execute(
                "select * from tasks where id=? and status='needs_reply'", (key,)
            ).fetchone()
            if not row or not profiles.available(self.cfg, row["agent"]):
                raise Refuse(self.msg["reply"])
            if turn is not None and turn != row["turn"]:
                raise Refuse(self.msg["stale"])
            self.extensions.check(row["agent"], answer)
            db.execute(
                """update tasks set turn=turn+1,answer=?,queued=?,status='queued',result=''
                where id=?""",
                (answer, time.time(), key),
            )
        return {"id": key, "status": "queued"}
