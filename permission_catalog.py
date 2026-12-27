"""Versioned, serializable access inventory shared by admin and contract checks."""
from __future__ import annotations

from dataclasses import asdict

from permissions_manifest import (
    AGENT,
    LOGIN,
    PERMISSION_CATALOG,
    PLATFORM,
    PUBLIC,
    ROLE_PACKAGES,
    ROLE_PREFIX,
    ROUTE_MATRIX,
    is_any,
    is_dc_scoped,
    required_permissions,
)

VERSION = 1

# Only capabilities whose current handlers can enforce the selected scope are
# assignable through the dynamic package editor.
WEB_CODES = frozenset({
    "procurement.po.manage", "procurement.source.register",
    "procurement.cost.view", "stock.purchase_receive", "stock.internal_receive",
    "recipe.rd.edit", "recipe.rd.approve",
})
RD_READ_ENDPOINTS = frozenset({
    "recipe_cost.landing", "recipe_cost.ic_recipes_list", "recipe_cost.recipes_list",
    "recipe_cost.recipe_versions_history",
})
RD_SCOPED_CODES = frozenset({"recipe.rd.scoped.edit", "recipe.rd.scoped.approve"})
RD_SCOPED_ACTIONS = {
    "recipe_cost.recipe_edit": "recipe.rd.scoped.edit",
    "recipe_cost.ic_recipe_edit": "recipe.rd.scoped.edit",
    "recipe_cost.recipe_bom_row_delete": "recipe.rd.scoped.edit",
    "recipe_cost.ic_recipe_bom_row_delete": "recipe.rd.scoped.edit",
    "recipe_cost.recipe_submit": "recipe.rd.scoped.edit",
    "recipe_cost.recipe_approve": "recipe.rd.scoped.approve",
}

MCP_CODES = frozenset({
    "stock.purchase_receive", "stock.internal_receive", "stock.restock.view", "item.lifecycle.view", "item.lifecycle.create",
    "item.lifecycle.update", "item.lifecycle.publish", "item.lifecycle.orderable",
    "item.lifecycle.cost.view", "item.lifecycle.cost.edit",
    "item.lifecycle.store_supply.view", "item.lifecycle.store_supply.edit",
})
ACTOR_CODES = frozenset({
    "stock.purchase_receive", "stock.internal_receive", "item.lifecycle.view",
    "item.lifecycle.cost.view", "item.lifecycle.cost.edit",
    "item.lifecycle.store_supply.view", "item.lifecycle.store_supply.edit",
    "item.lifecycle.create", "item.lifecycle.update",
    "item.lifecycle.publish", "item.lifecycle.orderable",
})

FIELD_GRANTS = {
    "procurement.purchase_order.unit_cost": {
        "read": "procurement.cost.view", "write": "procurement.cost.view",
        "channels": ["web"], "projection": "gene_procurement and gene_procurement_pure",
    },
    "item.lifecycle.unit_cost": {
        "read": "item.lifecycle.cost.view", "write": "item.lifecycle.cost.edit",
        "managed_actor_read": "item.lifecycle.cost.view",
        "managed_actor_write": "item.lifecycle.cost.edit",
        "channels": ["mcp"], "projection": "item_lifecycle scoped price edits",
    },
    "item.lifecycle.store_supply_price": {
        "read": "item.lifecycle.store_supply.view", "write": "item.lifecycle.store_supply.edit",
        "managed_actor_read": "item.lifecycle.store_supply.view",
        "managed_actor_write": "item.lifecycle.store_supply.edit",
        "channels": ["mcp"], "projection": "item_lifecycle selling_price edits",
    },
    "recipe.sale_price": {
        "exception": "Recipe retail price is stored as sale_price; no independent dynamic grant.",
        "channels": ["web"],
    },
    "item.lifecycle.margin": {
        "exception": "The lifecycle tool has no independent margin projection.",
    },
    "report.cost": {
        "read": "report.cost.view", "channels": ["web"],
        "projection": "cost_redaction_pure; existing summary/inventory exception retained",
    },
}
POLICY_CODES = {
    "routing_item_status": "routing.view",
    "routing_pause_item": "routing.pause",
    "routing_restore_item": "routing.restore",
    "wms_document_lines": "wms.document.lines",
    "production_consumption": "production.consumption.view",
}
ORDER_ACTOR_CODES = {
    "store_order_shipment_export": ["order.ship"],
    "store_order_review": ["order.approve"],
    "store_order_ship": ["order.ship"],
    "store_order_receive": ["order.receive"],
    "store_order_create": ["order.create", "transfer.create"],
    "store_order_change_submit": ["order.approve"],
    "store_order_change_preview": ["order.approve"],
    "store_order_change_withdraw": ["order.approve"],
}
ACTION_LABELS = {"store_order_shipment_export": "发货导出（原件）"}
CORRECTION_EXCEPTIONS = {
    "store_ordering.correct_inulin_fulfillment":
        "One approved production fulfillment correction; platform admin, fixed source and frozen gate.",
    "store_ordering.release_inulin_receipt":
        "One approved production receipt release; platform admin, fixed source and frozen gate.",
}
DEPENDENCIES = {
    "procurement.cost.view": ("procurement.po.manage",),
    "item.lifecycle.cost.edit": ("item.lifecycle.update",),
    "item.lifecycle.store_supply.edit": ("item.lifecycle.update",),
    "item.lifecycle.cost.view": ("item.lifecycle.update", "item.lifecycle.view"),
    "item.lifecycle.store_supply.view": ("item.lifecycle.update", "item.lifecycle.view"),
}


