import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from blueprints import inulin_fulfillment_correction as correction
from blueprints import store_ordering_pure as orders
from tests.test_ship_op_protocol import _ship

pytest_plugins = ("tests.test_ship_op_protocol",)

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
    assert migrate_up(master, MIGRATIONS[:11], backup) == [11]
    assert migrate_down(master, 10, MIGRATIONS, backup) == [11]
    assert migrate_up(master, MIGRATIONS[:11], backup) == [11]

    apply(env)
    with pytest.raises(RuntimeError, match="收货保护必须保留"):
        migrate_down(master, 10, MIGRATIONS, backup)
    assert count(env["master"], "store_order_fulfillment_corrections") == 1
    assert env["master"].execute("PRAGMA user_version").fetchone()[0] == 11


@pytest.mark.parametrize(("version", "expected"), [(10, True), (11, True), (12, True), (13, True), (14, False)])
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


RECONCILIATION = "A-" + "b" * 32
RELEASE_APPROVAL = "A-" + "c" * 32
RELEASE_ROUTE = ROUTE + "/receipt-release"


def add_reconciled_debit(line, *, item_id=1, delta=-1, key=None, note=None):
    with closing(orders.open_warehouse_db("A")) as warehouse, warehouse:
        cur = warehouse.execute(
            """INSERT INTO stock_movements(item_id,action,delta,note,op_no,created_at)
               VALUES (?,'对账凭证',?,?,?,'2026-12-12 00:00:00')""",
            (item_id, delta, note, key or f"reconciled:{line}"),
        )
        return cur.lastrowid


def release_gate(movement, *, approval=RELEASE_APPROVAL, revision=0, actor=4):
    return f"{approval}:{actor}:{revision}:{RECONCILIATION}:{movement}"


def test_clearance_has_its_own_evidence_and_enables_only_the_normal_receipt(incident):
    env, order, line = incident
    with pytest.raises(ValueError, match="须先完成"):
        correction.release_receipt(env["master"], operator_id=4, gate=release_gate(1))
    correction_audit = apply(env)
    receipt_audit_before = dict(env["master"].execute(
        "SELECT * FROM store_order_fulfillment_corrections"
    ).fetchone())
    assert correction.release_receipt(env["master"], operator_id=4)["status"] == "pending_reconciliation"
    movement_id = add_reconciled_debit(line)
    gate = release_gate(movement_id)

    def unlock():
        with closing(sqlite3.connect(env["master_path"])) as conn:
            return correction.release_receipt(conn, operator_id=4, gate=gate)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(lambda _: unlock(), range(2))
    assert first == second
    assert first["status"] == "released" and first["movement_id"] == movement_id
    assert first["reconciliation_ref"] == RECONCILIATION and first["approval_ref"] == RELEASE_APPROVAL
    assert first["actor_id"] == 4
    assert count(env["master"], "store_order_fulfillment_receipt_releases") == 1
    assert count(env["master"], "store_order_receipts") == 0
    assert count(env["master"], "store_order_status_history") == 2
    assert env["stock"]("A", 101) == env["stock"]("store_test", 101) == 0
    assert dict(env["master"].execute("SELECT * FROM store_order_fulfillment_corrections").fetchone()) == receipt_audit_before
    assert correction_audit["approval_ref"] == APPROVAL
    with closing(orders.open_warehouse_db("A")) as warehouse:
        assert count(warehouse, "stock_movements") == 1

    args = dict(order_id=order, item_qty={line: 1}, op_no="real-store-receipt", received_by=1)
    orders.receive_partial(env["master"], orders.open_warehouse_db, **args)
    orders.receive_partial(env["master"], orders.open_warehouse_db, **args)
    assert env["stock"]("store_test", 101) == 1
    assert env["stock"]("A", 101) == 0
    assert count(env["master"], "store_order_receipts") == 1
    assert unlock() == first  # Replay still works after real receiving changes fulfilled quantity.


