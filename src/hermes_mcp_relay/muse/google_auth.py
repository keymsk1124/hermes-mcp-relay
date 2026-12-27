"""Google login through Hermes' standard MCP client. No token lives in the relay."""

import atexit
import hashlib
import hmac
import html
import http.client
import json
import os
import queue
import re
import secrets
import signal
import stat
import subprocess
import threading
import time
from contextlib import closing, suppress
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from ..messages import Refuse
from . import policy

ROOT = None  # set by cards.use()
PORT = 18770
PREFIX = "/hermes-google"
ORIGIN = ""
CALLBACK = ORIGIN + PREFIX + "/callback"
LOGIN_PORT = 18771
LOGIN_TIMEOUT = 300
HOME = Path.home()
HERMES = HOME / ".local/bin/hermes"
MCP = {
    "gmail_read": (
        "gmail",
        "https://gmailmcp.googleapis.com/mcp/v1",
        "https://www.googleapis.com/auth/gmail.readonly",
    ),
    "calendar_read": (
        "calendar",
        "https://calendarmcp.googleapis.com/mcp/v1",
        (
            "https://www.googleapis.com/auth/calendar.calendarlist.readonly "
            "https://www.googleapis.com/auth/calendar.events.readonly"
        ),
    ),
    "drive_read": (
        "drive",
        "https://drivemcp.googleapis.com/mcp/v1",
        "https://www.googleapis.com/auth/drive.readonly",
    ),
    "drive_write": (
        "drive",
        "https://drivemcp.googleapis.com/mcp/v1self",
        "https://www.googleapis.com/auth/drive",
    ),
}
LABELS = {
    "gmail_read": "Gmail を読む",
    "calendar_read": "Google カレンダーを読む",
    "drive_read": "Google ドライブを読む",
    "drive_write": "Google ドライブを読み書き",
}
SCOPES = {key: frozenset(value[2].split()) for key, value in MCP.items()}
SERVERS = ("gmail", "calendar", "drive")
UNAVAILABLE = "Google の接続がまだ準備されていません"
RECONNECT = (
    "Google の再接続が必要です。manage_agent の list で接続リンクを確認してください。"
)
EXPIRED = "リンクが無効か期限切れです。Muse で接続リンクを再発行してください。"
FAILED = "Google に接続できませんでした。Muse で接続リンクを再発行してください。"


FAILURES = {
    "google": RECONNECT,
    "google_temporary": "Google に接続できないか、読み取りの道具を使えませんでした。通信状況や Google 側の一時的な障害を確認し、時間を置いて再依頼してください。",
}


def check_origin(value):
    if not isinstance(value, str) or not value:
        raise ValueError("plugins.settings")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("plugins.settings") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or value != value.lower()
        or not re.fullmatch(r"[A-Za-z0-9.\[\]:_-]+", parsed.netloc)
        or parsed.path
        or parsed.query
        or parsed.fragment
        or port in (0, 443)
    ):
        raise ValueError("plugins.settings")
    host = parsed.hostname
    host_part = f"[{host}]" if ":" in host else host
    expected = "https://" + host_part + (f":{port}" if port is not None else "")
    if value != expected:
        raise ValueError("plugins.settings")
    return value


def configure(origin):
    global ORIGIN, CALLBACK
    ORIGIN = check_origin(origin)
    CALLBACK = ORIGIN + PREFIX + "/callback"


def needed(features):
    return LABELS.keys() & set(features)


def servers(features):
    """One entry per actual server. drive_write includes drive_read, so the wider
    drive connection replaces the read-only one rather than adding a second server."""
    found = {}
    for feature, (name, url, scope) in MCP.items():
        if feature not in features:
            continue
        if name == "drive" and feature == "drive_read" and "drive_write" in features:
            continue
        found[name] = (url, frozenset(scope.split()))
    return found


def removed(old_features, features):
    """Servers whose connection can no longer be reused after an update."""
    old, new = servers(old_features), servers(features)
    return sorted(name for name, spec in old.items() if new.get(name) != spec)


def service_label(server, features):
    if server == "drive" and "drive_write" in features:
        return LABELS["drive_write"]
    for feature, (name, _, _) in MCP.items():
        if name == server and feature in features:
            return LABELS[feature]
    raise KeyError(server)


def short_label(server, features):
    if server == "drive" and "drive_write" in features:
        return "Google ドライブの読み書き"
    return service_label(server, features).removesuffix("を読む")


def check_dir():
    info = ROOT.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.getuid()
    ):
        raise Refuse(UNAVAILABLE)


def read(name):
    check_dir()
    fd = os.open(ROOT / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 65536
        ):
            raise Refuse(UNAVAILABLE)
        return json.load(f)


