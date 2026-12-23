import argparse
import fcntl
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path

from . import config, delivery
from .lane import Lane
from .ledger import Ledger
from .messages import EN
from .notify import Notifier
from .plugins import Extensions
from .service import Service


def repeat(fn, delay):
    def loop():
        while True:
            try:
                fn()
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("Background operation unavailable")
            time.sleep(delay)

    threading.Thread(target=loop, daemon=True).start()


def serve(cfg, path, key, extensions, root):
    import uvicorn

    from .server import app

    host, port = cfg.server.host, cfg.server.port
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    authority = f"[{host}]" if family == socket.AF_INET6 else host
    endpoint = f"http://{authority}:{port}/mcp"
    try:
        listener = socket.create_server((host, port), family=family)
    except OSError as exc:
        raise SystemExit(
            cfg.msg["bind"].format(endpoint=endpoint, reason=exc.strerror)
        ) from None
    with listener:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (root / "server.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SystemExit(cfg.msg["running"]) from None
            ledger = Ledger(root)
            lane = Lane(cfg, ledger)
            notify = Notifier(cfg, path, ledger)
            http = app(Service(cfg, ledger, extensions), key)
            logger = logging.getLogger(__package__)
            logger.setLevel(logging.INFO)
            logger.propagate = False
            logger.addHandler(logging.StreamHandler(sys.stderr))
            notify.tick(time.time(), baseline_only=True)
            print(
                cfg.msg["listen"].format(endpoint=endpoint), file=sys.stderr, flush=True
            )
            repeat(lane.cycle, 0.5)
            repeat(lambda: notify.tick(time.time()), 2)
            server = uvicorn.Config(
                http,
                host=cfg.server.host,
                port=cfg.server.port,
                proxy_headers=False,
                ws="none",
                access_log=False,
                log_level="critical",
                log_config=None,
            )
            uvicorn.Server(server).run(sockets=[listener])


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("init", "check", "rotate-key", "serve"))
    parser.add_argument(
        "--config",
        type=Path,
        default=Path.home() / ".config/hermes-mcp-relay/config.toml",
    )
    args = parser.parse_args()
    path = args.config.expanduser().absolute()
    env = path.with_name("secrets.env")
    msg = EN
    field = "config.toml / secrets.env"
    try:
        if args.command == "init":
            config.init(path)
            print(msg["init"])
            return
        cfg = config.load(path)
        msg = cfg.msg
        field = "secrets.env"
        if args.command == "rotate-key":
            config.rotate(env)
            print(msg["rotate-key"])
            return
        values, _ = config.credentials(env)
        delivery.destination(cfg.notify.method, values)
        if cfg.notify.method != "none" and not values.get("NOTIFY_URL"):
            print(msg["paused"], file=sys.stderr, flush=True)
        if not cfg.agents.allow:
            print(msg["disabled"], file=sys.stderr, flush=True)
        field = "hermes.command"
        cfg.hermes.executable()
        field = "hermes.home"
        if not cfg.hermes.root.is_dir() or not os.access(
            cfg.hermes.root, os.R_OK | os.X_OK
        ):
            raise ValueError(field)
        extensions = Extensions(cfg)
        root = Path.home() / ".local/state/hermes-mcp-relay"
        field = "state"
        if root.is_symlink() or (
            root.exists()
            and (
                not root.is_dir()
                or root.stat().st_mode & 0o077
                or root.stat().st_uid != os.getuid()
            )
        ):
            raise ValueError(field)
        if args.command == "check":
            for name, ids in (
                ("agents.default", [cfg.agents.default]),
                ("cron.agents", cfg.cron.agents),
            ):
                for agent in ids:
                    if not cfg.agents.allows(agent):
                        print(
                            msg["excluded"].format(key=name, agent=agent),
                            file=sys.stderr,
                        )
            print(msg["ok"])
            return
        try:
            serve(cfg, path, values["API_KEY"], extensions, root)
        except KeyboardInterrupt:
            return
    except (OSError, ValueError, RuntimeError) as e:
        if isinstance(e, ValueError) and not isinstance(e, UnicodeError):
            field = str(e) or field
        raise SystemExit(msg["config"].format(key=field)) from None


if __name__ == "__main__":
    main()
