"""Muse approvals, profiles and scheduled jobs."""

import calendar
import itertools
import json
import logging
import re
import secrets
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..messages import Refuse
from . import cards, existing, policy
from . import google_auth as google
from . import muse_profiles as profiles

JST = ZoneInfo("Asia/Tokyo")
WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
SETTLE_RETRY = 600  # seconds between attempts to repair a profile that did not settle
SETTLE_AGAIN = 30  # seconds before looking again when Hermes could not run
MOVED = "処理中に状態が変わりました。もう一度お試しください"
LOG = logging.getLogger("relay.audit")
NOT_HERE = (
    "Hermes の既存エージェントの定期ジョブは、中継から一時停止・再開・頻度変更・削除できません。"
    "Hermes で操作してください"
)
EXISTING_REFUSALS = {
    "pause": NOT_HERE,
    "resume": NOT_HERE,
    "schedule": NOT_HERE,
    "run": "run は Muse で作った担当の登録内容を実行する操作です。このエージェントには "
    "submit_task の agent_id を指定して依頼してください",
    "connect_google": "Hermes の既存エージェントの Google 接続は中継では扱いません",
}
INVALID = "日本時間で none、daily 08:00、weekdays 08:12,16:12、weekly mon,wed,fri 09:00、monthly 31 10:00、once 2027-01-15 10:00 の形式で指定してください"


def iso(stamp):
    return datetime.fromtimestamp(stamp, JST).isoformat() if stamp is not None else None


def next_time(schedule, after):
    """Strictly later than after. For short months use the last day."""
    if schedule == "none":
        return None
    if re.fullmatch(r"once [0-9]{4}-[0-9]{2}-[0-9]{2} " + CLOCK, schedule):
        try:
            stamp = int(
                datetime.fromisoformat(schedule[5:]).replace(tzinfo=JST).timestamp()
            )
        except ValueError:
            raise Refuse(INVALID) from None
        return stamp if stamp > after else None
    days = "|".join(WEEK)
    match = re.fullmatch(
        rf"(daily|weekdays|weekly (?:{days})(?:,(?:{days}))*|monthly (?:[1-9]|[12][0-9]|3[01])) ({CLOCK}(?:,{CLOCK}){{0,23}})",
        schedule,
    )
    if not match:
        raise Refuse(INVALID)
    period, times = match.groups()
    selected = None
    if period.startswith("weekly"):
        names = period[7:].split(",")
        if len(names) != len(set(names)):
            raise Refuse(INVALID)
        selected = {WEEK.index(name) for name in names}
    minutes = sorted(int(v[:2]) * 60 + int(v[3:]) for v in times.split(","))
    gaps = list(itertools.pairwise(minutes)) + [(minutes[-1], minutes[0] + 1440)]
    for a, b in gaps:
        across_day = b >= 1440
        consecutive = period == "daily" or period == "weekdays"
        if across_day and selected:
            consecutive = any((day + 1) % 7 in selected for day in selected)
        if b - a < 60 and (not across_day or consecutive):
            raise Refuse("定期実行の間隔は日をまたいでも1時間以上にしてください")
    start = datetime.fromtimestamp(after, JST).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    for n in range(32):
        day = start + timedelta(days=n)
        if period == "weekdays" and day.weekday() > 4:
            continue
        if selected and day.weekday() not in selected:
            continue
        if period.startswith("monthly") and day.day != min(
            int(period[8:]), calendar.monthrange(day.year, day.month)[1]
        ):
            continue
        for minute in minutes:
            stamp = int((day + timedelta(minutes=minute)).timestamp())
            if stamp > after:
                return stamp
    raise Refuse(INVALID)


def summary(data, paused, next_run):
    show = data.copy()
    features = show.pop("features")
    show.pop("epoch", None)
    return {
        **show,
        "status": "paused" if paused else "active",
        "next_run": next_run,
        "capabilities": [profiles.CAPABILITIES[f] for f in features] + ["完了・質問"],
    }


RESET = "Google の内容を持ち出せないよう、専用メモと過去の履歴を引き継ぎません。"
CANCEL = "Google の接続を待っている以下の依頼も取り消します。"


def validate(data, *, deleting=False):
    features = data.get("features")
    if (
        not isinstance(features, list)
        or any(k not in profiles.CAPABILITIES for k in features)
        or len(set(features)) != len(features)
    ):
        raise Refuse(
            "能力は web、memory、skills、history、shared、gmail_read、calendar_read、drive_read、drive_write から重複なく指定してください"
        )
    if not deleting:
        profiles.check_features(features)
    if google.needed(features) and not deleting:
        google.client()
    for key, limit in (("name", 80), ("purpose", 1000), ("instructions", 4000)):
        if not 0 < len(data.get(key, "")) <= limit:
            raise Refuse("表示名1〜80字、目的1〜1000字、指示1〜4000字が必要です")
    if len(data["name"].splitlines()) != 1 or data["name"] != data["name"].strip():
        raise Refuse("表示名は前後の空白や改行なしで指定してください")
    for field in ("agent_id", "name", "purpose", "instructions", "schedule"):
        cards.check_text(data[field])
        if "【" in data[field] or "】" in data[field]:
            raise Refuse("Muse で表示できるよう、隅付き括弧は［］に置き換えてください")
    cards.check_text(
        " ".join(data[k] for k in ("agent_id", "name", "purpose", "instructions"))
    )
    if type(data.get("silent_if_unchanged")) is not bool:
        raise Refuse("通知設定が不正です")


