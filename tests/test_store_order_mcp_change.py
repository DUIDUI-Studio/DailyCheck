"""Gene's MCP proposer path with isolated SQLite data and actual tool dispatch."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from jsonschema import validate

import cli
import config
from blueprints import order_changes_pure as ocp
from blueprints import store_ordering_pure as sop
from mcp_server.data import unit_of_work
from mcp_server.infra import access_log
from mcp_server.protocol import registry, server
from mcp_server.service.auth import authenticate, request_auth
from tests.test_mcp_access_log import CapturingServer
from tests.test_order_changes_pure import change_env as change_env
from tests.test_order_changes_pure import decide, intent_for, new_order, replacement_intent

ORDER = "store_order_detail"
PREVIEW = "store_order_change_preview"
SUBMIT = "store_order_change_submit"
DETAIL = "store_order_change_detail"
WITHDRAW = "store_order_change_withdraw"
PATH = "/api/v1/store-orders"
WAREHOUSES = ["store_one", "store_two", "store_three", "store_four", "dc_alpha", "dc_beta"]
BUSINESS_TABLES = (
    "store_orders", "store_order_items", "store_order_deliveries", "store_order_receipts",
    "store_order_change_proposals", "store_order_change_lines", "store_order_change_events",
    "store_order_change_commands", "notifications",
)


@pytest.fixture
def mcp_change(change_env, monkeypatch):
    env = change_env
    monkeypatch.setattr(unit_of_work, "MASTER_DB", env["master_path"])
    monkeypatch.setattr(cli, "MASTER_DB", env["master_path"])
    monkeypatch.setattr(access_log, "_ACCESS_LOG_PATH", env["root"] / "mcp-access.log")
    result = env["app"].test_cli_runner().invoke(args=[
        "create-agent-token", "synthetic-gene", "--bound-actor-id", "4",
        "--warehouses", ",".join(WAREHOUSES), "--read-paths", f"{PATH},{PATH}/*",
        "--write-paths", f"{PATH},{PATH}/*",
    ])
    assert result.exit_code == 0
    token = result.output.split("DAILYCHECK_MCP_TOKEN=", 1)[1].strip()
    ctx = authenticate(f"Bearer {token}")
    assert ctx and ctx.bound_actor_id == 4 and ctx.allowed_warehouses == WAREHOUSES
    captured = CapturingServer("issue-83")
    monkeypatch.setattr(server, "Server", lambda _name: captured)
    server.build_server()

    def call(name, args, *, auth=ctx):
        with request_auth(auth):
            result = asyncio.run(captured.handler(name, args))
        assert len(result) == 1 and result[0].type == "text"
        return json.loads(result[0].text)

    return env, ctx, call


def change_args(order, intent=None):
    return {
        "order_id": order["id"], "actor_id": 4, "current_warehouse_code": "dc_alpha",
        "intent": intent or replacement_intent(order),
    }


def withdraw_args(order, proposal_id):
    return {
        "order_id": order["id"], "proposal_id": proposal_id,
        "actor_id": 4, "current_warehouse_code": "dc_alpha", "request_key": "withdraw",
    }


def persisted(env):
    return {
        "master": {table: env["master"].execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                   for table in BUSINESS_TABLES},
        "warehouses": {code: path.read_bytes() for code, path in env["paths"].items()},
    }


def check_shape(name, args, result):
    entry = next(entry for entry in registry.REGISTRY if entry.name == name)
    validate(args, entry.tool.inputSchema)
    validate(result, entry.output_shape)


def test_proposer_path_and_serialized_shapes(mcp_change):
    env, _, call = mcp_change
    sop.upsert_shipping_rule(env["master"], base_fee=1, pct_fee=0.1)
    order = new_order(env)
    read_args = {"order_id": order["id"]}
    original = call(ORDER, read_args)
    check_shape(ORDER, read_args, original)
    assert original["order"]["change_revision"] == order["change_revision"]
    first, untouched = original["items"]
    assert first["line_revision"] == 0
    args = change_args(order)
    before = persisted(env)
    preview = call(PREVIEW, args)
    check_shape(PREVIEW, args, preview)
    assert persisted(env) == before
    assert preview["required_warehouses"] == ["dc_alpha", "dc_beta"]
    assert preview["operations"][0]["base_line_revision"] == first["line_revision"]
    assert preview["before"]["lines"][0]["quantity"] == "10.00"
    assert preview["before"]["goods_amount"] == "111.00"
    assert preview["after"]["goods_amount"] == "33.00"
    assert preview["before"]["shipping_fee"] == "12.10"
    assert preview["after"]["shipping_fee"] == "4.30"
    assert preview["delta"] == "-85.80"
    assert preview["after"]["lines"][-2]["canonical_id"] == 207
    for side in ("before", "after"):
        assert set(preview[side]) == {"lines", "goods_amount", "shipping_fee", "total_amount"}
    submit_args = {**args, "request_key": "submit", "seen_digest": preview["digest"]}
    receipt = call(SUBMIT, submit_args)
    check_shape(SUBMIT, submit_args, receipt)
    assert (receipt["applied"], receipt["replayed"], receipt["status"]) == (True, False, "pending")
    proposal_id = receipt["proposal_id"]
    after_submit = persisted(env)
    replay = call(SUBMIT, submit_args)
    assert replay == {**receipt, "applied": False, "replayed": True}
    assert persisted(env) == after_submit

    proposal_args = {**read_args, "proposal_id": proposal_id}
    detail = call(DETAIL, proposal_args)
    check_shape(DETAIL, proposal_args, detail)
    assert detail["proposal_id"] == proposal_id and detail["status"] == "pending"
    assert detail["lines"] == preview["operations"]
    assert persisted(env) == after_submit
    pending = call(ORDER, read_args)
    assert pending["items"][0]["ship_blocked_reason"]
    assert pending["items"][1] == untouched
    assert pending["order"]["change_revision"] == original["order"]["change_revision"]
    assert pending["deliveries"] == original["deliveries"]

    args = withdraw_args(order, proposal_id)
    withdrawn = call(WITHDRAW, args)
    check_shape(WITHDRAW, args, withdrawn)
    assert withdrawn == {"proposal_id": proposal_id, "request_key": "withdraw", "status": "withdrawn"}
    after_withdraw = persisted(env)
    assert call(WITHDRAW, args) == withdrawn
    assert persisted(env) == after_withdraw
    assert call(WITHDRAW, {**args, "note": "changed"})["error"] == "change_rejected"
    assert call(DETAIL, proposal_args)["status"] == "withdrawn"
    assert call(ORDER, read_args)["items"] == original["items"]
    assert after_withdraw["warehouses"] == before["warehouses"]


def test_submit_digest_and_stale_revision_recover_with_new_preview(mcp_change):
    env, _, call = mcp_change
    order = new_order(env)
    args = change_args(order)
    preview = call(PREVIEW, args)
    rejected = call(SUBMIT, {**args, "request_key": "wrong-digest", "seen_digest": "wrong"})
    assert rejected["error"] == "change_rejected" and "预览" in rejected["message"]
    assert not env["master"].execute("SELECT 1 FROM store_order_change_commands").fetchall()
    prior = call(SUBMIT, {**args, "request_key": "valid", "seen_digest": preview["digest"]})
    proposal = ocp.proposal_detail(env["master"], order["id"], prior["proposal_id"])
    assert decide(env, order, proposal)["status"] == "accepted"
    stale = call(SUBMIT, {**args, "request_key": "stale", "seen_digest": preview["digest"]})
    assert stale["error"] == "change_rejected" and "商业版本" in stale["message"]
    assert call(PREVIEW, args)["error"] == "change_rejected"
    detail = call(ORDER, {"order_id": order["id"]})
    refreshed = {**detail["order"], "order_items": detail["items"]}
    line = next(item for item in detail["items"] if item["canonical_id"] == 203)
    intent = intent_for(refreshed, [{"order_item_id": line["id"], "operation": "cancel"}])
    fresh_args = change_args(refreshed, intent)
    fresh = call(PREVIEW, fresh_args)
    assert fresh["base_change_revision"] == preview["base_change_revision"] + 1
    resubmitted = call(SUBMIT, {**fresh_args, "request_key": "fresh", "seen_digest": fresh["digest"]})
    assert resubmitted["status"] == "pending" and resubmitted["proposal_id"] != prior["proposal_id"]


def test_legacy_submit_replays_after_accept_and_catalog_change(mcp_change):
    env, _, call = mcp_change
    order = new_order(env)
    args = {**change_args(order), "request_key": "legacy"}
    first = call(SUBMIT, args)
    assert first["status"] == "pending" and first["applied"]
    master = env["master"]
    assert decide(env, order, ocp.proposal_detail(master, order["id"], first["proposal_id"]))[
        "status"
    ] == "accepted"
    master.execute("DELETE FROM item_routing WHERE canonical_id=207")
    master.commit()
    before = persisted(env)
    replay = call(SUBMIT, args)
    assert (replay["applied"], replay["replayed"], replay["proposal_id"]) == (
        False, True, first["proposal_id"],
    )
    changed = {**args, "intent": {**args["intent"], "reason": "changed"}}
    assert call(SUBMIT, changed)["error"] == "change_rejected"
    assert persisted(env) == before


def test_missing_replacement_scope_or_approval_cannot_publish_or_withdraw(mcp_change):
    env, ctx, call = mcp_change
    order = new_order(env)  # Both original lines route to dc_alpha.
    args = change_args(order)
    m = env["master"]
    assert sop.order_participants(m, order["id"]) == ["dc_alpha"]
    without_beta = replace(ctx, allowed_warehouses=["store_one", "dc_alpha"])
    without_approval = replace(ctx, bound_actor_id=2)
    for denied, payload in ((without_beta, args), (without_approval, {**args, "actor_id": 2})):
        before = persisted(env)
        assert call(PREVIEW, payload, auth=denied)["error"] == "forbidden"
        assert call(SUBMIT, {**payload, "request_key": "replace"}, auth=denied)["error"] == "forbidden"
        assert persisted(env) == before

    preview = call(PREVIEW, args)
    submit = {**args, "request_key": "replace", "seen_digest": preview["digest"]}
    result = call(SUBMIT, submit)
    withdraw = withdraw_args(order, result["proposal_id"])
    before = persisted(env)
    assert call(SUBMIT, submit, auth=without_beta)["message"] == "forbidden_order_scope"
    assert call(WITHDRAW, withdraw, auth=without_beta)["message"] == "forbidden_order_scope"
    assert call(WITHDRAW, {**withdraw, "actor_id": 2}, auth=without_approval)["error"] == "forbidden"
    assert persisted(env) == before
    # Another operator with approvals on every required DC retains the Web domain rule.
    m.execute("INSERT INTO warehouse_users(user_id,warehouse_id,role) VALUES(2,2,'manager')")
    m.commit()
    assert call(WITHDRAW, {**withdraw, "actor_id": 2}, auth=without_approval)["status"] == "withdrawn"
    assert call(WITHDRAW, {**withdraw, "actor_id": 2}, auth=replace(
        without_approval, allowed_warehouses=["dc_alpha"],
    ))["message"] == "forbidden_order_scope"


def test_missing_original_participant_is_forbidden_for_preview_and_submit(mcp_change):
    env, ctx, call = mcp_change
    order = new_order(env, ((201, 10), (202, 5)))
    args = change_args(order, intent_for(order))
    without_beta = replace(ctx, allowed_warehouses=["store_one", "dc_alpha"])
    before = persisted(env)
    assert call(PREVIEW, args, auth=without_beta)["message"] == "forbidden_order_scope"
    assert call(SUBMIT, {**args, "request_key": "original"}, auth=without_beta)[
        "message"
    ] == "forbidden_order_scope"
    assert persisted(env) == before


def test_revoked_replacement_approval_blocks_proposer_withdraw(mcp_change):
    env, ctx, call = mcp_change
    order = new_order(env)
    args = change_args(order)
    preview = call(PREVIEW, args)
    submit = {**args, "request_key": "revoke", "seen_digest": preview["digest"]}
    result = call(SUBMIT, submit)
    withdraw = withdraw_args(order, result["proposal_id"])
    read = {"order_id": order["id"]}
    assert call(ORDER, read)["items"][0]["ship_blocked_reason"]

    master = env["master"]
    revoked = master.execute(
        "DELETE FROM warehouse_users WHERE user_id=4 AND warehouse_id="
        "(SELECT id FROM warehouses WHERE code='dc_beta')"
    )
    assert revoked.rowcount == 1
    master.commit()
    before = persisted(env)
    assert call(PREVIEW, args)["error"] == "forbidden"
    assert call(SUBMIT, submit)["error"] == "forbidden"
    assert call(WITHDRAW, withdraw) == {
        "error": "forbidden", "message": "forbidden_actor_permission",
    }
    assert persisted(env) == before
    assert call(DETAIL, {**read, "proposal_id": result["proposal_id"]})["status"] == "pending"
    assert call(ORDER, read)["items"][0]["ship_blocked_reason"]

    master.execute("INSERT INTO warehouse_users(user_id,warehouse_id,role) VALUES(2,2,'manager')")
    master.commit()
    joint_approver = replace(ctx, bound_actor_id=2)
    assert call(WITHDRAW, {**withdraw, "actor_id": 2}, auth=joint_approver)["status"] == "withdrawn"
    assert call(ORDER, read)["items"][0]["ship_blocked_reason"] is None


def test_acl_binding_and_out_of_scope_are_enforced(mcp_change):
    env, ctx, call = mcp_change
    order = new_order(env)
    args = change_args(order)
    proposal = call(SUBMIT, {**args, "request_key": "visible"})
    read = {"order_id": order["id"], "proposal_id": proposal["proposal_id"]}
    withdraw = withdraw_args(order, proposal["proposal_id"])
    audit = persisted(env)
    for name, payload in ((PREVIEW, args), (DETAIL, read)):
        assert call(name, payload, auth=replace(ctx, allowed_read_paths=[]))["message"] == "forbidden_path"
    for name, payload in ((SUBMIT, {**args, "request_key": "x"}), (WITHDRAW, withdraw)):
        assert call(name, payload, auth=replace(ctx, allowed_write_paths=[]))["message"] == "forbidden_path"
        assert call(name, payload, auth=replace(ctx, read_only=True))["message"] == "forbidden_read_only"
        assert call(name, payload, auth=replace(ctx, allowed_warehouses=None))["error"] == "forbidden"
    read_only = replace(ctx, read_only=True, allowed_write_paths=[], bound_actor_id=None)
    assert call(DETAIL, read, auth=read_only)["status"] == "pending"
    assert call(PREVIEW, args, auth=read_only)["message"] == "forbidden_unbound_actor"
    outside = replace(ctx, allowed_warehouses=["store_two", "dc_gamma"])
    for name, payload in (
        (DETAIL, read), (PREVIEW, {**args, "current_warehouse_code": "dc_gamma"}),
        (SUBMIT, {**args, "current_warehouse_code": "dc_gamma", "request_key": "outside"}),
        (WITHDRAW, {**withdraw, "current_warehouse_code": "dc_gamma"}),
    ):
        expected = {"error": "not_found", "message": "not_found"}
        assert call(name, payload, auth=outside) == expected
        assert call(name, {**payload, "order_id": 999}, auth=outside) == expected
    assert call(DETAIL, {**read, "proposal_id": 999})["error"] == "not_found"
    assert call(WITHDRAW, {**withdraw, "proposal_id": 999})["error"] == "not_found"
    assert call(PREVIEW, {**args, "actor_id": 5})["message"] == "forbidden_actor_mismatch"
    assert call(PREVIEW, {**args, "actor_id": 6}, auth=replace(
        ctx, bound_actor_id=6,
    ))["message"] == "forbidden_admin_actor"
    assert persisted(env) == audit


def test_flag_off_leaves_read_and_withdraw_available(mcp_change, monkeypatch):
    env, _, call = mcp_change
    order = new_order(env)
    args = change_args(order)
    result = call(SUBMIT, {**args, "request_key": "before-flag-off"})
    monkeypatch.setattr(config, "ORDER_CHANGES_ENABLED", False)
    initial = persisted(env)
    assert call(PREVIEW, args)["digest"]
    read = {"order_id": order["id"], "proposal_id": result["proposal_id"]}
    assert call(DETAIL, read)["status"] == "pending"
    submit = call(SUBMIT, {**args, "request_key": "flag-off"})
    assert submit == {"error": "change_rejected", "message": "订单变更入口尚未启用"}
    assert persisted(env) == initial
    assert call(WITHDRAW, withdraw_args(order, result["proposal_id"]))["status"] == "withdrawn"


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_independent_web_decision_then_mcp_order_and_shipping_readback(mcp_change, action):
    env, _, call = mcp_change
    order = new_order(env)
    m = env["master"]
    line_id = order["order_items"][0]["id"]
    sop.ship_partial(
        m, sop.open_warehouse_db, order_id=order["id"], operator_dc_code="dc_alpha",
        op_no="initial-ship", line_qty={line_id: 2}, shipped_by=2,
    )
    original = call(ORDER, {"order_id": order["id"]})
    args = change_args(order)
    proposal = call(SUBMIT, {**args, "request_key": "independent-web"})
    pure = ocp.proposal_detail(m, order["id"], proposal["proposal_id"])
    assert not ocp.can_decide(m, order, pure, 4, "store_one")
    with pytest.raises(PermissionError):
        decide(env, order, pure, action, actor=4, key="self")
    assert {"store_order_change_accept", "store_order_change_reject"}.isdisjoint(server._tool_map)
    # Use the domain entry points called by the independent ordering-party Web routes.
    status = {"accept": "accepted", "reject": "rejected"}[action]
    assert decide(env, order, pure, action)["status"] == status
    after = call(ORDER, {"order_id": order["id"]})
    assert after["order"]["status"] == original["order"]["status"] == "approved"
    assert after["order"]["change_history"][0]["status"] == status
    assert after["items"][0]["shipped_quantity"] == 2
    assert after["items"][0]["ship_blocked_reason"] is None
    assert after["deliveries"] == original["deliveries"]
    if action == "accept":
        assert after["order"]["change_revision"] == original["order"]["change_revision"] + 1
        assert after["items"][0]["quantity"] == 2 and after["items"][0]["line_revision"] == 1
        assert any(row["replaces_order_item_id"] == line_id and row["shipped_quantity"] == 0
                   and row["source_warehouse_code"] == "dc_beta" for row in after["items"])
    else:
        assert after["order"]["change_revision"] == original["order"]["change_revision"]
        assert after["items"] == original["items"]
