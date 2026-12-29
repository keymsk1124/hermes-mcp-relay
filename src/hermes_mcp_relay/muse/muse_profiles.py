"""Provision only Muse-owned Hermes homes. No cloning, wrappers or gateway edits.

Every change is planned first: the caller commits the plan to the ledger, and only
then do these functions touch files. A plan is a plain dict, so a restart can finish
it (see agents.recover) instead of leaving files and ledger apart.
"""

import hashlib
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

from ..messages import Refuse
from . import google_auth, policy

ROOT = Path.home() / ".hermes"
PROFILES = ROOT / "profiles"
NATIVE = Path(__file__).resolve().with_name("native_runtime.py")
ARCHIVE = None  # set by cards.use()
DELETED = ".deleted"
LOG = logging.getLogger("relay.audit")
STARTED = False
GATE = threading.Lock()  # held to close the gate, and by the lane to start a turn
CAPABILITIES = {
    **google_auth.LABELS,
    "web": "公開ウェブの検索・取得",
    "memory": "専用メモ",
    "skills": "専用スキルの参照",
    "history": "専用の履歴検索",
    "shared": "共有記憶の参照（ウェブと併用不可）",
    "terminal": "ターミナル・ファイル操作（このMacでのコマンド実行）",
}
DEFAULT = ["web", "memory"]
PROMPT = (
    "定期実行です。承認された指示のとおりに実行してください。"
    "質問はせず、足りない点は「未確認」と書いてください。"
)
BAD = "管理台帳と専用プロファイルが一致しません。処理を停止しました"
BUSY = "このエージェントは別の処理中です。少し待って再試行してください"
REPAIR = "要修復です。設定が承認内容と一致せず、自動で直せませんでした。削除はできます"
PATH = os.defpath


class Busy(Refuse):
    """Another operation, or a running job, holds this profile for now."""


class Unavailable(Refuse):
    """Hermes could not run the operation. Try again later; nothing is wrong with the profile."""


class Drift(Refuse):
    """config.yaml differs from the approved bytes (a Hermes update rewrites it)."""


class Repair(Refuse):
    """Settled as unsafe to run. Only a delete is still allowed."""


def expressions(schedule):
    """One cron expression per clock. Handle short months with croniter's L."""
    if schedule == "none":
        return []
    if schedule.startswith("once "):
        return [
            datetime.fromisoformat(schedule[5:])
            .replace(tzinfo=ZoneInfo("Asia/Tokyo"))
            .isoformat()
        ]
    period, clocks = schedule.rsplit(" ", 1)
    suffix = ["* * *"]
    if period == "weekdays":
        suffix = ["* * 1-5"]
    if period.startswith("weekly"):
        suffix = ["* * " + period[7:]]
    if period.startswith("monthly"):
        day = int(period[8:])
        if day == 31:
            suffix = ["L * *"]
        elif day >= 29:
            suffix = [f"{day} 1,3,4,5,6,7,8,9,10,11,12 *", "L 2 *"]
        else:
            suffix = [f"{day} * *"]
    grouped = {}
    for clock in clocks.split(","):
        grouped.setdefault(int(clock[3:]), []).append(int(clock[:2]))
    return [
        f"{minute} {','.join(map(str, hours))} {expr}"
        for minute, hours in grouped.items()
        for expr in suffix
    ]


def runtime(home, env):
    run = subprocess.run(
        [
            str(policy.current.command or home / ".local/bin/hermes"),
            "--print-runtime-command",
        ],
        capture_output=True,
        check=True,
        env=env,
        timeout=15,
    )
    path = Path(json.loads(run.stdout)[0])
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError()
    return path


def cli(*args, timeout=60):
    """Run Hermes' own command against the real profiles, with no output."""
    if PROFILES != ROOT / "profiles":
        raise Refuse("開発用のコピーでは Hermes のプロファイルを操作できません")
    check_place()
    try:
        result = subprocess.run(
            [str(policy.current.command or Path.home() / ".local/bin/hermes"), *args],
            check=False,
            env={
                "HOME": str(Path.home()),
                "PATH": PATH,
                "LANG": "en_US.UTF-8",
                "HERMES_HOME": str(ROOT),
                "HERMES_DISABLE_LAZY_INSTALLS": "1",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except OSError, subprocess.SubprocessError:
        raise Unavailable("Hermes のコマンドを実行できませんでした") from None
    return result.returncode


def check_place():
    if not STARTED:
        raise Unavailable(
            "中継の起動処理がプロファイルの変更を許可するまでプロファイルは変更できません"
        )


def enable():
    """Allow profile changes and Hermes runs from serve startup.

    The plugin's start calls this after the core has bound its socket and locked
    the ledger, before agents.recover() and google_auth.listen()."""
    global STARTED
    STARTED = True


def disable():
    """Close the gate. A turn that the lane is starting right now begins first, and
    none after that. The wait is at most about 30 seconds, plus the start of one
    process: the ledger gives up after 15 (BUSY_TIMEOUT) for its write lock and after
    15 more for its commit. Never call this inside cards.transaction()."""
    global STARTED
    with GATE:
        STARTED = False


def hermes(spec, *, timeout=45):
    """Run one operation under the installed Hermes interpreter (native_runtime).

    The home is disposable and keyless: build, check and reset_history never read
    another profile's credentials."""
    root = Path.home()
    path = PATH
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / ".hermes/profiles" / spec["name"]
        home.mkdir(parents=True)
        env = {
            "HOME": tmp,
            "PATH": path,
            "LANG": "en_US.UTF-8",
            "HERMES_HOME": str(home),
            "HERMES_RUNTIME_DIR": str(ROOT / "tools"),
            "HERMES_INSTALL_STATE_DIR": tmp + "/state",
        }
        # Resolve the interpreter in the same disposable home as the build.
        # Point the launcher at the installed tools before its very first call.
        python = runtime(root, env)
        runner = subprocess.run(
            [
                str(python),
                "-I",
                str(NATIVE),
                str(ROOT / "hermes-agent"),
            ],
            check=False,
            env=env,
            cwd=tmp,
            text=True,
            input=json.dumps(spec),
            capture_output=True,
            timeout=timeout,
        )
        if runner.returncode:
            raise Unavailable("Hermes の予定・ツール・プラグイン検査に失敗しました")
    return json.loads(runner.stdout)


def build(name, features):
    """Use the installed parser and tool resolution, without any real profile keys."""
    spec = {
        "name": name,
        "verify": True,
        "features": features,
        "data": native_data(features),
    }
    if google_auth.needed(features):
        spec["client_id"] = google_auth.client()["client_id"]
    return hermes(spec, timeout=30)


def native_data(features):
    """Values passed to native_runtime so Hermes never imports this package."""
    check_features(features)
    return {
        "google_servers": {
            name: {"url": url, "scope": " ".join(sorted(scopes))}
            for name, (url, scopes) in google_auth.servers(features).items()
        },
        "callback": google_auth.CALLBACK,
        "extras": policy.current.extras(features),
        "model": policy.current.model,
    }


def stamp():
    """Both a relay template change and a Hermes update require regeneration."""
    repo = ROOT / "hermes-agent"
    parts = [policy.current.profile_version]
    try:
        head = (repo / ".git/HEAD").read_text().strip()
        parts.append(head)
        if head.startswith("ref: "):
            parts.append(commit_of(repo / ".git", head[5:]))
        info = (repo / "pyproject.toml").stat()
        parts.append(f"{info.st_size}:{info.st_mtime_ns}")
    except OSError:
        parts.append("unknown")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def commit_of(git, ref):
    """A branch is a loose file until git packs it into packed-refs."""
    try:
        return (git / ref).read_text().strip()
    except FileNotFoundError:
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0]
    return "unknown"


def available(name):
    """A free id: no folder, no reservation elsewhere, and no ledger holder."""
    p = PROFILES / name
    if (
        PROFILES.is_symlink()
        or p.exists()
        or p.is_symlink()
        or (PROFILES.parent / "profiles_run_elsewhere" / (name + ".json")).exists()
    ):
        raise Refuse("既存のプロファイル、別の場所で予約済みの識別子は使えません")


def unique_file(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise Refuse(BAD)
    return path


def proof(home, owner):
    """The home is the one Muse made: a real directory with our secret inside."""
    try:
        return (
            not PROFILES.is_symlink()
            and not home.is_symlink()
            and home.is_dir()
            and unique_file(home / ".muse-owner").read_text() == owner
        )
    except OSError, UnicodeError, Refuse:
        return False


def delete_proof(home, name, owner, inode=None):
    """Our owner file, or the one exception: Hermes' unfinished delete mark and the same folder."""
    if proof(home, owner):
        return True
    if inode is None or PROFILES.is_symlink() or home.is_symlink() or not home.is_dir():
        return False
    try:
        if os.path.lexists(home / ".muse-owner"):
            return False
        mark = PROFILES / DELETED / name
        if mark.is_symlink() or not mark.is_file():
            return False
        return mark.read_bytes() == b"incomplete\n" and home.stat().st_ino == inode
    except OSError:
        return False


DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LARGEST = 4 << 20  # no file Muse reads from a profile is anywhere near this


@contextmanager
def below(home, rel):
    """The descriptor of the directory that holds home/rel, and the file's name.

    Every directory from home down is opened without following a link, so a cron/
    that points into another profile is refused, never written through.
    Nothing below home is created here."""
    *folders, leaf = rel.split("/")
    fds = []
    try:
        try:
            if PROFILES.is_symlink() or home.parent != PROFILES:
                raise Refuse(BAD)
            fds.append(os.open(home, DIR))
            for folder in folders:
                fds.append(os.open(folder, DIR, dir_fd=fds[-1]))
        except OSError:
            raise Refuse(BAD) from None
        yield fds[-1], leaf
    finally:
        for fd in fds:
            os.close(fd)


def get(home, rel, *, private=False):
    """The bytes of a regular file inside a profile. Never follows a link; a file
    with a second name is refused, and so is one that others can read when private."""
    with below(home, rel) as (fd, leaf):
        try:
            handle = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        except OSError:
            raise Refuse(BAD) from None
        with os.fdopen(handle, "rb") as f:
            found = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(found.st_mode)
                or found.st_nlink != 1
                or (private and found.st_mode & 0o777 != 0o600)
            ):
                raise Refuse(BAD)
            data = f.read(LARGEST + 1)
            if len(data) > LARGEST:
                raise Refuse(BAD)
            return data


def put(home, rel, data, *, keep=False):
    """The one way to write inside a profile (config, SOUL.md, .env, memo, jobs...).

    The data goes to a new file beside the target and is renamed over it, so a reader
    never sees half a file. keep leaves an existing file alone. A target or a folder
    on the way that is a link, or not a plain file, is refused and nothing is written."""
    check_place()
    with below(home, rel) as (fd, leaf):
        try:
            found = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            found = None
        if found is not None:
            if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
                raise Refuse(BAD)
            if keep:
                return
        temp = f".{leaf}.{secrets.token_hex(4)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        out = os.open(temp, flags, 0o600, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.rename(temp, leaf, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass


def drop(home, rel):
    """Remove one file (or a link, which is only unlinked) inside a profile."""
    check_place()
    with below(home, rel) as (fd, leaf):
        try:
            os.unlink(leaf, dir_fd=fd)
        except FileNotFoundError:
            pass


def clear_google(home, servers, owner):
    """Invalidate consent first. Return the remaining Hermes files for removal."""
    if not servers:
        return []
    try:
        (home / "mcp-tokens").lstat()
    except FileNotFoundError:
        return []
    names = tuple(sorted({server + "." for server in servers}))
    for prefix in names:
        # The relay only renames approved to lost, never the reverse.
        for suffix in ("approved", "lost"):
            if not proof(home, owner):
                raise Refuse(BAD)
            drop(home, "mcp-tokens/" + prefix + suffix)
    with below(home, "mcp-tokens/") as (fd, _):
        return [
            "mcp-tokens/" + name
            for name in sorted(os.listdir(fd))
            if name.startswith(names) and not name.endswith(".refresh.lock")
        ]


def remove_google(home, servers, owner):
    for rel in clear_google(home, servers, owner):
        if not proof(home, owner):
            raise Refuse(BAD)
        drop(home, rel)


def binding(db, uid, *, owner_only=False, pausing=False):
    """The profile for a ledger row, or why it must not run. owner_only is the proof
    that the folder is ours, which is all a delete needs."""
    if db.execute("select 1 from muse_agent_ops where uid=?", (uid,)).fetchone():
        raise Busy(BUSY)
    return _profile(db, uid, owner_only=owner_only, pausing=pausing)


def _profile(db, uid, *, owner_only=False, pausing=False, pause_recovery=False):
    row = db.execute(
        """select p.*,a.agent_id,a.definition,a.version,a.paused from muse_native_profiles p
           join muse_agents a on p.uid=a.uid where p.uid=? and a.archived_at is null""",
        (uid,),
    ).fetchone()
    if (
        not row
        or not re.fullmatch("[a-z][a-z0-9-]{0,31}", row["agent_id"])
        or not re.fullmatch("muse-[a-f0-9]{24}", row["generation"])
    ):
        raise Refuse(BAD)
    p = PROFILES / row["agent_id"]
    # The folder's inode is not proof: a restore from backup changes it.
    if not proof(p, row["owner"]):
        raise Refuse(BAD)
    if owner_only:
        return p, row
    if row["state"] == "repair":
        raise Repair(REPAIR)
    try:
        keys = set(
            dotenv_values(
                stream=io.StringIO(get(p, ".env", private=True).decode()),
                interpolate=False,
            )
        )
        raw = get(p, "config.yaml")
    except UnicodeError, ValueError:
        raise Refuse(BAD) from None
    if (
        any(
            (p / sub).is_symlink() or not (p / sub).is_dir()
            for sub in ("cron", "skills", "memories")
        )
        # The gateway can mkdir an empty plugins/ on its maintenance pass.
        or (p / "plugins").is_symlink()
        or (
            (p / "plugins").exists()
            and (not (p / "plugins").is_dir() or any((p / "plugins").iterdir()))
        )
        or any(
            (p / sub).exists() or (p / sub).is_symlink()
            for sub in ("credentials", ".op.env")
        )
        or any(
            (p / sub).is_symlink()
            for sub in (
                "state.db",
                "cron/.jobs.lock",
                "memories/MEMORY.md",
                "mcp-tokens",
            )
        )
    ):
        raise Refuse(BAD)
    # Hermes rewrote config.yaml, or an interrupted change left the keys of another
    # set of capabilities. Both are put right from the approved design.
    # Check run permissions before reporting drift. Otherwise refresh could
    # attempt a repair when the model or an integration has been disabled.
    features = json.loads(row["definition"])["features"]
    if keys != key_names(features, pausing=pausing):
        raise Drift(BAD)
    if hashlib.sha256(raw).hexdigest() != row["config_hash"]:
        # Only a pause recovery may tolerate a Hermes-rewritten config, and
        # only while the current settings still permit its features.
        if not (pause_recovery and pausing):
            raise Drift(BAD)
        try:
            check_features(features)
        except Refuse:
            raise Drift(BAD) from None
    return p, row


def health(db, uid):
    """ok, busy, drift (a Hermes update rewrote config.yaml), repair, or broken."""
    if uid in INFLIGHT:
        return "busy"  # being settled or changed right now: files may be half-written
    try:
        binding(db, uid)
    except Busy:
        return "busy"
    except Drift:
        return "drift"
    except Repair:
        return "repair"
    except OSError, Refuse:
        return "broken"
    return "ok"


def check_features(features):
    if not policy.current.model:
        raise Refuse("専用エージェント用のモデルを設定してください")
    if google_auth.needed(features) and not google_auth.ORIGIN:
        raise Refuse(google_auth.UNAVAILABLE)
    if "shared" in features and not policy.current.shared:
        raise Refuse("共有記憶は設定されていません")
    if "terminal" in features and (
        google_auth.needed(features) or "shared" in features
    ):
        raise Refuse("ターミナル操作はGoogle・共有記憶の能力と併用できません")
    if (
        {"shared", "history"} & set(features)
        and {"web", "memory"} & set(features)
        and not policy.current.hooks(features)
    ):
        raise Refuse("この組み合わせには保護フックが必要です")


def key_names(features, *, pausing=False):
    if not pausing:
        check_features(features)
    return policy.current.key_names(features) | (
        {"RELAY_MCP_CLIENT_SECRET"} if google_auth.needed(features) else set()
    )


def credentials(features):
    lines = []
    for name in sorted(key_names(features)):
        value = (
            google_auth.client()["client_secret"]
            if name == "RELAY_MCP_CLIENT_SECRET"
            else policy.current.secret(name)
        )
        if not value or not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+", value):
            raise Refuse("必要な鍵を安全に準備できません")
        lines.append(f"{name}={value}\n")
    return "".join(lines)


def soul(data):
    return policy.current.soul(data)


# Plans -------------------------------------------------------------------------

INFLIGHT = set()
GUARD = threading.Lock()


def claim(uid):
    """Only one thread works on an agent's operation at a time."""
    with GUARD:
        if uid in INFLIGHT:
            return False
        INFLIGHT.add(uid)
        return True


def unclaim(uid):
    with GUARD:
        INFLIGHT.discard(uid)


def plan_of(action, data, made, *, old=None, reschedule, paused):
    """The file changes of one operation, as data. No keys are stored in a plan:
    credentials() supplies the .env when the plan is applied."""
    refresh = action in ("create", "update")
    generation = (
        old["generation"] if old is not None else "muse-" + secrets.token_hex(12)
    )
    edits = {}
    if refresh:
        edits = {
            "config.yaml": json.dumps(made["config"], indent=2),
            "profile.yaml": json.dumps(
                {"description": data["purpose"], "display_name": data["name"]},
                ensure_ascii=False,
            ),
            "SOUL.md": soul(data),
            ".env": None,
        }
    plan = {
        "op": "create" if action == "create" else "edit",
        "name": data["agent_id"],
        "features": data["features"],
        "edits": edits,
        "epoch": data.get("epoch"),
        "generation": generation,
        "owner": old["owner"] if old is not None else None,
        "hash": hashlib.sha256(edits["config.yaml"].encode()).hexdigest()
        if refresh
        else None,
        "stamp": stamp() if refresh else None,
    }
    if action == "create":
        plan.update(
            owner=secrets.token_hex(24),
        )
    if action == "create" or reschedule:
        plan["cron"] = {
            "expressions": expressions(data["schedule"]),
            "paused": bool(paused),
        }
    return plan


def check_pause_recovery(db, uid, plan):
    """Only the exact pending pause may finish without run permissions, or with a
    migrated config while those permissions remain."""
    _, row = _profile(db, uid, pausing=True, pause_recovery=True)
    data = json.loads(row["definition"])
    if not row["paused"] or row["agent_id"] != data["agent_id"]:
        raise Refuse(BAD)
    expected = plan_of("pause", data, None, old=row, reschedule=True, paused=True)
    expected["pause_version"] = row["version"]
    if plan != expected:
        raise Refuse(BAD)


def migrate_memory(home, epoch):
    # A single old note already is a Hermes entry. Preserve the original before
    # Hermes starts editing MEMORY.md. An epoch-specific note supersedes it.
    if epoch and not re.fullmatch("[0-9a-f]{32}", epoch):
        raise Refuse(BAD)
    marker = "memories/.native-" + (epoch or "initial")
    if (home / marker).exists():
        return
    target = "memories/MEMORY.md"
    if (home / target).exists():
        put(home, "memories/.before-native.md", get(home, target), keep=True)
    if epoch:
        source = f"memories/muse-{epoch}.md"
        if (home / source).exists():
            put(home, target, get(home, source))
        else:
            drop(home, target)
        if (home / "state.db").exists():
            unique_file(home / "state.db")
            hermes(
                {
                    "op": "reset_history",
                    "name": home.name,
                    "path": str(home),
                    "owner": get(home, ".muse-owner").decode(),
                    "epoch": epoch,
                }
            )
    put(home, marker, b"")


def write(home, plan):
    if "config.yaml" in plan["edits"]:
        migrate_memory(home, plan.get("epoch"))
    for rel, value in plan["edits"].items():
        if rel == ".env":
            value = credentials(plan["features"])
        put(home, rel, value.encode())


def ensure_dir(home, name):
    """Make one direct child directory of our home, never through a link."""
    check_place()
    fd = os.open(home, DIR)
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=fd)
        except FileExistsError:
            pass
        child = os.open(name, DIR, dir_fd=fd)
        os.close(child)
    except OSError:
        raise Refuse(BAD) from None
    finally:
        os.close(fd)


def past_once(expr):
    try:
        when = datetime.fromisoformat(expr)
    except ValueError:
        return False
    return when.timestamp() <= time.time()


def owned_jobs(home, name):
    cron = home / "cron"
    if cron.is_symlink() or not cron.is_dir():
        raise Refuse(BAD)
    if not os.path.lexists(cron / "jobs.json"):
        return []
    for attempt in range(2):
        try:
            document = json.loads(get(home, "cron/jobs.json"))
            listed = document["jobs"]
            if not isinstance(listed, list) or not all(
                isinstance(j, dict) for j in listed
            ):
                raise ValueError
            break
        except OSError, UnicodeError, ValueError, KeyError, TypeError, Refuse:
            # Hermes can replace jobs.json while it is read; try once more.
            if attempt:
                raise Refuse(BAD) from None
    return [
        job
        for job in listed
        if isinstance(job.get("id"), str) and job.get("name") == "Muse / " + name
    ]


def same_job(job, expr, paused):
    if bool(job.get("enabled", True)) != (not paused):
        return False
    schedule = job.get("schedule")
    if not isinstance(schedule, dict):
        return False
    if schedule.get("kind") == "once":
        try:
            return datetime.fromisoformat(
                schedule.get("run_at")
            ) == datetime.fromisoformat(expr)
        except TypeError, ValueError:
            return False
    return schedule.get("kind") == "cron" and schedule.get("expr") == expr


