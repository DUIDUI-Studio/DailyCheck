"""Authoritative MCP declarations, dispatch bindings and maintenance contracts.

Output shapes are internal regression metadata, never SDK outputSchema: the
existing TextContent(JSON) wire format and all handler behavior stay unchanged.
ACL metadata describes current enforcement, including legacy gaps; it grants
neither Bot execution nor external token permissions.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from mcp.types import Tool

from mcp_server.protocol.tools import (
    canonical,
    consumption,
    forecast,
    inbound,
    inventory,
    item_lifecycle,
    outbound,
    procurement,
    production_consumption,
    routing,
    store_order,
    wms,
)
from mcp_server.service.policy import (
    PRODUCTION_CONSUMPTION_READ,
    ROUTING_FIELDS,
    SAFE_FIELDS,
    WMS_LINES_ACTION,
    WMS_LINES_FIELDS,
)


def obj(**properties: dict) -> dict:
    """A verifiable minimum shape; extra business fields remain compatible."""
    return {"type": "object", "properties": properties, "required": list(properties)}


def array(row: dict) -> dict:
    return {"type": "array", "items": row}


INTEGER = {"type": "integer"}
NUMBER = {"type": "number"}
STRING = {"type": "string"}
BOOLEAN = {"type": "boolean"}
NULLABLE_STRING = {"type": ["string", "null"]}
ROW = {"type": "object"}
NULLABLE_NUMBER = {"type": ["number", "null"]}
NULLABLE_INTEGER = {"type": ["integer", "null"]}
PRODUCTION_REFERENCE = obj(run_id=INTEGER, line_id=INTEGER, created_at=STRING)
PRODUCTION_UNIT_GROUP = obj(
    unit=STRING, item_sku=STRING, canonical_item_id=NULLABLE_INTEGER,
    conversion_mode=STRING, grams_per_unit=NULLABLE_NUMBER, measurement_revision=INTEGER,
    line_count=INTEGER, planned_qty=NUMBER, manual_qty=NULLABLE_NUMBER,
    system_default_qty=NULLABLE_NUMBER, unknown_qty=NULLABLE_NUMBER,
)
PRODUCTION_SUMMARY = obj(
    warehouse_code=STRING, period_start=STRING, item_id=INTEGER, unit=NULLABLE_STRING,
    planned_count=INTEGER, manual_count=INTEGER, system_default_count=INTEGER, unknown_count=INTEGER,
    planned_qty=NULLABLE_NUMBER, manual_qty=NULLABLE_NUMBER,
    system_default_qty=NULLABLE_NUMBER, unknown_qty=NULLABLE_NUMBER, sample=PRODUCTION_REFERENCE,
    unit_groups=array(PRODUCTION_UNIT_GROUP), unknown_unit_count=INTEGER, unknown_unit_fraction=NUMBER,
)
PRODUCTION_LINE = obj(
    warehouse_code=STRING, item_id=INTEGER, unit=NULLABLE_STRING,
    planned_qty=NUMBER, booked_qty=NUMBER,
    unit_status=STRING, snapshot_source=NULLABLE_STRING, output_unit=NULLABLE_STRING,
    item_sku=NULLABLE_STRING, canonical_item_id=NULLABLE_INTEGER, bom_row_id=NULLABLE_INTEGER,
    bom_qty_per_unit=NULLABLE_NUMBER, conversion_mode=NULLABLE_STRING, grams_per_unit=NULLABLE_NUMBER,
    calculation_version=NULLABLE_INTEGER, measurement_revision=NULLABLE_INTEGER,
    booked_source={"type": "string", "enum": ["manual", "system_default", "unknown"]},
    **PRODUCTION_REFERENCE["properties"],
)
OUTBOUND_LIST_ROW = obj(id=INTEGER, item_id=INTEGER, quantity=NUMBER, rolled_back=INTEGER)
OUTBOUND_LIST_ROW["properties"].update(
    unit=NULLABLE_STRING, unit_status=STRING, snapshot_source=NULLABLE_STRING,
)
ITEM = obj(id=INTEGER, name=STRING, current_stock=NUMBER)
CANONICAL = obj(id=INTEGER, canonical_sku=STRING, name=STRING, unit=STRING, status=STRING)
DOCUMENT = obj(
    id=INTEGER, item_id=INTEGER, quantity=NUMBER, warehouse_code=STRING,
    doc_no=NULLABLE_STRING, line_no=NULLABLE_STRING,
    input_quantity={"type": ["number", "null"]}, factor=NUMBER,
    status=STRING, rolled_back={"type": ["integer", "null"]}, replayed=BOOLEAN, applied=BOOLEAN,
)
ORDER_CHANGE_OPERATION = obj(
    order_item_id=INTEGER, operation={"enum": ["cancel", "reduce", "replace"]},
    base_line_revision=INTEGER, baseline_quantity=STRING, baseline_shipped=STRING,
    remove_quantity=STRING, replacement={
        "anyOf": [
            obj(canonical_id=INTEGER, source_warehouse_code=STRING, unit=STRING,
                quantity=STRING, order_multiple=STRING, unit_price_snapshot=STRING, product=ROW),
            {"type": "null"},
        ],
    },
)
ORDER_CHANGE_TOTALS = obj(
    goods_amount=STRING, shipping_fee=STRING, total_amount=STRING,
    lines=array(obj(order_item_id=NULLABLE_INTEGER, canonical_id=INTEGER,
                    source_warehouse_code=STRING, quantity=STRING, unit=STRING,
                    line_amount=STRING, product=ROW)),
)


def page(key: str, row: dict) -> dict:
    return obj(**{key: array(row)}, total=INTEGER, limit=INTEGER, offset=INTEGER, truncated=BOOLEAN)


def canonical_page() -> dict:
    shape = page("items", CANONICAL)
    shape["properties"]["categories"] = array(ROW)
    shape["required"].append("categories")
    return shape


@dataclass(frozen=True)
class AccessContract:
    method: str
    path: str
    path_enforcement: str
    warehouse_scope: str


@dataclass(frozen=True)
class ToolRegistration:
    tool: Tool
    domain: str
    handler: Callable
    access: AccessContract
    output_shape: dict
    external_subset: bool
    bot_approved: bool
    tests: tuple[str, ...]
    compatibility: str = "preserved-input-description-and-TextContent-JSON"
    policy_action: str | None = None
    policy_only: bool = False
    # Option A: classic token enforcement uses these codes (path kept for audit/legacy).
    permission_codes: tuple[str, ...] = ()
    permission_match: str = "all"  # all = every code required; any = at least one

    @property
    def name(self) -> str:
        return self.tool.name

    @property
    def mode(self) -> str:
        return "read" if self.access.method == "GET" else "write"


_ROUTING_READ_OUTPUT = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "canonical": obj(id=INTEGER, canonical_sku=STRING, name=STRING, status=STRING, unit=STRING,
                         gram_per_unit=NUMBER, aux_unit=NULLABLE_STRING, aux_rate=NUMBER),
        "binding": obj(warehouse_code=STRING, items=array(obj(
            id=INTEGER, sku=STRING, unit=STRING, is_active=INTEGER, is_alias=INTEGER, is_orderable=INTEGER,
        ))),
        "routing": obj(
            configured_source=NULLABLE_STRING, effective_source=NULLABLE_STRING, orderable=BOOLEAN,
            reason=STRING, version=STRING, pause_id=NULLABLE_STRING, availability=STRING, existing_open_orders=INTEGER,
        ),
        "mode": obj(mcp_multi_warehouse=BOOLEAN, web_multi_warehouse={"type": ["boolean", "null"]},
                    writes_enabled=BOOLEAN),
    },
    "minProperties": 1,
}
_ROUTING_RECEIPT = obj(
    event_id=STRING, pause_id=STRING, canonical_id=INTEGER, warehouse_code=STRING, actor_id=INTEGER,
    decided_at=STRING, operation=STRING, before_state=STRING, after_state=STRING,
    before_version=STRING, version=STRING,
    evidence=obj(kind=STRING, reference=STRING, observed_at=STRING, quantity=STRING, unit=STRING),
)


def _routing_entry(name, action, handler, schema, description, shape):
    return ToolRegistration(
        tool=Tool(name=name, description=description, inputSchema=schema),
        domain="routing", handler=handler,
        access=AccessContract(
            "GET" if action == "read" else "POST", f"/api/v1/item-routing/{action}",
            "bound Gene policy only on StreamableHTTP /api/mcp/; no standalone REST endpoint",
            "exact authorized tenant/canonical/warehouse pair; transitions require original source",
        ),
        output_shape=shape, external_subset=False, bot_approved=False,
        tests=("tests/test_routing_stockout_http.py::test_gene_storefront_stockout",),
        policy_action=f"routing.{action}", policy_only=True,
    )


_REGISTRY_BASE = (
    ToolRegistration(
        tool=Tool(
            name="warehouse_list",
            title="List Warehouses",
            description="List all warehouses accessible to this token, returning code and display name. Returns: array of {code, name}.",
            inputSchema={
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        domain='inventory', handler=inventory.warehouse_list_impl,
        access=AccessContract('GET', '/api/v1/warehouses', 'none; Bot adapter checks the documented path', 'filter warehouses by token'),
        output_shape=array(obj(code=STRING, name=STRING)),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[warehouse_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="items_list",
            title="List Warehouse Items",
            description="List all items in a warehouse. Returns: array of {id, sku, name, category_id, category_name, current_stock, safety_stock, unit, unit_cost, gram_per_unit, updated_at}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    }
                },
                "required": ["warehouse_code"],
            },
        ),
        domain='inventory', handler=inventory.items_list_impl,
        access=AccessContract('GET', '/api/v1/items', 'handler', 'warehouse_code checked in handler/service'),
        output_shape=array(ITEM),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[items_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="items_detail",
            title="Get Item Detail",
            description="Get full details for a single inventory item by ID. Returns: {id, sku, name, category_id, category_name, current_stock, safety_stock, unit, unit_cost, gram_per_unit, updated_at}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "integer",
                        "description": "Item ID",
                    },
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                },
                "required": ["item_id", "warehouse_code"],
            },
        ),
        domain='inventory', handler=inventory.items_detail_impl,
        access=AccessContract('GET', '/api/v1/items/<id>', 'handler', 'warehouse_code checked in handler/service'),
        output_shape=array(ITEM),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[items_detail]",),
        policy_action="inventory.read",
    ),
    ToolRegistration(
        tool=Tool(
            name="movements_list",
            title="List Stock Movements",
            description="List recent stock movements (outbound requests and stocktake adjustments) for a warehouse. Returns: array of {id, type, item_id, item_name, qty, reason, created_at}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    }
                },
                "required": ["warehouse_code"],
            },
        ),
        domain='inventory', handler=inventory.movements_list_impl,
        access=AccessContract('GET', '/api/v1/movements', 'handler', 'warehouse_code checked in handler/service'),
        output_shape=array(obj(id=INTEGER, type=STRING, item_id=INTEGER, qty=NUMBER)),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[movements_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="restock_create",
            title="Create Restock",
            description='Create a restock (inbound) record. Returns: {id, item_id, quantity, warehouse_code, doc_no, line_no, input_quantity, factor, status, rolled_back, replayed, applied}. quantity is effective base units; replay does not apply stock again; deleted keys remain consumed.',
            inputSchema={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "integer",
                        "description": "Item ID",
                    },
                    "quantity": {
                        "type": "number",
                        "description": "Quantity to restock",
                    },
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                    "reason": {
                        "type": ["string", "null"],
                        "description": "Reason for restock (optional)",
                    },
                    'doc_no': {'type': 'string', 'minLength': 1, 'maxLength': 128, 'description': 'Opaque, case-sensitive identity; caller convention <source>:<external_doc_no> (e.g. juleng:JL-001); UTF-8 <=512 bytes, no controls or edge whitespace. Supply together with line_no; explicit null invalid.'},
                    'line_no': {'type': 'string', 'minLength': 1, 'maxLength': 64, 'description': 'Opaque line identity; preserves leading zeros; UTF-8 <=256 bytes, no controls or edge whitespace. Supply together with doc_no; explicit null invalid.'},
                    'factor': {'type': 'number', 'exclusiveMinimum': 0, 'default': 1, 'description': 'Finite positive source-to-base multiplier, applied once before 2dp HALF_EVEN rounding; may be used without a document key.'},
                },
                "required": ["item_id", "quantity", "warehouse_code"],
                "dependentRequired": {"doc_no": ["line_no"], "line_no": ["doc_no"]},
            },
        ),
        domain='inbound', handler=inbound.restock_create_impl,
        access=AccessContract('POST', '/api/v1/restock', 'handler', 'warehouse_code checked in handler/service'),
        output_shape=DOCUMENT,
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[restock_create]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="restock_list",
            title="List Restocks",
            description=(
                "List inbound restock requests for a warehouse with pagination. "
                "Returns: {items: [{id, item_id, item_name, quantity, status, reason, "
                "created_at, doc_no, line_no, input_quantity, factor}], total, limit, offset, truncated}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 100,
                        "description": "Page size (1-500, default 100).",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "Page offset (default 0; negative values are treated as 0).",
                    },
                },
                "required": ["warehouse_code"],
            },
        ),
        domain='inbound', handler=inbound.restock_list_impl,
        access=AccessContract('GET', '/api/v1/restock', 'handler', 'warehouse_code checked in handler/service'),
        output_shape=page("items", obj(id=INTEGER, item_id=INTEGER, quantity=NUMBER, status=STRING)),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[restock_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="purchase_receive",
            title="Receive Purchase Arrival",
            description=(
                "Gene purchase arrival posting. Reuses the restock document-write transaction. "
                "Requires a bound non-admin operator with stock.purchase_receive on the target "
                "warehouse, a registered inbound_source_lines row matching warehouse/item, "
                "paired doc_no/line_no, batch_code, and quantity/factor. Identical replay returns "
                "replayed=true; conflicting payload or source mismatch rejects without rewriting stock."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {"type": "string"},
                    "item_id": {"type": "integer"},
                    "quantity": {"type": "number", "exclusiveMinimum": 0},
                    "doc_no": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "Opaque source document identity",
                    },
                    "line_no": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 64,
                        "description": "Opaque source line identity",
                    },
                    "batch_code": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "description": "Caller batch / lot receipt identity",
                    },
                    "actor_id": {
                        "type": "integer",
                        "description": "Must match token bound_actor_id when presented",
                    },
                    "factor": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "default": 1,
                        "description": "Source-to-base multiplier before 2dp HALF_EVEN",
                    },
                    "reason": {"type": ["string", "null"]},
                },
                "required": [
                    "warehouse_code", "item_id", "quantity",
                    "doc_no", "line_no", "batch_code",
                ],
            },
        ),
        domain='inbound', handler=inbound.purchase_receive_impl,
        access=AccessContract(
            'POST', '/api/v1/restock/receive', 'handler',
            'warehouse must be in token scope; bound actor holds stock.purchase_receive; source line registered',
        ),
        output_shape=DOCUMENT,
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[purchase_receive]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="internal_receive",
            title="Receive Internal Ordinary Inbound",
            description=(
                "Internal ordinary warehouse receipt on an independent path, permission and "
                "business-key domain. Requires a bound non-admin operator with "
                "stock.internal_receive on the target warehouse, explicit unit, mandatory "
                "internal doc_no/line_no, batch_code and purpose. Same key with identical "
                "content replays the original receipt across Web/MCP without another stock "
                "increment; conflicting content rejects. preview=true is side-effect-free."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {"type": "string"},
                    "item_id": {"type": "integer"},
                    "quantity": {"type": "number", "exclusiveMinimum": 0},
                    "unit": {
                        "type": "string", "minLength": 1, "maxLength": 32,
                        "description": "Base unit or item aux_unit; server verifies conversion",
                    },
                    "doc_no": {
                        "type": "string", "minLength": 1, "maxLength": 128,
                        "description": "Stable internal document identity",
                    },
                    "line_no": {
                        "type": "string", "minLength": 1, "maxLength": 64,
                        "description": "Stable internal line identity",
                    },
                    "batch_code": {"type": "string", "minLength": 1, "maxLength": 128},
                    "purpose": {"type": "string", "minLength": 1, "maxLength": 255},
                    "manufacturer_lot": {
                        "type": "string", "maxLength": 128,
                        "description": "Only when evidenced; omitted/blank records unknown",
                    },
                    "preview": {"type": "boolean", "default": False},
                },
                "required": [
                    "warehouse_code", "item_id", "quantity", "unit",
                    "doc_no", "line_no", "batch_code", "purpose",
                ],
                "additionalProperties": False,
            },
        ),
        domain='inbound', handler=inbound.internal_receive_impl,
        access=AccessContract(
            'POST', '/api/v1/internal-receive', 'handler',
            'warehouse in token scope; bound non-admin actor holds stock.internal_receive; exact path',
        ),
        output_shape=obj(
            id={"type": ["integer", "null"]}, item_id=INTEGER, quantity=NUMBER,
            warehouse_code=STRING, doc_no=STRING, line_no=STRING,
            input_quantity=NUMBER, factor=NUMBER, unit=STRING, base_unit=STRING,
            batch_code=STRING, manufacturer_lot=STRING, purpose=STRING,
            channel={"type": ["string", "null"]}, created_by={"type": ["integer", "null"]},
            movement_id={"type": ["integer", "null"]}, before_quantity=NUMBER,
            after_quantity=NUMBER, created_at={"type": ["string", "null"]},
            status=STRING, rolled_back={"type": ["integer", "null"]},
            replayed=BOOLEAN, applied=BOOLEAN, preview=BOOLEAN,
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[internal_receive]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_forecast",
            title="Get Item Forecast",
            description="Get consumption forecast for an item. Returns: {item_id, warehouse_code, horizon_days, daily_avg, forecast_total, confidence, computed_at, data_status}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "integer",
                        "description": "Item ID",
                    },
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                    "horizon_days": {
                        "type": "integer",
                        "description": "Forecast horizon in days (1-90, default 14)",
                    },
                },
                "required": ["item_id", "warehouse_code"],
            },
        ),
        domain='forecast', handler=forecast.item_forecast_impl,
        access=AccessContract('GET', '/api/v1/forecast/item/<id>', 'handler', 'warehouse_code checked in handler/service'),
        output_shape=obj(item_id=INTEGER, warehouse_code=STRING, horizon_days=INTEGER, daily_avg=NUMBER, forecast_total=NUMBER, confidence=STRING, computed_at=STRING, data_status=STRING),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_forecast]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="procurement_store",
            title="Get Store Procurement",
            description="Get procurement recommendations for a store. Returns: {warehouse_code, computed_at, items: [{item_id, item_name, current_qty, in_transit_qty, daily_avg, forecast_total_horizon, safety_stock, suggested_qty}]}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    }
                },
                "required": ["warehouse_code"],
            },
        ),
        domain='procurement', handler=procurement.procurement_store_impl,
        access=AccessContract('GET', '/api/v1/procurement/store', 'handler', 'warehouse_code checked in handler/service'),
        output_shape=obj(warehouse_code=STRING, computed_at=STRING, items=array(obj(item_id=INTEGER, suggested_qty=NUMBER))),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[procurement_store]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="procurement_hub",
            title="Get Hub Procurement",
            description="Get procurement recommendations aggregated across all warehouses. Returns: {computed_at, items: [{item_id, item_name, total_suggested_qty, stores_needing, stores_detail}]}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (optional, for specific warehouse)",
                    },
                },
                "required": [],
            },
        ),
        domain='procurement', handler=procurement.procurement_hub_impl,
        access=AccessContract('GET', '/api/v1/procurement/hub', 'handler', 'filter authorized warehouses before aggregation'),
        output_shape=array(obj(item_id=INTEGER, total_suggested_qty=NUMBER, stores_needing=INTEGER, stores_detail=array(ROW))),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[procurement_hub]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="outbound_create",
            title="Create Outbound",
            description='Create an outbound record. Returns: {id, item_id, quantity, warehouse_code, doc_no, line_no, input_quantity, factor, status, rolled_back, replayed, applied}. quantity is effective base units; replay does not apply stock again; deleted keys remain consumed.',
            inputSchema={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "integer",
                        "description": "Item ID",
                    },
                    "quantity": {
                        "type": "number",
                        "description": "Quantity to outbound (must be <= current stock)",
                    },
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                    "reason": {
                        "type": ["string", "null"],
                        "description": "Reason for outbound (optional)",
                    },
                    'doc_no': {'type': 'string', 'minLength': 1, 'maxLength': 128, 'description': 'Opaque, case-sensitive identity; caller convention <source>:<external_doc_no> (e.g. juleng:JL-001); UTF-8 <=512 bytes, no controls or edge whitespace. Supply together with line_no; explicit null invalid.'},
                    'line_no': {'type': 'string', 'minLength': 1, 'maxLength': 64, 'description': 'Opaque line identity; preserves leading zeros; UTF-8 <=256 bytes, no controls or edge whitespace. Supply together with doc_no; explicit null invalid.'},
                    'factor': {'type': 'number', 'exclusiveMinimum': 0, 'default': 1, 'description': 'Finite positive source-to-base multiplier, applied once before 2dp HALF_EVEN rounding; may be used without a document key.'},
                },
                "required": ["item_id", "quantity", "warehouse_code"],
                "dependentRequired": {"doc_no": ["line_no"], "line_no": ["doc_no"]},
            },
        ),
        domain='outbound', handler=outbound.outbound_create_impl,
        access=AccessContract('POST', '/api/v1/outbound', 'handler', 'warehouse_code checked in service'),
        output_shape=DOCUMENT,
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[outbound_create]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="outbound_list",
            title="List Outbounds",
            description=(
                "List outbound requests for a warehouse with pagination. "
                "Returns: {items: [{id, item_id, item_name, quantity, reason, status, "
                "rolled_back, created_at}], total, limit, offset, truncated}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 100,
                        "description": "Page size (1-500, default 100).",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "Page offset (default 0; negative values are treated as 0).",
                    },
                },
                "required": ["warehouse_code"],
            },
        ),
        domain='outbound', handler=outbound.outbound_list_impl,
        access=AccessContract('GET', '/api/v1/outbound', 'handler', 'warehouse_code checked in service'),
        output_shape=page("items", OUTBOUND_LIST_ROW),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[outbound_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="outbound_rollback",
            title="Rollback Outbound",
            description="Roll back an outbound request: return stock to warehouse. Returns: {id, item_id, quantity}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "request_id": {
                        "type": "integer",
                        "description": "Outbound request ID to roll back",
                    },
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                },
                "required": ["request_id", "warehouse_code"],
            },
        ),
        domain='outbound', handler=outbound.outbound_rollback_impl,
        access=AccessContract('POST', '/api/v1/outbound/rollback', 'handler', 'warehouse_code checked in service'),
        output_shape=obj(id=INTEGER, item_id=INTEGER, quantity=NUMBER),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[outbound_rollback]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="warehouse_consumption",
            title="Warehouse Consumption Summary",
            description=(
                "Return per-item consumption summary for a warehouse with rank, qty, daily avg, turnover rate, and percentage. "
                "Returns: {items: [{rank, item_id, sku, name, category_name, unit, current_stock, safety_stock, "
                "consume_qty, active_days, daily_avg, turnover_rate, consume_pct, first_date, last_date}], "
                "warehouse_turnover: {window_days, warehouse_cogs_value, warehouse_avg_inventory_value, "
                "turnover_value, items_with_turnover, items_total, data_quality, method}}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                    "days": {
                        "type": "integer",
                        "enum": [7, 14, 30],
                        "description": "Time window: 7, 14, or 30 days (default 7)",
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["qty", "value", "turnover", "name"],
                        "description": "Sort by: qty (default), value, turnover, name",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max items to return (default 100, max 200)",
                    },
                },
                "required": ["warehouse_code"],
            },
        ),
        domain='consumption', handler=consumption.warehouse_consumption_impl,
        access=AccessContract('GET', '/api/v1/consumption/warehouse', 'handler', 'warehouse_code checked in service'),
        output_shape=obj(items=array(obj(item_id=INTEGER, consume_qty=NUMBER, rank=INTEGER)), warehouse_turnover=ROW),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[warehouse_consumption]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_consumption",
            title="Item Consumption Detail",
            description=(
                "Return consumption stats for a single item: 7d / 14d / 30d / monthly totals, weekly breakdown. "
                "Opt-in include_turnover adds a stocktake-anchored inventory turnover estimate. "
                "Returns: {item_id, sku, name, category_name, unit, current_stock, safety_stock, "
                "consume_7d{qty,window_days,daily_avg}, consume_14d{...}, consume_30d{...}, consume_monthly{...}, "
                "weekly[{...}], "
                "[opt-in when include_turnover=true: inventory_turnover]}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "item_id": {
                        "type": "integer",
                        "description": "Item ID",
                    },
                    "warehouse_code": {
                        "type": "string",
                        "description": "Warehouse code (e.g. WH001)",
                    },
                    "include_turnover": {
                        "type": "boolean",
                        "description": "If true, also return inventory_turnover (stocktake-anchored average-inventory estimate). Default false.",
                        "default": False,
                    },
                    "turnover_days": {
                        "type": "integer",
                        "enum": [7, 14, 30],
                        "description": "Window for the inventory_turnover calculation (default 30).",
                        "default": 30,
                    },
                },
                "required": ["item_id", "warehouse_code"],
            },
        ),
        domain='consumption', handler=consumption.item_consumption_impl,
        access=AccessContract('GET', '/api/v1/consumption/item/<id>', 'handler', 'warehouse_code checked in service'),
        output_shape=obj(item_id=INTEGER, consume_7d=obj(qty=NUMBER, window_days=INTEGER, daily_avg=NUMBER), consume_14d=ROW, consume_30d=ROW, consume_monthly=ROW, weekly=array(ROW)),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_consumption]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_list",
            title="List Canonical Items",
            description=(
                "List canonical master items with optional status/category/q filters. "
                "Returns: {items: [{id, canonical_sku, name, category_code, unit, "
                "gram_per_unit, aux_unit, aux_rate, selling_price, unit_cost, "
                "barcode, status, created_from, created_at, updated_at}], total, "
                "limit, offset, truncated, categories: [{code, name, item_count}]}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["active", "disabled"],
                        "description": "Optional status filter.",
                    },
                    "category_code": {
                        "type": "string",
                        "description": "Optional canonical category code filter (e.g. PRODUCE_CONSUMABLE).",
                    },
                    "q": {
                        "type": "string",
                        "description": "Optional keyword search across name / canonical_sku / barcode.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max items to return (default 200, max 500).",
                        "default": 200,
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Offset for pagination (default 0).",
                        "default": 0,
                    },
                },
                "required": [],
            },
        ),
        domain='canonical', handler=canonical.canonical_list_impl,
        access=AccessContract('GET', '/api/v1/canonical', 'handler', 'global; no token warehouse filtering'),
        output_shape=canonical_page(),
        external_subset=False, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_detail",
            title="Get Canonical Item",
            description=(
                "Get one canonical item with aliases and per-warehouse bindings. "
                "Returns: {canonical: {id, canonical_sku, name, ...}, "
                "bindings: [{warehouse_code, warehouse_type, id, sku, name, unit, "
                "canonical_id, is_alias, canonical_status, is_store_exclusive, "
                "is_active}], bound_warehouse_count}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "canonical_id": {
                        "type": "integer",
                        "description": "Canonical master item id.",
                    },
                },
                "required": ["canonical_id"],
            },
        ),
        domain='canonical', handler=canonical.canonical_detail_impl,
        access=AccessContract('GET', '/api/v1/canonical/<id>', 'handler', 'global bindings; no token warehouse filtering'),
        output_shape=obj(canonical=CANONICAL, bindings=array(ROW), bound_warehouse_count=INTEGER),
        external_subset=False, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_detail]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_categories",
            title="List Canonical Categories",
            description=(
                "List canonical categories with per-category item counts (for filter dropdowns). "
                "Returns: array of {code, name, item_count}."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        domain='canonical', handler=canonical.canonical_categories_impl,
        access=AccessContract('GET', '/api/v1/canonical/categories', 'handler', 'global; no token warehouse filtering'),
        output_shape=array(obj(code=STRING, name=STRING, item_count=INTEGER)),
        external_subset=False, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_categories]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_fanout_targets",
            title="List Fanout Target Warehouses",
            description=(
                "List warehouses eligible as fanout targets: storefront + rd + distribution_center. "
                "Returns: array of {code, name, warehouse_type}."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        domain='canonical', handler=canonical.canonical_fanout_targets_impl,
        access=AccessContract('GET', '/api/v1/canonical/fanout-targets', 'handler', 'global; no token warehouse filtering'),
        output_shape=array(obj(code=STRING, name=STRING, warehouse_type=STRING)),
        external_subset=False, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_fanout_targets]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_conflicts",
            title="List Open Canonical Conflicts",
            description=(
                "List status='open' canonical_conflicts optionally filtered by canonical_id. "
                "Returns: array of {id, canonical_id, warehouse_code, local_item_id, "
                "field, conflict_type, canonical_value, local_value, last_synced_value, "
                "status, canonical_sku, canonical_name, created_at}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "canonical_id": {
                        "type": "integer",
                        "description": "Optional canonical_id filter.",
                    },
                },
                "required": [],
            },
        ),
        domain='canonical', handler=canonical.canonical_conflicts_impl,
        access=AccessContract('GET', '/api/v1/canonical/conflicts', 'handler', 'global; no token warehouse filtering'),
        output_shape=array(obj(id=INTEGER, canonical_id=INTEGER, warehouse_code=STRING, status=STRING)),
        external_subset=False, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_conflicts]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_fanout_event",
            title="Get Fanout Event",
            description=(
                "Get one fanout/publish event with per-warehouse and per-item results. "
                "Returns: {event: {id, summary, status, started_by, started_at, "
                "completed_at, item_count, ...}, warehouses: [...], items: [...]}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "event_id": {"type": "integer", "description": "Fanout event id."},
                },
                "required": ["event_id"],
            },
        ),
        domain='canonical', handler=canonical.canonical_fanout_event_impl,
        access=AccessContract('GET', '/api/v1/canonical/fanout/event/<id>', 'handler', 'global; no token warehouse filtering'),
        output_shape={"anyOf": [obj(event=ROW, warehouses=array(ROW), items=array(ROW)), {"type": "null"}]},
        external_subset=False, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_fanout_event]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_create",
            title="Create Canonical Item",
            description=(
                "Create one canonical master item. Two-phase insert returns {id, canonical_sku, ...}. "
                "Requires the token's allowed_write_paths includes POST /api/v1/canonical."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Standard name (required)."},
                    "unit": {"type": "string", "description": "Unit (required)."},
                    "category_code": {"type": "string", "description": "Optional category code."},
                    "gram_per_unit": {"type": "number", "description": "Grams per unit (default 0)."},
                    "aux_unit": {"type": "string", "description": "Optional auxiliary unit (e.g. 克)."},
                    "aux_rate": {"type": "number", "description": "Aux unit conversion rate (default 0)."},
                    "barcode": {"type": "string", "description": "Optional barcode."},
                    "status": {
                        "type": "string",
                        "enum": ["active", "disabled"],
                        "description": "Status (default 'active'). Q3=deactivate_only — 'deleted' is rejected.",
                    },
                    "selling_price": {
                        "type": "number",
                        "description": "Optional selling price (only when Q6=canonical_managed; negative rejected).",
                    },
                    "unit_cost": {
                        "type": "number",
                        "description": "Optional unit cost (only when Q6=canonical_managed).",
                    },
                },
                "required": ["name", "unit"],
            },
        ),
        domain='canonical', handler=canonical.canonical_create_impl,
        access=AccessContract('POST', '/api/v1/canonical', 'handler', 'global; no token warehouse filtering'),
        output_shape=CANONICAL,
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_create]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_update",
            title="Update Canonical Item",
            description=(
                "Update editable fields on a canonical item. Only the listed properties "
                "are accepted; status='deleted' is rejected by Q3=deactivate_only. "
                "Returns the updated canonical row."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "canonical_id": {"type": "integer", "description": "Canonical master item id."},
                    "name": {"type": "string"},
                    "unit": {"type": "string"},
                    "category_code": {"type": "string"},
                    "gram_per_unit": {"type": "number"},
                    "aux_unit": {"type": "string"},
                    "aux_rate": {"type": "number"},
                    "barcode": {"type": "string"},
                    "status": {"type": "string", "enum": ["active", "disabled"]},
                    "selling_price": {"type": "number"},
                    "unit_cost": {"type": "number"},
                },
                "required": ["canonical_id"],
            },
        ),
        domain='canonical', handler=canonical.canonical_update_impl,
        access=AccessContract('POST', '/api/v1/canonical/<id>/update', 'handler', 'global; no token warehouse filtering'),
        output_shape=CANONICAL,
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_update]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_claim",
            title="Claim Item to Canonical",
            description=(
                "Claim one items row to a canonical_items row. Strict 4-column write "
                "(canonical_id / is_alias / canonical_status / updated_at); inventory / "
                "business fields untouched (Q7 §7.7.2). Returns the claim receipt."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {"type": "string", "description": "Warehouse code (e.g. WH001)."},
                    "local_item_id": {"type": "integer", "description": "items.id in the warehouse db."},
                    "canonical_id": {"type": "integer", "description": "canonical_items.id."},
                    "is_alias": {
                        "type": "boolean",
                        "default": False,
                        "description": "If true, keep the local name as an alias on the canonical item.",
                    },
                    "local_keep_name": {"type": "string", "description": "Optional alias name to record."},
                    "reason": {"type": "string", "description": "Optional reason / audit note."},
                },
                "required": ["warehouse_code", "local_item_id", "canonical_id"],
            },
        ),
        domain='canonical', handler=canonical.canonical_claim_impl,
        access=AccessContract('POST', '/api/v1/canonical/claim', 'handler', 'warehouse_code checked in service'),
        output_shape=obj(warehouse_code=STRING, local_item_id=INTEGER, canonical_id=INTEGER, request_id=INTEGER),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_claim]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_unclaim",
            title="Unclaim Item from Canonical",
            description=(
                "Unbind one items row from its canonical item. Symmetric to claim_item. "
                "Returns the unclaim receipt."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {"type": "string"},
                    "local_item_id": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["warehouse_code", "local_item_id"],
            },
        ),
        domain='canonical', handler=canonical.canonical_unclaim_impl,
        access=AccessContract('POST', '/api/v1/canonical/unclaim', 'handler', 'warehouse_code checked in service'),
        output_shape=obj(warehouse_code=STRING, local_item_id=INTEGER, canonical_id=INTEGER, action=STRING),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_unclaim]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_fanout",
            title="Fanout Canonical Items",
            description=(
                "Fanout canonical item fields to target warehouses (M2 关键路径). "
                "Q4=freeze: if local field diverges from last_synced and not force, "
                "the field is frozen. Returns {event_id, status, total_written, "
                "total_frozen, warehouses: [{code, status, error_message}], "
                "items: [...]}. warehouse_codes MUST include at least one "
                "distribution_center, otherwise new items cannot be ordered (P0-10)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "canonical_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Canonical item ids to publish.",
                    },
                    "warehouse_codes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Target warehouse codes. Must include at least one distribution_center.",
                    },
                    "action": {
                        "type": "string",
                        "enum": ["overwrite", "skip"],
                        "default": "overwrite",
                    },
                    "force": {
                        "type": "boolean",
                        "default": False,
                        "description": "Force override frozen fields (Q4=freeze bypass).",
                    },
                    "summary": {"type": "string", "description": "Optional event summary."},
                },
                "required": ["canonical_ids", "warehouse_codes"],
            },
        ),
        domain='canonical', handler=canonical.canonical_fanout_impl,
        access=AccessContract('POST', '/api/v1/canonical/fanout', 'handler', 'explicit warehouse_codes; no token warehouse filtering; distribution center required'),
        output_shape=obj(event_id=INTEGER, per_canonical=array(ROW), total_written=INTEGER, total_frozen=INTEGER, status=STRING),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_fanout]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_resolve_conflict",
            title="Resolve Canonical Conflict",
            description=(
                "Resolve one open canonical_conflict. decision ∈ "
                "{'keep_local', 'accept_canonical', 'waive'}. Returns "
                "{conflict_id, status}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "conflict_id": {"type": "integer"},
                    "decision": {
                        "type": "string",
                        "enum": ["keep_local", "accept_canonical", "waive"],
                    },
                    "note": {"type": "string", "description": "Optional resolution note."},
                },
                "required": ["conflict_id", "decision"],
            },
        ),
        domain='canonical', handler=canonical.canonical_resolve_conflict_impl,
        access=AccessContract('POST', '/api/v1/canonical/conflicts/<id>/resolve', 'handler', 'global; no token warehouse filtering'),
        output_shape=obj(conflict_id=INTEGER, status=STRING),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_resolve_conflict]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="canonical_set_binding_active",
            title="Set Warehouse Binding Active",
            description=(
                "P0-10 — Toggle a per-warehouse binding row's is_active flag. "
                "Only writes items.is_active + updated_at; inventory, history "
                "and master data fields are untouched. Returns "
                "{item_id, warehouse_code, canonical_id, active, quantity}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {"type": "string"},
                    "canonical_id": {"type": "integer"},
                    "active": {"type": "boolean"},
                },
                "required": ["warehouse_code", "canonical_id", "active"],
            },
        ),
        domain='canonical', handler=canonical.canonical_set_binding_active_impl,
        access=AccessContract('POST', '/api/v1/canonical/binding-active', 'handler', 'warehouse_code checked in service'),
        output_shape=obj(item_id=INTEGER, warehouse_code=STRING, canonical_id=INTEGER, active=BOOLEAN, quantity=NUMBER),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[canonical_set_binding_active]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_list",
            title="List Store Orders",
            description=(
                "List store orders (store ordering / DC transfer documents) visible to "
                "this token. Read-only. Visibility is by participating warehouse: an "
                "order is visible when the token is allowed on its store warehouse or "
                "on ANY participating warehouse (a line's source warehouse, with the "
                "header DC as legacy fallback). ACL expansion (explicit): a token "
                "allowed on any participating warehouse can read the full order, "
                "including line items fulfilled by other warehouses and their amounts. "
                "Optional filters: warehouse_code (matches the store side or any "
                "participating warehouse of an order), status, limit, offset. Returns: "
                "{orders: [{id, order_no, store_warehouse_code, "
                "dc_warehouse_code, flow_type, status, requested_by, expected_delivery_date, "
                "created_at, updated_at, ...}], total, limit, offset, truncated}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "warehouse_code": {
                        "type": "string",
                        "description": (
                            "Optional warehouse code filter; matches an order whose "
                            "store warehouse or any participating warehouse is this "
                            "warehouse (e.g. wh_000)."
                        ),
                    },
                    "status": {
                        "type": "string",
                        "enum": [
                            "pending",
                            "approved",
                            "rejected",
                            "shipped",
                            "delivered",
                            "cancelled",
                        ],
                        "description": "Optional order status filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 200,
                        "description": "Page size (1-500, default 200).",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 0,
                        "description": "Page offset (default 0).",
                    },
                },
                "required": [],
            },
        ),
        domain='store_order', handler=store_order.store_order_list_impl,
        access=AccessContract('GET', '/api/v1/store-orders', 'handler; exact path or path plus slash', 'any participating warehouse grants full order visibility, including other warehouses; optional warehouse filter'),
        output_shape=page("orders", obj(id=INTEGER, order_no=STRING, store_warehouse_code=STRING, dc_warehouse_code=STRING, status=STRING)),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[store_order_list]",),
        policy_action="orders.read",
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_detail",
            title="Get Store Order Detail",
            description=(
                "Get one store order with its header, line items, deliveries, receipts "
                "and status history. Read-only. Visible when the token is allowed on the "
                "store warehouse or on ANY participating warehouse; ACL expansion "
                "(explicit): such a token can read the full order, including line items "
                "fulfilled by other warehouses, their amounts and the receipt history. "
                "Returns: {order: {id, order_no, "
                "store_warehouse_code, dc_warehouse_code, flow_type, status, ...}, "
                "items: [{id, canonical_id, canonical_name, dc_item_id, dc_item_bound, "
                "source_warehouse_code, quantity, fulfilled_quantity, shipped_quantity, "
                "unit, status}], deliveries: [{..., warehouse_code}], receipts: [...], "
                "status_history: [...]}."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "integer",
                        "description": "Store order id (store_orders.id).",
                    },
                },
                "required": ["order_id"],
            },
        ),
        domain='store_order', handler=store_order.store_order_detail_impl,
        access=AccessContract('GET', '/api/v1/store-orders/<id>', 'handler; exact path or path plus slash', 'any participating warehouse grants full order visibility, including other warehouses'),
        output_shape=obj(order=obj(id=INTEGER, order_no=STRING, status=STRING,
            change_revision=INTEGER, amount_state=STRING, goods_amount=NULLABLE_STRING,
            total_amount=NULLABLE_STRING, shipping_rule_state=STRING, change_history=array(ROW)),
            items=array(obj(id=INTEGER, quantity=NUMBER, original_quantity=NUMBER,
                line_revision=INTEGER, unit_price_snapshot=NULLABLE_STRING, price_state=STRING,
                line_amount=NULLABLE_STRING, ship_blocked_reason=NULLABLE_STRING)),
            deliveries=array(ROW), receipts=array(ROW), status_history=array(ROW)),
        external_subset=True, bot_approved=True,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[store_order_detail]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_shipment_export",
            title="Export Store Order Shipment Workbook",
            description=(
                "Download the system-generated store-order Excel for one committed "
                "shipment batch from a distribution center. Reuses the same workbook "
                "renderer as Web. Token must cover the shipping DC on the store-orders "
                "read path and bind a non-admin operator with explicit order.ship "
                "(same MCP ship gate; no Web staff ladder). Returns base64 XLSX bytes, "
                "the original filename (including 资料待补 when mapping fields are "
                "incomplete), and complete=false when that marker applies. Does not "
                "mutate stock or order state."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {"type": "integer", "description": "store_orders.id"},
                    "batch_id": {
                        "type": "integer",
                        "description": "store_order_deliveries.id for the committed batch",
                    },
                    "operator_warehouse_code": {
                        "type": "string",
                        "description": "DC code that owns the shipment batch",
                    },
                    "actor_id": {
                        "type": "integer",
                        "description": "Active ship-capable user id; must match token binding",
                    },
                },
                "required": ["order_id", "batch_id", "operator_warehouse_code"],
            },
        ),
        domain='store_order', handler=store_order.store_order_shipment_export_impl,
        access=AccessContract(
            'GET', '/api/v1/store-orders/<id>/deliveries/<batch_id>/export', 'handler',
            'shipping DC in token scope; bound actor holds explicit order.ship',
        ),
        output_shape=obj(
            order_id=INTEGER, batch_id=INTEGER, operator_warehouse_code=STRING,
            filename=STRING, content_type=STRING, encoding=STRING,
            content_base64=STRING, complete=BOOLEAN,
        ),
        external_subset=False, bot_approved=False,
        tests=(
            "tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape"
            "[store_order_shipment_export]",
        ),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_review",
            title="Review Store Order",
            description=(
                "Approve or reject a pending store order / transfer. Token must cover "
                "EVERY participating warehouse and bind a non-admin operator "
                "(bound_actor_id); actor_id must match that binding (or be omitted) and "
                "hold order.approve on all those warehouses. Returns applied/replayed "
                "plus the store_order_detail envelope. Does not accept change proposals, "
                "ship, receive, or cancel."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {"type": "integer", "description": "store_orders.id"},
                    "decision": {
                        "type": "string",
                        "enum": ["approved", "rejected"],
                        "description": "approved or rejected",
                    },
                    "actor_id": {
                        "type": "integer",
                        "description": "Active user id recorded as the reviewer",
                    },
                    "note": {
                        "type": ["string", "null"],
                        "description": "Optional review note",
                    },
                },
                "required": ["order_id", "decision", "actor_id"],
            },
        ),
        domain='store_order', handler=store_order.store_order_review_impl,
        access=AccessContract(
            'POST', '/api/v1/store-orders/<id>/review', 'handler',
            'token must cover all participating warehouses; actor audited',
        ),
        output_shape=obj(applied=BOOLEAN, replayed=BOOLEAN, order=obj(id=INTEGER, status=STRING)),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[store_order_review]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_ship",
            title="Ship Store Order Lines",
            description=(
                "Ship outstanding quantities for one source warehouse on an approved "
                "order. Token must bind a non-admin operator; actor_id must match and "
                "hold explicit order.ship (MCP does not use Web staff ladder). "
                "operator_warehouse_code must match each line's frozen source; op_no is "
                "the idempotency key (identical replay returns replayed=true)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {"type": "integer"},
                    "actor_id": {"type": "integer", "description": "Active shipper user id"},
                    "operator_warehouse_code": {
                        "type": "string",
                        "description": "DC code that owns the lines being shipped",
                    },
                    "op_no": {
                        "type": "string",
                        "description": "Caller-supplied idempotency key",
                    },
                    "line_qty": {
                        "type": "object",
                        "description": "Map of store_order_items.id -> positive qty",
                        "additionalProperties": {"type": "number"},
                    },
                    "tracking_note": {"type": ["string", "null"]},
                },
                "required": [
                    "order_id", "actor_id", "operator_warehouse_code", "op_no", "line_qty",
                ],
            },
        ),
        domain='store_order', handler=store_order.store_order_ship_impl,
        access=AccessContract(
            'POST', '/api/v1/store-orders/<id>/ship', 'handler',
            'operator warehouse must be in token scope and own the shipped lines',
        ),
        output_shape=obj(
            applied=BOOLEAN, replayed=BOOLEAN, op_no=STRING,
            operator_warehouse_code=STRING, order=obj(id=INTEGER, status=STRING),
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[store_order_ship]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_receive",
            title="Receive Store Order Lines",
            description=(
                "Receive shipped quantities into the order destination warehouse via "
                "receive_partial. Token must bind a non-admin operator; actor_id must "
                "match and hold explicit order.receive on the receiving warehouse "
                "(MCP does not use the Web manager/admin ladder). op_no is the "
                "idempotency key; identical replay returns replayed=true."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {"type": "integer"},
                    "actor_id": {"type": "integer"},
                    "op_no": {
                        "type": "string",
                        "description": "Caller-supplied idempotency key",
                    },
                    "item_qty": {
                        "type": "object",
                        "description": "Map of store_order_items.id -> positive qty",
                        "additionalProperties": {"type": "number"},
                    },
                    "note": {"type": ["string", "null"]},
                },
                "required": ["order_id", "op_no", "item_qty"],
            },
        ),
        domain='store_order', handler=store_order.store_order_receive_impl,
        access=AccessContract(
            'POST', '/api/v1/store-orders/<id>/receive', 'handler',
            'receiving warehouse must be in token scope; actor holds order.receive',
        ),
        output_shape=obj(
            applied=BOOLEAN, replayed=BOOLEAN, op_no=STRING,
            receiving_warehouse_code=STRING, order=obj(id=INTEGER, status=STRING),
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[store_order_receive]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_create",
            title="Create Store Order or Transfer",
            description=(
                "Create a store_order (cart submit) or dc_transfer document. Token must "
                "bind a non-admin operator; actor_id must match. flow_type=store_order "
                "requires store_warehouse_code and items plus bound actor order.create; "
                "flow_type=dc_transfer requires from/to warehouses and transfer.create "
                "on the source DC. Does not grant inventory or canonical writes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "flow_type": {
                        "type": "string",
                        "enum": ["store_order", "dc_transfer"],
                    },
                    "actor_id": {"type": "integer"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "canonical_id": {"type": "integer"},
                                "quantity": {"type": "number"},
                                "unit": {"type": "string"},
                            },
                            "required": ["canonical_id", "quantity"],
                        },
                    },
                    "store_warehouse_code": {"type": "string"},
                    "dc_warehouse_code": {"type": "string"},
                    "from_warehouse_code": {"type": "string"},
                    "to_warehouse_code": {"type": "string"},
                    "expected_delivery_date": {"type": ["string", "null"]},
                    "note": {"type": ["string", "null"]},
                    "confirm_price_change": {"type": "boolean", "default": False},
                },
                "required": ["flow_type", "actor_id", "items"],
            },
        ),
        domain='store_order', handler=store_order.store_order_create_impl,
        access=AccessContract(
            'POST', '/api/v1/store-orders', 'handler',
            'store/from/to warehouses must be in token scope',
        ),
        output_shape=obj(applied=BOOLEAN, replayed=BOOLEAN, order=obj(id=INTEGER, status=STRING)),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[store_order_create]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_change_submit",
            title="Submit Store Order Change Proposal",
            description=(
                "Submit a whole-order change proposal (application only). Does NOT "
                "accept or reject the proposal — accept remains a separate Web "
                "decision. request_key is idempotent. Token must bind a non-admin "
                "operator; actor_id must match and hold order.approve on original and "
                "replacement source DCs; token must cover all those DCs. Supply "
                "seen_digest from preview to detect quote or line changes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {"type": "integer"},
                    "actor_id": {"type": "integer"},
                    "current_warehouse_code": {
                        "type": "string",
                        "description": "Participating DC used as propose context",
                    },
                    "request_key": {
                        "type": "string",
                        "description": "Idempotency key for this change command",
                    },
                    "intent": {
                        "type": "object",
                        "description": "Same intent object as Web order change preview",
                    },
                    "seen_digest": {
                        "type": "string",
                        "description": "Digest from preview. Legacy callers may omit it.",
                    },
                },
                "required": [
                    "order_id", "actor_id", "current_warehouse_code",
                    "request_key", "intent",
                ],
            },
        ),
        domain='store_order', handler=store_order.store_order_change_submit_impl,
        access=AccessContract(
            'POST', '/api/v1/store-orders/<id>/changes', 'handler',
            'original and replacement source DCs in token scope; actor holds order.approve on all',
        ),
        output_shape=obj(
            applied=BOOLEAN, replayed=BOOLEAN, request_key=STRING,
            proposal_id=INTEGER, status=STRING,
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[store_order_change_submit]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_change_preview",
            title="Preview Store Order Change Proposal",
            description=(
                "Preview a whole-order change without writing. Requires a token-bound "
                "non-admin operator with order.approve and token scope covering all "
                "original and replacement source DCs. Review before/after lines, goods, "
                "shipping and totals. Pass digest to submit as seen_digest."
            ),
            inputSchema=obj(
                order_id=INTEGER, actor_id=INTEGER, current_warehouse_code=STRING,
                intent={
                    "type": "object",
                    "properties": {
                        "base_change_revision": INTEGER,
                        "reason": STRING,
                        "lines": array({
                            "type": "object",
                            "properties": {
                                "order_item_id": INTEGER,
                                "operation": {"enum": ["cancel", "reduce", "replace"]},
                                "remove_quantity": {"type": ["number", "string"]},
                                "replacement_canonical_id": INTEGER,
                                "replacement_quantity": {"type": ["number", "string"]},
                            },
                            "required": ["order_item_id", "operation"],
                        }),
                        "historical_prices": ROW,
                        "after_fee": {"type": ["number", "string", "null"]},
                        "fee_reference": STRING,
                        "fee_note": STRING,
                    },
                    "required": ["base_change_revision", "reason", "lines"],
                },
            ),
        ),
        domain="store_order", handler=store_order.store_order_change_preview_impl,
        access=AccessContract(
            "GET", "/api/v1/store-orders/<id>/changes/preview", "handler",
            "original and replacement source DCs in token scope; actor holds order.approve on all",
        ),
        output_shape=obj(
            order_id=INTEGER, base_change_revision=INTEGER, digest=STRING,
            required_warehouses=array(STRING), before=ORDER_CHANGE_TOTALS,
            after=ORDER_CHANGE_TOTALS, delta=STRING, fee_basis=STRING,
            operations=array(ORDER_CHANGE_OPERATION),
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_store_order_mcp_change.py::test_proposer_path_and_serialized_shapes",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_change_detail",
            title="Get Store Order Change Proposal",
            description="Read a proposal status, decision and line operations for a visible order.",
            inputSchema=obj(order_id=INTEGER, proposal_id=INTEGER),
        ),
        domain="store_order", handler=store_order.store_order_change_detail_impl,
        access=AccessContract(
            "GET", "/api/v1/store-orders/<id>/changes/<proposal_id>", "handler",
            "any participating warehouse or destination grants full proposal visibility",
        ),
        output_shape=obj(
            order_id=INTEGER, proposal_id=INTEGER, sequence=INTEGER, status=STRING,
            base_change_revision=INTEGER, proposed_by=INTEGER, reason=STRING, created_at=STRING,
            decided_by=NULLABLE_INTEGER, decided_at=NULLABLE_STRING, decision_note=NULLABLE_STRING,
            stale_reason=NULLABLE_STRING, required_warehouses=array(STRING),
            lines=array(ORDER_CHANGE_OPERATION),
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_store_order_mcp_change.py::test_proposer_path_and_serialized_shapes",),
    ),
    ToolRegistration(
        tool=Tool(
            name="store_order_change_withdraw",
            title="Withdraw Store Order Change Proposal",
            description=(
                "Withdraw a pending proposal as the proposer or an authorized joint "
                "approver. The token must bind an active non-admin operator and cover "
                "every current and proposal-required source DC. The operator must "
                "currently hold order.approve on each of those DCs. request_key is idempotent."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": INTEGER, "proposal_id": INTEGER, "actor_id": INTEGER,
                    "current_warehouse_code": STRING, "request_key": STRING, "note": NULLABLE_STRING,
                },
                "required": [
                    "order_id", "proposal_id", "actor_id", "current_warehouse_code", "request_key",
                ],
            },
        ),
        domain="store_order", handler=store_order.store_order_change_withdraw_impl,
        access=AccessContract(
            "POST", "/api/v1/store-orders/<id>/changes/<proposal_id>/withdraw", "handler",
            "token covers all current and proposal-required source DCs; "
            "proposer or joint approver currently holds order.approve on each",
        ),
        output_shape=obj(proposal_id=INTEGER, status=STRING, request_key=STRING),
        external_subset=False, bot_approved=False,
        tests=("tests/test_store_order_mcp_change.py::test_proposer_path_and_serialized_shapes",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_list",
            title="List Lifecycle Canonical Items",
            description=(
                "List canonical items for Gene item-lifecycle operators. Read path "
                "/api/v1/item-lifecycle. Does not grant global canonical admin writes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "status": {"type": ["string", "null"]},
                    "category_code": {"type": ["string", "null"]},
                    "q": {"type": ["string", "null"]},
                    "limit": {"type": "integer"},
                    "offset": {"type": "integer"},
                },
                "required": [],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_list_impl,
        access=AccessContract(
            "GET", "/api/v1/item-lifecycle", "handler",
            "managed token and live actor: current source DC or recorded origin in scope; legacy path behavior preserved",
        ),
        output_shape=obj(items=array(ROW), total=INTEGER, limit=INTEGER, offset=INTEGER, truncated=BOOLEAN),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_detail",
            title="Lifecycle Canonical Detail",
            description=(
                "Canonical detail plus in-scope warehouse bindings and source route. "
                "Cross-warehouse bindings outside the token warehouse list are omitted."
            ),
            inputSchema={
                "type": "object",
                "properties": {"canonical_id": {"type": "integer"}},
                "required": ["canonical_id"],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_detail_impl,
        access=AccessContract(
            "GET", "/api/v1/item-lifecycle/<id>", "handler",
            "managed token and live actor: in-scope source DC and bindings; legacy bindings filtered to token warehouses",
        ),
        output_shape=obj(
            canonical=ROW, bindings=array(ROW), bound_warehouse_count=INTEGER,
            source_warehouse_code=NULLABLE_STRING,
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_detail]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_create",
            title="Create Lifecycle Canonical Item",
            description=(
                "Create a canonical item without price fields. Requires bound non-admin "
                "actor with item.lifecycle.create on every token warehouse. New items are "
                "not orderable until set_source + publish."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "actor_id": {"type": "integer"},
                    "name": {"type": "string"},
                    "unit": {"type": "string"},
                    "category_code": {"type": ["string", "null"]},
                    "gram_per_unit": {"type": "number"},
                    "aux_unit": {"type": ["string", "null"]},
                    "aux_rate": {"type": "number"},
                    "barcode": {"type": ["string", "null"]},
                },
                "required": ["actor_id", "name", "unit"],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_create_impl,
        access=AccessContract(
            "POST", "/api/v1/item-lifecycle", "handler",
            "bound actor; scoped warehouses; no price writes",
        ),
        output_shape=obj(applied=BOOLEAN, canonical=ROW),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_create]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_update",
            title="Update Lifecycle Canonical Fields",
            description=(
                "Update whitelist fields (name/unit/aux/category/barcode) and, with explicit "
                "warehouse_codes, sync existing binding category and/or set master purchase "
                "cost plus store selling price on those bindings only. Rejects status, "
                "is_active and inventory fields. Generic fanout still does not rewrite "
                "existing category_id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "actor_id": {"type": "integer"},
                    "canonical_id": {"type": "integer"},
                    "name": {"type": ["string", "null"]},
                    "unit": {"type": ["string", "null"]},
                    "category_code": {"type": ["string", "null"]},
                    "gram_per_unit": {"type": ["number", "null"]},
                    "aux_unit": {"type": ["string", "null"]},
                    "aux_rate": {"type": ["number", "null"]},
                    "barcode": {"type": ["string", "null"]},
                    "unit_cost": {"type": ["number", "null"]},
                    "selling_price": {"type": ["number", "null"]},
                    "warehouse_codes": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "sync_binding_category": {"type": "boolean"},
                },
                "required": ["actor_id", "canonical_id"],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_update_impl,
        access=AccessContract(
            "POST", "/api/v1/item-lifecycle/<id>/update", "handler",
            "bound actor with item.lifecycle.update; price/category sync needs warehouse_codes",
        ),
        output_shape=obj(applied=BOOLEAN, canonical=ROW, bindings=array(ROW)),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_update]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_set_source",
            title="Set Lifecycle Source Warehouse",
            description=(
                "Fan out binding to one distribution_center, set item_routing, and force "
                "source is_orderable=0 until publish. Stockout pause/restore stays on routing_*."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "actor_id": {"type": "integer"},
                    "canonical_id": {"type": "integer"},
                    "source_warehouse_code": {"type": "string"},
                },
                "required": ["actor_id", "canonical_id", "source_warehouse_code"],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_set_source_impl,
        access=AccessContract(
            "POST", "/api/v1/item-lifecycle/<id>/source", "handler",
            "source DC must be in token scope; per-warehouse ACL",
        ),
        output_shape=obj(
            applied=BOOLEAN, canonical_id=INTEGER, source_warehouse_code=STRING,
            is_orderable=BOOLEAN,
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_set_source]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_publish",
            title="Publish Lifecycle Item To Stores",
            description=(
                "Fan out to explicit storefront targets, set store is_orderable=1, then "
                "enable source is_orderable. Empty/missing targets are rejected; unpublished "
                "items remain unorderable."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "actor_id": {"type": "integer"},
                    "canonical_id": {"type": "integer"},
                    "store_warehouse_codes": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "enable_orderable": {"type": "boolean", "default": True},
                },
                "required": ["actor_id", "canonical_id", "store_warehouse_codes"],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_publish_impl,
        access=AccessContract(
            "POST", "/api/v1/item-lifecycle/<id>/publish", "handler",
            "each target store and source DC checked individually",
        ),
        output_shape=obj(
            applied=BOOLEAN, canonical_id=INTEGER, source_warehouse_code=STRING,
            store_warehouse_codes=array(STRING), is_orderable=BOOLEAN,
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_publish]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_set_orderable",
            title="Set Lifecycle Orderable Flag",
            description=(
                "Toggle items.is_orderable on a scoped warehouse. Never changes is_active."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "actor_id": {"type": "integer"},
                    "canonical_id": {"type": "integer"},
                    "warehouse_code": {"type": "string"},
                    "is_orderable": {"type": "boolean"},
                },
                "required": ["actor_id", "canonical_id", "warehouse_code", "is_orderable"],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_set_orderable_impl,
        access=AccessContract(
            "POST", "/api/v1/item-lifecycle/<id>/orderable", "handler",
            "warehouse in token scope; item.lifecycle.orderable",
        ),
        output_shape=obj(
            applied=BOOLEAN, canonical_id=INTEGER, warehouse_code=STRING, is_orderable=BOOLEAN,
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_set_orderable]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="item_lifecycle_delist",
            title="Delist Lifecycle Item At Store",
            description=(
                "Store delist sets is_orderable=0 only. Inventory ops and history remain; "
                "is_active is never modified."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "actor_id": {"type": "integer"},
                    "canonical_id": {"type": "integer"},
                    "store_warehouse_code": {"type": "string"},
                },
                "required": ["actor_id", "canonical_id", "store_warehouse_code"],
            },
        ),
        domain="item_lifecycle", handler=item_lifecycle.item_lifecycle_delist_impl,
        access=AccessContract(
            "POST", "/api/v1/item-lifecycle/<id>/delist", "handler",
            "storefront in token scope; does not touch is_active",
        ),
        output_shape=obj(
            applied=BOOLEAN, canonical_id=INTEGER, store_warehouse_code=STRING,
            is_orderable=BOOLEAN, is_active=INTEGER,
        ),
        external_subset=False, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[item_lifecycle_delist]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="wms_stock_list",
            title="List WMS Stock (external)",
            description="Read-only: current stock of this tenant in the external WMS (Puyu cold store, SQL Server). Returns: array of {goods_code, goods_name, unit, qty, warehouse, zone, position, lot_no}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "goods_code": {
                        "type": "string",
                        "description": "Optional goods code filter, e.g. SC0001",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max rows (default 100, max 500)",
                    },
                },
                "required": [],
            },
        ),
        domain='wms', handler=wms.wms_stock_list_impl,
        access=AccessContract('GET', '/api/v1/wms/stock', 'handler', 'tenant fixed by server config; caller cannot widen it'),
        output_shape=array(obj(goods_code=STRING, goods_name=STRING, unit=STRING, qty=NUMBER)),
        external_subset=True, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[wms_stock_list]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="wms_stock_summary",
            title="Summarize WMS Stock (external)",
            description="Read-only: stock totals per warehouse for this tenant in the external WMS. Returns: array of {warehouse, sku_count, total_qty}.",
            inputSchema={
                "type": "object",
                "properties": {},
                "required": [],
            },
        ),
        domain='wms', handler=wms.wms_stock_summary_impl,
        access=AccessContract('GET', '/api/v1/wms/stock/summary', 'handler', 'tenant fixed by server config; caller cannot widen it'),
        output_shape=array(obj(warehouse=STRING, sku_count=INTEGER, total_qty=NUMBER)),
        external_subset=True, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[wms_stock_summary]",),
    ),
    ToolRegistration(
        tool=Tool(
            name="wms_documents_list",
            title="List WMS Documents (external)",
            description="Read-only: inbound/outbound documents of this tenant in the external WMS. Returns: array of {doc_no, biz_date, warehouse, qty, supplier|receiver, issued_by}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["in", "out"],
                        "description": "in = inbound (biz_storeIn), out = outbound (biz_storeOut)",
                    },
                    "date_from": {
                        "type": "string",
                        "description": "Optional lower bound, YYYY-MM-DD",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max rows (default 100, max 500)",
                    },
                },
                "required": ["direction"],
            },
        ),
        domain='wms', handler=wms.wms_documents_list_impl,
        access=AccessContract('GET', '/api/v1/wms/documents', 'handler', 'tenant fixed by server config; caller cannot widen it'),
        output_shape=array(obj(doc_no=STRING, biz_date=STRING, qty=NUMBER)),
        external_subset=True, bot_approved=False,
        tests=("tests/test_mcp_registry.py::test_registered_tool_real_serialized_shape[wms_documents_list]",),
    ),
    _routing_entry(
        "routing_item_status", "read", routing.routing_item_status_impl, routing.READ_INPUT,
        "Read approved canonical fields, warehouse binding, current route and verified Web/MCP mode.",
        _ROUTING_READ_OUTPUT,
    ),
    _routing_entry(
        "routing_pause_item", "pause", routing.routing_pause_item_impl, routing.PAUSE_INPUT,
        "Pause new orders at the original warehouse after manual confirmation of zero allocatable stock.",
        _ROUTING_RECEIPT,
    ),
    _routing_entry(
        "routing_restore_item", "restore", routing.routing_restore_item_impl, routing.RESTORE_INPUT,
        "Restore the original warehouse against its active pause and a new positive allocatable confirmation.",
        _ROUTING_RECEIPT,
    ),
    ToolRegistration(
        tool=Tool(
            name="wms_document_lines",
            title="Read Puyu WMS document lines",
            description=(
                "Read original inbound (in) or outbound (out) lines in authorized "
                "Puyu cold-storage warehouse 1. "
                "Use the exact case-sensitive original document number. Lines are in source order, "
                "with base-unit quantities as decimal strings or null. Status: complete, empty, "
                "not_found, ambiguous, or truncated. At most 2000 lines, with no continuation."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["in", "out"]},
                    "doc_no": {"type": "string", "minLength": 1, "maxLength": wms.MAX_DOC_NO_LENGTH},
                },
                "required": ["direction", "doc_no"],
                "additionalProperties": False,
            },
        ),
        domain="wms", handler=wms.wms_document_lines_impl,
        access=AccessContract(
            "GET", "/api/v1/wms/document-lines", "StreamableHTTP bound policy only",
            "explicit external WMS cold-storage warehouse 1 and fixed tenant 155 / RTS012",
        ),
        output_shape=obj(
            status={"enum": ["complete", "empty", "not_found", "ambiguous", "truncated"]},
            document={"anyOf": [obj(direction=STRING, doc_no=STRING), {"type": "null"}]},
            lines=array({
                **obj(**dict.fromkeys(WMS_LINES_FIELDS, NULLABLE_STRING)),
                "additionalProperties": False,
            }),
        ),
        external_subset=False, bot_approved=False,
        compatibility="new read-only bound-policy tool; legacy catalogs and ACLs unchanged",
        policy_action=WMS_LINES_ACTION, policy_only=True,
        tests=("tests/mcp_server/test_protocol/test_policy_presets_http.py::test_puyu_document_lines",),
    ),
    ToolRegistration(
        tool=Tool(
            name="production_consumption",
            title="Read Store Production Consumption",
            description=(
                "Read production consumption by Beijing day, Monday-based week, or batch line "
                "within an explicit half-open date range (up to 92 days). Separate results per "
                "authorized store. Group counts and traceable raw quantities preserve unknown provenance "
                "and historical units. Use the same request with next_cursor to continue."
            ),
            inputSchema=production_consumption.INPUT_SCHEMA,
        ),
        domain="production_consumption", handler=production_consumption.production_consumption_impl,
        access=AccessContract(
            "GET", "/api/mcp/", "StreamableHTTP bound policy action and view grant only",
            "granted storefronts within wh_002, wh_003, wh_004, wh_006",
        ),
        output_shape={
            **obj(
                view=STRING, warehouses=array(STRING), start_date=STRING, end_date=STRING, timezone=STRING,
                unit_status=STRING, cross_store_rollup=STRING, range_empty=BOOLEAN, page_empty=BOOLEAN,
                limit=INTEGER, truncated=BOOLEAN, next_cursor=NULLABLE_STRING,
            ),
            "oneOf": [obj(summary=array(PRODUCTION_SUMMARY)), obj(lines=array(PRODUCTION_LINE))],
        },
        external_subset=False, bot_approved=False,
        tests=(
            "tests/mcp_server/test_protocol/test_policy_presets_http.py::test_production_consumption_sdk",
            "tests/mcp_server/test_protocol/test_policy_presets_http.py::test_production_consumption_snapshots_sdk",
        ),
        compatibility="new-policy-only-StreamableHTTP-TextContent-JSON; legacy discovery and calls unchanged",
        policy_action=PRODUCTION_CONSUMPTION_READ, policy_only=True,
    ),
)


def _apply_permission_grants(
    registrations: tuple[ToolRegistration, ...],
) -> tuple[ToolRegistration, ...]:
    from mcp_server.protocol.tool_grants import TOOL_GRANTS
    from permissions_manifest import PERMISSION_CATALOG

    out: list[ToolRegistration] = []
    for entry in registrations:
        grant = TOOL_GRANTS.get(entry.name)
        if grant is None:
            raise ValueError(f"missing tool grant: {entry.name}")
        if entry.policy_only:
            if grant.codes:
                raise ValueError(f"policy-only tool must not list classic codes: {entry.name}")
            out.append(replace(entry, permission_codes=(), permission_match="all"))
            continue
        if not grant.codes or set(grant.codes) - PERMISSION_CATALOG.keys():
            raise ValueError(f"classic tool has missing or unknown permission_codes: {entry.name}")
        if grant.match not in {"all", "any"}:
            raise ValueError(f"invalid permission_match for {entry.name}")
        out.append(replace(entry, permission_codes=grant.codes, permission_match=grant.match))
    missing = sorted(set(TOOL_GRANTS) - {e.name for e in registrations})
    if missing:
        raise ValueError(f"tool grants for unknown tools: {missing}")
    return tuple(out)


REGISTRY = _apply_permission_grants(_REGISTRY_BASE)


def validate_registry(registrations: tuple[ToolRegistration, ...] | None = None) -> None:
    """Reject duplicate names, unbound handlers and incomplete metadata early."""
    if registrations is None:
        registrations = REGISTRY
    names = set()
    handlers = set()
    policy_actions = set()
    for entry in registrations:
        if entry.name in names:
            raise ValueError(f"duplicate tool name: {entry.name}")
        names.add(entry.name)
        if (
            not callable(entry.handler)
            or entry.handler.__name__ != entry.name + "_impl"
            or entry.handler.__module__ != "mcp_server.protocol.tools." + entry.domain
        ):
            raise ValueError(f"invalid handler binding: {entry.name}")
        if entry.handler in handlers:
            raise ValueError(f"duplicate handler: {entry.name}")
        handlers.add(entry.handler)
        if not entry.tests or not entry.compatibility or not entry.output_shape:
            raise ValueError(f"incomplete contract: {entry.name}")
        if entry.access.method not in {"GET", "POST"} or not all((
            entry.access.path.startswith("/api/v1/") or (entry.policy_only and entry.access.path == "/api/mcp/"),
            entry.access.path_enforcement, entry.access.warehouse_scope,
        )):
            raise ValueError(f"incomplete access contract: {entry.name}")
        if entry.policy_only:
            if entry.permission_codes:
                raise ValueError(f"policy-only tool must not carry permission_codes: {entry.name}")
        elif not entry.permission_codes or entry.permission_match not in {"all", "any"}:
            raise ValueError(f"classic tool missing permission grant: {entry.name}")
        action = entry.policy_action
        if entry.policy_only and (action is None or entry.external_subset or entry.bot_approved):
            raise ValueError(f"invalid policy-only exposure: {entry.name}")
        if action is not None:
            if (action not in SAFE_FIELDS | ROUTING_FIELDS or action in policy_actions
                    or (not entry.policy_only and entry.mode != "read")):
                raise ValueError(f"invalid scoped policy action: {entry.name}")
            policy_actions.add(action)


def get_tools() -> list[Tool]:
    """Keep declarations independent between callers, as before the registry."""
    return [entry.tool.model_copy(deep=True) for entry in REGISTRY if not entry.policy_only]


def get_handlers() -> dict[str, Callable]:
    return {entry.name: entry.handler for entry in REGISTRY if not entry.policy_only}


def get_policy_actions() -> dict[str, str]:
    return {entry.name: entry.policy_action for entry in REGISTRY if entry.policy_action is not None}


validate_registry()