def available(db, agent_id):
    """A free id for a new Muse profile."""
    if db.execute(
        "select 1 from muse_agents where agent_id=? and archived_at is null",
        (agent_id,),
    ).fetchone():
        raise Refuse("使用中の識別子です")
    if db.execute(
        """select 1 from muse_agents a join muse_agent_ops o on o.uid=a.uid
           where a.agent_id=? and o.op='retire'""",
        (agent_id,),
    ).fetchone():
        raise Refuse("削除の後処理中です。完了してから同じ識別子で作成してください")
    profiles.available(agent_id)
    if policy.current.max_agents is not None and (
        db.execute(
            "select count(*) from muse_agents where archived_at is null"
        ).fetchone()[0]
        >= policy.current.max_agents
    ):
        raise Refuse(f"専用エージェントは{policy.current.max_agents}個までです")


@contextmanager
def operating(uid):
    """Own the agent's operation. The ledger journal makes the same promise across a
    restart; this keeps two threads of one process from sharing it."""
    if not profiles.claim(uid):
        raise profiles.Busy(profiles.BUSY)
    try:
        yield
    finally:
        profiles.unclaim(uid)


def propose(action, agent_id, request_id, changes):
    with cards.connect() as db:
        if existing.exists(db, agent_id):
            raise Refuse(
                "Hermes の既存エージェントは中継から作成・変更・削除できません。依頼は submit_task です"
            )
    cards.check_agent_id(agent_id)
    if action == "update":
        refresh(agent_id)
    req = cards.digest(request_id)
    signature = cards.digest(json.dumps([action, agent_id, changes], sort_keys=True))
    with cards.transaction() as db:
        now = int(time.time())
        row = db.execute("select * from muse_proposals where req=?", (req,)).fetchone()
        if row:
            if row["signature"] != signature:
                raise Refuse("同じrequest_idで内容が異なります")
            if row["confirmed"]:
                return json.loads(row["preview"])
            prior = json.loads(row["preview"])
            if not needs_confirm(prior):
                db.execute("delete from muse_proposals where id=?", (row["id"],))
            else:
                if row["expires"] <= now:
                    raise Refuse(
                        "案は期限切れまたは確定済みです。新しい request_id で change_agent を呼んでください"
                    )
                return prior | {"confirmation_required": True}
        uid = version = None
        paused = False
        if action == "create":
            available(db, agent_id)
            data = {
                "agent_id": agent_id,
                "schedule": "none",
                "silent_if_unchanged": False,
                "features": profiles.DEFAULT,
            }
        else:
            row = cards.agent_row(db, agent_id)
            # Any agent can be deleted while its proof of ownership holds, even
            # one that no longer passes the checks a run needs.
            profiles.binding(db, row["uid"], owner_only=action == "delete")
            uid, version = row["uid"], row["version"]
            paused = bool(row["paused"])
            data = json.loads(row["definition"])
            if (action == "delete" and changes) or (action == "update" and not changes):
                raise Refuse("削除では変更点を省き、変更では変更点を指定してください")
        old_google = google.needed(data["features"])
        old_schedule = data["schedule"]
        data.update(changes)
        if action != "delete":
            validate(data)
        stamp = next_time(data["schedule"], now)
        if (
            (action == "create" or data["schedule"] != old_schedule)
            and stamp is None
            and data["schedule"] != "none"
        ):
            raise Refuse("未来の日時を指定してください")
        if paused or action == "delete":
            stamp = None
        proposal_id = "p_" + secrets.token_hex(16)
        expires = now + 86400
        preview = {
            "proposal_id": proposal_id,
            "hermes_profile": True,
            "action": action,
            "expires_at": iso(expires),
            "summary": summary(data, paused, iso(stamp)),
        }
        if old_google and not google.needed(data["features"]):
            preview["summary"]["data_reset"] = RESET
            if google.availability(old_google, data["agent_id"]) is None:
                waiting = sorted(
                    t["id"]
                    for t in cards.snapshot(db)
                    if t["agent_uid"] == uid and t["label"] in ("待ち", "返事待ち")
                )
                if waiting:
                    preview["summary"]["cancel_tasks"] = waiting
                    preview["summary"]["cancellation"] = CANCEL
        db.execute(
            """insert into muse_proposals(id,req,signature,expires,uid,version,preview)
                      values(?,?,?,?,?,?,?)""",
            (proposal_id, req, signature, expires, uid, version, json.dumps(preview)),
        )
    if needs_confirm(preview):
        return preview | {"confirmation_required": True}
    return preview