def apply_cron(home, name, cron, owner):
    owned = owned_jobs(home, name)
    remaining = list(owned)
    for expr in cron["expressions"]:
        match = next((j for j in remaining if same_job(j, expr, cron["paused"])), None)
        if match is not None:
            remaining.remove(match)
            continue
        if past_once(expr):
            continue
        if not proof(home, owner):
            raise Refuse(BAD)
        args = [
            "-p",
            name,
            "cron",
            "create",
            expr,
            PROMPT,
            "--name",
            "Muse / " + name,
            "--timezone",
            "Asia/Tokyo",
            "--catch-up",
            "on",
            "--deliver",
            "local",
        ]
        if cron["paused"]:
            args.append("--paused")
        if cli(*args, timeout=30) != 0:
            raise Unavailable("定期実行を設定できませんでした")
    for job in remaining:
        if not proof(home, owner):
            raise Refuse(BAD)
        if cli("-p", name, "cron", "remove", job["id"], timeout=30) != 0:
            raise Unavailable("定期実行を設定できませんでした")


def purge_once(name):
    try:
        if cli("profile", "purge-identity", name, timeout=30) != 0:
            LOG.warning("purge-identity failed for %s", name)
    except Refuse, Unavailable:
        LOG.warning("purge-identity failed for %s", name)