@pytest.mark.parametrize("case", ["missing", "foreign", "quantity", "unrelated", "reversed", "duplicate"])
def test_bad_stock_evidence_keeps_hold(incident, case):
    env, order, line = incident
    apply(env)
    movement = {
        "missing": lambda: 9000,
        "foreign": lambda: add_reconciled_debit(line, item_id=2),
        "quantity": lambda: add_reconciled_debit(line, delta=-2),
        "unrelated": lambda: add_reconciled_debit(line, key="another-order:987"),
        "reversed": lambda: add_reconciled_debit(line),
        "duplicate": lambda: add_reconciled_debit(line),
    }[case]()
    if case == "reversed":
        add_reconciled_debit(line, key=f"REV:reconciled:{line}", delta=1)
    if case == "duplicate":
        add_reconciled_debit(line)
    with pytest.raises(ValueError, match="保持收货限制"):
        correction.release_receipt(env["master"], operator_id=4, gate=release_gate(movement))
    with pytest.raises(ValueError, match="超过待收 0"):
        orders.receive_partial(env["master"], orders.open_warehouse_db, order_id=order,
                               item_qty={line: 1}, op_no="blocked", received_by=1)
    assert count(env["master"], "store_order_fulfillment_receipt_releases") == 0


def test_clearance_gate_is_separate_and_rolls_back_with_audit(incident, monkeypatch):
    env, _, line = incident
    apply(env)
    movement = add_reconciled_debit(line)
    with pytest.raises(PermissionError):
        correction.release_receipt(env["master"], operator_id=4, gate="")
    with pytest.raises(ValueError, match="独立审批"):
        correction.release_receipt(env["master"], operator_id=4, gate=release_gate(movement, approval=APPROVAL))
    with pytest.raises(ValueError, match="行版本"):
        correction.release_receipt(env["master"], operator_id=4, gate=release_gate(movement, revision=1))

    def fail(*args):
        raise RuntimeError("simulated clearance audit failure")

    with monkeypatch.context() as patch:
        patch.setattr(orders, "_insert_status_history", fail)
        with pytest.raises(RuntimeError, match="audit failure"):
            correction.release_receipt(env["master"], operator_id=4, gate=release_gate(movement))
    assert count(env["master"], "store_order_fulfillment_receipt_releases") == 0
    assert correction.release_receipt(env["master"], operator_id=4)["status"] == "pending_reconciliation"
    assert correction.release_receipt(env["master"], operator_id=4, gate=release_gate(movement))["status"] == "released"
    with pytest.raises(ValueError, match="其他对账授权"):
        correction.release_receipt(env["master"], operator_id=4, gate=release_gate(movement, approval="A-" + "d" * 32))


def test_clearance_web_role_csrf_and_store_ui(incident, monkeypatch):
    env, order, line = incident
    apply(env)
    movement = add_reconciled_debit(line)
    client = env["client"]
    with env["master"]:
        env["master"].execute("UPDATE warehouse_users SET role='manager' WHERE user_id=1 AND warehouse_id=3")

    def login(user_id, warehouse_id):
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["warehouse_id"] = warehouse_id

    login(1, 3)
    assert client.post(RELEASE_ROUTE).status_code == 403
    assert "暂不可收货" in client.get(f"/store-ordering/orders/{order}").get_data(as_text=True)
    login(4, 2)
    assert client.get(RELEASE_ROUTE).status_code == 403
    login(4, 1)
    assert client.get(RELEASE_ROUTE).get_json()["status"] == "pending_reconciliation"
    assert client.post(RELEASE_ROUTE).status_code == 403
    monkeypatch.setattr(correction, "FROZEN_RECEIPT_RELEASE_GATE", release_gate(movement))
    assert client.post(RELEASE_ROUTE, json={"order_id": 7}).status_code == 400
    client.application.config["WTF_CSRF_FORCE_ENABLED"] = True
    assert client.post(RELEASE_ROUTE).status_code == 400
    client.application.config["WTF_CSRF_FORCE_ENABLED"] = False
    assert client.post(RELEASE_ROUTE).get_json()["status"] == "released"
    login(1, 3)
    released_html = client.get(f"/store-ordering/orders/{order}").get_data(as_text=True)
    assert "暂不可收货" not in released_html
    assert 'name="order_item_id"' in released_html
    assert count(env["master"], "store_order_receipts") == 0
