"""Run under the installed Hermes interpreter.

build and check use a disposable, keyless home. reset_history settles the history of the
one profile path in the request.
"""

import json
import os
import sys
from pathlib import Path

LOGIN_PORT = 18771


WEB_BACKENDS = {"web-exa", "web-parallel", "web-firecrawl", "web-keenable"}
NATIVE = {
    "web": ("web", ["web_search", "web_extract"]),
    "memory": ("memory", ["memory"]),
    "history": ("session_search", ["session_search"]),
    "skills": ("skills", ["skills_list", "skill_view", "skill_manage"]),
    # The terminal capability also enables the file toolset (see config()).
    "terminal": (
        "terminal",
        [
            "terminal",
            "process_manage",
            "read_file",
            "write_file",
            "patch",
            "search_files",
        ],
    ),
}
MCP = {
    "gmail": ["search_threads", "get_message", "get_thread"],
    "calendar": ["list_calendars", "list_events"],
    "drive": ["search_files", "get_file_metadata", "read_file_content"],
}
DRIVE_WRITE_TOOLS = [
    "copy_file",
    "create_file",
    "download_file_content",
    "get_file_metadata",
    "get_file_permissions",
    "get_shared_drive_metadata",
    "list_file_revisions",
    "list_recent_files",
    "read_file_content",
    "search_files",
    "trash_file",
    "update_file",
]


def tools(server, features):
    if server == "drive" and "drive_write" in features:
        return DRIVE_WRITE_TOOLS
    return MCP[server]


def google_servers(features, client_id, data):
    """The official Google MCP servers for the approved capabilities only."""
    servers = {}
    for name, spec in data["google_servers"].items():
        servers[name] = {
            "url": spec["url"],
            "auth": "oauth",
            "oauth": {
                "client_id": client_id,
                "client_secret": "${RELAY_MCP_CLIENT_SECRET}",
                "redirect_uri": data["callback"],
                "redirect_port": LOGIN_PORT,
                "scope": spec["scope"],
            },
            "tools": {
                "include": tools(name, features),
                "resources": False,
                "prompts": False,
            },
        }
    return servers


def config(features=(), client_id="", data=None):
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    from hermes_cli.plugins_discovery import collect_directory_manifests, manifest_key

    if not isinstance(data, dict):
        raise TypeError("native_runtime.data")
    servers = google_servers(features, client_id, data)
    settings = data["extras"]
    if "shared" in features:
        servers.update(settings["mcp_servers"])
    extra = {
        key: settings[key] for key in ("hooks", "hooks_auto_accept") if key in settings
    }
    model = data["model"]
    limits = settings.get("limits", {})
    enabled = [group for feature, (group, _) in NATIVE.items() if feature in features]
    if "terminal" in features:
        enabled.append("file")
    enabled.extend("mcp-" + name for name in servers)
    restricted = [
        "project",
        "catalog",
        "desktop_ui",
        "web",
        "browser",
        "terminal",
        "file",
        "code_execution",
        "cronjob",
        "delegation",
        "skills",
        "send_message",
        "computer_use",
        "memory",
        "kanban",
        "session_search",
        "clarify",
        "todo",
    ]

    route = {
        "provider": model["provider"],
        "model": model["default"],
        "base_url": model["base_url"],
        "api_key": "${" + model["key_env"] + "}",
    }
    aux = {
        k: dict(route)
        for k, v in DEFAULT_CONFIG["auxiliary"].items()
        if isinstance(v, dict) and "provider" in v
    }
    aux["title_generation"].update(enabled=False, model_upgrade_enabled=False)
    aux["background_review"].update(enabled=False)
    disabled = sorted(
        manifest_key(m)
        for m in collect_directory_manifests()
        if m.kind != "model-provider"
        and not ("web" in features and m.name in WEB_BACKENDS)
    )
    return {
        "_config_version": DEFAULT_CONFIG["_config_version"],
        "timezone": "Asia/Tokyo",
        "model": model,
        "fallback_providers": [],
        "security": {"allow_lazy_installs": False, "allow_private_urls": False},
        "auxiliary": aux,
        "auth": {"adopt_external_logins": False},
        **extra,
        "toolsets": enabled,
        **({"tool_budget": limits["tool_budget"]} if "tool_budget" in limits else {}),
        "tools": {"tool_search": {"enabled": "off"}},
        "platform_toolsets": {
            p: enabled for p in ("cli", "cron", "acp", "api_server", "tui", "gui")
        },
        "agent": {
            **limits.get("agent", {}),
            "coding_context": "off",
            "disabled_toolsets": sorted(set(restricted) - set(enabled)),
        },
        "plugins": {
            "enabled": [],
            "disabled": disabled,
            "auto_update_check_hours": 0,
            "auto_apply": False,
        },
        "memory": {
            **limits.get("memory", {}),
            "memory_enabled": "memory" in features,
            "user_profile_enabled": False,
            "provider": "",
        },
        "compression": {"enabled": False},
        "mcp_servers": servers,
        "stt": {"enabled": False},
        "terminal": {"home_mode": "profile", "env_passthrough": []},
        "skills": {"external_dirs": [], "inline_shell": False, "write_approval": True},
    }