def needs_confirm(preview):
    return preview["action"] == "delete" or "data_reset" in preview["summary"]


def change_agent(action, agent_id, request_id, changes):
    proposal = propose(action, agent_id, request_id, changes)
    if proposal.get("confirmation_required"):
        return proposal
    receipt = confirm(proposal["proposal_id"], request_id)
    if needs_confirm(proposal):
        return receipt
    return {**receipt, "summary": proposal["summary"]}


def decide(db, proposal_id, req):
    """Everything confirm must check, with no writes. It runs once before the
    Hermes build and again under the write lock, so a change made while the build
    ran is noticed (the step's key then differs)."""
    now = int(time.time())
    row = db.execute(
        "select * from muse_proposals where id=?", (proposal_id,)
    ).fetchone()
    if not row:
        raise Refuse("案が見つかりません")
    preview = json.loads(row["preview"])
    cards.check_agent_id(preview["summary"]["agent_id"])
    confirming = needs_confirm(preview)
    if row["confirmed"] and (row["confirmed"] == req or req == row["req"]):
        # Return the receipt only once the files agree with it.
        if (
            row["uid"] is not None
            and db.execute(
                "select 1 from muse_agent_ops where uid=? and op!='retire'",
                (row["uid"],),
            ).fetchone()
        ):
            raise profiles.Busy(profiles.BUSY)
        return {"receipt": json.loads(row["receipt"])}
    if req == row["req"]:
        if confirming:
            raise Refuse("確定には提案とは別のrequest_idを指定してください")
    elif not confirming:
        raise Refuse("確認の要らない依頼です。change_agent を使ってください")
    if row["confirmed"] or row["expires"] <= now:
        raise Refuse(
            "案は期限切れまたは確定済みです。新しい request_id で change_agent を呼んでください"
        )
    if db.execute("select 1 from muse_proposals where confirmed=?", (req,)).fetchone():
        raise Refuse("別の確定に使われたrequest_idです")
    action, data = preview["action"], preview["summary"]
    agent_id = data["agent_id"]
    status = data.pop("status")
    labels = data.pop("capabilities")
    names = {v: k for k, v in profiles.CAPABILITIES.items()}
    if (
        not labels
        or labels[-1] != "完了・質問"
        or any(k not in names for k in labels[:-1])
        or "hermes_profile" not in preview
    ):
        raise Refuse(
            "旧方式の案は使えません。新しい request_id で change_agent を呼んでください"
        )
    data["features"] = [names[k] for k in labels[:-1]]
    validate(data, deleting=action == "delete")
    reset = data.pop("data_reset", None)
    cancel = data.pop("cancel_tasks", [])
    cancellation = data.pop("cancellation", None)
    nxt = data.pop("next_run")
    stamp = int(datetime.fromisoformat(nxt).timestamp()) if nxt else None
    schedule_changed = action == "create"
    uid = native = active = None
    if action != "create":
        active = cards.agent_row(db, agent_id)
        _, native = profiles.binding(db, active["uid"], owner_only=action == "delete")
        uid = active["uid"]
        if uid != row["uid"] or active["version"] != row["version"]:
            raise Refuse(
                "案の作成後に状態が変わりました。新しい request_id で change_agent を呼んでください"
            )
        original = json.loads(active["definition"])
        if "epoch" in original:
            data["epoch"] = original["epoch"]
        if google.needed(original["features"]) and not google.needed(data["features"]):
            if reset != RESET:
                raise Refuse(
                    "引き継ぎの扱いを含む新しい案が必要です。新しい request_id で change_agent を呼んでください"
                )
            # The edit plan uses this epoch to reset memory and history once.
            data["epoch"] = proposal_id[2:]
        schedule_changed = data["schedule"] != original["schedule"]
    if schedule_changed and stamp is not None and stamp <= now:
        raise Refuse(
            "案の次回予定を過ぎました。新しい request_id で change_agent を呼んでください"
        )
    if action == "create":
        available(db, agent_id)
    elif (
        action == "update"
        and data["features"] != json.loads(active["definition"])["features"]
    ):
        pending = [
            t
            for t in cards.snapshot(db)
            if t["agent_uid"] == uid and t["label"] in cards.PENDING
        ]
        if cancel:
            if (
                reset != RESET
                or cancellation != CANCEL
                or google.needed(data["features"])
                or google.availability(original["features"], agent_id) is not None
                or sorted(t["id"] for t in pending) != cancel
                or any(t["label"] == "作業中" for t in pending)
            ):
                raise Refuse(
                    "接続状態または取り消し対象が変わりました。新しい request_id で change_agent を呼んでください"
                )
        elif pending:
            raise Refuse(
                "能力の変更は、未完了の依頼が終わってからもう一度お試しください"
            )
    elif action == "delete":
        if any(
            t["agent_uid"] == uid and t["label"] == "作業中" for t in cards.snapshot(db)
        ):
            raise Refuse("作業中です。終了後にもう一度確定してください")
        status = "archived"
    return {
        "action": action,
        "agent_id": agent_id,
        "uid": uid,
        "data": data,
        "status": status,
        "paused": status == "paused",
        "reschedule": schedule_changed,
        "cancel": cancel,
        "active": active,
        "native": native,
        "key": json.dumps(
            [action, agent_id, uid, row["version"], data, status, schedule_changed],
            sort_keys=True,
        ),
    }


