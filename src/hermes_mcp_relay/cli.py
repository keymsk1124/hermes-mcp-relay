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
from contextlib import contextmanager
from pathlib import Path

from . import config
from .lane import Lane
from .ledger import Ledger
from .messages import EN
from .notify import Notifier
from .plugins import Extensions, safe_error
from .service import Service

LOG = logging.getLogger(f"{__package__}.cli")
REQUEST_SHUTDOWN_TIMEOUT = 3
BACKGROUND_TIMEOUT = 3


class Background:
    def __init__(self, stop_event=None):
        self.stop_event = stop_event or threading.Event()
        self.threads = []

    def _start(self, loop):
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        self.threads.append(thread)

    def repeat(self, fn, delay):
        def loop():
            while not self.stop_event.is_set():
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    LOG.warning("Background operation unavailable")
                if self.stop_event.wait(delay):
                    return

        self._start(loop)

    def worker(self, name, worker):
        def loop():
            while not self.stop_event.is_set():
                try:
                    worker.fn()
                except KeyboardInterrupt:
                    return
                except BaseException as error:  # noqa: BLE001
                    LOG.warning(
                        "plugin worker failed %s %s", name, type(error).__name__
                    )
                if self.stop_event.wait(worker.every):
                    return

        self._start(loop)

    def stop(self, timeout=BACKGROUND_TIMEOUT):
        self.stop_event.set()
        deadline = time.monotonic() + timeout
        for thread in self.threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)


def setup_logging(cfg, use_file=True):
    logger = logging.getLogger(__package__)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for old in list(logger.handlers):
        logger.removeHandler(old)
        old.close()
    logger.addHandler(logging.StreamHandler(sys.stderr))
    if use_file and cfg.log.file:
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

    class Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self):
            yield

    received = []
    shutdown = threading.Event()
    box = {}
    previous = {}

    def handle_signal(signum, _frame):
        received.append(signum)
        if len(received) == 1:
            extensions.deadline = time.monotonic() + REQUEST_SHUTDOWN_TIMEOUT
            server = box.get("server")
            if server is not None:
                server.should_exit = True
            shutdown.set()
        else:
            os._exit(1)

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, handle_signal)
    setup_logging(cfg)
    host, port = cfg.server.host, cfg.server.port
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    authority = f"[{host}]" if family == socket.AF_INET6 else host
    endpoint = f"http://{authority}:{port}/mcp"
    try:
        try:
            listener = socket.create_server((host, port), family=family)
        except OSError as exc:
            LOG.error(
                "%s",
                cfg.msg["bind"].format(endpoint=endpoint, reason=exc.strerror),
            )
            raise SystemExit(1) from None
        with listener:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (root / "server.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    LOG.error("%s", cfg.msg["running"])
                    raise SystemExit(1) from None
                extensions.prepare()
                ledger = Ledger(root)
                extensions.bind(ledger)
                service = Service(cfg, ledger, extensions)
                http = app(service, key)
                server_config = uvicorn.Config(
                    http,
                    host=cfg.server.host,
                    port=cfg.server.port,
                    proxy_headers=False,
                    ws="none",
                    access_log=False,
                    log_level="critical",
                    log_config=None,
                    timeout_graceful_shutdown=REQUEST_SHUTDOWN_TIMEOUT,
                )
                server = Server(server_config)
                box["server"] = server
                if shutdown.is_set():
                    server.should_exit = True
                started = False
                background = None
                try:
                    if not shutdown.is_set():
                        extensions.apply_schema(ledger)
                    if not shutdown.is_set():
                        started = extensions.start(stop=shutdown.is_set)
                    if started and not shutdown.is_set():
                        lane = Lane(cfg, ledger, shutdown, extensions.turns)
                        service.occupied = lane.occupied
                        notify = Notifier(
                            cfg, path, ledger, extensions, stop_event=shutdown
                        )
                        background = Background(shutdown)
                        notify.tick(time.time(), baseline_only=True)
                        LOG.info(
                            "%s",
                            cfg.msg["listen"].format(endpoint=endpoint),
                        )
                        if not shutdown.is_set():
                            background.repeat(lane.cycle, 0.5)
                            background.repeat(lambda: notify.tick(time.time()), 2)
                            for plugin in extensions.plugins:
                                for worker in plugin.workers:
                                    background.worker(plugin.name, worker)
                            if not shutdown.is_set():
                                server.run(sockets=[listener])
                finally:
                    if background is not None:
                        background.stop()
                    if started:
                        extensions.stop()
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
        setup_logging(cfg, use_file=args.command == "serve")
        field = "secrets.env"
        values, _ = config.credentials(env, cfg.secret_names())
        if not cfg.agents.allow:
            LOG.warning("%s", msg["disabled"])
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
        for name, destination in extensions.destinations.items():
            try:
                target = destination.target()
            except KeyboardInterrupt:
                raise
            except ValueError as error:
                key = safe_error(
                    str(error),
                    path,
                    cfg.secret_names(),
                    fallback="plugins.destinations",
                )
                raise ValueError(key) from None
            except BaseException:  # noqa: BLE001
                raise ValueError("plugins.destinations") from None
            if target is not None and not isinstance(target, str):
                raise ValueError("plugins.destinations")
            if target is None:
                LOG.warning("%s", msg["paused"].format(name=name))
        if args.command == "check":
            for name in cfg.secret_names():
                if not values.get(name):
                    LOG.warning("%s", msg["secret_missing"].format(name=name))
            for name, ids in (
                ("agents.default", [cfg.agents.default]),
                ("cron.agents", cfg.cron.agents),
            ):
                for agent in ids:
                    if not cfg.agents.allows(agent):
                        LOG.warning(
                            "%s",
                            msg["excluded"].format(key=name, agent=agent),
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