def verify_inventory(expected):
    from gateway.session_policy import _resolve_toolsets
    from hermes_cli.config import load_config_readonly
    from hermes_cli.plugins import discover_plugins, get_plugin_manager
    from run_agent import AIAgent
    from tools.registry import discover_builtin_tools

    discover_builtin_tools()
    discover_plugins()
    cfg = load_config_readonly()
    if any(
        p.get("enabled")
        and p.get("kind") != "model-provider"
        and not (
            "web" in expected["toolsets"]
            and p.get("kind") == "backend"
            and p["name"] in WEB_BACKENDS
        )
        for p in get_plugin_manager().list_plugins()
    ):
        raise RuntimeError("plugins")
    if cfg.get("mcp_servers") != expected["mcp_servers"] or cfg["plugins"]["enabled"]:
        raise RuntimeError("mcp")
    from tools.mcp.handlers import _register_from_cache_sync

    # Before login, exercise Hermes' real selection against an offline manifest.
    want = {
        tool
        for group, names in NATIVE.values()
        if group in expected["toolsets"]
        for tool in names
    }
    for server, settings in cfg["mcp_servers"].items():
        names = settings["tools"]["include"]
        _register_from_cache_sync(
            server, settings, {"tools": [{"name": n} for n in [*names, "unapproved"]]}
        )
        want.update(f"mcp__{server}__{name}" for name in names)
    enabled = sorted(_resolve_toolsets({}, cfg, "cli", False))
    a = AIAgent(
        model=expected["model"]["default"],
        provider=expected["model"]["provider"],
        api_key="inventory-only",
        base_url=expected["model"]["base_url"],
        enabled_toolsets=enabled,
        disabled_toolsets=cfg["agent"]["disabled_toolsets"],
        skip_background_review=True,
        quiet_mode=True,
        platform="cli",
    )
    if {t["function"]["name"] for t in a.tools} != want or set(
        a.valid_tool_names
    ) != want:
        raise RuntimeError("inventory")
    a.close()


def build(spec):
    from hermes_cli.profiles import validate_profile_name

    validate_profile_name(spec["name"])
    home = Path(os.environ["HERMES_HOME"])
    cfg = config(spec["features"], spec.get("client_id", ""), spec.get("data"))
    (home / "config.yaml").write_text(json.dumps(cfg))
    from hermes_cli.default_plugins import fetch_policy

    if fetch_policy(home) != "denied":
        raise RuntimeError("automatic plugin installation")
    if spec["verify"]:
        verify_inventory(cfg)
    return {"config": cfg}


def check(spec):
    """Read the on-disk config the way Hermes does, compare it with the one this
    Hermes generates, and run the tool inventory on it."""
    import tempfile

    from hermes_cli.config_store import ConfigLayer, ConfigStore
    from hermes_cli.default_plugins import fetch_policy

    home = Path(os.environ["HERMES_HOME"])
    (home / "config.yaml").write_text(spec["disk"])
    inventory = True
    try:
        if fetch_policy(home) != "denied":
            raise RuntimeError("automatic plugin installation")
        verify_inventory(spec["expected"])
    except Exception:  # noqa: BLE001
        inventory = False
    with tempfile.TemporaryDirectory() as tmp:
        other = Path(tmp)
        (other / "config.yaml").write_text(json.dumps(spec["expected"]))
        disk = ConfigStore.for_home(home).read(
            ConfigLayer.MERGED, readonly=True, backup=False
        )
        want = ConfigStore.for_home(other).read(
            ConfigLayer.MERGED, readonly=True, backup=False
        )
    return {"equal": disk == want, "inventory": inventory}


def reset_history(spec):
    """Let Hermes retire the gateway records and the transcript together."""
    import sqlite3
    from contextlib import closing

    from persistence_assembly import open_persistence, profile_scope

    home = Path(spec["path"])
    if (
        home.name != spec["name"]
        or home.parent.name != "profiles"
        or home.is_symlink()
        or home.parent.is_symlink()
        or (home / ".muse-owner").read_text() != spec["owner"]
    ):
        raise RuntimeError("owner")
    # A previous relay may already have written sessions in the new namespace.
    with closing(
        sqlite3.connect((home / "state.db").as_uri() + "?mode=ro", uri=True)
    ) as db:
        ids = [
            r[0]
            for r in db.execute(
                "select id from sessions where id not like ?",
                (f"muse-{spec['epoch']}-%",),
            )
        ]
        with closing(open_persistence(profile_scope(home=home), eager=True)) as store:
            store.sessions.delete_many(
                ids,
                skip_guarded=True,
                media_root=str(home / "cache/documents/native-inputs"),
            )
        if db.execute(
            "select 1 from sessions where id not like ?", (f"muse-{spec['epoch']}-%",)
        ).fetchone():
            raise RuntimeError("history")
    return {}


OPS = {
    "reset_history": reset_history,
    "build": build,
    "check": check,
}


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    # --print-runtime-command may return the bare managed interpreter. Select
    # its committed dependencies without moving the test HOME onto real data.
    from pm.environments import committed_venv_under

    repo = Path(sys.argv[1])
    venv = committed_venv_under(repo, repo.parent)
    if venv and Path(sys.prefix).resolve() != venv.resolve():
        if len(sys.argv) > 2:
            raise RuntimeError("interpreter")
        python = str(venv / "bin/python")
        os.execv(python, [python, "-I", *sys.argv, "selected"])
    import hermes_bootstrap  # noqa: F401

    request = json.load(sys.stdin)
    print(json.dumps(OPS[request.get("op", "build")](request)))
