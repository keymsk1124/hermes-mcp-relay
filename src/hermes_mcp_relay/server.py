"""Authenticated Streamable HTTP endpoint."""

import hmac
import re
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
            try:
                tool = self._tool_manager.get_tool(name)
                if not tool or not isinstance(arguments, dict):
                    tools.audit(name, "invalid", tools.argument_id(arguments))
                    raise ValueError(msg["invalid"])
                if set(arguments) - tool.parameters["properties"].keys():
                    tools.audit(name, "invalid", tools.argument_id(arguments))
                    raise ValueError(msg["unknown"])
                if name in builtin_names and name in ("reply", "get_result"):
                    item = arguments.get("id")
                    if not isinstance(item, str) or not (
                        re.fullmatch(r"t_[a-f0-9]{6,32}|job-[a-f0-9]{12}", item)
                        or item.startswith(tuple(service.extensions.sources))
                    ):
                        tools.audit(name, "invalid", tools.argument_id(arguments))
                        raise ValueError(msg["invalid"])
                try:
                    # FastMCP's second parsing pass would turn an agent named
                    # "null" into None and dispatch to the default agent.
                    args = tool.fn_metadata.arg_model.model_validate(
                        arguments, strict=True
                    )
                except Exception:  # noqa: BLE001
                    tools.audit(name, "invalid", tools.argument_id(arguments))
                    raise ValueError(msg["invalid"]) from None
                values = args.model_dump_one_level()
                try:
                    if name in plugin_tools:
                        result = await service.extensions.call_plugin_tool(
                            tool.fn, **values
                        )
                    else:
                        result = await tool.fn(**values)
                except Refuse as exc:
                    result = {"error": str(exc)}
                    tools.audit(name, "error", tools.result_id(result, arguments))
                except KeyboardInterrupt:
                    raise
                except BaseException as exc:  # noqa: BLE001
                    result = {"error": msg["unavailable"]}
                    tools.audit(name, type(exc).__name__, tools.argument_id(arguments))
                else:
                    tools.audit(
                        name,
                        tools.result_kind(result),
                        tools.result_id(result, arguments),
                    )
                try:
                    return tool.fn_metadata.convert_result(result)
                except Exception:  # noqa: BLE001
                    raise ValueError(msg["invalid"]) from None
            finally:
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
