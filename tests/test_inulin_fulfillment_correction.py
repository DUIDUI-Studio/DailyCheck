from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3

import pytest

from blueprints import inulin_fulfillment_correction as correction
from blueprints import store_ordering_pure as orders
from tests.test_ship_op_protocol import _ship, ship_env


APPROVAL = "A-" + "a" * 32
GATE = f"{APPROVAL}:4:0"
ROUTE = "/store-ordering/admin/fulfillment-corrections/w2-261202-41bd7dea"


@pytest.fixture
def incident(ship_env, monkeypatch):
    env = ship_env
    order, lines = env["create_order"]([(101, 1, "A")])
    env["set_stock"]("A", 101, 0)
    monkeypatch.setattr(correction, "ORDER_ID", order)
    monkeypatch.setattr(correction, "ORDER_NO", "SO-TEST-0001")
    monkeypatch.setattr(correction, "LINE_ID", lines[0])
    monkeypatch.setattr(correction, "SOURCE", "A")
    monkeypatch.setattr(correction, "WAREHOUSE_ITEM_ID", 1)
    monkeypatch.setattr(correction, "SKU", "IC-000101")
    return env, order, lines[0]


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def apply(env):
    return correction.correct(env["master"], operator_id=4, gate=GATE)


def test_exact_line_replay_and_receipt_holds_preserve_other_lines_and_stock(incident):
    env, order, line = incident
    sibling = env["master"].execute(
        """INSERT INTO store_order_items
           (order_id,canonical_id,quantity,unit,source_warehouse_code,created_at)
           VALUES (?,102,2,'件','B','2026-12-12 00:00:00')""", (order,)
    ).lastrowid
    env["master"].commit()

    receipt = apply(env)
    assert receipt == apply(env)
    assert receipt["approval_ref"] == APPROVAL
    assert receipt["shipment_evidence"] == correction.SHIPMENT_EVIDENCE
    assert receipt["actor_id"] == 4
    assert receipt["inventory_status"] == "pending_reconciliation"
    assert receipt["shipped_before"] == 0 and receipt["shipped_after"] == 1
    detail = orders.get_order_detail(env["master"], order)
    assert detail["status"] == "approved"
    assert [(row["quantity"], row["shipped_quantity"], row["fulfilled_quantity"])
            for row in detail["order_items"]] == [(1, 1, 0), (2, 0, 0)]
    assert detail["order_items"][0]["source_warehouse_code"] == "A"
    assert count(env["master"], "store_order_fulfillment_corrections") == 1
    assert count(env["master"], "store_order_status_history") == 1
    assert count(env["master"], "store_order_deliveries") == 0

    with pytest.raises(ValueError, match="专用于履约纠正"):
        _ship(env, order, "A", correction.CORRECTION_KEY, {line: 1})
    with pytest.raises(ValueError):
        _ship(env, order, "A", "normal-ship", {line: 1})
    assert count(env["master"], "store_order_ship_claims") == 0
    with pytest.raises(ValueError, match="超过待收 0"):
        orders.receive_partial(env["master"], orders.open_warehouse_db, order_id=order,
                               item_qty={line: 1}, op_no="receive-corrected", received_by=1)
    # The DB guard also protects an older application during code rollback.
    with pytest.raises(sqlite3.IntegrityError, match="awaits inventory reconciliation"):
        env["master"].execute(
            """INSERT INTO store_order_receipts(order_id,order_item_id,quantity,received_by,created_at)
               VALUES (?,?,1,1,'2026-12-12 00:00:00')""", (order, line)
        )
    env["master"].rollback()

    assert count(env["master"], "store_order_receipts") == 0
    for warehouse_code in ("A", "B", "store_test"):
        with closing(orders.open_warehouse_db(warehouse_code)) as warehouse:
            assert count(warehouse, "stock_movements") == 0
    assert env["stock"]("A", 101) == env["stock"]("store_test", 101) == 0

    _ship(env, order, "B", "normal-sibling", {sibling: 2})
    assert orders.get_order_detail(env["master"], order)["status"] == "shipped"
    orders.receive_partial(env["master"], orders.open_warehouse_db, order_id=order,
                           item_qty={sibling: 2}, op_no="receive-sibling", received_by=1)
    assert orders.get_order_detail(env["master"], order)["status"] == "shipped"
    assert env["stock"]("store_test", 101) == 0
    assert env["stock"]("store_test", 102) == 2


def test_concurrent_single_line_correction_applies_once(incident):
    env, order, _ = incident

    def run():
        with closing(sqlite3.connect(env["master_path"])) as conn:
            return correction.correct(conn, operator_id=4, gate=GATE)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(lambda _: run(), range(2))
    assert first == second
    assert first["order_status"] == "shipped"
    assert count(env["master"], "store_order_fulfillment_corrections") == 1
    assert count(env["master"], "store_order_status_history") == 1
    assert orders.get_order_detail(env["master"], order)["order_items"][0]["shipped_quantity"] == 1


def test_failure_rolls_back_audit_line_and_order(incident, monkeypatch):
    env, order, _ = incident

    def fail(*args):
        raise RuntimeError("simulated interrupted posting")

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_insert_status_history", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            apply(env)
    detail = orders.get_order_detail(env["master"], order)
    assert detail["status"] == "approved" and detail["order_items"][0]["shipped_quantity"] == 0
    assert count(env["master"], "store_order_fulfillment_corrections") == 0
    assert env["stock"]("A", 101) == 0
    assert apply(env)["status"] == "applied"


