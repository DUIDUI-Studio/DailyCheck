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


def approve_recipe(client, kind, recipe_id, *, usable_yield_g="", capture=False):
    root = f"/recipe-cost/{kind}/{recipe_id}"
    if capture:
        assert client.post(f"{root}/draft").status_code == 302
    history = client.get(f"{root}/versions")
    token = form_value(history, "draft_token")
    match = re.search(r'action="[^"]+/versions/(\d+)/approve"', history.get_data(as_text=True))
    assert match
    version_id = int(match[1])
    response = client.post(f"{root}/versions/{version_id}/approve", data={
        "draft_token": token, "usable_yield_g": usable_yield_g,
    })
    assert response.status_code == 302, response.get_data(as_text=True)
    return version_id