def confirm(proposal_id, request_id):
    receipt = apply_confirmation(proposal_id, request_id)
    if receipt["action"] != "delete":
        with cards.connect() as db:
            row = db.execute(
                """select a.* from muse_agents a join muse_proposals p on a.uid=p.uid
                              where p.id=? and a.archived_at is null""",
                (proposal_id,),
            ).fetchone()
        if row:
            return google.describe(row, receipt)
    return receipt


def apply_confirmation(proposal_id, request_id):
    req = cards.digest(request_id)
    with cards.connect() as db:
        found = db.execute(
            "select preview from muse_proposals where id=?", (proposal_id,)
        ).fetchone()
    if found and json.loads(found["preview"])["action"] == "update":
        # A Hermes update since the proposal is put right first, then the change goes on.
        refresh(json.loads(found["preview"])["summary"]["agent_id"])
    for _ in range(3):
        with cards.transaction() as db:
            step = decide(db, proposal_id, req)
        if "receipt" in step:
            return step["receipt"]
        # Hermes builds take seconds. No lock is held, and the ledger is read again.
        made = None
        if step["action"] in ("create", "update"):
            made = profiles.build(step["data"]["agent_id"], step["data"]["features"])
        done = commit(proposal_id, req, step, made)
        if done is not None:
            return done
    raise Refuse(MOVED)


def commit(proposal_id, req, step, made):
    """Ledger first: the plan is committed, then the files change, then the journal
    row goes. A crash in between leaves the row, and agent_ops finishes the job."""
    uid = step["uid"]
    with ExitStack() as hold:
        if uid is not None:
            hold.enter_context(operating(uid))
        with google.GUARD:
            with cards.transaction() as db:
                again = decide(db, proposal_id, req)
                if "receipt" in again:
                    return again["receipt"]
                if again["key"] != step["key"]:
                    return None
                uid, plan, receipt = write_confirm(db, again, made, proposal_id, req)
                if step["uid"] is None:
                    hold.enter_context(operating(uid))
            google.cancel(uid)
        if plan["op"] == "retire":
            return receipt  # the recover thread exports and deletes the folder
        run(uid, plan)
        return receipt


def write_confirm(db, step, made, proposal_id, req):
    action, data, now = step["action"], step["data"], int(time.time())
    agent_id, uid = step["agent_id"], step["uid"]
    receipt = {"action": action, "agent_id": agent_id, "status": step["status"]}
    if action == "create":
        plan = profiles.plan_of(
            "create",
            data,
            made,
            reschedule=True,
            paused=step["paused"],
        )
        uid = db.execute(
            "insert into muse_agents(agent_id,definition) values(?,?)",
            (agent_id, json.dumps(data)),
        ).lastrowid
        db.execute(
            """insert into muse_native_profiles(uid,owner,inode,generation,config_hash,stamp)
               values(?,?,?,?,?,?)""",
            (uid, plan["owner"], 0, plan["generation"], plan["hash"], plan["stamp"]),
        )
    elif action == "delete":
        plan = {"op": "retire", "name": agent_id, "owner": step["native"]["owner"]}
        db.execute(
            "update muse_agents set archived_at=? where uid=?",
            (now, uid),
        )
        cards.withdraw(db, uid, "担当の削除により、この依頼を取り消しました。")
    else:
        active, native = step["active"], step["native"]
        if step["cancel"]:
            # Same ledger transaction as the approved change.
            cards.cancel(
                db,
                step["cancel"],
                "Google の能力を外す承認により、この依頼を取り消しました。",
            )
            receipt["cancelled_tasks"] = step["cancel"]
        plan = profiles.plan_of(
            "update",
            data,
            made,
            old=native,
            reschedule=step["reschedule"],
            paused=step["paused"],
        )
        previous = json.loads(active["definition"])["features"]
        plan["remove_google"] = google.removed(previous, data["features"])
        db.execute(
            "update muse_agents set definition=?,version=version+1 where uid=?",
            (json.dumps(data), uid),
        )
        db.execute(
            """update muse_native_profiles set config_hash=?,stamp=?,state='ok',note=''
               where uid=?""",
            (plan["hash"], plan["stamp"], uid),
        )
    db.execute(
        "update muse_proposals set confirmed=?,receipt=?,uid=? where id=?",
        (req, json.dumps(receipt), uid, proposal_id),
    )
    profiles.begin(
        db,
        uid,
        "retire" if action == "delete" else plan["op"],
        "export" if action == "delete" else "apply",
        plan,
    )
    return uid, plan, receipt


