import inspect
import logging
import math
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from . import config, profiles
from .messages import CATALOG, Refuse

LOG = logging.getLogger(__name__)
PLUGIN_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SECRET = re.compile(
    r"(?:bearer\s+\S+|(?:api[_ -]?key|access[_ -]?token|token|password|パスワード|トークン)\s*[:=：]\s*\S+|-----begin [a-z ]*private key|(?:sk-|gh[pousr]_|github_pat_|xox[bpar]-|akia)[a-z0-9_-]{12,}|eyj[\w-]+\.[\w-]+\.[\w-]+|(?<!\d)(?:\d[ -]?){12,18}\d(?!\d))",
)


class TextCheck(Protocol):
    def __call__(self, agent: str, text: str) -> str | None: ...


@dataclass(frozen=True)
class Question:
    id: str
    title: str
    body: str


class Inbox(Protocol):
    prefix: str

    def questions(self) -> Iterable[Question]: ...
    def answer(self, id: str, answer: str) -> None: ...


@dataclass(frozen=True)
class Worker:
    every: float
    fn: Callable[[], None]


@dataclass(frozen=True)
class Plugin:
    name: str
    schema: Callable[[sqlite3.Connection], None] | None = None
    tools: Sequence[Callable] = ()
    messages: Mapping[str, str] = field(default_factory=dict)
    checks: Sequence[TextCheck] = ()
    inboxes: Sequence[Inbox] = ()
    turns: object | None = None
    destinations: Sequence[object] = ()
    workers: Sequence[Worker] = ()
    start: Callable[[], None] | None = None
    stop: Callable[[], None] | None = None


class _Tasks:
    """Stable Task API reference; bind() installs the running ledger."""

    def __init__(self, root):
        self._root = root
        self._ledger = None

    def bind(self, ledger):
        self._ledger = ledger

    def _get(self):
        if self._ledger is None:
            from .ledger import Ledger

            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._ledger = Ledger(self._root)
        return self._ledger

    def __getattr__(self, name):
        return getattr(self._get(), name)


def check_secrets(cfg, text):
    if cfg.checks.secrets and SECRET.search(
        unicodedata.normalize("NFKC", text).lower()
    ):
        raise Refuse(cfg.msg["secret"])


class _LazyPath(os.PathLike):
    """Path captured during create; resolves after Plugin.name is known."""

    def __init__(self, resolve, parts=()):
        self._resolve = resolve
        self._parts = parts

    def _path(self):
        path = self._resolve()
        for part in self._parts:
            path = path / part
        return path

    def __truediv__(self, key):
        if not isinstance(key, (str, os.PathLike)):
            return NotImplemented
        return _LazyPath(self._resolve, (*self._parts, os.fspath(key)))

    def __rtruediv__(self, key):
        return type(self._resolve())(key) / self._path()

    def __fspath__(self):
        return os.fspath(self._path())

    def __str__(self):
        return str(self._path())

    def __repr__(self):
        return repr(self._path())

    def __eq__(self, other):
        if isinstance(other, _LazyPath):
            other = other._path()
        return self._path() == other

    def __hash__(self):
        return hash(self._path())

    def __getattr__(self, name):
        return getattr(self._path(), name)


class Context:
    def __init__(self, cfg, config_path, root, tasks, entry):
        self._cfg = cfg
        self._config_path = Path(config_path)
        self._declared = frozenset(entry.secrets)
        self.settings = MappingProxyType(dict(entry.settings))
        self._root = Path(root)
        self._data_dir = None
        self.tasks = tasks
        self.profiles = profiles.Profiles(cfg)

    @property
    def data_dir(self):
        if self._data_dir is not None:
            return self._data_dir
        return _LazyPath(lambda: self._data_dir or self._root / "plugins")

    def secret(self, name):
        if not isinstance(name, str) or name == "API_KEY" or name not in self._declared:
            raise ValueError("plugins.secrets")
        values, _ = config.credentials(
            self._config_path.with_name("secrets.env"), self._declared
        )
        return values.get(name, "")

    def check_secrets(self, text):
        check_secrets(self._cfg, text)


def _factory(reference):
    module, _, name = reference.partition(":")
    try:
        value = getattr(import_module(module), name)
    except Exception:  # noqa: BLE001
        raise ValueError("plugins.use") from None
    if not callable(value):
        raise ValueError("plugins.use")  # noqa: TRY004
    return value


def _signature(fn, *args, key):
    try:
        inspect.signature(fn).bind(*args)
    except (TypeError, ValueError):
        raise ValueError(key) from None


def _schema_objects(db):
    return {
        row[0]: row[1]
        for row in db.execute(
            """select name,sql from sqlite_master
               where type in ('table','index') and name not like 'sqlite_%'"""
        )
    }


