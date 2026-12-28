"""Optional Muse tools and managed Hermes profiles."""

import hashlib
import json
import re
from urllib.parse import urlsplit

from ..plugins import Context, Plugin, Worker
from . import agents, cards, google_auth, policy, tools, turns
from . import muse_profiles as profiles
from .policy import Policy


def create(ctx: Context) -> Plugin:
    """The standalone plugin. Model settings are needed only for managed profiles."""
    options = dict(ctx.settings)
    host = Policy()
    if ctx.profiles.home("default").resolve() != profiles.ROOT.resolve():
        raise ValueError("hermes.home")
    origin = options.pop("google_origin", None)
    if origin is not None:
        google_auth.check_origin(origin)
    if options:
        if set(options) != {"provider", "model", "base_url"} or any(
            not isinstance(value, str) or not value for value in options.values()
        ):
            raise ValueError("plugins.settings")
        url = urlsplit(options["base_url"])
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or url.port == 0
            or not re.fullmatch(
                r"https://[A-Za-z0-9.:-]+(?:/[A-Za-z0-9._/-]*)?", options["base_url"]
            )
            or any(
                not re.fullmatch(r"[a-zA-Z0-9._:/-]+", options[k])
                for k in ("model", "provider")
            )
        ):
            raise ValueError("plugins.settings")
        key = policy.MODEL_KEY
        if not re.fullmatch(r"[A-Za-z0-9._~+/=:-]+", ctx.secret(key)):
            raise ValueError("plugins.secrets")
        host.model = {
            "provider": options["provider"],
            "default": options["model"],
            "base_url": options["base_url"],
            "key_env": key,
        }
        host.secret = ctx.secret
        host.profile_version += hashlib.sha256(
            json.dumps(host.model).encode()
        ).hexdigest()
    elif origin:
        raise ValueError("plugins.settings")
    return assemble(ctx, host, google_origin=origin)


def assemble(ctx: Context, host: Policy, *, google_origin=None, inboxes=()) -> Plugin:
    """Compose the same lifecycle, tools and ledger with a trusted host policy."""
    if google_origin is not None:
        google_auth.check_origin(google_origin)
    listener = None

    def start():
        nonlocal listener
        if profiles.STARTED:
            raise RuntimeError("plugins.start")
        if ctx.profiles.home("sample").parent.resolve() != profiles.PROFILES.resolve():
            raise ValueError("hermes.home")
        cfg = ctx.profiles.cfg
        host.allow = tuple(cfg.agents.allow)
        host.max_pending = cfg.agents.max_pending
        host.command = cfg.hermes.executable()
        policy.current = host
        google_auth.HERMES = host.command
        if google_origin:
            google_auth.configure(google_origin)
        else:
            google_auth.ORIGIN = google_auth.CALLBACK = ""
        cards.use(ctx.tasks, ctx.data_dir)
        profiles.enable()
        try:
            agents.recover(retire=False)
            if google_origin:
                listener = google_auth.listen()
        except BaseException:
            profiles.disable()
            raise

    def stop():
        profiles.disable()
        if listener is not None:
            listener.shutdown()
            listener.server_close()
            google_auth.stop()

    return Plugin(
        name="muse",
        schema=cards.schema,
        start=start,
        stop=stop,
        turns=turns,
        tools=tools.for_plugin(ctx, host),
        inboxes=inboxes,
        workers=(Worker(2, agents.recover), Worker(2, agents.cycle)),
        messages={
            **turns.MESSAGES,
            "marker": tools.MARKER,
            "rules": tools.RULES_TEMPLATE,
            "initial": "{rules}\n\n件名: {title}\n\n{body}",
            "resume": "利用者の回答:\n{answer}\n\n{rules}",
            "unknown": "無効な操作または引数です",
            "invalid": "引数または処理を確認してください",
            "reply": "確認待ちではありません",
            "source": "一時的に処理できません。あとでお試しください",
            "unavailable": "一時的に処理できません。あとでお試しください",
            "no_output": "この実行の結果はありません",
            "archive": "出力形式を確認できません",
            "never": "未実行",
            "silent": "変化なし",
        },
    )