def clean_install(target):
    """Remove only what a killed profile install can leave before .muse-owner."""
    if PROFILES.is_symlink() or target.is_symlink() or not target.is_dir():
        return False
    try:
        entries = list(target.iterdir())
        for entry in entries:
            info = entry.lstat()
            if entry.name in ("config.yaml.lock", ".muse-owner"):
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or (entry.name == ".muse-owner" and info.st_size != 0)
                ):
                    return False
            elif not stat.S_ISDIR(info.st_mode) or any(entry.iterdir()):
                return False
        for entry in entries:
            if entry.name in ("config.yaml.lock", ".muse-owner"):
                entry.unlink()
            else:
                entry.rmdir()
        target.rmdir()
        return True
    except OSError:
        return False


def create(plan):
    check_place()
    name, owner = plan["name"], plan["owner"]
    target = PROFILES / name
    credentials(plan["features"])
    if (
        (target.exists() or target.is_symlink())
        and not proof(target, owner)
        and not clean_install(target)
    ):
        raise Refuse(BAD)
    if not (target.exists() or target.is_symlink()):
        available(name)
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / name
            stage.mkdir(mode=0o700)
            files = {
                ".muse-owner": owner,
                ".no-bundled-skills": "",
                "config.yaml": plan["edits"]["config.yaml"],
                "distribution.yaml": json.dumps(
                    {
                        "name": name,
                        "version": "1",
                        "distribution_owned": [
                            ".muse-owner",
                            ".no-bundled-skills",
                            "config.yaml",
                        ],
                    }
                ),
            }
            for rel, text in files.items():
                path = stage / rel
                path.write_text(text)
                path.chmod(0o600)
            cli("profile", "install", str(stage), "--name", name, "-y", timeout=120)
    if not proof(target, owner):
        if target.exists() or target.is_symlink():
            if clean_install(target):
                raise Unavailable("プロファイルを作成できませんでした")
            raise Refuse(BAD)
        raise Unavailable("プロファイルを作成できませんでした")
    drop(target, "distribution.yaml")
    try:
        os.chmod(target, 0o700)
    except OSError:
        raise Refuse(BAD) from None
    put(target, ".muse-owner", owner.encode())
    put(target, ".no-bundled-skills", b"")
    for folder in (
        "memories",
        "sessions",
        "skills",
        "logs",
        "plans",
        "workspace",
        "cron",
        "skins",
    ):
        ensure_dir(target, folder)
    write(target, plan)
    put(target, "cron/jobs.json", b'{"jobs": []}', keep=True)
    apply_cron(target, name, plan["cron"], owner)


