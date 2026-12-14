"""Request-scoped policy view over the existing MCP SDK server."""
from __future__ import annotations

import json
import time

from mcp import types
from mcp.server import Server
from starlette.concurrency import run_in_threadpool

from mcp_server.infra.errors import ForbiddenError, McpError, ValidationError
from mcp_server.protocol.registry import REGISTRY, get_policy_actions
from mcp_server.service.auth import _current_auth, check_path
from mcp_server.service.policy import (
    MAX_SQLITE_ID,
    PRODUCTION_CONSUMPTION_READ,
    WMS_LINES_ACTION,
    BoundPolicy,
)
from mcp_server.service.policy_reads import get_inventory, list_orders
from mcp_server.service.production_consumption import VIEW_FIELDS
from mcp_server.service.store_order import DEFAULT_LIMIT, MAX_LIMIT

_INPUT_SCHEMAS = {
    "items_detail": {
        "type": "object",
        "properties": {
            "item_id": {"type": "integer", "minimum": 1, "maximum": MAX_SQLITE_ID},
            "warehouse_code": {"type": "string", "minLength": 1},
        },
        "required": ["item_id", "warehouse_code"],
        "additionalProperties": False,
    },
    "store_order_list": {
        "type": "object",
        "properties": {
            "warehouse_code": {"type": "string", "minLength": 1},
            "status": {"type": "string", "enum": [
                "pending", "approved", "rejected", "shipped", "delivered", "cancelled",
            ]},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT},
            "offset": {"type": "integer", "minimum": 0, "maximum": MAX_SQLITE_ID, "default": 0},
        },
        "required": [],
        "additionalProperties": False,
    },
}
_HANDLERS = {"items_detail": get_inventory, "store_order_list": list_orders}
_POLICY_ONLY = {entry.name: entry for entry in REGISTRY if entry.policy_only}
_CLASSIC = {entry.name: entry for entry in REGISTRY if not entry.policy_only}
_INPUT_SCHEMAS.update({name: entry.tool.inputSchema for name, entry in _POLICY_ONLY.items()})
_HANDLERS.update({name: entry.handler for name, entry in _POLICY_ONLY.items()})


def _validate_arguments(schema: dict, arguments: dict) -> None:
    properties = schema["properties"]
    if not isinstance(arguments, dict) or not set(schema["required"]) <= arguments.keys() <= properties.keys():
        raise ValidationError("invalid_arguments")
    for key, value in arguments.items():
        spec = properties[key]
        if spec["type"] == "integer":
            if type(value) is not int or not spec["minimum"] <= value <= spec["maximum"]:
                raise ValidationError("invalid_arguments")
        elif spec["type"] == "object":
            _validate_arguments(spec, value)
        elif (
            not isinstance(value, str) or not value
            or ("enum" in spec and value not in spec["enum"])
            or ("maxLength" in spec and len(value) > spec["maxLength"])
        ):
            raise ValidationError("invalid_arguments")


def _input_schema(name: str, fields: tuple[str, ...]) -> dict:
    schema = _INPUT_SCHEMAS[name]
    if name == "store_order_list" and "status" not in fields:
        return {**schema, "properties": {key: value for key, value in schema["properties"].items() if key != "status"}}
    return schema


def _policy_tools(policy: BoundPolicy, actions: dict[str, str]) -> list[types.Tool]:
    tools = []
    for name, action in actions.items():
        if fields := policy.fields(action):
            if name in _POLICY_ONLY and action != PRODUCTION_CONSUMPTION_READ:
                tools.append(_POLICY_ONLY[name].tool.model_copy(deep=True))
                continue
            entry = _POLICY_ONLY.get(name)
            description = f"Read authorized storefront data. Returned record fields: {', '.join(fields)}."
            if entry:
                views = ", ".join(view for view, field in VIEW_FIELDS.items() if field in fields)
                description = f"{entry.tool.description} Granted views: {views}."
            tools.append(types.Tool(
                name=name, inputSchema=_input_schema(name, fields),
                description=description,
            ))
    return tools


def bind_policy_dispatch(server: Server, audit) -> None:
    actions = get_policy_actions()
    if actions.keys() != _INPUT_SCHEMAS.keys() or actions.keys() != _HANDLERS.keys():
        raise RuntimeError("Scoped policy adapters must match registered tools")
    # Scoped declarations never get written to SDK's shared legacy tool cache.
    legacy_list = server.request_handlers[types.ListToolsRequest]
    legacy_call = server.request_handlers[types.CallToolRequest]

    async def list_tools(request):
        ctx = _current_auth.get()
        if ctx is not None and ctx.managed_access:
            tools = [entry.tool.model_copy(deep=True) for entry in _CLASSIC.values()
                     if check_path(ctx, entry.access.method, entry.access.path)]
            return types.ServerResult(types.ListToolsResult(tools=tools))
        if ctx is None or ctx.policy is None:
            return await legacy_list(request)
        return types.ServerResult(types.ListToolsResult(tools=_policy_tools(ctx.policy, actions)))

    async def call_tool(request: types.CallToolRequest):
        ctx = _current_auth.get()
        name = request.params.name
        policy = ctx.policy if ctx is not None else None
        action = actions.get(name)
        if policy is None and name not in _POLICY_ONLY:
            entry = _CLASSIC.get(name)
            if ctx is None or not ctx.managed_access or (
                entry and check_path(ctx, entry.access.method, entry.access.path)
            ):
                return await legacy_call(request)

        started_ns = time.perf_counter_ns()
        fields = policy.fields(action) if policy is not None else ()
        status = 500
        try:
            if not fields:
                raise ForbiddenError("forbidden_tool")
            arguments = request.params.arguments or {}
            if request.params.model_extra:
                raise ValidationError("invalid_arguments")
            _validate_arguments(_input_schema(name, fields), arguments)
            if action == WMS_LINES_ACTION:
                payload = await run_in_threadpool(_HANDLERS[name], arguments, ctx=ctx)
            else:
                payload = await run_in_threadpool(_HANDLERS[name], policy, fields, **arguments)
            status = 200
        except McpError as exc:
            payload = exc.to_dict()
            status = exc.http_status
        except Exception:
            payload = {"error": "internal_error", "message": "internal_error"}
        finally:
            audit(name if fields else "restricted", status, started_ns)
        text = types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
        return types.ServerResult(types.CallToolResult(content=[text], isError=status != 200))

    server.request_handlers[types.ListToolsRequest] = list_tools
    server.request_handlers[types.CallToolRequest] = call_tool