def export_catalog(url_map) -> dict:
    """Join runtime routes and registered tools to their authorization declarations."""
    from mcp_server.protocol.registry import REGISTRY
    from mcp_server.service.policy import ROUTING_FIELDS, SAFE_FIELDS

    policy_fields = SAFE_FIELDS | ROUTING_FIELDS

    web = []
    for rule in sorted(url_map.iter_rules(), key=lambda row: (row.endpoint, row.rule)):
        intent = ROUTE_MATRIX.get(rule.endpoint)
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            web.append({
                "endpoint": rule.endpoint, "handler": rule.endpoint,
                "method": method, "path": rule.rule, "intent": intent,
                "codes": sorted(required_permissions(intent)) if intent else [],
                "match": "any" if intent and is_any(intent) else "all",
                "warehouse_type": "distribution_center" if intent and is_dc_scoped(intent) else None,
                "exception": _web_exception(rule.endpoint, intent),
                "scoped_code": RD_SCOPED_ACTIONS.get(rule.endpoint),
                "dynamic_read_any": ["recipe.rd.edit", "recipe.rd.approve", *sorted(RD_SCOPED_CODES)]
                if rule.endpoint in RD_READ_ENDPOINTS else [],
            })
    mcp = [{
        "tool": entry.name, "handler": entry.handler.__module__ + "." + entry.handler.__name__,
        "mode": entry.mode, "access": asdict(entry.access),
        "codes": list(entry.permission_codes),
        "match": entry.permission_match, "policy_action": entry.policy_action,
        "policy_only": entry.policy_only, "policy_code": POLICY_CODES.get(entry.name),
        "policy_fields": list(policy_fields.get(entry.policy_action, ())),
        "bound_actor_codes": ORDER_ACTOR_CODES.get(
            entry.name, sorted(set(entry.permission_codes) & ACTOR_CODES),
        ),
        "external_subset": entry.external_subset, "bot_approved": entry.bot_approved,
        "tests": list(entry.tests),
        "exception": "Existing bound policy controls issuance and execution."
        if entry.policy_only else None,
    } for entry in REGISTRY]
    web_keys = {code for route in web for code in route["codes"]}
    web_keys.update(RD_SCOPED_CODES)
    mcp_keys = {code for tool in mcp for code in tool["codes"]} | set(POLICY_CODES.values())
    permissions = {
        code: {
            "category": meta["category"], "description": meta["description"],
            "web": code in web_keys, "mcp": code in mcp_keys,
            "configurable_channels": [
                channel for channel, codes in (("web", WEB_CODES | RD_SCOPED_CODES), ("mcp", MCP_CODES), ("actor", ACTOR_CODES))
                if code in codes
            ],
            "depends_on": DEPENDENCIES.get(code),
            "channel_exception": _channel_exception(code, web_keys, mcp_keys),
        }
        for code, meta in sorted(PERMISSION_CATALOG.items())
    }
    for tool in mcp:
        label = ACTION_LABELS.get(tool["tool"])
        if label:
            for code in tool["codes"]:
                permissions[code].setdefault("actions", []).append({
                    "name": tool["tool"], "label": label,
                })
    return {
        "version": VERSION, "permissions": permissions,
        "built_in_packages": {name: sorted(value) for name, value in ROLE_PACKAGES.items()},
        "web": web, "mcp": mcp, "fields": FIELD_GRANTS,
    }


def _channel_exception(code, web_keys, mcp_keys):
    if code in web_keys and code in mcp_keys:
        return None
    if code in POLICY_CODES.values():
        return "Policy action stays in the existing bound policy channel."
    if code in web_keys:
        return "Current registered implementation is Web-only."
    if code in mcp_keys:
        return "Current registered implementation is MCP-only."
    if code in {point for field in FIELD_GRANTS.values()
                for point in (field.get("read"), field.get("write"))}:
        return "Field-level permission; see the field projection."
    return "Existing platform or compatibility authority; no independently registered action."


def _web_exception(endpoint, intent):
    if endpoint in CORRECTION_EXCEPTIONS:
        return CORRECTION_EXCEPTIONS[endpoint]
    if endpoint.startswith("gene_procurement.") and "inbound" not in endpoint:
        return "Supplier PO/source channel is Web-only; MCP receipt posting has its own source gate."
    if endpoint.startswith("recipe_cost."):
        return "Research workflow is Web-only; production consumption policy exposes different data."
    if intent is None:
        return None
    descriptions = {
        AGENT: "Existing machine credential; outside warehouse delegation.",
        LOGIN: "Existing session and endpoint-specific guards apply.",
        PLATFORM: "Existing platform-only authority; outside warehouse delegation.",
        PUBLIC: "Public infrastructure surface; no business grant.",
    }
    if intent.startswith(ROLE_PREFIX):
        return "Existing role ladder; outside dynamic delegation."
    return descriptions.get(intent)