class Extensions:
    def __init__(self, cfg, path=None, root=None):
        self.cfg = cfg
        self.plugins: list[Plugin] = []
        self.checks: list[TextCheck] = []
        self.sources: dict[str, Inbox] = {}
        self.contexts: list[Context] = []
        path = path or Path.home() / ".config/hermes-mcp-relay/config.toml"
        root = root or Path.home() / ".local/state/hermes-mcp-relay"
        tasks = _Tasks(Path(root))
        overrides: dict[str, str] = {}
        names = set()
        plugins_root = Path(root) / "plugins"
        if cfg.plugins:
            Path(root).mkdir(mode=0o700, parents=True, exist_ok=True)
            plugins_root.mkdir(mode=0o700, exist_ok=True)
            plugins_root.chmod(0o700)
        for entry in cfg.plugins:
            context = Context(cfg, path, root, tasks, entry)
            factory = _factory(entry.use)
            try:
                plugin = factory(context)
            except ValueError as error:
                raise ValueError(str(error) or "plugins.settings") from None
            except Exception:  # noqa: BLE001
                raise ValueError("plugins.use") from None
            if not isinstance(plugin, Plugin):
                raise ValueError("plugins.use")  # noqa: TRY004
            if not isinstance(plugin.name, str) or not PLUGIN_NAME.fullmatch(
                plugin.name
            ):
                raise ValueError("plugins.name")
            if plugin.name in names:
                raise ValueError("plugins.name")
            names.add(plugin.name)
            context._data_dir = plugins_root / plugin.name
            context._data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            context._data_dir.chmod(0o700)
            self._validate(plugin, cfg)
            if plugin.messages:
                for key, value in plugin.messages.items():
                    if (
                        key not in CATALOG["en"]
                        or not isinstance(value, str)
                        or key in overrides
                    ):
                        raise ValueError("plugins.messages")
                    overrides[key] = value
            for check in plugin.checks:
                _signature(check, "", "", key="plugins.checks")
                self.checks.append(check)
            for inbox in plugin.inboxes:
                prefix = getattr(inbox, "prefix", None)
                if (
                    not isinstance(prefix, str)
                    or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,32}", prefix)
                    or any(
                        prefix.startswith(old) or old.startswith(prefix)
                        for old in ("t_", "job-", *self.sources)
                    )
                ):
                    raise ValueError("plugins.inboxes.prefix")
                _signature(inbox.questions, key="plugins.inboxes")
                _signature(inbox.answer, "", "", key="plugins.inboxes")
                self.sources[prefix] = inbox
            self.plugins.append(plugin)
            self.contexts.append(context)
        cfg.override_messages(overrides)
        self._tasks = tasks
        self._started = False

    @staticmethod
    def _validate(plugin, cfg):
        if not callable(plugin.schema) and plugin.schema is not None:
            raise ValueError("plugins.schema")
        if not callable(plugin.start) and plugin.start is not None:
            raise ValueError("plugins.start")
        if not callable(plugin.stop) and plugin.stop is not None:
            raise ValueError("plugins.stop")
        if plugin.tools:
            raise ValueError("plugins.tools")
        if plugin.turns is not None:
            raise ValueError("plugins.turns")
        if plugin.destinations:
            raise ValueError("plugins.destinations")
        if not isinstance(plugin.messages, Mapping):
            raise ValueError("plugins.messages")  # noqa: TRY004
        for worker in plugin.workers:
            if (
                not isinstance(worker, Worker)
                or not isinstance(worker.every, (int, float))
                or isinstance(worker.every, bool)
                or not math.isfinite(worker.every)
                or worker.every <= 0
                or not callable(worker.fn)
            ):
                raise ValueError("plugins.workers")

    def bind(self, ledger):
        self._tasks.bind(ledger)

    def apply_schema(self, ledger):
        with ledger.transaction() as db:
            for plugin in self.plugins:
                if plugin.schema is None:
                    continue
                before = _schema_objects(db)
                try:
                    plugin.schema(db)
                except Exception:  # noqa: BLE001
                    raise ValueError("plugins.schema") from None
                after = _schema_objects(db)
                if any(
                    before.get(name) != after.get(name)
                    and not name.startswith(plugin.name + "_")
                    for name in before.keys() | after.keys()
                ):
                    raise ValueError("plugins.schema")

    def _safe_stop(self, plugin):
        if plugin.stop is None:
            return
        try:
            plugin.stop()
        except Exception as error:  # noqa: BLE001
            LOG.warning("plugin stop failed %s %s", plugin.name, type(error).__name__)

    def start(self):
        for index, plugin in enumerate(self.plugins):
            if plugin.start is None:
                continue
            try:
                plugin.start()
            except Exception:  # noqa: BLE001
                for prior in reversed(self.plugins[:index]):
                    self._safe_stop(prior)
                raise ValueError("plugins.start") from None
        self._started = True

    def stop(self):
        for plugin in reversed(self.plugins):
            self._safe_stop(plugin)
        self._started = False

    def check(self, agent, text):
        if not text.strip() or "\0" in text:
            raise Refuse(self.cfg.msg["invalid"])
        check_secrets(self.cfg, text)
        for check in self.checks:
            refusal = check(agent, text)
            if refusal is not None:
                if not isinstance(refusal, str):
                    raise ValueError()
                raise Refuse(refusal)

    def questions(self, issues, only=None):
        for prefix, source in self.sources.items():
            if only is not None and not only.startswith(prefix):
                continue
            try:
                items = {}
                for q in source.questions():
                    if (
                        not isinstance(q, Question)
                        or not q.id.startswith(prefix)
                        or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,96}", q.id)
                        or q.id in items
                        or not isinstance(q.title, str)
                        or not isinstance(q.body, str)
                    ):
                        raise ValueError()
                    items[q.id] = {
                        "id": q.id,
                        "kind": "inbox",
                        "title": q.title,
                        "body": q.body,
                        "status": "needs_reply",
                    }
                yield from items.values()
            except Exception:  # noqa: BLE001
                issues[prefix] = self.cfg.msg["source"]