def run(uid, plan):
    """Apply a committed plan. If it fails, the journal row stays and agent_ops
    decides: try again later, or settle the ledger with what is on disk."""
    try:
        profiles.execute(plan)
        with cards.transaction() as db:
            done(db, uid, plan)
    except Exception as error:
        fail(uid, plan, error)
        raise


def done(db, uid, plan):
    if plan["op"] == "create":
        # Informational only: a restore from backup changes it, so it proves nothing.
        db.execute(
            "update muse_native_profiles set inode=? where uid=?",
            ((profiles.PROFILES / plan["name"]).stat().st_ino, uid),
        )
    profiles.end(db, uid)


def fail(uid, plan, error):
    """Decide without holding a ledger lock while Hermes removes a refused create."""
    if (
        isinstance(error, Refuse)
        and not isinstance(error, (profiles.Busy, profiles.Unavailable))
        and plan["op"] == "create"
    ):
        home = profiles.PROFILES / plan["name"]
        if (
            home.exists()
            and not home.is_symlink()
            and profiles.proof(home, plan["owner"])
        ):
            plan = {**plan, "abort": True, "inode": home.stat().st_ino}
            with cards.transaction() as db:
                db.execute(
                    "update muse_agent_ops set plan=? where uid=?",
                    (json.dumps(plan), uid),
                )
        try:
            profiles.discard(plan)
        except profiles.Unavailable:
            plan = {**plan, "abort": True}
            with cards.transaction() as db:
                db.execute(
                    "update muse_agent_ops set plan=?,attempts=attempts+1,due=? where uid=?",
                    (
                        json.dumps(plan),
                        int(time.time()) + 60,
                        uid,
                    ),
                )
            return
    with cards.transaction() as db:
        failed(db, uid, plan, error)


def failed(db, uid, plan, error):
    """A transient error is retried later. A refusal means the plan can never
    apply: undo a create, or mark the agent as needing repair."""
    row = db.execute("select * from muse_agent_ops where uid=?", (uid,)).fetchone()
    if not row:
        return
    if isinstance(error, Refuse) and not isinstance(
        error, (profiles.Busy, profiles.Unavailable)
    ):
        return abort(db, uid, plan, str(error))
    db.execute(
        "update muse_agent_ops set attempts=attempts+1,due=? where uid=?",
        (int(time.time()) + min(300, 5 * 2 ** min(row["attempts"], 6)), uid),
    )


def abort(db, uid, plan, note):
    if plan["op"] == "create":
        db.execute("delete from muse_native_profiles where uid=?", (uid,))
        db.execute("delete from muse_agents where uid=?", (uid,))
        db.execute(
            "update muse_proposals set confirmed=null,receipt=null,uid=null where uid=?",
            (uid,),
        )
    elif plan["op"] == "edit":
        db.execute(
            "update muse_native_profiles set state='repair',note=?,checked=? where uid=?",
            (note[:200], int(time.time()), uid),
        )
    profiles.end(db, uid)


def abort_retry(row, plan):
    uid = row["uid"]
    try:
        profiles.discard(plan)
    except profiles.Unavailable:
        return later(uid, 60)
    with cards.transaction() as db:
        return abort(db, uid, plan, "")


def listing(agent_id):
    """Muse's agents from the ledger and every other Hermes profile. One that cannot
    be read is reported as such; the rest are still listed."""
    # One state of the ledger for all of it. google.describe comes after, since it
    # takes google.GUARD.
    with cards.transaction() as db:
        others = existing.names(db)
        changing = {
            r[0] for r in db.execute("select uid from muse_agent_ops where op='create'")
        }
        if agent_id is None:
            rows = db.execute(
                "select * from muse_agents where archived_at is null"
            ).fetchall()
        elif agent_id in others:
            rows, others = [], [agent_id]
        else:
            rows, others = [cards.agent_row(db, agent_id)], []
            if rows[0]["uid"] in changing:
                raise profiles.Busy(profiles.BUSY)
        rows = [
            r
            for r in rows
            if r["uid"] not in changing and policy.current.allows(r["agent_id"])
        ]
        tasks = list(cards.snapshot(db))  # newest first
        notices = {}
        for r in rows:
            try:
                notices[r["uid"]] = attention(db, r)
            except Exception as error:  # noqa: BLE001
                notices[r["uid"]] = error
    latest = {}
    for t in tasks:
        key = t["agent_uid"] if t["agent_uid"] is not None else t["agent"]
        if key is not None and key not in latest:
            latest[key] = {
                "id": t["id"],
                "at": iso(t["created"]),
                "status": t["label"],
            }
    out = []
    for r in rows:
        try:
            out.append(muse_item(r, latest.get(r["uid"]), notices[r["uid"]]))
        except Exception as error:  # noqa: BLE001
            LOG.warning("list %s", type(error).__name__)
            out.append(
                {
                    "agent_id": r["agent_id"],
                    "type": "muse",
                    "status": "unreadable",
                    "attention": {
                        "state": "unreadable",
                        "message": "この担当の状態を読み取れませんでした。",
                    },
                }
            )
    running = {t["agent"] for t in tasks if t["label"] == "作業中"}
    for name in others:
        out.append(existing_item(name, latest.get(name), name in running))
    return {"agents": sorted(out, key=lambda item: item["agent_id"])}


