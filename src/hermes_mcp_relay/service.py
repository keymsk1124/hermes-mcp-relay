import hashlib
import json
from threading import Lock

from . import profiles
from .ledger import FINISHED
from .messages import Refuse


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class Service:
    def __init__(self, cfg, ledger, extensions):
        self.cfg = cfg
        self.ledger = ledger
        self.extensions = extensions
        self.inbox_lock = Lock()
        # Tasks with a live process, which can outlast a cancelled task's status.
        self.occupied = list

    @property
    def msg(self):
        return self.cfg.msg

    def agents(self):
        agents = []
        names, attention = profiles.names(self.cfg)
        occupied = self.occupied()
        marks = ",".join("?" * len(occupied))
        with self.ledger.connect() as db:
            for agent in names:
                last = db.execute(
                    "select id,title,status,queued from tasks where agent=? and hidden=0 order by queued desc,rowid desc limit 1",
                    (agent,),
                ).fetchone()
                busy = db.execute(
                    f"""select 1 from tasks where agent=? and hidden=0
                        and (status='running' or id in ({marks}))""",
                    (agent, *occupied),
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
        with self.ledger.transaction() as db:
            prior = self.ledger.find(db, request_id)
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
            key = self.ledger.accept(
                db,
                request_id=request_id,
                signature=signature,
                agent=agent,
                title=title,
                body=body,
            )
        return {"id": key}

    def items(self, kind, issues, only=None):
        if kind in ("all", "task"):
            if only is not None:
                with self.ledger.connect() as db:
                    row = db.execute(
                        "select * from tasks where id=? and hidden=0", (only,)
                    ).fetchone()
                rows = [dict(row)] if row else []
            else:
                with self.ledger.connect() as db:
                    rows = self.ledger.rows(db)
            allowed = [row for row in rows if self.cfg.agents.allows(row["agent"])]
            if only is None:
                # A long-running task enters the latest 200 when it finishes.
                kept = []
                finished = 0
                for row in allowed:
                    if row["status"] in FINISHED:
                        if finished >= 200:
                            continue
                        finished += 1
                    kept.append(row)
                allowed = kept
            for row in allowed:
                yield {
                    "id": row["id"],
                    "kind": "task",
                    "agent_id": row["agent"],
                    "title": row["title"],
                    "status": row["status"],
                    "body": row["result"],
                    "turn": row["turn"],
                    "queued": row["queued"],
                }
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
        issues = {}
        items = []
        hashes = {}
        for item in self.items(kind, issues):
            key = item["id"]
            hashes[key] = digest(item)
            items.append(item)
        try:
            changed, cursor = self.ledger.changes(kind, hashes, since)
        except ValueError:
            raise Refuse(self.msg["cursor"]) from None
        selected = []
        for item in items:
            if item["id"] in changed:
                item.pop("body")
                selected.append(item)
        return {"items": selected, "cursor": cursor, "attention": issues}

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
                        self.extensions.answer(source, key, answer)
                    except Refuse:
                        raise
                    except Exception:  # noqa: BLE001
                        raise Refuse(self.msg["source"]) from None
                return {"id": key, "status": "done"}
        with self.ledger.transaction() as db:
            row = db.execute(
                "select * from tasks where id=? and hidden=0", (key,)
            ).fetchone()
            if (
                not row
                or row["status"] != "needs_reply"
                or not profiles.available(self.cfg, row["agent"])
            ):
                raise Refuse(self.msg["reply"])
            if turn is not None and turn != row["turn"]:
                raise Refuse(self.msg["stale"])
            self.extensions.check(row["agent"], answer)
            try:
                self.ledger.reply(db, key, answer, turn=turn)
            except ValueError:
                raise Refuse(self.msg["reply"]) from None
        return {"id": key, "status": "queued"}
