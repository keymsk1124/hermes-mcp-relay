import hashlib
import json
import re
import unicodedata

from ..messages import Refuse
from ..plugins import SECRET
from . import existing, policy
from . import google_auth as google
from . import muse_profiles as profiles

TASKS = None  # the core's ledger: ctx.tasks in the plugin
PENDING = ("待ち", "作業中", "返事待ち")


def check_agent_id(agent_id):
    if (
        not isinstance(agent_id, str)
        or not re.fullmatch("[a-z][a-z0-9-]{0,31}", agent_id)
        or agent_id in policy.current.reserved
        or not policy.current.allows(agent_id)
    ):
        raise Refuse(
            "予約名は使えません。識別子は英小文字で始まる英小文字・数字・ハイフンの32文字以内です"
        )
    check_text(agent_id)


def agent_row(db, agent_id):
    check_agent_id(agent_id)
    row = db.execute(
        "select * from muse_agents where agent_id=? and archived_at is null",
        (agent_id,),
    ).fetchone()
    if not row:
        raise Refuse("専用エージェントが見つかりません")
    return row


def active_agent(db, agent_id, *, owner_only=False):
    """A usable agent. A delete needs only the proof that the home is ours."""
    row = agent_row(db, agent_id)
    profiles.binding(db, row["uid"], owner_only=owner_only)
    return row


def check_secrets(text):
    """Refuse blank text and credentials. Returns the normalized text."""
    normal = unicodedata.normalize("NFKC", text).lower()
    if not text.strip() or "\0" in text:
        raise Refuse("空白や無効な文字を除いて入力してください。")
    if SECRET.search(normal):
        raise Refuse(
            "鍵、トークン、カード番号などの秘密情報を削除してから送ってください。"
        )
    return normal


def check_text(text):
    policy.current.check_text(check_secrets(text))


def use(tasks, data_dir):
    """Keep everything of Muse in this ledger and this folder."""
    global TASKS
    TASKS = tasks
    google.ROOT = data_dir / "google"
    profiles.ARCHIVE = data_dir / "archived-profiles"


def connect():
    """For reading. It takes no write lock, so it may be used while google.GUARD is
    held, and google.GUARD may be taken while it is open."""
    return TASKS.connect()


def transaction():
    """For checks and the writes that depend on them: one writer at a time, all or
    nothing. Take google.GUARD before it, never inside, and run no Hermes command
    inside. Pass db on: a second transaction would wait for the first."""
    return TASKS.transaction()


def schema(db):
    # What Muse knows of a request beyond the core's row in tasks. definition is the
    # agent's design when the request was accepted.
    db.execute("""create table if not exists muse_requests(
        task text primary key, kind text not null, direct integer not null default 1,
        uid integer, definition text, scheduled integer not null default 0)""")
    # Requests older than the ledger of requests, known only to answer a resend. uid is
    # the Muse agent that took it, if one did.
    db.execute("""create table if not exists muse_old_requests(
        request text primary key, signature text not null, task text unique not null,
        uid integer)""")
    db.execute("""create table if not exists muse_agents(
        uid integer primary key, agent_id text not null, definition text not null,
        version integer not null default 1, paused integer not null default 0,
        next_run integer, last_scheduled integer, archived_at integer,
        memo text not null default '', carry integer, slot integer)""")
    db.execute("""create unique index if not exists muse_active_agent
        on muse_agents(agent_id) where archived_at is null""")
    db.execute("""create table if not exists muse_proposals(
        id text primary key, req text unique not null, signature text not null,
        expires integer not null, uid integer, version integer, preview text not null,
        confirmed text unique, receipt text)""")
    db.execute("""create table if not exists muse_native_profiles(
        uid integer primary key, owner text unique not null, inode integer not null,
        generation text not null, config_hash text not null,
        state text not null default 'ok', note text not null default '',
        checked integer not null default 0, stamp text not null default '')""")
    # One row per profile operation that has been committed here but not yet fully
    # applied to the files. A restart finishes it from the stored plan.
    db.execute("""create table if not exists muse_agent_ops(
        uid integer primary key, op text not null, stage text not null,
        plan text not null, started integer not null,
        attempts integer not null default 0, due integer not null default 0)""")