def client():
    if not ORIGIN:
        raise Refuse(UNAVAILABLE)
    try:
        web = read("client-mcp.json")["web"]
        keys = {key: web[key] for key in ("client_id", "client_secret")}
        if (
            all(isinstance(v, str) and v.strip() for v in keys.values())
            and isinstance(web["redirect_uris"], list)
            and CALLBACK in web["redirect_uris"]
        ):
            return keys
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise Refuse(UNAVAILABLE)


def expire(agent_id, names):
    """A late run cannot restore consent after removal or revocation."""
    from . import muse_profiles as profiles

    profiles.check_place()
    home = profiles.PROFILES / agent_id
    if not (home / "mcp-tokens").is_dir():
        return
    with profiles.below(home, "mcp-tokens/") as (fd, _):
        for name in set(names):
            with suppress(FileNotFoundError):
                os.rename(
                    name + ".approved", name + ".lost", src_dir_fd=fd, dst_dir_fd=fd
                )


def status(features, agent_id):
    """Return the pending state, missing services and latest consent time."""
    from . import muse_profiles as profiles

    required = servers(features)
    if not required:
        return {}, set(), 0
    home = profiles.PROFILES / agent_id
    missing, reconnect, since = set(), False, 0
    try:
        client()
        folder = home / "mcp-tokens"
        if folder.is_symlink() or home.is_symlink():
            raise Refuse(UNAVAILABLE)
        for name in required:
            marker = folder / (name + ".approved")
            token = marker.with_suffix(".json")
            lost = marker.with_suffix(".lost").is_file()
            present = marker.is_file()
            if not lost and present and token.is_file():
                profiles.unique_file(token)
                since = max(
                    since, float(profiles.get(home, "mcp-tokens/" + marker.name))
                )
            else:
                missing.add(name)
                reconnect |= lost or present
    except (OSError, ValueError, Refuse):
        return attention("needs_google", UNAVAILABLE), set(), None
    if not missing:
        return {}, set(), since
    if reconnect:
        return attention("needs_reconnect", RECONNECT), missing, None
    return {"status": "needs_google"}, missing, None


def attention(state, message):
    return {"status": state, "attention": {"state": state, "message": message}}


def connection(features, agent_id):
    return status(features, agent_id)[:2]


def availability(features, agent_id):
    return status(features, agent_id)[2]


# A ticket is consumed only by POST /start. The resulting browser-bound flow is
# consumed separately by GET /callback. Neither survives a relay restart.
GUARD = threading.Lock()
TICKETS = {}
FLOWS = {}


