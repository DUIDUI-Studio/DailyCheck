"""Test-client helpers for the RD edit and approval forms."""
import re


def form_value(response, name):
    assert response.status_code == 200
    match = re.search(fr'name="{name}" value="([^"]+)"', response.get_data(as_text=True))
    assert match, f"missing form field {name}"
    return match[1]


def post_recipe_edit(client, path, data, **kwargs):
    data = {"edit_token": form_value(client.get(path), "edit_token"), **data}
    return client.post(path, data=data, **kwargs)


def submit_draft(conn, version_id, snapshot, yield_g=None):
    import json

    from blueprints.publish_recipe_pure import get_version, submit_version, workflow_token

    def token():
        version = get_version(conn, version_id)
        return workflow_token(version, json.loads(version["snapshot_json"]))

    editor = get_version(conn, version_id)["created_by"]
    submit_version(conn, version_id, expected_token=token(), snapshot=snapshot,
                   user_id=editor, usable_yield_g=yield_g)
    return token()


def approve_recipe(client, kind, recipe_id, *, usable_yield_g="", capture=False):
    from db import get_master_db

    root = f"/recipe-cost/{kind}/{recipe_id}"
    if capture:
        assert client.post(f"{root}/draft").status_code == 302
    history = client.get(f"{root}/versions")
    token = form_value(history, "draft_token")
    match = re.search(r'action="[^"]+/versions/(\d+)/submit"', history.get_data(as_text=True))
    assert match
    version_id = int(match[1])
    assert client.post(f"{root}/versions/{version_id}/submit", data={
        "draft_token": token, "usable_yield_g": usable_yield_g,
    }).status_code == 302
    with client.application.app_context():
        master = get_master_db()
        actor = master.execute(
            "INSERT INTO users (username, password_hash, is_admin, created_at) "
            "VALUES ('test_rd_independent', 'unused', 1, '2000-01-01') "
            "ON CONFLICT(username) DO UPDATE SET username=excluded.username RETURNING id",
        ).fetchone()[0]
        master.commit()
    with client.session_transaction() as session:
        warehouse_id = session["warehouse_id"]
    approver = client.application.test_client()
    with approver.session_transaction() as session:
        session["user_id"], session["warehouse_id"] = actor, warehouse_id
    token = form_value(approver.get(f"{root}/versions"), "draft_token")
    response = approver.post(f"{root}/versions/{version_id}/approve", data={"draft_token": token})
    assert response.status_code == 302, response.get_data(as_text=True)
    return version_id
