import os
import re
import secrets
import shutil
import stat
import tempfile
import tomllib
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
)

from .messages import CATALOG

PROFILE = r"^[a-z0-9][a-z0-9_-]{0,63}$"
Profile = Annotated[str, Field(pattern=PROFILE)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Server(Strict):
    name: str = Field(default="Hermes MCP Relay", min_length=1)
    host: str = Field(default="127.0.0.1", pattern=r"^[\w.:-]+$")
    port: int = Field(default=8765, ge=1, le=65535)
    public_url: str = ""
    language: Literal["en", "ja"] = "en"

    @field_validator("public_url")
    @classmethod
    def origin(cls, value):
        if value:
            u = urlsplit(value)
            if (
                u.scheme not in ("http", "https")
                or not u.hostname
                or u.username is not None
                or value != f"{u.scheme}://{u.netloc}"
                or not re.fullmatch(r"[A-Za-z0-9.\[\]:_-]+", u.netloc)
                or u.port == 0
            ):
                raise ValueError()
        return value


class Hermes(Strict):
    command: str = Field(default="hermes", min_length=1)
    home: str = Field(default="~/.hermes", min_length=1)

    @property
    def root(self):
        return Path(self.home).expanduser().absolute()

    def executable(self):
        path = shutil.which(os.path.expanduser(self.command))
        if not path and self.command == "hermes":
            path = shutil.which(str(Path.home() / ".local/bin/hermes"))
        if not path:
            raise ValueError("hermes.command")
        return os.path.abspath(path)


class Agents(Strict):
    allow: list[str] = []
    default: Profile = "default"
    wait_for_own_cron: list[Profile] = []
    max_pending: int = Field(default=5, ge=1)
    turn_timeout_minutes: float = Field(default=60, gt=0)

    @field_validator("allow")
    @classmethod
    def profiles(cls, value):
        if value != ["*"] and any(not re.fullmatch(PROFILE, x) for x in value):
            raise ValueError()
        return value

    def allows(self, agent):
        return self.allow == ["*"] or agent in self.allow


class Cron(Strict):
    agents: list[Profile] = []
    silent_texts: list[str] = []

    @field_validator("silent_texts")
    @classmethod
    def trimmed_silent_texts(cls, value):
        texts = []
        for text in value:
            text = text.strip()
            if not text:
                raise ValueError()
            texts.append(text)
        return texts


class PluginEntry(Strict):
    use: str
    secrets: list[str] = []
    settings: dict[str, Any] = Field(default_factory=dict)

    @field_validator("use")
    @classmethod
    def reference(cls, value):
        module, sep, factory = value.partition(":")
        if (
            not sep
            or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", module
            )
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", factory)
        ):
            raise ValueError()
        return value

    @field_validator("secrets")
    @classmethod
    def secret_names(cls, value):
        for name in value:
            if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name) or name == "API_KEY":
                raise ValueError()
        if len(set(value)) != len(value):
            raise ValueError()
        return value


class Checks(Strict):
    secrets: bool = True


class Notify(Strict):
    method: Literal["none", "webhook", "apps_script"] = "none"


class Log(Strict):
    file: str = ""

    @field_validator("file")
    @classmethod
    def path(cls, value):
        if "\0" in value:
            raise ValueError()
        return value


class Tools(Strict):
    builtin: bool = True


class Config(Strict):
    server: Server = Server()
    hermes: Hermes = Hermes()
    agents: Agents = Agents()
    cron: Cron = Cron()
    checks: Checks = Checks()
    notify: Notify = Notify()
    log: Log = Log()
    tools: Tools = Tools()
    plugins: list[PluginEntry] = []
    _messages: dict[str, str] = PrivateAttr(default_factory=dict)

    @property
    def msg(self):
        return {**CATALOG[self.server.language], **self._messages}

    def override_messages(self, values):
        self._messages = dict(values)

    def secret_names(self):
        return tuple(dict.fromkeys(n for p in self.plugins for n in p.secrets))

    @property
    def scheduled(self):
        return list(dict.fromkeys(a for a in self.cron.agents if self.agents.allows(a)))


def load(path):
    if path.is_symlink() or path.stat().st_mode & 0o022:
        raise ValueError("config.toml")
    with path.open("rb") as f:
        data = tomllib.load(f)
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        raise ValueError(
            ", ".join(".".join(map(str, e["loc"])) for e in exc.errors())
        ) from None


def credentials(path, names=()):
    for name in names:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", name) or name == "API_KEY":
            raise ValueError("secrets.env")
    allowed = {"API_KEY", "NOTIFY_URL", "NOTIFY_KEY", *names}
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "r"
    ) as f:
        info = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid()
        ):
            raise ValueError("secrets.env")
        values = {}
        for line in f:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, sep, value = line.strip().partition("=")
            if not sep or name not in allowed or name in values:
                raise ValueError("secrets.env")
            values[name] = value
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,}", values.get("API_KEY", "")):
            raise ValueError("API_KEY")
        return values, info.st_mtime


def init(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = path.with_name("secrets.env")
    if os.path.lexists(env) or os.path.lexists(path) or env == path:
        raise ValueError("config.toml / secrets.env")
    with path.open("x") as f:
        f.write(Path(__file__).with_name("config.example.toml").read_text())
    with os.fdopen(os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(f"API_KEY={secrets.token_urlsafe(32)}\nNOTIFY_URL=\nNOTIFY_KEY=\n")


def rotate(env, names=()):
    values, _ = credentials(env, names)
    values["API_KEY"] = secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile(dir=env.parent, mode="w", delete=False) as f:
        temp = Path(f.name)
        try:
            for k, v in values.items():
                f.write(f"{k}={v}\n")
            f.flush()
            os.fsync(f.fileno())
            temp.replace(env)
        finally:
            temp.unlink(missing_ok=True)
