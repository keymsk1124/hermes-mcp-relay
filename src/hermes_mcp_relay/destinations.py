"""Built-in notification destination plugins. Never forward a POST on redirect."""

import base64
import hmac
import http.client
import ipaddress
import json
import re
import time
from contextlib import closing
from urllib.parse import urlsplit

from .plugins import Destination, Notice, Plugin

__all__ = [
    "Destination",
    "Notice",
    "Plugin",
    "apps_script",
    "endpoint",
    "request",
    "secret",
    "send_apps_script",
    "send_webhook",
    "webhook",
]

SCRIPT = "script.google.com"
CONTENT = "script.googleusercontent.com"
URL = re.compile(r"https://script\.google\.com/macros/s/[a-zA-Z0-9_-]+/exec")
IDENTIFIER = re.compile(r"t_[a-f0-9]{6,32}|job-[a-f0-9]{12}")


def request(host, method, target, body=None):
    with closing(http.client.HTTPSConnection(host, timeout=15)) as conn:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, target, body=body, headers=headers)
        r = conn.getresponse()
        return r.status, r.getheader("Location"), r.read(4097)


def send_apps_script(url, key, identifier, event, once):
    if (
        not URL.fullmatch(url)
        or not key
        or not IDENTIFIER.fullmatch(identifier)
        or event not in ("done", "question", "failed")
        or not re.fullmatch("[a-f0-9]{32}", once)
    ):
        return "format"
    payload = json.dumps(
        {"key": key, "id": identifier, "event": event, "once": once}
    ).encode()
    try:
        status, location, data = request(SCRIPT, "POST", urlsplit(url).path, payload)
        if status == 302:
            if not location or not re.fullmatch(
                r"https://script\.googleusercontent\.com/[^\s#\\\x00-\x1f\x7f]*",
                location,
            ):
                return "redirect"
            # The redirect is a new GET. Never forward the POST body or its headers.
            status, _, data = request(
                CONTENT, "GET", location.removeprefix("https://" + CONTENT)
            )
        if 300 <= status < 400:
            return "redirect"
        if status != 200 or len(data) > 4096:
            return "network"
        result = json.loads(data)
        if isinstance(result, dict):
            if result.get("ok") is True:
                return "sent"
            reason = result.get("reason")
            if result.get("ok") is False and reason in (
                "busy",
                "key",
                "format",
                "limit",
            ):
                return reason
    except (OSError, ValueError, http.client.HTTPException):
        pass
    return "network"


def secret(key, error="NOTIFY_KEY"):
    if not key.startswith("whsec_"):
        raise ValueError(error)
    try:
        raw = base64.b64decode(key[6:], validate=True)
    except ValueError:
        raise ValueError(error) from None
    if not 24 <= len(raw) <= 64:
        raise ValueError(error)
    return raw


def endpoint(url, error="NOTIFY_URL"):
    try:
        u = urlsplit(url)
        if (
            not u.hostname
            or u.username is not None
            or u.fragment
            or u.port == 0
            or re.search(r"[\s\\\x00-\x1f\x7f]", url)
            or not url.isascii()
        ):
            raise ValueError()
        if u.scheme != "https" and not (
            u.scheme == "http"
            and (
                u.hostname == "localhost"
                or ipaddress.ip_address(u.hostname).is_loopback
            )
        ):
            raise ValueError()
        return u
    except ValueError:
        raise ValueError(error) from None


def send_webhook(url, key, identifier, event, once):
    u = endpoint(url)
    data = json.dumps(
        {"id": identifier, "event": event, "once": once}, separators=(",", ":")
    ).encode()
    ts = str(int(time.time()))
    signed = f"{once}.{ts}.".encode() + data
    signature = base64.b64encode(hmac.digest(secret(key), signed, "sha256")).decode()
    headers = {
        "Content-Type": "application/json",
        "webhook-id": once,
        "webhook-timestamp": ts,
        "webhook-signature": "v1," + signature,
    }
    connection = (
        http.client.HTTPSConnection
        if u.scheme == "https"
        else http.client.HTTPConnection
    )
    target = (u.path or "/") + ("?" + u.query if u.query else "")
    try:
        with closing(connection(u.hostname, u.port, timeout=15)) as conn:
            conn.request("POST", target, data, headers)
            status = conn.getresponse().status
    except (OSError, http.client.HTTPException):
        return "network"
    if 200 <= status < 300:
        return "sent"
    if status in (408, 429) or 500 <= status < 600:
        return "network"
    return "rejected"


class _AppsScript:
    give_up_after = 5 * 3600

    def __init__(self, ctx, name, url_secret, key_secret):
        self._ctx = ctx
        self.name = name
        self._url_secret = url_secret
        self._key_secret = key_secret

    def target(self):
        url = self._ctx.secret(self._url_secret)
        key = self._ctx.secret(self._key_secret)
        if not url:
            return None
        if not URL.fullmatch(url):
            raise ValueError(self._url_secret)
        if not key:
            raise ValueError(self._key_secret)
        return url

    def send(self, notice):
        url = self._ctx.secret(self._url_secret)
        key = self._ctx.secret(self._key_secret)
        if not url:
            return "paused"
        return send_apps_script(url, key, notice.id, notice.event, notice.once)


class _Webhook:
    give_up_after = 24 * 3600

    def __init__(self, ctx, name, url_secret, key_secret):
        self._ctx = ctx
        self.name = name
        self._url_secret = url_secret
        self._key_secret = key_secret

    def target(self):
        url = self._ctx.secret(self._url_secret)
        key = self._ctx.secret(self._key_secret)
        if not url:
            return None
        endpoint(url, self._url_secret)
        secret(key, self._key_secret)
        return url

    def send(self, notice):
        url = self._ctx.secret(self._url_secret)
        key = self._ctx.secret(self._key_secret)
        if not url:
            return "paused"
        try:
            return send_webhook(url, key, notice.id, notice.event, notice.once)
        except ValueError:
            return "format"


SETTINGS = {"name", "url_secret", "key_secret"}


def _settings(ctx, default_name):
    if set(ctx.settings) - SETTINGS:
        raise ValueError("plugins.settings")
    name = ctx.settings.get("name", default_name)
    url_secret = ctx.settings.get("url_secret", "NOTIFY_URL")
    key_secret = ctx.settings.get("key_secret", "NOTIFY_KEY")
    if not all(
        isinstance(value, str) and value for value in (name, url_secret, key_secret)
    ):
        raise ValueError("plugins.settings")
    return name, url_secret, key_secret


def apps_script(ctx):
    name, url_secret, key_secret = _settings(ctx, "apps_script")
    return Plugin(
        name=name,
        destinations=[_AppsScript(ctx, name, url_secret, key_secret)],
    )


def webhook(ctx):
    name, url_secret, key_secret = _settings(ctx, "webhook")
    return Plugin(
        name=name,
        destinations=[_Webhook(ctx, name, url_secret, key_secret)],
    )