LABELS = {
    "queued": "待ち",
    "running": "作業中",
    "needs_reply": "返事待ち",
    "done": "完了",
    "failed": "失敗",
    "cancelled": "取り消し",
}


def requests(db):
    """The core's rows with Muse's own columns, newest first. Those of a deleted agent
    are hidden in the core, except the notice about its deletion."""
    own = {
        row["task"]: dict(row)
        for row in db.execute(
            """select r.rowid as number, r.task, r.kind, r.direct, r.uid as agent_uid,
                      r.definition, a.paused
               from muse_requests r left join muse_agents a on a.uid=r.uid"""
        )
    }
    found = [
        t | own[t["id"]] | {"created": int(t["created"])}
        for t in TASKS.rows(db)
        if t["id"] in own
    ]
    return sorted(found, key=lambda t: (t["created"], t["number"]), reverse=True)


def snapshot(db=None):
    """Every request that Muse may see, as Muse sees it."""
    if db is None:
        with connect() as reading:
            yield from snapshot(reading)
        return
    for t in requests(db):
        if not policy.current.allows(t["agent"]):
            continue
        if t["kind"] == "alert":
            t["kind"] = policy.current.kind
        t["label"] = LABELS[t["status"]]
        t["title"] = shown_title(
            t["kind"], t["agent"] if t["direct"] else None, t["title"]
        )
        waiting = t["status"] in ("queued", "running")
        t["result"] = None if waiting else t["result"] or t["label"]
        yield t


def shown_title(kind, agent, title):
    title = policy.current.title(kind, title)
    return f"[{agent}] {title}" if agent else title


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def pending(db=None, *, resuming=None):
    """Count running cards and questions even while their agent is paused."""
    return [
        t
        for t in snapshot(db)
        if t["label"] in PENDING
        and (
            not policy.current.separate_queue(t["agent"]) or t["agent_uid"] is not None
        )
        and not (t["label"] == "待ち" and t["paused"] and t["agent_uid"] != resuming)
    ]


def check_capacity(busy):
    if len(busy) >= policy.current.max_pending:
        raise Refuse(f"未完了の依頼は{policy.current.max_pending}件までです")


def check_resume(db, uid):
    busy = pending(db, resuming=uid)
    own = [t for t in busy if t["agent_uid"] == uid]
    if len(own) > 1:
        raise Refuse("このエージェントに未完了の依頼が複数あります")
    if own and own[0]["label"] == "待ち":
        busy.remove(own[0])
        check_capacity(busy)


def submit(kind, title, body, request_id, agent_id=None):
    if kind not in policy.current.routes or not re.fullmatch(
        "[a-zA-Z0-9_.:-]{1,96}", request_id
    ):
        raise Refuse("依頼形式が不正です")
    target = agent_id if agent_id is not None else policy.current.routes[kind]
    if not target or not policy.current.allows(target):
        raise Refuse(NO_AGENT)
    fields = [kind, title, body]
    if agent_id is not None:
        fields.append(agent_id)
    sig = digest(json.dumps(fields))
    with transaction() as db:
        seen = (
            TASKS.find(db, request_id)
            or db.execute(
                """select task as id, signature, uid is not null and uid not in (
                       select uid from muse_agents where archived_at is null) as hidden
                   from muse_old_requests where request=?""",
                (digest(request_id),),
            ).fetchone()
        )
        if seen:
            if seen["signature"] != sig:
                raise Refuse("同じrequest_idで内容が異なります")
            if seen["hidden"]:
                raise Refuse("以前のエージェントのrequest_idです")
            return seen["id"]
        if agent_id is None or existing.exists(db, agent_id):
            return submit_existing(
                db,
                request_id,
                sig,
                kind,
                title,
                body,
                target,
                agent_id is not None,
            )
        if not db.execute(
            "select 1 from muse_agents where agent_id=? and archived_at is null",
            (agent_id,),
        ).fetchone():
            raise Refuse(NO_AGENT)
        check_agent_id(agent_id)
        agent = active_agent(db, agent_id)
        busy = pending(db)
        check_capacity(busy)
        design = json.loads(agent["definition"])
        profiles.check_features(design["features"])
        if google.availability(design["features"], agent_id) is None:
            raise Refuse(
                "Google の接続が必要です。manage_agent の list で状態を確認してください"
            )
        if agent["paused"]:
            raise Refuse("一時停止中です。再開してから依頼してください")
        if any(t["agent_uid"] == agent["uid"] for t in busy):
            raise Refuse("このエージェントには未完了の依頼があります")
        if title is None and body is None:
            title, body = design["name"], design["purpose"]
        check_shape(title, body)
        check_text(title + " " + body)
        return accept(db, request_id, sig, kind, agent_id, title, body, agent=agent)


