"""Existing Web workflow with synthetic recipe and version grants."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

import access_packages as access
import db
from tests.test_access_packages import _bind, _conn, _login, _role, _submit
from tests.test_access_packages import setup as setup
from tests.test_recipe_bom_delete import (
    _ic_rows,
    _recipe_rows,
    _seed_ic_recipe,
    _seed_items,
    _seed_recipe,
)


@pytest.fixture
def scoped_recipes(setup):
    from blueprints.publish_recipe_pure import snapshot_recipe, upsert_draft_version

    client, source_path = setup
    with closing(_conn()) as master, closing(sqlite3.connect(source_path)) as rd, master, rd:
        master.execute(
            """INSERT INTO users (id,username,password_hash,created_at,is_admin)
               VALUES (4,'synthetic_reviewer','x','fixture',0)"""
        )
        master.execute(
            """INSERT INTO warehouses(id,code,name,db_path,warehouse_type,created_at)
               VALUES (2,'outside_rd','Outside RD',?,'rd','fixture')""", (str(source_path),),
        )
        rd.execute(
            """INSERT INTO recipes(id,name,output_unit,output_qty,sale_price,created_at,updated_at)
               VALUES (10,'Selected fixture','g',1,428.97,'fixture','fixture'),
                      (11,'Unshared recipe','g',1,650.23,'fixture','fixture')"""
        )
        selected = snapshot_recipe(rd, "recipe", 10)
        historical = {**selected, "head": {**selected["head"], "name": "Unshared older revision"}}
        old = upsert_draft_version(master, "recipe", 10, "wh_test", historical, user_id=2)
        master.execute("UPDATE recipe_versions SET status='superseded' WHERE id=?", (old,))
        active = upsert_draft_version(master, "recipe", 10, "wh_test", selected, user_id=2)
        other = upsert_draft_version(master, "recipe", 11, "wh_test",
                                     snapshot_recipe(rd, "recipe", 11), user_id=2)
        foreign = upsert_draft_version(master, "recipe", 10, "outside_rd", selected, user_id=2)
    return client, source_path, active, old, other, foreign


def _publish_scope(client, role_kind, code, anchor, *, subject_id=2, kind="version"):
    created = _submit(client, "create", _role(role_kind, code), f"create-{role_kind}-role")
    assert created.status_code == 200
    with closing(_conn()) as conn:
        role_id = conn.execute("SELECT id FROM roles WHERE code=?", (f"custom_{role_kind}",)).fetchone()[0]
    payload = {**_bind(role_id), "subject_id": subject_id, "rd_scope": kind, "anchor_version_id": anchor}
    assert _submit(client, "bind", payload, f"bind-{role_kind}-scope").status_code == 200
    return role_id, payload


def _html_token(response, field):
    import re

    match = re.search(rb'name="' + field.encode() + rb'" value="([^"]+)"', response.data)
    assert match is not None, response.status_code
    return match[1].decode()


def test_version_binding_filters_cards_history_and_transitions(scoped_recipes):
    from blueprints.publish_recipe_pure import workflow_token

    client, _, active, old, other, foreign = scoped_recipes
    role_id, payload = _publish_scope(client, "version_edit", "recipe.rd.scoped.edit", active)
    with closing(_conn()) as conn:
        with pytest.raises(ValueError, match="不属于本研发仓"):
            access.preview(conn, 1, "bind", {**payload, "anchor_version_id": foreign})
        assert access.user_codes(conn, 2, 1, 1) == set()
        assert access.recipe_scopes(conn, 2, 1, 1)[0]["anchor_version_id"] == active
        assert access.recipe_scopes(conn, 2, 1, 2) == []
        current = conn.execute("SELECT * FROM recipe_versions WHERE id=?", (active,)).fetchone()
        raw = workflow_token(current, json.loads(current["snapshot_json"]))
    _login(client, 2)
    root = "/recipe-cost/recipe/10"
    index = client.get("/recipe-cost/recipes")
    assert index.status_code == 200 and b"Selected fixture" in index.data
    assert b"Unshared recipe" not in index.data and b"428.97" not in index.data
    history = client.get(root + "/versions")
    assert history.status_code == 200 and b"<td>V1" not in history.data and b"<td>V2" in history.data
    token = _html_token(history, "draft_token")
    assert token != raw
    assert client.get("/recipe-cost/recipe/11/versions").status_code == 404
    assert client.get("/recipe-cost/recipes/10/edit").status_code == 403
    assert client.get("/recipe-cost/recipes/export.csv").status_code == 403
    assert client.get("/recipe-cost/recipes/10/export.csv").status_code == 403
    assert client.get("/recipe-cost/api/cost/recipe/10").status_code == 403
    assert client.post(root + f"/versions/{old}/submit", data={"draft_token": token}).status_code == 403
    assert client.post(f"/recipe-cost/recipe/11/versions/{other}/submit",
                       data={"draft_token": token}).status_code == 403
    assert client.post(root + f"/versions/{active}/approve", data={"draft_token": token}).status_code == 403
    assert client.post(root + f"/versions/{active}/submit", data={"draft_token": raw}).status_code == 409
    assert client.post(root + f"/versions/{active}/submit", data={"draft_token": token}).status_code == 302
    with closing(_conn()) as conn:
        version = conn.execute("SELECT snapshot_json FROM recipe_versions WHERE id=?", (active,)).fetchone()
        assert json.loads(version[0])["submission"]["by"] == 2
        binding = conn.execute("SELECT id,version FROM access_bindings WHERE role_id=?", (role_id,)).fetchone()
    _login(client, 1)
    assert _submit(client, "withdraw", {"binding_id": binding[0], "version": binding[1]},
                   "withdraw-version-scope").status_code == 200
    _login(client, 2)
    assert client.get(root + "/versions").status_code == 302


def test_recipe_binding_draft_save_retains_retail_and_rejects_other_recipe(scoped_recipes):
    client, source_path, active, *_ = scoped_recipes
    _publish_scope(client, "recipe_edit", "recipe.rd.scoped.edit", active, kind="recipe")
    _login(client, 2)
    history = client.get("/recipe-cost/recipe/10/versions")
    assert b"<td>V1" in history.data and b"<td>V2" in history.data
    form = client.get("/recipe-cost/recipes/10/edit")
    assert form.status_code == 200
    assert b'name="sale_price"' not in form.data and b"428.97" not in form.data
    assert client.get("/recipe-cost/recipes/11/edit").status_code == 403
    assert client.get("/recipe-cost/recipes/new").status_code == 403
    token = _html_token(form, "edit_token")
    saved = client.post("/recipe-cost/recipes/10/edit", data={
        "name": "Edited scoped fixture", "edit_token": token, "sale_price": "1.23",
    })
    assert saved.status_code == 302
    with closing(sqlite3.connect(source_path)) as conn:
        assert conn.execute("SELECT name,sale_price FROM recipes WHERE id=10").fetchone() == (
            "Edited scoped fixture", 428.97,
        )
    assert client.post("/recipe-cost/recipes/11/edit", data={
        "name": "Forbidden edit", "edit_token": token,
    }).status_code == 403


def _grant_bom_fixture(setup, recipe_type):
    from blueprints.publish_recipe_pure import snapshot_recipe, upsert_draft_version

    client, source_path = setup
    items = _seed_items(source_path)
    if recipe_type == "ic_recipe":
        selected = _seed_ic_recipe(source_path, "Selected fixture", items[:2])
        unshared = _seed_ic_recipe(source_path, "Unshared fixture", items[2:])
    else:
        selected = _seed_recipe(source_path, "Selected fixture", [("item", item, 500) for item in items[:2]])
        unshared = _seed_recipe(source_path, "Unshared fixture", [("item", items[2], 500)])
    with closing(_conn()) as master, closing(sqlite3.connect(source_path)) as rd, master:
        rd.row_factory = sqlite3.Row
        anchor = upsert_draft_version(master, recipe_type, selected[0], "wh_test",
                                     snapshot_recipe(rd, recipe_type, selected[0]), user_id=1)
    _publish_scope(client, "bom_edit", "recipe.rd.scoped.edit", anchor, kind="recipe")
    _login(client, 2)
    return selected, unshared


def test_scoped_ic_recipe_edit_allows_selected_recipe(setup):
    client, source_path = setup
    (selected, _), _ = _grant_bom_fixture(setup, "ic_recipe")
    url = f"/recipe-cost/ic-recipes/{selected}/edit"
    form = client.get(url)
    assert form.status_code == 200
    response = client.post(url, data={
        "name": "Edited IC recipe", "edit_token": _html_token(form, "edit_token"),
    })
    assert response.status_code == 302
    with closing(sqlite3.connect(source_path)) as rd:
        assert rd.execute("SELECT name FROM ic_recipes WHERE id=?", (selected,)).fetchone()[0] == "Edited IC recipe"


def test_scoped_ic_recipe_edit_rejects_unshared_recipe(setup):
    client, source_path = setup
    (selected, _), (unshared, _) = _grant_bom_fixture(setup, "ic_recipe")
    selected_form = client.get(f"/recipe-cost/ic-recipes/{selected}/edit")
    url = f"/recipe-cost/ic-recipes/{unshared}/edit"
    assert client.get(url).status_code == 403
    assert client.post(url, data={
        "name": "Disallowed edit", "edit_token": _html_token(selected_form, "edit_token"),
    }).status_code == 403
    with closing(sqlite3.connect(source_path)) as rd:
        assert rd.execute("SELECT name FROM ic_recipes WHERE id=?", (unshared,)).fetchone()[0] == "Unshared fixture"


@pytest.mark.parametrize("recipe_type,route,read_rows", [
    ("recipe", "recipes", _recipe_rows),
    ("ic_recipe", "ic-recipes", _ic_rows),
], ids=["recipe", "ic_recipe"])
def test_scoped_bom_delete_allows_selected_row(setup, recipe_type, route, read_rows):
    client, source_path = setup
    (selected, [deleted, kept]), (unshared, [unshared_row]) = _grant_bom_fixture(setup, recipe_type)
    url = f"/recipe-cost/{route}/{selected}"
    token = _html_token(client.get(url + "/edit"), "edit_token")
    assert client.post(f"{url}/bom/{deleted}/delete", data={"edit_token": token}).status_code == 302
    assert [row[0] for row in read_rows(source_path, selected)] == [kept]
    assert [row[0] for row in read_rows(source_path, unshared)] == [unshared_row]
    with closing(sqlite3.connect(source_path)) as rd:
        assert rd.execute(
            "SELECT user_id, target_type, target_id FROM audit_log WHERE action=?",
            (f"recipe_cost.{recipe_type}_bom.delete",),
        ).fetchall() == [(2, recipe_type, selected)]


@pytest.mark.parametrize("recipe_type,route,read_rows", [
    ("recipe", "recipes", _recipe_rows),
    ("ic_recipe", "ic-recipes", _ic_rows),
], ids=["recipe", "ic_recipe"])
def test_scoped_bom_delete_rejects_unshared_row(setup, recipe_type, route, read_rows):
    client, source_path = setup
    (selected, selected_rows), (unshared, [unshared_row]) = _grant_bom_fixture(setup, recipe_type)
    url = f"/recipe-cost/{route}/{selected}"
    data = {"edit_token": _html_token(client.get(url + "/edit"), "edit_token")}
    denied = client.post(f"/recipe-cost/{route}/{unshared}/bom/{unshared_row}/delete", data=data)
    assert denied.status_code == 403
    borrowed = client.post(f"{url}/bom/{unshared_row}/delete", data=data)
    assert borrowed.status_code == 302 and borrowed.location == url + "/edit"
    assert [row[0] for row in read_rows(source_path, selected)] == selected_rows
    assert [row[0] for row in read_rows(source_path, unshared)] == [unshared_row]
    with closing(sqlite3.connect(source_path)) as rd:
        assert rd.execute(
            "SELECT count(*) FROM audit_log WHERE action=?", (f"recipe_cost.{recipe_type}_bom.delete",),
        ).fetchone()[0] == 0


def test_scoped_approval_keeps_governance_and_independent_reviewer(scoped_recipes):
    from blueprints.publish_recipe_pure import submit_version, workflow_token

    client, source_path, active, *_ = scoped_recipes
    role_id, payload = _publish_scope(client, "version_approve", "recipe.rd.scoped.approve", active, subject_id=4)
    with closing(_conn()) as conn, conn:
        assert conn.execute(
            "SELECT status FROM access_changes WHERE request_id='bind-version_approve-scope'",
        ).fetchone()[0] == "applied"
        assert access.recipe_scopes(conn, 4, 1, 1)[0]["role_id"] == role_id
        version = conn.execute("SELECT * FROM recipe_versions WHERE id=?", (active,)).fetchone()
        snapshot = json.loads(version["snapshot_json"])
        submit_version(conn, active, expected_token=workflow_token(version, snapshot),
                       snapshot=snapshot, user_id=2, usable_yield_g=1)
    # Grant the editor the same permission to exercise the independent-review guard.
    assert _submit(client, "bind", {**payload, "subject_id": 2},
                   "bind-editor-approval").status_code == 200
    url = f"/recipe-cost/recipe/10/versions/{active}/approve"
    _login(client, 4)
    token = _html_token(client.get("/recipe-cost/recipe/10/versions"), "draft_token")
    _login(client, 2)
    with closing(_conn()) as conn:
        version = conn.execute("SELECT * FROM recipe_versions WHERE id=?", (active,)).fetchone()
        raw = workflow_token(version, json.loads(version["snapshot_json"]))
    with client.application.test_request_context("/"):
        from flask import g

        from blueprints.recipe_access import protected_token

        g.user = {"id": 2}
        editor_token = protected_token(raw, "workflow")
    assert client.post(url, data={"draft_token": editor_token}).status_code == 409
    _login(client, 4)
    assert client.post(url, data={"draft_token": token}).status_code == 302
    history = client.get("/recipe-cost/recipe/10/versions")
    assert b"428.97" not in history.data and b"api/cost" not in history.data
    with closing(_conn()) as conn:
        row = conn.execute("SELECT status,snapshot_json FROM recipe_versions WHERE id=?", (active,)).fetchone()
        assert row["status"] == "approved" and json.loads(row["snapshot_json"])["cost_freeze"]["by"] == 4
    with closing(sqlite3.connect(source_path)) as conn:
        assert conn.execute("SELECT sale_price FROM recipes WHERE id=10").fetchone()[0] == 428.97


def test_recipe_scope_archive_downgrade_leaves_warehouse_role_active(scoped_recipes, tmp_path):
    from migrations import MIGRATIONS
    from migrations_runner import migrate_down, migrate_up

    client, _, active, *_ = scoped_recipes
    role_id, _ = _publish_scope(client, "archive_scope", "recipe.rd.scoped.edit", active)
    assert _submit(client, "create", _role("warehouse_rd", "recipe.rd.edit"), "create-wide-rd").status_code == 200
    with closing(_conn()) as conn:
        broad_id = conn.execute("SELECT id FROM roles WHERE code='custom_warehouse_rd'").fetchone()[0]
        conn.execute("PRAGMA user_version=12")
    assert _submit(client, "bind", _bind(broad_id), "bind-wide-rd").status_code == 200
    assert migrate_up(db.MASTER_DB, MIGRATIONS, tmp_path / "bak") == [13]
    with closing(_conn()) as conn:
        assert access.recipe_scopes(conn, 2, 1, 1)
    assert migrate_down(db.MASTER_DB, 12, MIGRATIONS, tmp_path / "bak") == [13]
    assert migrate_up(db.MASTER_DB, MIGRATIONS, tmp_path / "bak") == [13]
    with closing(_conn()) as conn:
        assert not access.recipe_scopes(conn, 2, 1, 1)
        assert access.user_codes(conn, 2, 1, 1) == {"recipe.rd.edit"}
        assert conn.execute(
            "SELECT withdrawn_at FROM access_bindings WHERE role_id=?", (role_id,),
        ).fetchone()[0] is not None
        assert conn.execute("SELECT count(*) FROM access_recipe_scopes").fetchone()[0] == 1


def test_withdrawal_previews_surviving_object_and_legacy_grants(scoped_recipes):
    client, _, active, old, *_ = scoped_recipes
    recipe_role, _ = _publish_scope(client, "recipe_survivor", "recipe.rd.scoped.edit", active, kind="recipe")
    version_role, _ = _publish_scope(client, "specific_withdraw", "recipe.rd.scoped.edit", active)
    sibling_role, _ = _publish_scope(client, "sibling_scope", "recipe.rd.scoped.edit", old)
    with closing(_conn()) as conn:
        selected = conn.execute(
            "SELECT id,version FROM access_bindings WHERE role_id=?", (version_role,),
        ).fetchone()
        payload = {"binding_id": selected["id"], "version": selected["version"]}
        preview = access.preview(conn, 1, "withdraw", payload)
        assert preview["rd_scope"]["anchor_version_id"] == active
        assert preview["remaining_warehouse_permissions"] == []
        assert [row["role_id"] for row in preview["remaining_object_grants"]] == [recipe_role]
        assert preview["remaining_object_grants"][0]["scope_kind"] == "recipe"
    assert _submit(client, "withdraw", payload, "withdraw-specific-object").status_code == 200
    _login(client, 2)
    assert client.get("/recipe-cost/recipes/10/edit").status_code == 200
    assert client.get("/recipe-cost/recipe/10/versions").status_code == 200
    with closing(_conn()) as conn, conn:
        conn.execute("INSERT INTO warehouse_users VALUES (2,1,'rd_research')")
        recipe_binding = conn.execute(
            "SELECT id FROM access_bindings WHERE role_id=?", (recipe_role,),
        ).fetchone()[0]
        preview = access.preview(conn, 1, "withdraw", {"binding_id": recipe_binding, "version": 1})
        assert "recipe.rd.edit" in preview["remaining_warehouse_permissions"]
        assert [row["role_id"] for row in preview["remaining_object_grants"]] == [sibling_role]
