"""Object-specific gates for the existing R&D Web workflow."""
from __future__ import annotations

import hmac
from functools import wraps

from flask import abort, current_app, g

from access_packages import recipe_scopes
from db import get_master_db
from permissions import has_permission, require_login


def current_scopes():
    warehouse = g.get("warehouse")
    if not warehouse or warehouse["warehouse_type"] != "rd" or not g.get("user"):
        return []
    if "rd_object_scopes" not in g:
        g.rd_object_scopes = recipe_scopes(
            get_master_db(), g.user["id"], g.user["tenant_id"], warehouse["id"],
        )
    return g.rd_object_scopes


def uses_filtered_recipe_reads() -> bool:
    """A scoped-only warehouse member gets an object-filtered recipe index."""
    return (g.get("role") is None
            and not has_permission("recipe.rd.edit")
            and not has_permission("recipe.rd.approve")
            and bool(current_scopes()))


def matching_scopes(scopes, recipe_type, recipe_id, version_id=None):
    return [scope for scope in scopes
            if (scope["recipe_type"], scope["recipe_id"]) == (recipe_type, recipe_id)
            and (scope["scope_kind"] == "recipe" or scope["anchor_version_id"] == version_id)]


def allows(scopes, action, recipe_type, recipe_id, version_id=None):
    code = f"recipe.rd.scoped.{action}"
    return any(scope["permission_code"] == code for scope in matching_scopes(
        scopes, recipe_type, recipe_id, version_id,
    ))


def protected_token(token, purpose):
    """Keep pricing-bearing structural digests opaque on newly scoped routes."""
    secret = current_app.secret_key
    if isinstance(secret, str):
        secret = secret.encode()
    return hmac.digest(secret, f"rd-scope:{purpose}:{g.user['id']}:{token}".encode(), "sha256").hex()


def token_matches(expected, supplied):
    return hmac.compare_digest(expected.encode(), supplied.encode())


def require_recipe_action(action, *, fixed_type=None, id_arg="recipe_id"):
    def decorator(view):
        @require_login
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not has_permission(f"recipe.rd.{action}") and not allows(
                current_scopes(), action, fixed_type or kwargs["recipe_type"],
                kwargs[id_arg], kwargs.get("version_id"),
            ):
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator
