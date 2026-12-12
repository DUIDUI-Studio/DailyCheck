"""One-order operational correction for W2-261202-41BD7DEA."""
from contextlib import closing
import re
import sqlite3

from blueprints import order_changes_pure as changes


ORDER_ID = 39
ORDER_NO = "SO-20261115-0002"
LINE_ID = 164
SOURCE = "wh_005"
WAREHOUSE_ITEM_ID = 89
SKU = "IC-000134"
CORRECTION_KEY = "W2-261202-41BD7DEA"
SHIPMENT_EVIDENCE = "A-cd62235fade74f74a57a7b83d284d852"
# Set only in the reviewed activation commit: approval artifact, operator ID, line revision.
FROZEN_APPROVAL_GATE = ""


def receipt_on_hold(item: dict) -> bool:
    return item.get("id") == LINE_ID and item.get("ship_op_no") == CORRECTION_KEY


def approval_for_operator(gate: str, operator_id: int) -> tuple[str, int]:
    """The reviewed gate binds the approval, operator, and observed line revision."""
    match = re.fullmatch(r"(A-[0-9a-f]{32}):([1-9][0-9]*):([0-9]+)", gate)
    if match is None or match[2] != str(operator_id):
        raise PermissionError("本次操作未启用或未授权给当前操作者")
    return match[1], int(match[3])