def discard(plan):
    """Undo a refused create, but only the folder whose proof matches this plan."""
    name = plan["name"]
    home = PROFILES / name
    if not home.exists() and not home.is_symlink():
        return
    if not delete_proof(home, name, plan["owner"], plan.get("inode")):
        return
    code = cli("profile", "delete", name, "-y", timeout=120)
    if home.exists() or home.is_symlink():
        raise Unavailable("プロファイルを取り消せませんでした")
    if code != 0:
        purge_once(name)


def edit(plan):
    """Apply an edit plan. Safe to repeat: a restart runs it again from the ledger."""
    name = plan["name"]
    home = PROFILES / name
    if not proof(home, plan["owner"]):
        raise Refuse(BAD)
    remove_google(home, plan.get("remove_google", ()), plan["owner"])
    write(home, plan)
    if plan.get("cron"):
        apply_cron(home, name, plan["cron"], plan["owner"])


def execute(plan):
    return create(plan) if plan["op"] == "create" else edit(plan)


# Journal -------------------------------------------------------------------------


def begin(db, uid, op, stage, plan):
    try:
        db.execute(
            "insert into muse_agent_ops(uid,op,stage,plan,started) values(?,?,?,?,?)",
            (uid, op, stage, json.dumps(plan), int(time.time())),
        )
    except sqlite3.IntegrityError:
        raise Busy(BUSY) from None