def muse_item(row, last_run, notice):
    design = json.loads(row["definition"])
    jobs = existing.cron(row["agent_id"])
    next_run = min(
        (job["next_run"] for job in jobs if job.get("next_run")), default=None
    )
    item = {
        **summary(design, row["paused"], next_run),
        "type": "muse",
        "last_run": last_run,
        "cron": jobs,
    }
    item = google.describe(row, item)
    if item.get("status") in ("needs_google", "needs_reconnect"):
        item["next_run"] = None
    elif isinstance(notice, Exception):
        raise notice
    elif notice:
        item["attention"] = notice
    try:
        text = existing.description(row["agent_id"])
    except Exception:  # noqa: BLE001
        text = ""  # attention already says when the profile is not as approved
    item["description"] = text or design["purpose"]
    return item


def existing_item(name, last_run, running):
    item = {
        "agent_id": name,
        "type": "existing",
        "description": "",
        "status": "active",
        "last_run": last_run,
        "cron": [],
    }
    unread = []
    for field, read, file in (
        ("description", existing.description, "profile.yaml"),
        ("cron", existing.cron, "cron/jobs.json"),
    ):
        try:
            item[field] = read(name)
        except Exception as error:  # noqa: BLE001
            LOG.warning("list %s", type(error).__name__)
            unread.append(file)
    if running or (
        "cron/jobs.json" not in unread and item["cron"] and existing.cron_running(name)
    ):
        item["status"] = "running"
    if unread:
        item["attention"] = {
            "state": "unreadable",
            "message": "読み取れないファイルがあります：" + "、".join(unread),
        }
    return item


def attention(db, row):
    """Only present when something needs a person: a profile that cannot run."""
    state = profiles.health(db, row["uid"])
    if state in ("drift", "repair", "broken"):
        profile = db.execute(
            "select note from muse_native_profiles where uid=?", (row["uid"],)
        ).fetchone()
        if state == "drift" and profile and profile["note"]:
            return settle_attention(profile["note"])
        return {
            "state": "needs_repair",
            "message": "要修復："
            + {
                "drift": "設定が承認内容と一致するか自動で検査しています。",
                "repair": "設定が承認内容と一致せず、自動で直せませんでした。",
                "broken": "管理台帳と専用プロファイルが一致しません。",
            }[state]
            + "新しい依頼は止まっています。削除はできます。",
        }
    if state == "ok":
        profile = db.execute(
            "select note,stamp from muse_native_profiles where uid=?", (row["uid"],)
        ).fetchone()
        if profile and profile["note"] and profile["stamp"] != profiles.stamp():
            return settle_attention(profile["note"])
    return None


def settle_attention(note):
    return {
        "state": "needs_settle",
        "message": "Hermes の設定を更新できず、新しい依頼を始められない状態です。"
        "自動でやり直しているので、しばらく待ってから確認してください。"
        "理由：" + note,
    }


def manage(action, agent_id, schedule, request_id):
    if (action == "schedule") != (schedule is not None) or (action == "run") != (
        request_id is not None
    ):
        raise Refuse(
            "scheduleは頻度変更のときだけ、request_idは今すぐ実行のときだけ指定してください"
        )
    if action in ("revoke_google", "connect_google") and not google.ORIGIN:
        raise Refuse(google.UNAVAILABLE)
    if action == "revoke_google":
        if agent_id is not None:
            raise Refuse(
                "取り消しは Google を使う全エージェントが対象です。agent_id は指定できません"
            )
        return google.revoke()
    if agent_id is not None:
        with cards.connect() as db:
            found = existing.exists(db, agent_id)
            if (
                not found
                and not db.execute(
                    "select 1 from muse_agents where agent_id=? and archived_at is null",
                    (agent_id,),
                ).fetchone()
            ):
                raise Refuse(cards.NO_AGENT)
        if found:
            if action == "list":
                return listing(agent_id)
            raise Refuse(EXISTING_REFUSALS[action])
    if action == "connect_google":
        with cards.connect() as db:
            row = cards.active_agent(db, agent_id)
        return google.describe(row, {"agent_id": agent_id}, replace=True)
    if action != "list" or agent_id is not None:
        cards.check_agent_id(agent_id)
    if action == "run":
        return {"id": submit(policy.current.kind, None, None, request_id, agent_id)}
    if action == "list":
        return listing(agent_id)
    refresh(agent_id)
    with cards.connect() as db:
        uid = cards.agent_row(db, agent_id)["uid"]
    with operating(uid):
        return commit_manage(uid, action, agent_id, schedule)