def correct(conn: sqlite3.Connection, *, operator_id: int, gate: str | None = None) -> dict:
    """Preview without a gate, or apply using a gate supplied by the app operator."""
    from blueprints import store_ordering_pure as orders

    approval = approval_for_operator(gate, operator_id) if gate is not None else None
    if conn.in_transaction:
        raise ValueError("补记须从独立事务开始")
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN IMMEDIATE" if approval else "BEGIN")
    try:
        order = orders.get_order_detail(conn, ORDER_ID)
        source = conn.execute(
            "SELECT tenant_id, warehouse_type FROM warehouses WHERE code=?", (SOURCE,)
        ).fetchone()
        if (
            order is None
            or order["order_no"] != ORDER_NO
            or order["flow_type"] != "store_order"
            or source is None
            or source["warehouse_type"] != orders.WAREHOUSE_TYPE_DC
        ):
            raise ValueError("补记目标已变化")
        operator = changes._fresh_user(conn, order, operator_id)
        if not operator or not operator["is_admin"] or operator["tenant_id"] != source["tenant_id"]:
            raise PermissionError("须由同租户在岗平台管理员操作")

        line = next((row for row in order["order_items"] if row["id"] == LINE_ID), None)
        if line is None or line["source_warehouse_code"] != SOURCE or line["quantity"] != 1:
            raise ValueError("补记订单行、来源仓或有效数量已变化")

        prior = conn.execute(
            "SELECT * FROM store_order_fulfillment_corrections WHERE correction_key=?",
            (CORRECTION_KEY,),
        ).fetchone()
        if prior is not None:
            if line["ship_op_no"] != CORRECTION_KEY or line["shipped_quantity"] != 1:
                raise ValueError("订单行与补记审计不一致")
            if approval and (prior["approval_ref"], prior["line_revision"]) != approval:
                raise ValueError("补记已由另一审批或行版本结算")
            conn.rollback()
            return {**dict(prior), "status": "applied", "order_status": order["status"]}

        if (
            order["status"] != orders.ORDER_STATUS_APPROVED
            or line["status"] == orders.ORDER_ITEM_STATUS_CANCELLED
            or line["ship_op_no"] is not None
            or line["shipped_quantity"] != 0
            or line["fulfilled_quantity"] != 0
            or line["dc_item_id"] not in (None, WAREHOUSE_ITEM_ID)
        ):
            raise ValueError("订单状态、既有履约或收货记录不允许本次补记")
        if approval and line["line_revision"] != approval[1]:
            raise ValueError("行版本已变化，请重新核对批准范围")

        if conn.execute(
            """SELECT 1 FROM store_order_ship_claim_lines WHERE order_item_id=?
               UNION ALL SELECT 1 FROM store_order_delivery_items WHERE order_item_id=?
               UNION ALL SELECT 1 FROM store_order_receipts WHERE order_item_id=?
               UNION ALL SELECT 1 FROM store_order_change_lines c
                 JOIN store_order_change_proposals p ON p.id=c.proposal_id
                WHERE c.order_item_id=? AND p.status='pending' LIMIT 1""",
            (LINE_ID, LINE_ID, LINE_ID, LINE_ID),
        ).fetchone():
            raise ValueError("存在原发货请求、配送、收货或待确认改单，须先对账")

        sku = conn.execute(
            "SELECT canonical_sku, tenant_id FROM canonical_items WHERE id=?",
            (line["canonical_id"],),
        ).fetchone()
        if sku is None or sku["canonical_sku"] != SKU or sku["tenant_id"] != source["tenant_id"]:
            raise ValueError("品项身份已变化")
        with closing(changes._readonly_warehouse(conn, SOURCE)) as warehouse:
            item = warehouse.execute(
                "SELECT unit, canonical_id, quantity FROM items WHERE id=?", (WAREHOUSE_ITEM_ID,)
            ).fetchone()
            if item is None or item["canonical_id"] != line["canonical_id"] or item["unit"] != line["unit"]:
                raise ValueError("仓品绑定或单位不一致")
            if warehouse.execute(
                """SELECT 1 FROM stock_movements WHERE item_id=? AND (
                    substr(op_no, -length(?))=? OR instr(COALESCE(note,''), ?) > 0
                ) LIMIT 1""",
                (WAREHOUSE_ITEM_ID, f":{LINE_ID}", f":{LINE_ID}", ORDER_NO),
            ).fetchone():
                raise ValueError("仓库已有可能对应的库存事件，须先对账")

        result = {
            "correction_key": CORRECTION_KEY,
            "order_id": ORDER_ID,
            "order_no": ORDER_NO,
            "order_item_id": LINE_ID,
            "source_warehouse_code": SOURCE,
            "warehouse_item_id": WAREHOUSE_ITEM_ID,
            "line_revision": line["line_revision"],
            "effective_quantity": 1,
            "source_balance_observed": item["quantity"],
            "shipment_evidence": SHIPMENT_EVIDENCE,
            "inventory_status": "pending_reconciliation",
        }
        if approval is None:
            conn.rollback()
            return {**result, "status": "ready", "shipped_quantity": 0}

        applied_at = orders.now()
        conn.execute(
            """INSERT INTO store_order_fulfillment_corrections
                 (correction_key, order_id, order_item_id, source_warehouse_code, warehouse_item_id,
                  line_revision, actor_id, approval_ref, shipment_evidence, inventory_status,
                  source_balance_observed, shipped_before, shipped_after, applied_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,0,1,?)""",
            (CORRECTION_KEY, ORDER_ID, LINE_ID, SOURCE, WAREHOUSE_ITEM_ID,
             line["line_revision"], operator_id, approval[0], SHIPMENT_EVIDENCE,
             result["inventory_status"], item["quantity"], applied_at),
        )
        conn.execute(
            """UPDATE store_order_items SET shipped_quantity=1, status='fulfilled', ship_op_no=?
                 WHERE id=? AND order_id=?""",
            (CORRECTION_KEY, LINE_ID, ORDER_ID),
        )
        after = order["status"]
        if changes.effective_progress(conn, ORDER_ID)["all_shipped"]:
            after = orders.ORDER_STATUS_SHIPPED
            conn.execute(
                "UPDATE store_orders SET status=?, updated_at=? WHERE id=?",
                (after, applied_at, ORDER_ID),
            )
        orders._insert_status_history(
            conn, ORDER_ID, order["status"], after, operator_id,
            f"补记实发 1 件，来源库存待对账，收货暂缓（{CORRECTION_KEY}）",
        )
        audit = conn.execute(
            "SELECT * FROM store_order_fulfillment_corrections WHERE correction_key=?",
            (CORRECTION_KEY,),
        ).fetchone()
        conn.commit()
        return {**dict(audit), "status": "applied", "order_status": after}
    except Exception:
        conn.rollback()
        raise
