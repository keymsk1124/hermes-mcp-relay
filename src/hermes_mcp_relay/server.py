"""Authenticated Streamable HTTP endpoint."""

import asyncio
import hmac
from collections.abc import Mapping
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import Response

from . import tools
from .messages import Refuse


class Gate:
    def __init__(self, inner, key):
        self.inner = inner
        self.auth = b"Bearer " + key.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = [v for k, v in scope["headers"] if k == b"authorization"]
            if len(auth) != 1 or not hmac.compare_digest(auth[0], self.auth):
                return await Response(
                    status_code=401, headers={"WWW-Authenticate": "Bearer"}
                )(scope, receive, send)
            if scope["raw_path"] != b"/mcp" or scope["query_string"]:
                return await Response(status_code=404)(scope, receive, send)
        await self.inner(scope, receive, send)


def app(service, key):
    cfg = service.cfg.server
    msg = service.msg
    host = f"[{cfg.host}]" if ":" in cfg.host else cfg.host
    local = f"{host}:{cfg.port}"
    public = cfg.public_url or "http://" + local
    plugin_tools = service.extensions.tool_fns
    builtin_names = (
        set(tools.BUILTIN_TOOL_NAMES) if service.cfg.tools.builtin else set()
    )

    class Server(FastMCP):
        async def call_tool(self, name, arguments):
            token = tools.begin_audit()
            tool = self._tool_manager.get_tool(name)
            display = tool.name if tool else "?"
            kind = "invalid"
            result = {}
            try:
                if not tool or not isinstance(arguments, dict):
                    raise ValueError(msg["invalid"])
                if set(arguments) - tool.parameters["properties"].keys():
                    raise ValueError(msg["unknown"])
                if display in builtin_names and display in ("reply", "get_result"):
                    item = arguments.get("id")
                    if not isinstance(item, str) or not (
                        tools.fixed_id(item)
                        or item.startswith(tuple(service.extensions.sources))
                    ):
                        raise ValueError(msg["invalid"])
                try:
                    # FastMCP's second parsing pass would turn an agent named
                    # "null" into None and dispatch to the default agent.
                    args = tool.fn_metadata.arg_model.model_validate(
                        arguments, strict=True
                    )
                except Exception:  # noqa: BLE001
                    raise ValueError(msg["invalid"]) from None
                values = args.model_dump_one_level()
                try:
                    if display in plugin_tools:
                        result = await service.extensions.call_plugin_tool(
                            tool.fn, **values
                        )
                    else:
                        result = await tool.fn(**values)
                    if not isinstance(result, Mapping):
                        raise TypeError("plugins.tools.result")
                    converted = tool.fn_metadata.convert_result(dict(result))
                    kind = tools.final_kind(result)
                    return converted
                except asyncio.CancelledError as exc:
                    # A tool's own CancelledError arrives as another exception.
                    kind = tools.exception_kind(exc)
                    raise
                except BaseException as exc:  # noqa: BLE001
                    kind = tools.exception_kind(exc)
                    error = str(exc) if isinstance(exc, Refuse) else msg["unavailable"]
                    result = {"error": error}
                try:
                    return tool.fn_metadata.convert_result(result)
                except Exception:  # noqa: BLE001
                    raise ValueError(msg["unavailable"]) from None
            finally:
                # Audit from memory only: I/O here would block every request.
                given = arguments.get("id") if isinstance(arguments, dict) else None
                item = None
                if "error" not in result:
                    item = result.get("id")
                    if display in builtin_names:
                        item = tools.safe_identifier(item)
                    else:
                        item = tools.known_id(item)
                tools.audit(display, kind, item or tools.known_id(given))
                tools.end_audit(token)

    mcp = Server(
        cfg.name,
        stateless_http=True,
        json_response=True,
        max_request_body_size=65536,
        log_level="CRITICAL",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[local, urlsplit(public).netloc],
            allowed_origins=[public],
        ),
    )

    if service.cfg.tools.builtin:
        for fn in tools.builtin_tools(service):
            mcp.add_tool(fn)
    for fn in plugin_tools.values():
        try:
            mcp.add_tool(fn)
        except Exception:  # noqa: BLE001
            raise ValueError("plugins.tools") from None

    for tool in mcp._tool_manager.list_tools():
        tool.parameters["additionalProperties"] = False
    return Gate(mcp.streamable_http_app(), key)
