"""Master-only audit and durable receipt guard for the scoped correction."""
import sqlite3

DDL = (
    """CREATE TABLE IF NOT EXISTS store_order_fulfillment_corrections (
        correction_key TEXT PRIMARY KEY, order_id INTEGER NOT NULL,
        order_item_id INTEGER NOT NULL UNIQUE,
        source_warehouse_code TEXT NOT NULL REFERENCES warehouses(code),
        warehouse_item_id INTEGER NOT NULL,
        line_revision INTEGER NOT NULL, actor_id INTEGER NOT NULL REFERENCES users(id),
        approval_ref TEXT NOT NULL, shipment_evidence TEXT NOT NULL,
        inventory_status TEXT NOT NULL CHECK(inventory_status='pending_reconciliation'),
        source_balance_observed REAL NOT NULL,
        shipped_before REAL NOT NULL CHECK(shipped_before=0),
        shipped_after REAL NOT NULL CHECK(shipped_after=1), applied_at TEXT NOT NULL,
        FOREIGN KEY(order_item_id, order_id) REFERENCES store_order_items(id, order_id)
    )""",
    """CREATE TABLE IF NOT EXISTS store_order_fulfillment_receipt_releases (
        correction_key TEXT PRIMARY KEY REFERENCES store_order_fulfillment_corrections(correction_key),
        line_revision INTEGER NOT NULL, actor_id INTEGER NOT NULL REFERENCES users(id),
        approval_ref TEXT NOT NULL, reconciliation_ref TEXT NOT NULL,
        movement_id INTEGER NOT NULL, movement_op_no TEXT NOT NULL,
        movement_delta REAL NOT NULL CHECK(movement_delta=-1), released_at TEXT NOT NULL
    )""",
    """CREATE TRIGGER IF NOT EXISTS order_fulfillment_correction_receipt_guard
       BEFORE INSERT ON store_order_receipts
       WHEN EXISTS (SELECT 1 FROM store_order_fulfillment_corrections
                     WHERE order_item_id=NEW.order_item_id
                       AND NOT EXISTS (
                           SELECT 1 FROM store_order_fulfillment_receipt_releases r
                            WHERE r.correction_key=store_order_fulfillment_corrections.correction_key
                       ))
       BEGIN SELECT RAISE(ABORT, 'corrected fulfillment awaits inventory reconciliation'); END""",
)


def registered_up(conn: sqlite3.Connection) -> None:
    for statement in DDL[:2]:
        conn.execute(statement)
    receipts_exist = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='store_order_receipts'"
    ).fetchone()
    if receipts_exist:
        conn.execute(DDL[2])


def registered_down(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM store_order_fulfillment_corrections LIMIT 1").fetchone():
        raise RuntimeError("已补记审计及收货保护必须保留；使用兼容代码回退")
    conn.execute("DROP TRIGGER IF EXISTS order_fulfillment_correction_receipt_guard")
    conn.execute("DROP TABLE store_order_fulfillment_receipt_releases")
    conn.execute("DROP TABLE store_order_fulfillment_corrections")
