import argparse
import fcntl
import logging
import logging.handlers
import os
import signal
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

LOG = logging.getLogger(f"{__package__}.cli")


class Background:
    def __init__(self):
        self.stop_event = threading.Event()
        self.threads = []

    def _start(self, loop):
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        self.threads.append(thread)

    def repeat(self, fn, delay):
        def loop():
            while True:
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    LOG.warning("Background operation unavailable")
                if self.stop_event.wait(delay):
                    return

        self._start(loop)

    def worker(self, name, worker):
        def loop():
            while True:
                try:
                    worker.fn()
                except Exception as error:  # noqa: BLE001
                    LOG.warning(
                        "plugin worker failed %s %s", name, type(error).__name__
                    )
                if self.stop_event.wait(worker.every):
                    return

        self._start(loop)

    def stop(self, timeout=5):
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=timeout)


def setup_logging(cfg):
    logger = logging.getLogger(__package__)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    logger.addHandler(logging.StreamHandler(sys.stderr))
    if cfg.log.file:
        path = Path(cfg.log.file).expanduser()
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                path, maxBytes=128 * 1024, backupCount=3, encoding="utf-8"
            )
        except OSError:
            raise ValueError("log.file") from None
        logger.addHandler(handler)


def serve(cfg, path, key, extensions, root):
    import uvicorn

    from .server import app

    received = []
    previous = {}

    def record_signal(signum, _frame):
        received.append(signum)

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, record_signal)
    setup_logging(cfg)
    host, port = cfg.server.host, cfg.server.port
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    authority = f"[{host}]" if family == socket.AF_INET6 else host
    endpoint = f"http://{authority}:{port}/mcp"
    try:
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
                extensions.bind(ledger)
                extensions.apply_schema(ledger)
                extensions.start()
                background = Background()
                try:
                    lane = Lane(cfg, ledger)
                    notify = Notifier(cfg, path, ledger)
                    http = app(Service(cfg, ledger, extensions), key)
                    notify.tick(time.time(), baseline_only=True)
                    print(
                        cfg.msg["listen"].format(endpoint=endpoint),
                        file=sys.stderr,
                        flush=True,
                    )
                    background.repeat(lane.cycle, 0.5)
                    background.repeat(lambda: notify.tick(time.time()), 2)
                    for plugin in extensions.plugins:
                        for worker in plugin.workers:
                            background.worker(plugin.name, worker)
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
                    if not received:
                        uvicorn.Server(server).run(sockets=[listener])
                finally:
                    try:
                        extensions.stop()
                    finally:
                        background.stop()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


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
        if args.command == "rotate-key":
            config.rotate(env, cfg.secret_names())
            print(msg["rotate-key"])
            return
        field = "secrets.env"
        values, _ = config.credentials(env, cfg.secret_names())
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
        extensions = Extensions(cfg, path=path, root=root)
        msg = cfg.msg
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