def stop_process(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


def drop(state_key, flow):
    timer = flow.get("timer")
    if timer is not None:
        timer.cancel()
    stop_process(flow.get("proc"))
    FLOWS.pop(state_key, None)


def expire_flow(state_key):
    with GUARD:
        flow = FLOWS.get(state_key)
        if flow is not None:
            drop(state_key, flow)


def cancel(uid=None):
    """Caller holds GUARD, including across ledger commits that change a profile."""
    for key, flow in list(FLOWS.items()):
        if uid is None or flow["uid"] == uid:
            drop(key, flow)
    if uid is None:
        TICKETS.clear()
    else:
        TICKETS.pop(uid, None)


def stop():
    with GUARD:
        cancel()


atexit.register(stop)


def prune():
    now = time.time()
    for key, item in list(TICKETS.items()):
        if item["expires"] <= now:
            del TICKETS[key]
    for state_key, flow in list(FLOWS.items()):
        if flow["expires"] <= now:
            drop(state_key, flow)


def ticket(uid, version, features, missing):
    item = TICKETS.get(uid)
    if not item or item["version"] != version or item["server"] not in missing:
        item = TICKETS[uid] = {
            "uid": uid,
            "version": version,
            "features": needed(features),
            "server": next(key for key in SERVERS if key in missing),
            "ticket": secrets.token_urlsafe(32),
            "expires": int(time.time()) + 1800,
        }
    return item


def describe(row, result, *, replace=False):
    from . import cards

    with GUARD:
        # Changes are committed under GUARD. Look again here, so that a link for an
        # older version never replaces the one for the current version.
        with cards.connect() as db:
            row = (
                db.execute(
                    "select * from muse_agents where uid=? and archived_at is null",
                    (row["uid"],),
                ).fetchone()
                or row
            )
        design = json.loads(row["definition"])
        features = design["features"]
        if not needed(features):
            if replace:
                raise Refuse("Google を読む能力がありません")
            return result
        prune()
        pending, missing = connection(features, design["agent_id"])
        if not pending:
            if replace:
                raise Refuse("必要な Google の権限は接続済みです")
            return result
        result = result | pending
        if row["paused"]:
            result["paused"] = True
        if not missing:
            if replace:
                raise Refuse(pending["attention"]["message"])
            return result
        uid = row["uid"]
        if replace:
            cancel(uid)
        item = ticket(uid, row["version"], features, missing)
        return dict(
            result,
            connect={
                "url": ORIGIN
                + PREFIX
                + "/start?"
                + urlencode({"link": item["ticket"]}),
                "expires_at": datetime.fromtimestamp(
                    item["expires"], ZoneInfo("Asia/Tokyo")
                ).isoformat(),
                "needs": [service_label(k, features) for k in SERVERS if k in missing],
            },
        )


def revoke_token(token):
    with closing(
        http.client.HTTPSConnection("oauth2.googleapis.com", timeout=15)
    ) as conn:
        conn.request(
            "POST",
            "/revoke",
            urlencode({"token": token}).encode(),
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        response = conn.getresponse()
        response.read(65537)
        return response.status == 200


def revoke():
    """Invalidate all owned consent before contacting Google or removing keys."""
    from . import cards
    from . import muse_profiles as profiles

    with GUARD:
        cancel()
        files, incomplete = [], False
        with cards.connect() as db:
            rows = db.execute(
                """select agent_id, owner from muse_agents
                   join muse_native_profiles using(uid)
                   where archived_at is null or uid in (select uid from muse_agent_ops)"""
            ).fetchall()
        for name, owner in rows:
            home = profiles.PROFILES / name
            if (
                not policy.current.allows(name)
                or name in policy.current.reserved
                or not profiles.proof(home, owner)
            ):
                continue
            try:
                files.extend(
                    (home, rel, owner)
                    for rel in profiles.clear_google(home, SERVERS, owner)
                )
            except (OSError, Refuse):
                incomplete = True
        remote = "unconfirmed" if incomplete else "not_connected"
        keys = {f"mcp-tokens/{name}.json" for name in SERVERS}
        for home, rel, owner in files:
            if rel not in keys:
                continue
            if not profiles.proof(home, owner):
                continue
            remote = "unconfirmed"
            try:
                data = json.loads(profiles.get(home, rel))
                if not isinstance(data, dict):
                    continue
                token = data.get("refresh_token") or data.get("access_token")
                if isinstance(token, str) and token and revoke_token(token):
                    remote = "revoked"
                    break
            except (OSError, Refuse, http.client.HTTPException, ValueError):
                continue
        for home, rel, owner in files:
            if not home.exists() and not home.is_symlink():
                continue
            if not profiles.proof(home, owner):
                if not home.exists() and not home.is_symlink():
                    continue
                incomplete = True
                continue
            try:
                profiles.drop(home, rel)
            except (OSError, Refuse):
                if not home.exists() and not home.is_symlink():
                    continue
                incomplete = True
    message = (
        "手元の許可を消去できませんでした。権限を確認し、revoke_google を再実行してください。"
        if incomplete
        else "手元の許可を消去しました。Google を使う全担当が再接続まで停止します。"
    )
    if remote == "unconfirmed":
        message += "Google 側の取り消しは確認できません。Google アカウントで接続を解除してください。"
    return {
        "action": "revoke_google",
        "affected": "all_google_agents",
        "remote": remote,
        "message": message,
    }


def approved(item):
    from . import cards
    from . import muse_profiles as profiles

    with cards.connect() as db:
        home, row = profiles.binding(db, item["uid"])
        design = json.loads(row["definition"])
        if (
            item["uid"] in profiles.INFLIGHT
            or home.name != design["agent_id"]
            or needed(design["features"]) != item["features"]
            or row["version"] != item["version"]
            or item["server"] not in servers(design["features"])
        ):
            raise Refuse(EXPIRED)
    return design


def command(agent_id, server_name):
    return [str(HERMES), "-p", agent_id, "mcp", "login", server_name]


def authorization_url(url, server, features, client_id):
    if not url.startswith("https://accounts.google.com/"):
        raise Refuse(FAILED)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "accounts.google.com":
        raise Refuse(FAILED)
    params = parse_qs(parsed.query)

    def one(name):
        return params.get(name, [""])[0]

    if one("redirect_uri") != CALLBACK:
        raise Refuse(FAILED)
    required = servers(features)
    if server not in required or set(one("scope").split()) != required[server][1]:
        raise Refuse(FAILED)
    if one("client_id") != client_id:
        raise Refuse(FAILED)
    state_key = one("state")
    if not state_key or len(state_key) > 512:
        raise Refuse(FAILED)
    return state_key


def read_url(proc, timeout=20):
    lines = queue.Queue()

    def pump():
        try:
            with proc.stderr:
                for line in proc.stderr:
                    lines.put(line)
        except (OSError, ValueError):
            pass
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    deadline = time.monotonic() + timeout
    while True:
        rest = deadline - time.monotonic()
        if rest <= 0:
            return ""
        try:
            line = lines.get(timeout=rest)
        except queue.Empty:
            return ""
        if line is None:
            return ""
        value = line.strip()
        if value.startswith("https://accounts.google.com/"):
            return value


def start(ticket_value, *, consume=False):
    from . import muse_profiles as profiles

    with GUARD:
        prune()
        item = next(
            (
                v
                for v in TICKETS.values()
                if hmac.compare_digest(v["ticket"], ticket_value)
            ),
            None,
        )
        if not item:
            raise Refuse(EXPIRED)
        uid = item["uid"]
        design = approved(item)
        features = design["features"]
        required = servers(features)
        pending, missing = connection(features, design["agent_id"])
        if not required or not pending:
            raise Refuse("接続済みです。Muse で状態を確認してください。")
        if not missing:
            raise Refuse(pending["attention"]["message"])

        def labels(group):
            return (
                "、".join(service_label(k, features) for k in SERVERS if k in group)
                or "なし"
            )

        if not consume:
            return (
                f"<h1>{html.escape(design['name'])} の接続</h1>"
                f"<p>この担当の権限　{labels(required)}</p>"
                f"<p>接続済み　{labels(required.keys() - missing)}</p>"
                "<p>読み取った内容は回答を作るためにモデル提供元にも渡ります。</p>"
                f'<form method="post" action="{PREFIX}/start">'
                f'<input type="hidden" name="link" value="{html.escape(ticket_value)}">'
                '<button type="submit">Google で許可する</button></form>'
            )
        del TICKETS[uid]
        server = item["server"]
        if server not in missing:
            raise Refuse(EXPIRED)
        # A replacement key must not activate an old marker before the last check.
        expire(design["agent_id"], [server])
        home = profiles.PROFILES / design["agent_id"]
        if (home / "mcp-tokens").is_dir():
            profiles.drop(home, f"mcp-tokens/{server}.json")
        for key, flow in list(FLOWS.items()):
            drop(key, flow)

        try:
            proc = subprocess.Popen(
                command(design["agent_id"], server),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                # Hermes opens the page on this Mac too unless it sees a remote
                # shell. The person signing in may be holding an iPhone.
                env={
                    "HOME": str(HOME),
                    "LANG": "en_US.UTF-8",
                    "SSH_CLIENT": "relay",
                },
            )
        except OSError:
            raise Refuse(FAILED) from None
        url = read_url(proc)
        try:
            state_key = authorization_url(url, server, features, client()["client_id"])
        except Exception:
            stop_process(proc)
            raise
        cookie = secrets.token_urlsafe(32)
        flow = {
            **item,
            "name": design["agent_id"],
            "cookie": cookie,
            "expires": time.time() + LOGIN_TIMEOUT,
            "proc": proc,
        }
        timer = threading.Timer(LOGIN_TIMEOUT, expire_flow, args=(state_key,))
        timer.daemon = True
        flow["timer"] = timer
        FLOWS[state_key] = flow
        timer.start()
        return (
            url,
            f"__Secure-hermes-{uid}={cookie}; Path={PREFIX}/callback; Max-Age={LOGIN_TIMEOUT}; Secure; HttpOnly; SameSite=Lax",
        )


def callback(state_key, code, cookie, iss=""):
    with GUARD:
        prune()
        flow = FLOWS.get(state_key)
        if not flow:
            raise Refuse(EXPIRED)
        value = SimpleCookie(cookie).get(f"__Secure-hermes-{flow['uid']}")
        if not value or not hmac.compare_digest(value.value, flow["cookie"]):
            raise Refuse(EXPIRED)
        if not code:
            drop(state_key, flow)
            raise Refuse(
                "接続を取りやめました。必要なときは Muse でリンクを再発行してください。"
            )
        try:
            return finish_login(flow, code, state_key, iss)
        except (OSError, http.client.HTTPException, subprocess.TimeoutExpired):
            raise Refuse(FAILED) from None
        finally:
            drop(state_key, flow)


def finish_login(flow, code, state_key, iss):
    from . import cards
    from . import muse_profiles as profiles

    approved(flow)
    with cards.connect() as db:
        _, row = profiles.binding(db, flow["uid"])
    owner = row["owner"]
    params = {"code": code, "state": state_key}
    if iss:
        params["iss"] = iss
    with closing(
        http.client.HTTPConnection("127.0.0.1", LOGIN_PORT, timeout=15)
    ) as conn:
        conn.request("GET", "/callback?" + urlencode(params))
        conn.getresponse().read(65536)
    home = profiles.PROFILES / flow["name"]
    server = flow["server"]
    prefix = "mcp-tokens/" + server
    # Hermes also exits with 0 when Google rejects the code, but saves no key then.
    if flow["proc"].wait(timeout=30) or not (home / (prefix + ".json")).exists():
        raise Refuse(FAILED)
    try:
        approved(flow)
        profiles.unique_file(home / (prefix + ".json"))
        profiles.put(home, prefix + ".approved", str(time.time()).encode())
        profiles.drop(home, prefix + ".lost")
    except Exception:
        try:
            profiles.remove_google(home, [server], owner)
        except Refuse:
            pass
        raise
    TICKETS.pop(flow["uid"], None)
    _, missing = connection(flow["features"], flow["name"])
    page = "<h1>Google に接続しました</h1>"
    if not missing:
        return page + "<p>Muse に戻ってください。一時停止中の担当は停止を続けます。</p>"
    item = ticket(flow["uid"], flow["version"], flow["features"], missing)
    label = short_label(item["server"], flow["features"])
    return (
        page + "<p>残りのサービスも続けて許可できます。</p>"
        f'<form method="post" action="{PREFIX}/start">'
        f'<input type="hidden" name="link" value="{item["ticket"]}">'
        f'<button type="submit">{label}を許可する</button></form>'
    )


def owner(headers):
    # Serve replaces this header for tailnet requests. Never bind this listener
    # to a network interface. Only the digest of the local login is pinned.
    logins = headers.get_all("Tailscale-User-Login", [])
    if len(logins) != 1 or not logins[0] or not logins[0].isascii():
        return False
    try:
        return hmac.compare_digest(
            hashlib.sha256(logins[0].encode()).hexdigest(), read("owner.json")
        )
    except (OSError, Refuse, TypeError, ValueError):
        return False


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass  # even malformed requests can contain a code or a state

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path not in (PREFIX + "/start", PREFIX + "/callback"):
            return self.unsupported()
        self.handle_page(path, query)

    def do_POST(self):
        if self.path != PREFIX + "/start":
            return self.unsupported()
        if (
            self.headers.get_all("Origin") != [ORIGIN]
            or self.headers.get_content_type() != "application/x-www-form-urlencoded"
            or self.headers.get("Transfer-Encoding")
            or len(self.headers.get_all("Content-Length", [])) != 1
        ):
            return self.respond(403, "接続画面から操作してください。")
        self.handle_page(self.path, None)

    def handle_page(self, path, query):
        if not owner(self.headers):
            return self.respond(
                403, "この Mac と同じ Tailscale アカウントで接続してください。"
            )
        posting = query is None
        try:
            if posting:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 256:
                    raise Refuse(EXPIRED)
                query = self.rfile.read(length).decode("ascii")
            args = parse_qs(query, max_num_fields=16, keep_blank_values=True)

            def one(name):
                values = args.get(name, [])
                return values[0] if len(values) == 1 else ""

            if posting:
                url, cookie = start(one("link"), consume=True)
                return self.respond(303, "", location=url, cookie=cookie)
            if path == PREFIX + "/start":
                page = start(one("link"))
            else:
                page = callback(
                    one("state"),
                    "" if "error" in args else one("code"),
                    self.headers.get("Cookie", ""),
                    one("iss"),
                )
        except Exception as error:  # noqa: BLE001
            message = FAILED
            if isinstance(error, Refuse):
                message = html.escape(str(error))
            return self.respond(400, message)
        self.respond(200, page, form=True)

    def respond(self, status, page, *, location=None, cookie=None, form=False):
        raw = (
            '<!doctype html><html lang="ja"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Muse の Google 接続</title><body>" + page + "</body></html>"
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self' https://accounts.google.com",
        )
        # no-referrer on the form itself would turn its POST Origin into null.
        # Never forward the ticket query, nor any referrer on the 303 to Google.
        self.send_header("Referrer-Policy", "strict-origin" if form else "no-referrer")
        if location:
            self.send_header("Location", location)
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(raw)

    def unsupported(self):
        self.send_error(404)

    do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = unsupported


class Listener(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass  # never log request data or exception text


def listen():
    listener = Listener(("127.0.0.1", PORT), Handler)
    threading.Thread(
        target=listener.serve_forever, daemon=True, name="google-connect"
    ).start()
    return listener