def end(db, uid):
    db.execute("delete from muse_agent_ops where uid=?", (uid,))


# Config checks after a Hermes update -----------------------------------------------


def settle(name, owner, data, native):
    """Put the approved design and cron jobs back, as this Hermes would write them.

    `hermes update` migrates every profile's config.yaml, and a hand edit or an
    interrupted change can leave any file wrong. Nothing is compared: whenever the
    hash or Hermes changed, config.yaml, SOUL.md, profile.yaml and .env are written
    again from the ledger's design, and the result is read back through Hermes with
    the tool inventory, then the cron jobs are brought in line with the ledger's
    schedule and paused state. Returns (sha256 of config.yaml, install stamp) to
    record. Raises Busy or Unavailable to try again later, Repair when the result
    is not safe, or Refuse when the profile or cron jobs cannot be read or changed
    now."""
    home = PROFILES / name
    if not proof(home, owner):
        raise Refuse(BAD)
    made = build(name, data["features"])
    plan = plan_of(
        "update",
        data,
        made,
        old=native,
        reschedule=True,
        paused=bool(native["paused"]),
    )
    write(home, plan)
    try:
        disk = get(home, "config.yaml").decode()
    except UnicodeError, Refuse:
        raise Repair(REPAIR) from None
    result = hermes(
        {
            "op": "check",
            "name": name,
            "disk": disk,
            "expected": made["config"],
        },
        timeout=60,
    )
    if not (result["equal"] and result["inventory"]):
        raise Repair(REPAIR)
    apply_cron(home, name, plan["cron"], owner)
    return plan["hash"], plan["stamp"]