def decide_manage(db, uid, action, agent_id, schedule):
    row = cards.agent_row(db, agent_id)
    if row["uid"] != uid:
        raise Refuse(MOVED)
    _, native = profiles.binding(db, uid, pausing=action == "pause")
    data = json.loads(row["definition"])
    if data["agent_id"] != agent_id:
        raise Refuse(profiles.BAD)
    paused = bool(row["paused"])
    now = int(time.time())
    schedule_changed = action == "schedule" and schedule != data["schedule"]
    if action == "pause" and not paused:
        paused = True
    elif action == "resume" and paused:
        cards.check_resume(db, row["uid"])
        paused = False
    elif schedule_changed:
        cards.check_text(schedule)
        data["schedule"] = schedule
    stamp = next_time(data["schedule"], now)
    if schedule_changed and stamp is None and data["schedule"] != "none":
        raise Refuse("未来の日時を指定してください")
    if paused:
        stamp = None
    result = {
        "agent_id": agent_id,
        "status": "paused" if paused else "active",
        "schedule": data["schedule"],
        "next_run": iso(stamp),
    }
    if google.ORIGIN:
        pending, _ = google.connection(data["features"], agent_id)
        if pending:
            result.update(pending, paused=paused, next_run=None)
    if paused == bool(row["paused"]) and not schedule_changed:
        return {"idle": result}
    return {
        "action": action,
        "uid": row["uid"],
        "native": native,
        "agent_id": agent_id,
        "data": data,
        "paused": paused,
        "result": result,
    }


def commit_manage(uid, action, agent_id, schedule):
    with google.GUARD:
        with cards.transaction() as db:
            step = decide_manage(db, uid, action, agent_id, schedule)
            if "idle" in step:
                return step["idle"]
            plan = profiles.plan_of(
                step["action"],
                step["data"],
                None,
                old=step["native"],
                reschedule=True,
                paused=step["paused"],
            )
            if action == "pause":
                # A schedule change on a paused profile also has cron.paused set.
                plan["pause_version"] = step["native"]["version"] + 1
            db.execute(
                """update muse_agents set definition=?,paused=?,version=version+1
                   where uid=?""",
                (json.dumps(step["data"]), step["paused"], uid),
            )
            profiles.begin(db, uid, "edit", "apply", plan)
        google.cancel(uid)
    run(uid, plan)
    return step["result"]


# Repair after a restart or a Hermes update -----------------------------------------


def submit(kind, title, body, request_id, agent_id=None):
    if agent_id is not None:
        refresh(agent_id)
    return cards.submit(kind, title, body, request_id, agent_id)


def recover(*, retire=True):
    """Finish what the journal says was begun. Called when the relay starts and
    again on its own thread."""
    with cards.connect() as db:
        rows = db.execute(
            "select uid from muse_agent_ops where due<=? order by started",
            (int(time.time()),),
        ).fetchall()
    for candidate in rows:
        uid = candidate["uid"]
        if not profiles.claim(uid):
            continue  # a request thread is on it
        row = None
        try:
            with cards.connect() as db:
                row = db.execute(
                    "select * from muse_agent_ops where uid=? and due<=?",
                    (uid, int(time.time())),
                ).fetchone()
            if not row or (row["op"] == "retire" and not retire):
                continue
            plan = json.loads(row["plan"])
            if not policy.current.allows(plan["name"]):
                continue
            if row["op"] == "edit" and "pause_version" in plan:
                cards.check_agent_id(plan["name"])
                with cards.connect() as db:
                    profiles.check_pause_recovery(db, uid, plan)
            elif row["op"] != "retire":
                profiles.check_features(plan["features"])
            resume(row)
        except Exception as error:  # noqa: BLE001
            LOG.warning(
                "recover %s %s",
                row["op"] if row is not None else "?",
                type(error).__name__,
            )
        finally:
            profiles.unclaim(uid)


def resume(row):
    uid, plan = row["uid"], json.loads(row["plan"])
    if row["op"] == "retire":
        return retire(row, plan)
    if plan.get("abort"):
        return abort_retry(row, plan)
    try:
        profiles.execute(plan)
    except Exception as error:  # noqa: BLE001
        return fail(uid, plan, error)
    with cards.transaction() as db:
        done(db, uid, plan)


def later(uid, seconds):
    with cards.transaction() as db:
        db.execute(
            "update muse_agent_ops set attempts=attempts+1,due=? where uid=?",
            (int(time.time()) + seconds, uid),
        )
        row = db.execute(
            "select attempts from muse_agent_ops where uid=?", (uid,)
        ).fetchone()
    return row["attempts"] if row else 0


def advance(uid, stage, plan):
    with cards.transaction() as db:
        db.execute(
            "update muse_agent_ops set stage=?,plan=? where uid=?",
            (stage, json.dumps(plan), uid),
        )