@pytest.mark.parametrize("change", ["revision", "effective_quantity", "source"])
def test_changed_line_fails_closed(incident, change):
    env, _, line = incident
    updates = {
        "revision": "line_revision=1",
        "effective_quantity": "quantity=2",
        "source": "source_warehouse_code='B'",
    }
    env["master"].execute(f"UPDATE store_order_items SET {updates[change]} WHERE id=?", (line,))
    env["master"].commit()
    with pytest.raises(ValueError, match="已变化"):
        apply(env)
    assert count(env["master"], "store_order_fulfillment_corrections") == 0


def test_existing_debit_or_reversal_blocks_without_a_new_deduction(incident):
    env, _, line = incident
    for key, delta in ((f"legacy:{line}", -1), (f"REV:legacy:{line}", 1)):
        with closing(orders.open_warehouse_db("A")) as warehouse:
            warehouse.execute("DELETE FROM stock_movements")
            warehouse.execute(
                """INSERT INTO stock_movements(item_id, action, delta, note, created_at, op_no)
                   VALUES (1,'test',?,'已存在的发货流水','2026-12-12 00:00:00',?)""",
                (delta, key),
            )
            warehouse.commit()
        with pytest.raises(ValueError, match="已有可能对应"):
            apply(env)
        assert count(env["master"], "store_order_fulfillment_corrections") == 0
        with closing(orders.open_warehouse_db("A")) as warehouse:
            assert [row[0] for row in warehouse.execute("SELECT delta FROM stock_movements")] == [delta]


def test_web_gate_evidence_and_participant_ui(incident, monkeypatch):
    env, order, _ = incident
    client = env["client"]

    def login(user_id, warehouse_id):
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["warehouse_id"] = warehouse_id

    login(2, 1)
    assert client.get(ROUTE).status_code == 403
    login(4, 2)
    assert client.get(ROUTE).status_code == 403
    login(4, 1)
    assert client.get(ROUTE).get_json()["status"] == "ready"
    assert client.post(ROUTE).status_code == 403
    monkeypatch.setattr(correction, "FROZEN_APPROVAL_GATE", GATE)
    assert client.post(ROUTE, data={"quantity": 2}).status_code == 400
    env["client"].application.config["WTF_CSRF_FORCE_ENABLED"] = True
    assert client.post(ROUTE).status_code == 400
    env["client"].application.config["WTF_CSRF_FORCE_ENABLED"] = False
    assert client.post(ROUTE).get_json()["status"] == "applied"
    monkeypatch.setattr(correction, "FROZEN_APPROVAL_GATE", "")
    assert client.get(ROUTE).get_json()["shipped_after"] == 1

    login(1, 3)
    response = client.get(f"/store-ordering/orders/{order}")
    assert response.status_code == 200
    assert "库存待对账，暂不可收货" in response.get_data(as_text=True)
    assert 'name="order_item_id"' not in response.get_data(as_text=True)


def test_active_claim_with_deduction_keeps_existing_recovery_path(incident, monkeypatch):
    env, order, line = incident
    env["set_stock"]("A", 101, 1)

    def fail(_conn):
        raise RuntimeError("simulated interrupted shipment")

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_generate_delivery_no", fail)
        with pytest.raises(RuntimeError, match="interrupted shipment"):
            _ship(env, order, "A", "original-request", {line: 1})
    assert env["stock"]("A", 101) == 0
    with pytest.raises(ValueError, match="存在原发货请求"):
        apply(env)
    assert count(env["master"], "store_order_fulfillment_corrections") == 0
    _ship(env, order, "A", "original-request", {line: 1})
    assert count(env["master"], "store_order_deliveries") == 1
    assert env["stock"]("A", 101) == 0


def test_schema_rollback_cannot_remove_a_posted_hold(incident, tmp_path):
    from migrations import MIGRATIONS
    from migrations_runner import migrate_down, migrate_up

    env, _, _ = incident
    backup = tmp_path / "backups"
    master = env["master_path"]
    with env["master"]:
        env["master"].execute("PRAGMA user_version=10")
    assert migrate_up(master, MIGRATIONS, backup) == [11]
    assert migrate_down(master, 10, MIGRATIONS, backup) == [11]
    assert migrate_up(master, MIGRATIONS, backup) == [11]

    apply(env)
    with pytest.raises(RuntimeError, match="收货保护必须保留"):
        migrate_down(master, 10, MIGRATIONS, backup)
    assert count(env["master"], "store_order_fulfillment_corrections") == 1
    assert env["master"].execute("PRAGMA user_version").fetchone()[0] == 11


@pytest.mark.parametrize(("version", "expected"), [(10, True), (11, True), (12, False)])
def test_routing_writer_schema_admission_is_explicit(version, expected, monkeypatch, tmp_path):
    from contextlib import nullcontext

    import config
    import routing_mode

    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    monkeypatch.setattr(routing_mode, "_snapshot", lambda *args, **kwargs: {
        "database": "same", "multi_warehouse": True, "dry_run": False,
    })
    monkeypatch.setattr(routing_mode, "_web_mode", lambda database: {
        "database": database, "multi_warehouse": True, "dry_run": False,
    })
    monkeypatch.setattr(routing_mode, "routing_writer_fence", nullcontext)
    assert routing_mode.routing_modes(tmp_path / "master.db", schema_version=version)["writes_enabled"] is expected