NO_AGENT = "エージェントが見つかりません。manage_agent の list で確認してください"


def check_shape(title, body):
    if (
        not title
        or not body
        or len(title) > 120
        or len(body) > 6000
        or len(title.splitlines()) != 1
        or not title.strip()
        or not body.strip()
    ):
        raise Refuse("依頼形式が不正です")


def accept(db, request_id, sig, kind, name, title, body, *, direct=True, agent=None):
    card = TASKS.accept(
        db, request_id=request_id, signature=sig, agent=name, title=title, body=body
    )
    db.execute(
        """insert into muse_requests(task,kind,direct,uid,definition)
           values(?,?,?,?,?)""",
        (
            card,
            kind,
            direct,
            agent["uid"] if agent else None,
            agent["definition"] if agent else None,
        ),
    )
    return card


def submit_existing(db, request_id, sig, kind, title, body, agent, direct):
    if not existing.exists(db, agent):
        raise Refuse(NO_AGENT)
    check_shape(title, body)
    (check_secrets if direct else check_text)(title + " " + body)
    if not policy.current.separate_queue(agent):
        check_capacity(pending(db))
    elif (
        sum(
            t["agent_uid"] is None
            and policy.current.separate_queue(t["agent"])
            and t["label"] in PENDING
            for t in snapshot(db)
        )
        >= policy.current.max_pending
    ):
        raise Refuse(
            f"既存エージェントへの未完了の依頼は{policy.current.max_pending}件までです"
        )
    return accept(db, request_id, sig, kind, agent, title, body, direct=direct)


def alert(uid, agent_id, title, text):
    """A failed request that carries the notice. The notifier reports it once."""
    request_id = f"signal/{uid}/-1"
    with transaction() as db:
        agent = db.execute("select * from muse_agents where uid=?", (uid,)).fetchone()
        if TASKS.find(db, request_id) or not agent:
            return
        card = accept(db, request_id, "", "alert", agent_id, title, "", agent=agent)
        TASKS.finish(db, card, "failed", text)


def cancel(db, ids, text):
    for key in ids:
        TASKS.finish(db, key, "cancelled", text)


def withdraw(db, uid, text):
    """Cancel what a deleted agent has not begun, and show none of its requests."""
    waiting = [
        t["id"]
        for t in requests(db)
        if t["agent_uid"] == uid and t["status"] == "queued"
    ]
    cancel(db, waiting, text)
    TASKS.hide(
        db,
        [
            row["task"]
            for row in db.execute(
                "select task from muse_requests where uid=? and kind!='alert'", (uid,)
            )
        ],
    )


def resume(key, answer):
    with transaction() as db:
        t = next((t for t in snapshot(db) if t["id"] == key), None)
        if not t or t["label"] != "返事待ち":
            raise Refuse("中継の返事待ちの依頼だけに回答できます")
        (check_secrets if t["direct"] and t["agent_uid"] is None else check_text)(
            answer
        )
        TASKS.reply(db, key, answer, turn=t["turn"])
    return "再開を受け付けました"


def same_access(design, current):
    return design["features"] == current["features"] and design.get(
        "epoch"
    ) == current.get("epoch")


def runnable(db, uid):
    if uid is None:
        return True
    row = db.execute(
        "select definition from muse_agents where uid=? and archived_at is null", (uid,)
    ).fetchone()
    if not row:
        return False
    design = json.loads(row[0])
    return google.availability(design["features"], design["agent_id"]) is not None