def retire(row, plan):
    """Export first, then delete with Hermes; each stage is safe to repeat."""
    uid, name, owner, stage = row["uid"], plan["name"], plan["owner"], row["stage"]
    try:
        if stage == "export":
            final = profiles.archive(uid, name, owner)
            home = profiles.PROFILES / name
            if not profiles.proof(home, owner):
                raise Refuse(profiles.BAD)
            plan["archive"] = final.name
            plan["inode"] = home.stat().st_ino
            stage = "delete"
            advance(uid, stage, plan)
        if stage == "delete":
            profiles.delete(name, owner, plan.get("inode"))
            with cards.transaction() as db:
                profiles.end(db, uid)
    except Exception as error:
        if isinstance(error, Refuse) and not isinstance(error, profiles.Unavailable):
            # Not ours any more. Do not move anything else, and do not loop.
            LOG.warning("retire refused %s", type(error).__name__)
            notify_retire(uid, name, "削除を中止しました", str(error))
            with cards.transaction() as db:
                profiles.end(db, uid)
            return
        unavailable = isinstance(error, profiles.Unavailable)
        attempts = later(uid, 120 if unavailable else 60)
        if attempts >= 4:
            reason = str(error) if unavailable else type(error).__name__
            notify_retire(uid, name, "削除を続けられません", reason)
        if not unavailable:
            raise


def notify_retire(uid, name, title, reason):
    with cards.connect() as db:
        row = db.execute(
            "select definition from muse_agents where uid=?", (uid,)
        ).fetchone()
    display = name
    if row:
        try:
            display = json.loads(row["definition"]).get("name") or name
        except ValueError:
            pass
    cards.alert(
        uid,
        name,
        title,
        f"担当「{display}」（{name}）の削除で問題が起きました。{reason}",
    )


def refresh(agent_id):
    """Put a drifted profile right before acting, so that a Hermes update never
    leaves an agent stuck until the next pass of the drive thread. An agent that
    is being worked on right now is busy, not broken."""
    if not policy.current.allows(agent_id):
        raise Refuse(cards.NO_AGENT)
    with cards.connect() as db:
        row = db.execute(
            """select a.uid,p.stamp from muse_agents a join muse_native_profiles p using(uid)
               where a.agent_id=? and a.archived_at is null""",
            (agent_id,),
        ).fetchone()
        if not row:
            return
        state = profiles.health(db, row["uid"])
    if state == "busy" and row["uid"] in profiles.INFLIGHT:
        raise profiles.Busy(profiles.BUSY)
    if state == "drift" or (state == "ok" and row["stamp"] != profiles.stamp()):
        settle_agent(row["uid"])


def settle_agent(uid):
    """Write one profile's approved design and cron jobs again, outside every lock
    but the ledger's short writes, and record ok, or repair with the reason."""
    if not profiles.claim(uid):
        return
    try:
        with cards.connect() as db:
            row = db.execute(
                """select p.*,a.agent_id,a.definition,a.paused
                   from muse_native_profiles p
                   join muse_agents a on a.uid=p.uid
                   where p.uid=? and a.archived_at is null
                   and not exists(select 1 from muse_agent_ops o where o.uid=p.uid)""",
                (uid,),
            ).fetchone()
        if not row:
            return
        if not policy.current.allows(row["agent_id"]):
            return
        digest = note = None
        try:
            digest, stamp = profiles.settle(
                row["agent_id"], row["owner"], json.loads(row["definition"]), row
            )
        except profiles.Busy:
            return
        except profiles.Unavailable as error:
            # Hermes could not run now (the failure may be only a cron command).
            # Leave the state unchanged and look again later.
            digest, note = False, str(error)
        except Refuse as error:
            note = str(error)
        with cards.transaction() as db:
            if digest:
                db.execute(
                    """update muse_native_profiles set config_hash=?,stamp=?,state='ok',
                       note='',checked=? where uid=?""",
                    (digest, stamp, int(time.time()), uid),
                )
            elif digest is False:
                db.execute(
                    "update muse_native_profiles set stamp='',checked=?,note=? where uid=?",
                    (int(time.time()), note[:200], uid),
                )
            else:
                db.execute(
                    "update muse_native_profiles set state='repair',note=?,checked=? where uid=?",
                    (note[:200], int(time.time()), uid),
                )
    finally:
        profiles.unclaim(uid)


def settle_all():
    """Notice a Hermes update: the config or the keys differ, or the install itself
    changed."""
    now, current = int(time.time()), profiles.stamp()
    with cards.connect() as db:
        rows = db.execute(
            """select a.agent_id,p.uid,p.state,p.checked,p.stamp from muse_native_profiles p
               join muse_agents a on a.uid=p.uid where a.archived_at is null
               and not exists(select 1 from muse_agent_ops o where o.uid=p.uid)"""
        ).fetchall()
        todo = []
        for r in rows:
            if not policy.current.allows(r["agent_id"]):
                continue
            state = profiles.health(db, r["uid"])
            wait = SETTLE_RETRY if state == "repair" else SETTLE_AGAIN
            if (
                state == "drift"
                or (state == "ok" and r["stamp"] != current)
                or state == "repair"
            ) and now - r["checked"] >= wait:
                todo.append(r["uid"])
    for uid in todo:
        settle_agent(uid)


def cycle():
    """One pass of the drive thread: repair settings."""
    try:
        settle_all()
    except Exception as error:  # noqa: BLE001
        LOG.warning("cycle settle_all %s", type(error).__name__)