# Delete ------------------------------------------------------------------------------


def archive(uid, name, owner):
    """Export the profile to a private archive; the delete only proceeds after this."""
    home = PROFILES / name
    if not proof(home, owner):
        raise Refuse(BAD)
    try:
        ARCHIVE.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = ARCHIVE.lstat()
    except OSError as error:
        raise Unavailable(
            "控えの置き場所を作成できません（"
            + (error.strerror or type(error).__name__)
            + "）"
        ) from None
    if not stat.S_ISDIR(info.st_mode):
        raise Unavailable("控えの置き場所がフォルダではありません")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise Unavailable("控えの置き場所の権限が不正です")
    temp = ARCHIVE / f".{uid}-{name}.{secrets.token_hex(4)}.tar.gz"
    try:
        if not proof(home, owner):
            raise Refuse(BAD)
        code = cli("profile", "export", name, "-o", str(temp), timeout=60)
        if code != 0 or temp.is_symlink() or not temp.is_file():
            raise Unavailable("プロファイルの控えを作成できませんでした")
        os.chmod(temp, 0o600)
        final = ARCHIVE / f"{uid}-{name}.tar.gz"
        if final.exists() or final.is_symlink():
            stamp = int(time.time())
            final = ARCHIVE / f"{uid}-{name}-{stamp}.tar.gz"
            while final.exists() or final.is_symlink():
                stamp += 1
                final = ARCHIVE / f"{uid}-{name}-{stamp}.tar.gz"
        os.rename(temp, final)
        return final
    finally:
        if temp.is_symlink() or temp.is_file():
            temp.unlink(missing_ok=True)


def delete(name, owner, inode=None):
    """Delete the folder with Hermes; complete when the folder is gone."""
    home = PROFILES / name
    if not home.exists() and not home.is_symlink():
        return True
    if not delete_proof(home, name, owner, inode):
        raise Refuse(BAD)
    code = cli("profile", "delete", name, "-y", timeout=120)
    if home.exists() or home.is_symlink():
        raise Unavailable("プロファイルを削除できませんでした")
    if code != 0:
        purge_once(name)
    return True
