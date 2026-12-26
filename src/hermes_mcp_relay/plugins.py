import asyncio
import inspect
import json
import logging
import math
import re
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from queue import SimpleQueue
from string import Formatter
from types import MappingProxyType, NoneType, UnionType
from typing import (
    Annotated,
    Any,
    Literal,
    Protocol,
    TypedDict,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from mcp.server.fastmcp.tools.base import Tool

from . import config, profiles
from .messages import CATALOG, Refuse
from .tools import (
    BUILTIN_TOOL_NAMES,
    audit,
    exception_kind,
    known_id,
    record_items,
    record_outcome,
    result_kind,
    share_audit,
)

LOG = logging.getLogger(__name__)
PLUGIN_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
PLUGIN_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PLUGIN_TIMEOUT = 3.0
# These take an argument but only read. Any other pragma with one sets a value.
READ_PRAGMAS = frozenset(
    {
        "foreign_key_check",
        "foreign_key_list",
        "index_info",
        "index_list",
        "index_xinfo",
        "integrity_check",
        "quick_check",
        "table_info",
        "table_list",
        "table_xinfo",
    }
)
PRELOAD_KEYS = frozenset({"init", "rotate-key", "paused", "disabled", "config"})
SECRET = re.compile(
    r"(?:bearer\s+\S+|(?:api[_ -]?key|access[_ -]?token|token|password|パスワード|トークン)\s*[:=：]\s*\S+|-----begin [a-z ]*private key|(?:sk-|gh[pousr]_|github_pat_|xox[bpar]-|akia)[a-z0-9_-]{12,}|eyj[\w-]+\.[\w-]+\.[\w-]+|(?<!\d)(?:\d[ -]?){12,18}\d(?!\d))",
)


class TextCheck(Protocol):
    def __call__(self, agent: str, text: str) -> str | None: ...


@dataclass(frozen=True)
class Notice:
    id: str
    event: str
    once: str


class Destination(Protocol):
    name: str
    give_up_after: float

    def target(self) -> str | None: ...
    def send(self, notice: Notice) -> str: ...


@dataclass(frozen=True)
class Question:
    id: str
    title: str
    body: str


class Inbox(Protocol):
    prefix: str
    checked: bool

    def questions(self) -> Iterable[Question]: ...
    def answer(self, id: str, answer: str) -> str | None: ...


class CronItem(TypedDict):
    id: str
    kind: str
    agent_id: str
    title: str
    status: str
    body: str
    last_run: str | None
    next_run: str | None


class Inboxes:
    """All registered inbox sources, shared by the service and plugin tools."""

    def __init__(self, extensions):
        self._extensions = extensions
        self._lock = threading.RLock()

    def matches(self, key):
        return isinstance(key, str) and any(
            key.startswith(prefix) for prefix in self._extensions.sources
        )

    def questions(self, issues, only=None):
        with self._lock:
            found = list(self._extensions.questions(issues, only))
        record_items(question["id"] for question in found)
        return found

    def answer(self, key, answer):
        ext = self._extensions
        prefix = next(
            (
                prefix
                for prefix in ext.sources
                if isinstance(key, str) and key.startswith(prefix)
            ),
            None,
        )
        if prefix is None:
            raise Refuse(ext.cfg.msg["reply"])
        source = ext.sources[prefix]
        with self._lock:
            try:
                ext.check("", answer, secrets=source.checked)
            except Refuse:
                raise
            except Exception as error:  # noqa: BLE001
                refusal = Refuse(ext.cfg.msg["unavailable"])
                refusal.audit_kind = exception_kind(error)
                raise refusal from None
            try:
                issues = {}
                questions = self.questions(issues, key)
                if issues:
                    raise Refuse(ext.cfg.msg["source"])
                if not any(q["id"] == key for q in questions):
                    raise Refuse(ext.cfg.msg["reply"])
                result = ext.answer(source, key, answer)
            except Refuse:
                raise
            except Exception:  # noqa: BLE001
                raise Refuse(ext.cfg.msg["source"]) from None
        if result is not None and not isinstance(result, str):
            raise Refuse(ext.cfg.msg["unconfirmed"])
        return "done" if result is None else result


@dataclass(frozen=True)
class Worker:
    every: float
    fn: Callable[[], None]


def _require(valid):
    if not valid:
        raise ValueError("plugins.turns")


def _plain(value):
    """Text that can be stored and passed to a process."""
    if not isinstance(value, str):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return "\0" not in value


@dataclass(frozen=True)
class Turn:
    """One request or reply that is about to run or has run."""

    id: str
    agent: str
    title: str
    body: str
    turn: int  # 0 for the request, then one more for each reply
    answer: str | None  # the user's reply; None at turn 0
    session: str | None  # the conversation a reply resumes
    cwd: str | None  # the folder an earlier turn ran in
    queued: float
    created: float


@dataclass(frozen=True)
class Guard:
    """A check that runs in its own process before and after the agent."""

    script: Path  # standard library only; started with python -I
    data: Mapping[str, Any] = field(default_factory=dict)  # passed on as JSON

    def __post_init__(self):
        _require(isinstance(self.script, Path) and self.script.is_absolute())
        _require(_plain(str(self.script)) and isinstance(self.data, Mapping))
        json.dumps(dict(self.data))


@dataclass(frozen=True)
class Launch:
    args: tuple[str, ...] = ()  # go before --resume or --source tool
    source_tool: bool = True  # False omits --source tool from a new conversation
    cwd: Path | None = None  # None keeps the relay's own choice
    guard: Guard | None = None

    def __post_init__(self):
        _require(isinstance(self.args, tuple) and all(map(_plain, self.args)))
        _require(isinstance(self.source_tool, bool))
        _require(
            self.cwd is None
            or (
                isinstance(self.cwd, Path)
                and self.cwd.is_absolute()
                and _plain(str(self.cwd))
            )
        )
        _require(self.guard is None or isinstance(self.guard, Guard))


@dataclass(frozen=True)
class Wait:
    """Leave the request queued and ask again in the next cycle."""


@dataclass(frozen=True)
class Fail:
    text: str

    def __post_init__(self):
        _require(_plain(self.text))


@dataclass(frozen=True)
class TurnResult:
    """What a finished run left. exit is None if the agent never started."""

    text: str
    session: str | None
    exit: int | None
    # None, "timeout", "interrupted", or the reason a Guard gave ("guard" if the
    # check itself failed). guard tells which check ended the turn.
    ended: str | None
    guard: Literal["before", "after"] | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Verdict:
    status: Literal["done", "needs_reply", "failed"]
    text: str
    note: str = ""  # shown before the text
    notify: bool = True

    def __post_init__(self):
        _require(self.status in ("done", "needs_reply", "failed"))
        _require(isinstance(self.notify, bool))
        for value in (self.text, self.note):
            _require(isinstance(value, str))
            value.encode()


class TurnPolicy(Protocol):
    def prepare(self, turn: Turn) -> AbstractContextManager[Launch | Wait | Fail]: ...
    def prompt(self, turn: Turn, text: str) -> str: ...
    def judge(self, turn: Turn, result: TurnResult, verdict: Verdict) -> Verdict: ...


@dataclass(frozen=True)
class Plugin:
    name: str
    schema: Callable[[sqlite3.Connection], None] | None = None
    tools: Sequence[Callable] = ()
    messages: Mapping[str, str] = field(default_factory=dict)
    checks: Sequence[TextCheck] = ()
    inboxes: Sequence[Inbox] = ()
    turns: TurnPolicy | None = None
    destinations: Sequence[Destination] = ()
    workers: Sequence[Worker] = ()
    start: Callable[[], None] | None = None
    stop: Callable[[], None] | None = None


class _Tasks:
    """Stable Task API reference; unavailable until bind() installs the ledger."""

    def __init__(self):
        self._ledger = None

    def bind(self, ledger):
        self._ledger = ledger

    def _get(self):
        if self._ledger is None:
            raise RuntimeError("plugins.context")
        return self._ledger

    def __getattr__(self, name):
        return getattr(self._get(), name)


class CallTimeout(TimeoutError):
    """The relay stopped waiting. The plugin call itself may still be running."""


class _PluginFailure(Exception):
    """An error of plugin code that must not act on the relay itself.

    SystemExit and KeyboardInterrupt would end the event loop, CancelledError
    would pass for a cancelled request and StopIteration cannot enter a future.
    """

    def __init__(self, error):
        self.audit_kind = exception_kind(error)
        super().__init__(self.audit_kind)


class _Call:
    def __init__(self, fn):
        self._fn = fn
        self._done = threading.Event()
        self._value = None
        self._error = None

    def run(self):
        try:
            self._value = self._fn()
        except BaseException as error:  # noqa: BLE001
            self._error = error
        finally:
            self._done.set()

    def wait(self, timeout):
        return self._done.wait(timeout)

    def result(self, timeout):
        if not self._done.wait(timeout):
            raise CallTimeout()
        if self._error is not None:
            raise self._error
        return self._value

    def outcome(self):
        """The finished call's value, or its error as an ordinary exception."""
        try:
            return self.result(0)
        except BaseException as error:
            if isinstance(error, Exception) and not isinstance(error, StopIteration):
                raise
            raise _PluginFailure(error) from None


class _PluginThread:
    """One thread per plugin, so that stop can use what start opened there."""

    def __init__(self):
        self._calls = None

    @staticmethod
    def _loop(calls):
        while (call := calls.get()) is not None:
            call.run()

    def submit(self, fn):
        if self._calls is None:
            calls = SimpleQueue()
            threading.Thread(target=self._loop, args=(calls,), daemon=True).start()
            self._calls = calls
        call = _Call(fn)
        self._calls.put(call)
        return call

    def close(self):
        if self._calls is not None:
            self._calls.put(None)
            self._calls = None


def check_secrets(cfg, text):
    if cfg.checks.secrets and SECRET.search(
        unicodedata.normalize("NFKC", text).lower()
    ):
        raise Refuse(cfg.msg["secret"])


def _message_fields(text):
    try:
        return {
            field for _, field, _, _ in Formatter().parse(text) if field is not None
        }
    except ValueError:
        raise ValueError("plugins.messages") from None


def _validate_message(cfg, key, value):
    if (
        not isinstance(key, str)
        or not isinstance(value, str)
        or key not in CATALOG[cfg.server.language]
        or key in PRELOAD_KEYS
    ):
        raise ValueError("plugins.messages")
    if key == "marker":
        if not value or "\n" in value or "\r" in value or value != value.strip():
            raise ValueError("plugins.messages")
        return
    default_fields = _message_fields(CATALOG[cfg.server.language][key])
    if default_fields and _message_fields(value) != default_fields:
        raise ValueError("plugins.messages")


class Context:
    def __init__(self, cfg, config_path, root, tasks, entry, extensions):
        self._cfg = cfg
        self._config_path = Path(config_path)
        self._declared = frozenset(entry.secrets)
        self.settings = MappingProxyType(dict(entry.settings))
        self._root = Path(root)
        self._data_dir = None
        self._ready = False
        self._tasks = tasks
        self._extensions = extensions
        self.profiles = profiles.Profiles(cfg)

    @property
    def data_dir(self):
        if not self._ready or self._data_dir is None:
            raise RuntimeError("plugins.context")
        return self._data_dir

    @property
    def tasks(self):
        if not self._ready:
            raise RuntimeError("plugins.context")
        return self._tasks

    @property
    def inbox(self):
        if not self._ready:
            raise RuntimeError("plugins.context")
        return self._extensions.inboxes

    def cron(self, issues=None):
        return self._extensions.cron_items(issues)

    async def run(self, label, fn, *args):
        kind = None
        try:
            result = await self._extensions.call_plugin_tool(fn, *args)
            if not isinstance(result, dict):
                raise TypeError("plugins.tools.result")
        except asyncio.CancelledError:
            raise
        except Refuse as error:
            result, kind = {"error": str(error)}, exception_kind(error)
        except BaseException as error:  # noqa: BLE001
            result, kind = (
                {"error": self._cfg.msg["unavailable"]},
                exception_kind(error),
            )
        if not record_outcome(result, kind):
            audit(label, kind or result_kind(result), known_id(result.get("id")))
        return result

    def secret(self, name):
        if not isinstance(name, str) or name == "API_KEY" or name not in self._declared:
            raise ValueError("plugins.secrets")
        values, _ = config.credentials(
            self._config_path.with_name("secrets.env"), self._cfg.secret_names()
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


def _accepts_str(annotation):
    if annotation is Any or annotation is object or annotation is str:
        return True
    origin = get_origin(annotation)
    if origin is Annotated:
        return _accepts_str(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return any(_accepts_str(arg) for arg in get_args(annotation))
    return False


def _supported_annotation(annotation):
    if annotation is Any or annotation is object:
        return True
    if annotation is None or annotation is NoneType:
        return True
    if annotation in (str, int, float, bool):
        return True
    if annotation in (list, dict, Mapping):
        return True
    origin = get_origin(annotation)
    if origin is Annotated:
        return _supported_annotation(get_args(annotation)[0])
    if origin in (Union, UnionType):
        return all(_supported_annotation(arg) for arg in get_args(annotation))
    if origin is Literal:
        return all(
            isinstance(value, (str, int, float, bool)) or value is None
            for value in get_args(annotation)
        )
    if origin is list:
        args = get_args(annotation)
        return not args or _supported_annotation(args[0])
    if origin in (dict, Mapping):
        args = get_args(annotation)
        if not args:
            return True
        key, value = args
        return _accepts_str(key) and _supported_annotation(value)
    return False


def _allows_error(annotation):
    """Whether it is dict[str, T] with a T that accepts the text of an error."""
    args = get_args(annotation)
    return get_origin(annotation) is dict and len(args) == 2 and _accepts_str(args[1])


def _validate_tool(fn):
    try:
        signature = inspect.signature(fn)
        hints = get_type_hints(fn, include_extras=True)
    except Exception:  # noqa: BLE001
        raise ValueError("plugins.tools") from None
    for parameter in signature.parameters.values():
        if parameter.annotation is inspect.Parameter.empty:
            continue
        annotation = hints.get(parameter.name, parameter.annotation)
        if not _supported_annotation(annotation):
            raise ValueError("plugins.tools")
    if signature.return_annotation is inspect.Signature.empty:
        raise ValueError("plugins.tools")
    if not _allows_error(hints.get("return", signature.return_annotation)):
        raise ValueError("plugins.tools")
    try:
        metadata = Tool.from_function(fn).fn_metadata
    except Exception:  # noqa: BLE001
        raise ValueError("plugins.tools") from None
    if metadata.output_schema is None or metadata.wrap_output:
        # The result, and with it an error, would not reach clients as it is.
        raise ValueError("plugins.tools")


def _schema_objects(db):
    return {
        (row[0], row[1]): (row[2], row[3])
        for row in db.execute("select type,name,tbl_name,sql from sqlite_master")
        if not row[1].startswith("sqlite_")
    }


def _user_version(db):
    return db.execute("pragma user_version").fetchone()[0]


def _authorize_schema(action, arg1, arg2, _dbname, _source):
    if action == sqlite3.SQLITE_TRANSACTION:
        return sqlite3.SQLITE_DENY
    if (
        action == sqlite3.SQLITE_PRAGMA
        and arg2 is not None
        and arg1.lower() not in READ_PRAGMAS
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _apply_schema(db, plugin):
    prefix = plugin.name + "_"
    factories = (db.row_factory, db.text_factory)
    version = _user_version(db)
    before = _schema_objects(db)
    db.set_authorizer(_authorize_schema)
    try:
        plugin.schema(db)
    finally:
        db.set_authorizer(None)
    if (db.row_factory, db.text_factory) != factories or _user_version(db) != version:
        raise ValueError("plugins.schema")
    after = _schema_objects(db)
    for key in before.keys() | after.keys():
        if before.get(key) == after.get(key):
            continue
        _kind, name = key
        tbl_name = (after.get(key) or before.get(key))[0]
        if not name.startswith(prefix) or not tbl_name.startswith(prefix):
            raise ValueError("plugins.schema")


def safe_error(text, path, names, fallback="plugins.settings"):
    """The setting to report for a factory's ValueError, never a secret value."""
    if not PLUGIN_KEY.fullmatch(text):
        return fallback
    try:
        values, _ = config.credentials(path.with_name("secrets.env"), names)
    except (OSError, ValueError):
        return fallback
    if any(value.strip() and value.strip() in text for value in values.values()):
        return fallback
    return text


def _create_error(text, path, names):
    return safe_error(text, path, names)


class Extensions:
    def __init__(self, cfg, path=None, root=None):
        self.cfg = cfg
        self.plugins: list[Plugin] = []
        self.checks: list[TextCheck] = []
        self.sources: dict[str, Inbox] = {}
        self.destinations: dict[str, Destination] = {}
        self.turns: TurnPolicy | None = None
        self.contexts: list[Context] = []
        self.tool_fns: dict[str, Callable] = {}
        self.inboxes = Inboxes(self)
        path = path or Path.home() / ".config/hermes-mcp-relay/config.toml"
        root = root or Path.home() / ".local/state/hermes-mcp-relay"
        self.root = Path(root)
        self._tasks = _Tasks()
        self._threads: dict[str, _PluginThread] = {}
        # Set by the first signal: calls for MCP requests share what is left.
        self.deadline = None
        overrides: dict[str, str] = {}
        names = set()
        plugins_root = self.root / "plugins"
        for entry in cfg.plugins:
            context = Context(cfg, path, root, self._tasks, entry, self)
            factory = _factory(entry.use)
            try:
                plugin = factory(context)
            except KeyboardInterrupt:
                raise
            except ValueError as error:
                key = _create_error(str(error), Path(path), cfg.secret_names())
                raise ValueError(key) from None
            except BaseException:  # noqa: BLE001
                raise ValueError("plugins.use") from None
            if not isinstance(plugin, Plugin):
                raise ValueError("plugins.use")  # noqa: TRY004
            if not isinstance(plugin.name, str) or not PLUGIN_NAME.fullmatch(
                plugin.name
            ):
                raise ValueError("plugins.name")
            if plugin.destinations and (
                not isinstance(plugin.destinations, Sequence)
                or isinstance(plugin.destinations, (str, bytes))
            ):
                raise ValueError("plugins.destinations")
            if any(
                plugin.name == old
                or plugin.name.startswith(old + "_")
                or old.startswith(plugin.name + "_")
                for old in names
            ):
                raise ValueError("plugins.name")
            names.add(plugin.name)
            context._data_dir = plugins_root / plugin.name
            context._ready = True
            self._validate(plugin, cfg)
            destination_names = [
                destination.name for destination in plugin.destinations
            ]
            if len(set(destination_names)) != len(destination_names) or any(
                name in self.destinations for name in destination_names
            ):
                raise ValueError("plugins.destinations")
            if plugin.messages:
                for key, value in plugin.messages.items():
                    if key in overrides:
                        raise ValueError("plugins.messages")
                    _validate_message(cfg, key, value)
                    overrides[key] = value
            for check in plugin.checks:
                _signature(check, "", "", key="plugins.checks")
                self.checks.append(check)
            for inbox in plugin.inboxes:
                prefix = getattr(inbox, "prefix", None)
                checked = getattr(inbox, "checked", None)
                if (
                    not isinstance(prefix, str)
                    or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,32}", prefix)
                    or any(
                        prefix.startswith(old) or old.startswith(prefix)
                        for old in ("t_", "job-", *self.sources)
                    )
                ):
                    raise ValueError("plugins.inboxes.prefix")
                if not isinstance(checked, bool):
                    raise ValueError("plugins.inboxes")  # noqa: TRY004
                questions = getattr(inbox, "questions", None)
                answer = getattr(inbox, "answer", None)
                if not callable(questions) or not callable(answer):
                    raise ValueError("plugins.inboxes")  # noqa: TRY004
                _signature(questions, key="plugins.inboxes")
                _signature(answer, "", "", key="plugins.inboxes")
                self.sources[prefix] = inbox
            for fn in plugin.tools:
                name = getattr(fn, "__name__", None)
                if (
                    not callable(fn)
                    or not isinstance(name, str)
                    or not TOOL_NAME.fullmatch(name)
                    or name in self.tool_fns
                    or (cfg.tools.builtin and name in BUILTIN_TOOL_NAMES)
                ):
                    raise ValueError("plugins.tools")
                _validate_tool(fn)
                self.tool_fns[name] = fn
            if plugin.turns is not None:
                if self.turns is not None:
                    raise ValueError("plugins.turns")
                for method, count in (("prepare", 1), ("prompt", 2), ("judge", 3)):
                    fn = getattr(plugin.turns, method, None)
                    if not callable(fn):
                        raise ValueError("plugins.turns")  # noqa: TRY004
                    _signature(fn, *[None] * count, key="plugins.turns")
                self.turns = plugin.turns
            self.plugins.append(plugin)
            for destination in plugin.destinations:
                self.destinations[destination.name] = destination
            self._threads[plugin.name] = _PluginThread()
            self.contexts.append(context)
        cfg.override_messages(overrides)

    @staticmethod
    def _validate(plugin, cfg):
        if not callable(plugin.schema) and plugin.schema is not None:
            raise ValueError("plugins.schema")
        if not callable(plugin.start) and plugin.start is not None:
            raise ValueError("plugins.start")
        if not callable(plugin.stop) and plugin.stop is not None:
            raise ValueError("plugins.stop")
        for value, key in (
            (plugin.tools, "plugins.tools"),
            (plugin.checks, "plugins.checks"),
            (plugin.inboxes, "plugins.inboxes"),
            (plugin.destinations, "plugins.destinations"),
            (plugin.workers, "plugins.workers"),
        ):
            if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
                raise ValueError(key)  # noqa: TRY004
        for destination in plugin.destinations:
            name = getattr(destination, "name", None)
            if not isinstance(name, str) or not PLUGIN_NAME.fullmatch(name):
                raise ValueError("plugins.destinations")
            if not callable(getattr(destination, "target", None)) or not callable(
                getattr(destination, "send", None)
            ):
                raise ValueError("plugins.destinations")  # noqa: TRY004
            value = getattr(destination, "give_up_after", None)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError("plugins.destinations")
            _signature(destination.target, key="plugins.destinations")
            _signature(
                destination.send,
                Notice("", "", ""),
                key="plugins.destinations",
            )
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

    def prepare(self):
        if not self.plugins:
            return
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        plugins_root = self.root / "plugins"
        plugins_root.mkdir(mode=0o700, exist_ok=True)
        plugins_root.chmod(0o700)
        for context in self.contexts:
            directory = context._data_dir
            directory.mkdir(mode=0o700, exist_ok=True)
            directory.chmod(0o700)

    def bind(self, ledger):
        self._tasks.bind(ledger)

    def apply_schema(self, ledger):
        rejected = False
        try:
            with ledger.transaction() as db:
                for plugin in self.plugins:
                    if plugin.schema is None:
                        continue
                    try:
                        _apply_schema(db, plugin)
                    except KeyboardInterrupt:
                        raise
                    except BaseException:  # noqa: BLE001
                        rejected = True
                        raise ValueError("plugins.schema") from None
        except sqlite3.Error:
            # The rollback fails too when schema closed the connection.
            if not rejected:
                raise
            raise ValueError("plugins.schema") from None

    def _stop_plugins(self, plugins):
        for plugin in reversed(plugins):
            if plugin.stop is None:
                continue
            try:
                self._threads[plugin.name].submit(plugin.stop).result(PLUGIN_TIMEOUT)
            except KeyboardInterrupt:
                raise
            except BaseException as error:  # noqa: BLE001
                LOG.warning(
                    "plugin stop failed %s %s", plugin.name, type(error).__name__
                )
        for thread in self._threads.values():
            thread.close()

    def _start_plugin(self, plugin, stopping):
        """No limit until a signal arrives, then up to PLUGIN_TIMEOUT more."""
        call = self._threads[plugin.name].submit(plugin.start)
        while not call.wait(0.02):
            if stopping():
                return call.result(PLUGIN_TIMEOUT)
        return call.result(0)

    def start(self, stop=None):
        """Start in order. Once stop() is true, undo the finished starts instead."""
        stopping = stop or (lambda: False)
        for index, plugin in enumerate(self.plugins):
            if stopping():
                self._stop_plugins(self.plugins[:index])
                return False
            if plugin.start is None:
                continue
            try:
                self._start_plugin(plugin, stopping)
            except KeyboardInterrupt:
                self._stop_plugins(self.plugins[:index])
                raise
            except BaseException as error:  # noqa: BLE001
                shutdown = stopping()
                if shutdown:
                    LOG.warning(
                        "plugin start failed %s %s", plugin.name, type(error).__name__
                    )
                self._stop_plugins(self.plugins[:index])
                if shutdown:
                    return False
                raise ValueError("plugins.start") from None
        if stopping():
            self._stop_plugins(self.plugins)
            return False
        return True

    def stop(self):
        self._stop_plugins(self.plugins)

    def _call(self, fn):
        """Run a plugin function for an MCP request within the time limit.

        A timed-out call keeps its thread and can overlap with later calls.
        """
        timeout = PLUGIN_TIMEOUT
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise CallTimeout()
        call = _Call(fn)
        threading.Thread(target=share_audit(call.run), daemon=True).start()
        if not call.wait(timeout):
            raise CallTimeout()
        return call.outcome()

    def check(self, agent, text, *, secrets=True):
        if not text.strip() or "\0" in text:
            raise Refuse(self.cfg.msg["invalid"])
        if secrets:
            check_secrets(self.cfg, text)
        for check in self.checks:
            refusal = self._call(lambda check=check: check(agent, text))
            if refusal is not None:
                if not isinstance(refusal, str):
                    raise ValueError()
                raise Refuse(refusal)

    def answer(self, source, key, answer):
        try:
            return self._call(lambda: source.answer(key, answer))
        except CallTimeout:
            # The source may have stored the answer, or may still do so.
            raise Refuse(self.cfg.msg["unconfirmed"]) from None

    def cron_items(self, issues=None):
        for agent in self.cfg.scheduled:
            try:
                if profiles.exists(self.cfg, agent):
                    yield from profiles.cron(self.cfg, agent)
            except profiles.READ_ERRORS:
                if issues is not None:
                    issues["cron/" + agent] = self.cfg.msg["profile"]
                else:
                    LOG.warning("cron unavailable %s", agent)

    def _check_deadline(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise CallTimeout()

    async def _finished(self, future):
        """Wait within the shutdown deadline, or cancel the future.

        The result stays in the future: a CancelledError raised here always
        means that the caller is being cancelled.
        """
        try:
            while not future.done():
                self._check_deadline()
                await asyncio.wait((future,), timeout=0.05)
        finally:
            if not future.done():
                future.cancel()

    async def run_in_thread(self, fn):
        self._check_deadline()
        call = _Call(fn)
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def work():
            call.run()

            def finish():
                if not future.done():
                    future.set_result(None)

            try:
                loop.call_soon_threadsafe(finish)
            except RuntimeError:
                # The event loop closed after the caller stopped waiting.
                pass

        threading.Thread(target=share_audit(work), daemon=True).start()
        await self._finished(future)
        return call.outcome()

    async def call_plugin_tool(self, fn, *args, **kwargs):
        if inspect.iscoroutinefunction(fn):
            self._check_deadline()

            async def invoke():
                try:
                    return await fn(*args, **kwargs)
                except (Refuse, asyncio.CancelledError):
                    raise
                except BaseException as error:  # noqa: BLE001
                    raise _PluginFailure(error) from None

            task = asyncio.create_task(invoke())
            await self._finished(task)
            if task.cancelled():
                raise _PluginFailure(asyncio.CancelledError())
            return task.result()
        return await self.run_in_thread(lambda: fn(*args, **kwargs))

    def questions(self, issues, only=None):
        for prefix, source in self.sources.items():
            if only is not None and not only.startswith(prefix):
                continue
            try:
                items = {}
                for q in self._call(lambda source=source: list(source.questions())):
                    if (
                        not isinstance(q, Question)
                        or not q.id.startswith(prefix)
                        or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,96}", q.id)
                        or q.id in items
                        or not isinstance(q.title, str)
                        or not isinstance(q.body, str)
                    ):
                        raise ValueError()
                    if only is not None and q.id != only:
                        continue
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
