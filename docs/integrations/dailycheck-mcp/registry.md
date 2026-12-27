# MCP tool contracts (generated)

Source: `mcp_server/protocol/registry.py`. Regenerate with `python -m scripts.mcp_contracts --write`; verify in CI with `python -m scripts.mcp_contracts --check`.

Runtime: **56** tools; external integration subset: **19**; Bot approved: **22**; business writes: **26**.

`registry.json` contains every input declaration, handler, minimum output JSON shape, ACL enforcement/scope, test reference and compatibility status. `tools.json` intentionally publishes only the external integration subset. Neither file grants permissions.

Read/write classifies business intent; legacy HTTP/stdio reads may run migrations/cache writes. Bot read contexts remain read-only. Output shapes describe the existing JSON inside TextContent; no SDK outputSchema is enabled. `items_detail` keeps its list wrapper, `procurement_hub` keeps its array, `canonical_fanout_event` can return null, and `canonical_fanout` keeps per_canonical rather than the older description's warehouses/items.

| Tool | Domain | Mode | ACL path | Path enforcement | Warehouse scope | External subset | Bot approved |
|------|--------|------|----------|------------------|-----------------|-----------------|--------------|
| `warehouse_list` | inventory | read | `GET /api/v1/warehouses` | none; Bot adapter checks the documented path | filter warehouses by token | yes | yes |
| `items_list` | inventory | read | `GET /api/v1/items` | handler | warehouse_code checked in handler/service | yes | yes |
| `items_detail` | inventory | read | `GET /api/v1/items/<id>` | handler | warehouse_code checked in handler/service | yes | yes |
| `movements_list` | inventory | read | `GET /api/v1/movements` | handler | warehouse_code checked in handler/service | yes | yes |
| `restock_create` | inbound | write | `POST /api/v1/restock` | handler | warehouse_code checked in handler/service | yes | yes |
| `restock_list` | inbound | read | `GET /api/v1/restock` | handler | warehouse_code checked in handler/service | yes | yes |
| `purchase_receive` | inbound | write | `POST /api/v1/restock/receive` | handler | warehouse must be in token scope; bound actor holds stock.purchase_receive; source line registered | no | no |
| `internal_receive` | inbound | write | `POST /api/v1/internal-receive` | handler | warehouse in token scope; bound non-admin actor holds stock.internal_receive; exact path | no | no |
| `item_forecast` | forecast | read | `GET /api/v1/forecast/item/<id>` | handler | warehouse_code checked in handler/service | yes | yes |
| `procurement_store` | procurement | read | `GET /api/v1/procurement/store` | handler | warehouse_code checked in handler/service | yes | yes |
| `procurement_hub` | procurement | read | `GET /api/v1/procurement/hub` | handler | filter authorized warehouses before aggregation | yes | yes |
| `outbound_create` | outbound | write | `POST /api/v1/outbound` | handler | warehouse_code checked in service | yes | yes |
| `outbound_list` | outbound | read | `GET /api/v1/outbound` | handler | warehouse_code checked in service | yes | yes |
| `outbound_rollback` | outbound | write | `POST /api/v1/outbound/rollback` | handler | warehouse_code checked in service | yes | yes |
| `warehouse_consumption` | consumption | read | `GET /api/v1/consumption/warehouse` | handler | warehouse_code checked in service | yes | yes |
| `item_consumption` | consumption | read | `GET /api/v1/consumption/item/<id>` | handler | warehouse_code checked in service | yes | yes |
| `canonical_list` | canonical | read | `GET /api/v1/canonical` | handler | global; no token warehouse filtering | no | yes |
| `canonical_detail` | canonical | read | `GET /api/v1/canonical/<id>` | handler | global bindings; no token warehouse filtering | no | yes |
| `canonical_categories` | canonical | read | `GET /api/v1/canonical/categories` | handler | global; no token warehouse filtering | no | yes |
| `canonical_fanout_targets` | canonical | read | `GET /api/v1/canonical/fanout-targets` | handler | global; no token warehouse filtering | no | yes |
| `canonical_conflicts` | canonical | read | `GET /api/v1/canonical/conflicts` | handler | global; no token warehouse filtering | no | yes |
| `canonical_fanout_event` | canonical | read | `GET /api/v1/canonical/fanout/event/<id>` | handler | global; no token warehouse filtering | no | yes |
| `canonical_create` | canonical | write | `POST /api/v1/canonical` | handler | global; no token warehouse filtering | no | no |
| `canonical_update` | canonical | write | `POST /api/v1/canonical/<id>/update` | handler | global; no token warehouse filtering | no | no |
| `canonical_claim` | canonical | write | `POST /api/v1/canonical/claim` | handler | warehouse_code checked in service | no | no |
| `canonical_unclaim` | canonical | write | `POST /api/v1/canonical/unclaim` | handler | warehouse_code checked in service | no | no |
| `canonical_fanout` | canonical | write | `POST /api/v1/canonical/fanout` | handler | explicit warehouse_codes; no token warehouse filtering; distribution center required | no | no |
| `canonical_resolve_conflict` | canonical | write | `POST /api/v1/canonical/conflicts/<id>/resolve` | handler | global; no token warehouse filtering | no | no |
| `canonical_set_binding_active` | canonical | write | `POST /api/v1/canonical/binding-active` | handler | warehouse_code checked in service | no | no |
| `store_order_list` | store_order | read | `GET /api/v1/store-orders` | handler; exact path or path plus slash | any participating warehouse grants full order visibility, including other warehouses; optional warehouse filter | yes | yes |
| `store_order_detail` | store_order | read | `GET /api/v1/store-orders/<id>` | handler; exact path or path plus slash | any participating warehouse grants full order visibility, including other warehouses | yes | yes |
| `store_order_shipment_export` | store_order | read | `GET /api/v1/store-orders/<id>/deliveries/<batch_id>/export` | handler | shipping DC in token scope; bound actor holds explicit order.ship | no | no |
| `store_order_review` | store_order | write | `POST /api/v1/store-orders/<id>/review` | handler | token must cover all participating warehouses; actor audited | no | no |
| `store_order_ship` | store_order | write | `POST /api/v1/store-orders/<id>/ship` | handler | operator warehouse must be in token scope and own the shipped lines | no | no |
| `store_order_receive` | store_order | write | `POST /api/v1/store-orders/<id>/receive` | handler | receiving warehouse must be in token scope; actor holds order.receive | no | no |
| `store_order_create` | store_order | write | `POST /api/v1/store-orders` | handler | store/from/to warehouses must be in token scope | no | no |
| `store_order_change_submit` | store_order | write | `POST /api/v1/store-orders/<id>/changes` | handler | original and replacement source DCs in token scope; actor holds order.approve on all | no | no |
| `store_order_change_preview` | store_order | read | `GET /api/v1/store-orders/<id>/changes/preview` | handler | original and replacement source DCs in token scope; actor holds order.approve on all | no | no |
| `store_order_change_detail` | store_order | read | `GET /api/v1/store-orders/<id>/changes/<proposal_id>` | handler | any participating warehouse or destination grants full proposal visibility | no | no |
| `store_order_change_withdraw` | store_order | write | `POST /api/v1/store-orders/<id>/changes/<proposal_id>/withdraw` | handler | token covers all current and proposal-required source DCs; proposer or joint approver currently holds order.approve on each | no | no |
| `item_lifecycle_list` | item_lifecycle | read | `GET /api/v1/item-lifecycle` | handler | managed token and live actor: current source DC or recorded origin in scope; legacy path behavior preserved | no | no |
| `item_lifecycle_detail` | item_lifecycle | read | `GET /api/v1/item-lifecycle/<id>` | handler | managed token and live actor: in-scope source DC and bindings; legacy bindings filtered to token warehouses | no | no |
| `item_lifecycle_create` | item_lifecycle | write | `POST /api/v1/item-lifecycle` | handler | bound actor; scoped warehouses; no price writes | no | no |
| `item_lifecycle_update` | item_lifecycle | write | `POST /api/v1/item-lifecycle/<id>/update` | handler | bound actor with item.lifecycle.update; price/category sync needs warehouse_codes | no | no |
| `item_lifecycle_set_source` | item_lifecycle | write | `POST /api/v1/item-lifecycle/<id>/source` | handler | source DC must be in token scope; per-warehouse ACL | no | no |
| `item_lifecycle_publish` | item_lifecycle | write | `POST /api/v1/item-lifecycle/<id>/publish` | handler | each target store and source DC checked individually | no | no |
| `item_lifecycle_set_orderable` | item_lifecycle | write | `POST /api/v1/item-lifecycle/<id>/orderable` | handler | warehouse in token scope; item.lifecycle.orderable | no | no |
| `item_lifecycle_delist` | item_lifecycle | write | `POST /api/v1/item-lifecycle/<id>/delist` | handler | storefront in token scope; does not touch is_active | no | no |
| `wms_stock_list` | wms | read | `GET /api/v1/wms/stock` | handler | tenant fixed by server config; caller cannot widen it | yes | no |
| `wms_stock_summary` | wms | read | `GET /api/v1/wms/stock/summary` | handler | tenant fixed by server config; caller cannot widen it | yes | no |
| `wms_documents_list` | wms | read | `GET /api/v1/wms/documents` | handler | tenant fixed by server config; caller cannot widen it | yes | no |
| `routing_item_status` | routing | read | `GET /api/v1/item-routing/read` | bound Gene policy only on StreamableHTTP /api/mcp/; no standalone REST endpoint | exact authorized tenant/canonical/warehouse pair; transitions require original source | no | no |
| `routing_pause_item` | routing | write | `POST /api/v1/item-routing/pause` | bound Gene policy only on StreamableHTTP /api/mcp/; no standalone REST endpoint | exact authorized tenant/canonical/warehouse pair; transitions require original source | no | no |
| `routing_restore_item` | routing | write | `POST /api/v1/item-routing/restore` | bound Gene policy only on StreamableHTTP /api/mcp/; no standalone REST endpoint | exact authorized tenant/canonical/warehouse pair; transitions require original source | no | no |
| `wms_document_lines` | wms | read | `GET /api/v1/wms/document-lines` | StreamableHTTP bound policy only | explicit external WMS cold-storage warehouse 1 and fixed tenant 155 / RTS012 | no | no |
| `production_consumption` | production_consumption | read | `GET /api/mcp/` | StreamableHTTP bound policy action and view grant only | granted storefronts within wh_002, wh_003, wh_004, wh_006 | no | no |
