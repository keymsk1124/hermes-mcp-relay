import inspect
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from importlib import import_module
from typing import Protocol

from .messages import Refuse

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


def create(spec, kind):
    try:
        module, name = spec.split(":")
        plugin = getattr(import_module(module), name)()
        if kind == "checks":
            inspect.signature(plugin).bind("", "")
        else:
            inspect.signature(plugin.questions).bind()
            inspect.signature(plugin.answer).bind("", "")
        return plugin
    except Exception:  # noqa: BLE001
        raise ValueError(f"{kind}.plugins") from None


class Extensions:
    def __init__(self, cfg):
        self.cfg = cfg
        self.checks: list[TextCheck] = [create(s, "checks") for s in cfg.checks.plugins]
        self.sources: dict[str, Inbox] = {}
        for spec in cfg.inbox.plugins:
            source = create(spec, "inbox")
            prefix = getattr(source, "prefix", None)
            if (
                not isinstance(prefix, str)
                or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,32}", prefix)
                or any(
                    prefix.startswith(old) or old.startswith(prefix)
                    for old in ("t_", "job-", *self.sources)
                )
            ):
                raise ValueError("inbox.plugins.prefix")
            self.sources[prefix] = source

    def check(self, agent, text):
        if not text.strip() or "\0" in text:
            raise Refuse(self.cfg.msg["invalid"])
        if self.cfg.checks.secrets and SECRET.search(
            unicodedata.normalize("NFKC", text).lower()
        ):
            raise Refuse(self.cfg.msg["secret"])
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
