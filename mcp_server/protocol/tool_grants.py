"""MCP tool → permission_codes (option A). Single source used by registry + issuance."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolGrant:
    codes: tuple[str, ...]
    match: str = "all"  # all | any

TOOL_GRANTS: dict[str, ToolGrant] = {
    'warehouse_list': ToolGrant(('inventory.view',), 'all'),
    'items_list': ToolGrant(('inventory.view',), 'all'),
    'items_detail': ToolGrant(('inventory.view',), 'all'),
    'movements_list': ToolGrant(('inventory.view',), 'all'),
    'restock_create': ToolGrant(('stock.restock',), 'all'),
    'restock_list': ToolGrant(('stock.restock.view',), 'all'),
    'purchase_receive': ToolGrant(('stock.purchase_receive',), 'all'),
    'internal_receive': ToolGrant(('stock.internal_receive',), 'all'),
    'item_forecast': ToolGrant(('forecast.view',), 'all'),
    'procurement_store': ToolGrant(('procurement.view',), 'all'),
    'procurement_hub': ToolGrant(('procurement.view',), 'all'),
    'outbound_create': ToolGrant(('stock.outbound',), 'all'),
    'outbound_list': ToolGrant(('stock.outbound.view',), 'all'),
    'outbound_rollback': ToolGrant(('stock.outbound.rollback',), 'all'),
    'warehouse_consumption': ToolGrant(('consumption.view',), 'all'),
    'item_consumption': ToolGrant(('consumption.view',), 'all'),
    'canonical_list': ToolGrant(('canonical.view',), 'all'),
    'canonical_detail': ToolGrant(('canonical.view',), 'all'),
    'canonical_categories': ToolGrant(('canonical.view',), 'all'),
    'canonical_fanout_targets': ToolGrant(('canonical.view',), 'all'),
    'canonical_conflicts': ToolGrant(('canonical.view',), 'all'),
    'canonical_fanout_event': ToolGrant(('canonical.view',), 'all'),
    'canonical_create': ToolGrant(('canonical.create',), 'all'),
    'canonical_update': ToolGrant(('canonical.update',), 'all'),
    'canonical_claim': ToolGrant(('canonical.claim',), 'all'),
    'canonical_unclaim': ToolGrant(('canonical.unclaim',), 'all'),
    'canonical_fanout': ToolGrant(('canonical.fanout',), 'all'),
    'canonical_resolve_conflict': ToolGrant(('canonical.resolve_conflict',), 'all'),
    'canonical_set_binding_active': ToolGrant(('canonical.set_binding_active',), 'all'),
    'store_order_list': ToolGrant(('order.view',), 'all'),
    'store_order_detail': ToolGrant(('order.view',), 'all'),
    'store_order_shipment_export': ToolGrant(('order.ship',), 'all'),
    'store_order_review': ToolGrant(('order.approve',), 'all'),
    'store_order_ship': ToolGrant(('order.ship',), 'all'),
    'store_order_receive': ToolGrant(('order.receive',), 'all'),
    'store_order_create': ToolGrant(('order.create', 'transfer.create'), 'any'),
    'store_order_change_submit': ToolGrant(('order.change',), 'all'),
    'store_order_change_preview': ToolGrant(('order.change',), 'all'),
    'store_order_change_detail': ToolGrant(('order.view',), 'all'),
    'store_order_change_withdraw': ToolGrant(('order.change',), 'all'),
    'item_lifecycle_list': ToolGrant(('item.lifecycle.view',), 'all'),
    'item_lifecycle_detail': ToolGrant(('item.lifecycle.view',), 'all'),
    'item_lifecycle_create': ToolGrant(('item.lifecycle.create',), 'all'),
    'item_lifecycle_update': ToolGrant(('item.lifecycle.update',), 'all'),
    'item_lifecycle_set_source': ToolGrant(('item.lifecycle.publish',), 'all'),
    'item_lifecycle_publish': ToolGrant(('item.lifecycle.publish',), 'all'),
    'item_lifecycle_set_orderable': ToolGrant(('item.lifecycle.orderable',), 'all'),
    'item_lifecycle_delist': ToolGrant(('item.lifecycle.orderable',), 'all'),
    'wms_stock_list': ToolGrant(('wms.view',), 'all'),
    'wms_stock_summary': ToolGrant(('wms.view',), 'all'),
    'wms_documents_list': ToolGrant(('wms.view',), 'all'),
    'routing_item_status': ToolGrant((), 'all'),
    'routing_pause_item': ToolGrant((), 'all'),
    'routing_restore_item': ToolGrant((), 'all'),
    'wms_document_lines': ToolGrant((), 'all'),
    'production_consumption': ToolGrant((), 'all'),
}
