"""Muse decisions around one turn. The core owns the queue and the runner."""

import json
import re
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from ..messages import Refuse
from ..plugins import Fail, Guard, Launch, Verdict, Wait
from . import cards, existing, google_auth, google_read, policy
from . import muse_profiles as profiles

GUARD = Path(__file__).resolve().with_name("google_guard.py")
# Where Hermes starts to expand a reference (agent/context_references.py). It attaches
# the profile's files to the message without any tool or hook.
REFERENCE = re.compile(r"(?<![\w/])@(?=(?:diff|staged)\b|[A-Za-z][\w-]*:)")
NOTE = (
    "※ 人の承認が必要などの理由で実行できなかった操作があります"
    "（この実行では承認できません）。内容を確認してください。\n\n"
)
FAILURES = {
    **google_auth.FAILURES,
    "repair": "担当の設定を確認できないため、依頼を開始できませんでした。"
    "一覧で要修復の表示が消えたら、依頼し直してください。解消しない場合は担当を作り直してください。",
    "changed": "担当の能力が変わりました。新しく依頼してください。",
    "startup": "エージェントを起動できませんでした。",
    "missing": "エージェントが見つかりません。",
    "waited": "定期ジョブが終わらないため始められませんでした。時間を置いて依頼し直してください。",
    "timeout": "時間切れ（1時間）で中断しました。途中まで実行された操作があるかもしれません。",
    "interrupted": "中継の停止などで中断しました。二重の実行を避けるため、自動ではやり直しません。"
    "途中まで実行された操作があるかもしれません。",
    "exit": "エージェントの実行が失敗しました。",
    "empty": "エージェントが回答を返しませんでした。",
    "no_session": "会話の識別子を受け取れなかったため、この質問に返事をして続きから再開することはできません。"
    "必要な情報を足して、新しく依頼してください。途中まで実行された操作があるかもしれません。",
}


MESSAGES = {
    **{
        k: FAILURES[k]
        for k in (
            "startup",
            "missing",
            "waited",
            "timeout",
            "interrupted",
            "exit",
            "empty",
            "no_session",
        )
    },
    "note": NOTE,
    "question": "回答が必要です。",
}


def request(key):
    # Read the original capabilities even on resume or after a restart.
    with cards.connect() as db:
        row = db.execute(
            "select uid,definition from muse_requests where task=?", (key,)
        ).fetchone()
    if row is None:
        return None, None
    uid, definition = row
    return uid, json.loads(definition) if definition else None


def existing_plan(turn):
    with cards.connect() as db:
        if not existing.exists(db, turn.agent):
            return Fail(FAILURES["missing"])
    return policy.current.existing_plan(turn, existing.workdir)


def muse_plan(turn, uid, design):
    with cards.connect() as db:
        agent = cards.agent_row(db, turn.agent)
        if agent["uid"] != uid or agent["paused"]:
            return Wait()
        try:
            home, native = profiles.binding(db, uid)
        except (profiles.Busy, profiles.Drift):
            return Wait()
        except (OSError, Refuse):
            return Fail(FAILURES["repair"])
        if native["stamp"] != profiles.stamp() or home.name != design["agent_id"]:
            return Wait()
        if not cards.same_access(design, json.loads(agent["definition"])):
            return Fail(FAILURES["changed"])
        if not cards.runnable(db, uid):
            return Wait()

    features = set(design["features"])
    try:
        profiles.check_features(features)
    except Refuse:
        return Fail(FAILURES["repair"])
    hooks = policy.current.hooks(features)
    servers = list(google_auth.servers(features))
    return Launch(
        args=("--accept-hooks",) if hooks else (),
        source_tool=False,
        cwd=home,
        guard=Guard(GUARD, {"agent": turn.agent, "servers": servers})
        if servers
        else None,
    )


@contextmanager
def prepare(turn):
    # No database connection spans the yield. The core must be able to commit
    # while both the start gate and the agent's claim are still held.
    with profiles.GATE:
        if not profiles.STARTED:
            yield Wait()
            return
        if not policy.current.allows(turn.agent):
            yield Fail(FAILURES["missing"])
            return
        uid, design = request(turn.id)
        if uid is None:
            yield existing_plan(turn)
        elif not profiles.claim(uid):
            yield Wait()
        else:
            try:
                yield muse_plan(turn, uid, design)
            finally:
                profiles.unclaim(uid)


def prompt(turn, text):
    if policy.current.protect_references(turn.agent) or request(turn.id)[0] is not None:
        return REFERENCE.sub("＠", text)
    return text


def judge(turn, result, verdict):
    _, design = request(turn.id)
    if not design:
        return verdict
    servers = google_auth.servers(design["features"])
    if servers:
        if result.guard:
            lost = sorted(set(result.detail.get("lost", ())) & servers.keys())
            if lost:
                google_auth.expire(turn.agent, lost)
            return Verdict("failed", FAILURES["google" if lost else "google_temporary"])
        if result.ended or result.exit:
            return Verdict("failed", FAILURES[result.ended or "exit"])
        if verdict.status != "failed":
            verdict = replace(verdict, text=google_read.plain(verdict.text))
    if (
        design.get("silent_if_unchanged")
        and verdict.status == "done"
        and (verdict.note + verdict.text).strip() == "変化なし"
    ):
        return replace(verdict, notify=False)
    return verdict
