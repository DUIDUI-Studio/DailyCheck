"""Gene 品项生命周期 MCP 工具（Issue #69 / #75）。

读路径 ACL：
  - GET  /api/v1/item-lifecycle
  - GET  /api/v1/item-lifecycle/<id>

写路径 ACL：
  - POST /api/v1/item-lifecycle
  - POST /api/v1/item-lifecycle/<id>/update
  - POST /api/v1/item-lifecycle/<id>/source
  - POST /api/v1/item-lifecycle/<id>/publish
  - POST /api/v1/item-lifecycle/<id>/orderable
  - POST /api/v1/item-lifecycle/<id>/delist

不开放 ``/api/v1/canonical*`` 写 path；缺货停订/恢复仍用 routing_*。
Issue #75：update 可在显式 warehouse_codes 内同步已绑定分类与受限定价。
"""
from __future__ import annotations

from mcp_server.infra.errors import ForbiddenError, ValidationError
from mcp_server.service import item_lifecycle as svc
from mcp_server.service.auth import check_path, resolve_ctx

LIST_PATH = "/api/v1/item-lifecycle"
DETAIL_PATH = "/api/v1/item-lifecycle/<id>"
CREATE_PATH = "/api/v1/item-lifecycle"
UPDATE_PATH = "/api/v1/item-lifecycle/<id>/update"
SOURCE_PATH = "/api/v1/item-lifecycle/<id>/source"
PUBLISH_PATH = "/api/v1/item-lifecycle/<id>/publish"
ORDERABLE_PATH = "/api/v1/item-lifecycle/<id>/orderable"
DELIST_PATH = "/api/v1/item-lifecycle/<id>/delist"


def _ctx():
    return resolve_ctx()


def _check_read(ctx, path: str) -> bool:
    return check_path(ctx, "GET", path) or check_path(ctx, "GET", path + "/")


def _check_write(ctx, path: str) -> bool:
    return check_path(ctx, "POST", path) or check_path(ctx, "POST", path + "/")


def item_lifecycle_list_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_read(ctx, LIST_PATH):
        raise ForbiddenError("forbidden_path")
    return svc.list_items(
        ctx,
        status=args.get("status"),
        category_code=args.get("category_code"),
        q=args.get("q"),
        limit=args.get("limit", 200),
        offset=args.get("offset", 0),
    )


def item_lifecycle_detail_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_read(ctx, DETAIL_PATH):
        raise ForbiddenError("forbidden_path")
    if args.get("canonical_id") is None:
        raise ValidationError("canonical_id required")
    return svc.get_detail(ctx, int(args["canonical_id"]))


def item_lifecycle_create_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write(ctx, CREATE_PATH):
        raise ForbiddenError("forbidden_path")
    return svc.create_item(
        ctx,
        actor_id=args.get("actor_id"),
        name=args.get("name"),
        unit=args.get("unit"),
        category_code=args.get("category_code"),
        gram_per_unit=args.get("gram_per_unit", 0),
        aux_unit=args.get("aux_unit"),
        aux_rate=args.get("aux_rate", 0),
        barcode=args.get("barcode"),
    )


def item_lifecycle_update_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write(ctx, UPDATE_PATH):
        raise ForbiddenError("forbidden_path")
    if args.get("canonical_id") is None:
        raise ValidationError("canonical_id required")
    # Reject inventory/admin fields even if caller smuggles them.
    for banned in ("status", "is_active", "quantity", "safety_stock", "canonical_sku", "id"):
        if banned in args and args[banned] is not None:
            raise ForbiddenError("forbidden_field")
    allowed_keys = {
        "actor_id", "canonical_id",
        "name", "unit", "gram_per_unit", "aux_unit", "aux_rate",
        "category_code", "barcode", "selling_price", "unit_cost",
        "warehouse_codes", "sync_binding_category",
    }
    unknown = sorted(set(args) - allowed_keys)
    if unknown:
        raise ValidationError(f"unsupported fields: {unknown}")
    fields = {
        k: args[k]
        for k in (
            "name", "unit", "gram_per_unit", "aux_unit", "aux_rate",
            "category_code", "barcode", "selling_price", "unit_cost",
        )
        if k in args and args[k] is not None
    }
    warehouses = args.get("warehouse_codes")
    if warehouses is not None and not isinstance(warehouses, list):
        raise ValidationError("warehouse_codes must be an array")
    return svc.update_item(
        ctx,
        actor_id=args.get("actor_id"),
        canonical_id=int(args["canonical_id"]),
        fields=fields,
        warehouse_codes=warehouses,
        sync_binding_category=bool(args.get("sync_binding_category", False)),
    )


def item_lifecycle_set_source_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write(ctx, SOURCE_PATH):
        raise ForbiddenError("forbidden_path")
    if args.get("canonical_id") is None:
        raise ValidationError("canonical_id required")
    if not args.get("source_warehouse_code"):
        raise ValidationError("source_warehouse_code required")
    return svc.set_source(
        ctx,
        actor_id=args.get("actor_id"),
        canonical_id=int(args["canonical_id"]),
        source_warehouse_code=str(args["source_warehouse_code"]),
    )


def item_lifecycle_publish_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write(ctx, PUBLISH_PATH):
        raise ForbiddenError("forbidden_path")
    if args.get("canonical_id") is None:
        raise ValidationError("canonical_id required")
    stores = args.get("store_warehouse_codes") or []
    if not isinstance(stores, list):
        raise ValidationError("store_warehouse_codes must be an array")
    return svc.publish(
        ctx,
        actor_id=args.get("actor_id"),
        canonical_id=int(args["canonical_id"]),
        store_warehouse_codes=stores,
        enable_orderable=bool(args.get("enable_orderable", True)),
    )


def item_lifecycle_set_orderable_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write(ctx, ORDERABLE_PATH):
        raise ForbiddenError("forbidden_path")
    if args.get("canonical_id") is None:
        raise ValidationError("canonical_id required")
    if not args.get("warehouse_code"):
        raise ValidationError("warehouse_code required")
    if "is_orderable" not in args:
        raise ValidationError("is_orderable required")
    return svc.set_orderable(
        ctx,
        actor_id=args.get("actor_id"),
        canonical_id=int(args["canonical_id"]),
        warehouse_code=str(args["warehouse_code"]),
        is_orderable=bool(args["is_orderable"]),
    )


def item_lifecycle_delist_impl(args: dict, *, ctx=None) -> dict:
    ctx = ctx if ctx is not None else _ctx()
    if not _check_write(ctx, DELIST_PATH):
        raise ForbiddenError("forbidden_path")
    if args.get("canonical_id") is None:
        raise ValidationError("canonical_id required")
    if not args.get("store_warehouse_code"):
        raise ValidationError("store_warehouse_code required")
    return svc.delist(
        ctx,
        actor_id=args.get("actor_id"),
        canonical_id=int(args["canonical_id"]),
        store_warehouse_code=str(args["store_warehouse_code"]),
    )
