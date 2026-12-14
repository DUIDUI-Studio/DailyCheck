"""C4 merge-admission: permission coverage for newly added business actions.

This gate runs inside the existing required ``agent-framework-reports`` check
(via ``check_reports.py``); it is not a new optional check. It judges only what
the candidate introduces relative to the main merge-base (B...H), so a compatible
baseline is never retroactively failed.

Design contract (see docs/agent-framework/permission-coverage.md):

* New business actions/entrypoints are discovered INDEPENDENTLY of any
  self-declared list, from four real boundaries:
    - registration: ``permissions_manifest.ROUTE_MATRIX`` keys added (Web),
    - registration: the MCP registry ledger ``registry.json`` tools added,
    - touches/decorators: added ``@bp.route``-style decorators in blueprints/app,
    - field/scope: added implementation lines touching sensitive-field or
      warehouse-isolation tokens.
  A self-declared permission list alone is never accepted.
* Coverage is explicit and fail-closed. Each new action must declare a registered
  permission action, its channel(s) with an explicit reason for any absent
  channel, a coherent Web/MCP mapping, runtime admin configurability (not a mere
  test declaration), positive AND negative tests, and sensitive-field /
  warehouse-isolation tests when those boundaries apply.
* Reviewed Web-only / MCP-only exceptions are allowed only with an explicit,
  non-placeholder reason plus test evidence.
* It reuses the real MCP ledger reader and PR impact parser helpers
  (``check_mcp_impact``), the trusted test selector (``select_affected_tests``)
  and the same-run pytest evidence / known-failure baseline. It never imports
  application code from either revision and never runs pytest itself.

Detector limits are reported honestly (``limits``); an unknown is never converted
into a pass. Unsupported manifest syntax, missing references, missing evidence or
an unmappable selection fail closed.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# Standalone CLI execution puts scripts/ci/ on sys.path[0], not the repo root;
# bootstrap the root so the trusted sibling helpers import (mirrors check_reports).
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))

from scripts.agent_framework import check_mcp_impact as impact  # noqa: E402

START = "<!-- permission-coverage:v1 -->"
END = "<!-- /permission-coverage -->"
MANIFEST = "permissions_manifest.py"
CHANNELS = {"web", "mcp", "web+mcp"}
# These authorization administration and fixed, rollout-specific routes are
# platform controls. Granting them from their own editor would be recursive.
PLATFORM_CONTROL_ENDPOINTS = {
    "access_admin.index", "access_admin.preview", "access_admin.change",
    "store_ordering.correct_inulin_fulfillment", "store_ordering.release_inulin_receipt",
}
# Reviewed compatibility mappings from the existing registry at 4529695 and
# the first literal TOOL_GRANTS at 487b6fd. A PR cannot establish its own baseline
# association by adding a grant and catalog key together.
LEGACY_TOOL_GRANTS = {
    "canonical.claim": {"canonical_claim"},
    "canonical.create": {"canonical_create"},
    "canonical.fanout": {"canonical_fanout"},
    "canonical.resolve_conflict": {"canonical_resolve_conflict"},
    "canonical.set_binding_active": {"canonical_set_binding_active"},
    "canonical.unclaim": {"canonical_unclaim"},
    "canonical.update": {"canonical_update"},
    "canonical.view": {"canonical_list", "canonical_detail", "canonical_categories",
                       "canonical_fanout_targets", "canonical_conflicts", "canonical_fanout_event"},
    "consumption.view": {"warehouse_consumption", "item_consumption"},
    "forecast.view": {"item_forecast"},
    "inventory.view": {"warehouse_list", "items_list", "items_detail", "movements_list"},
    "order.change": {"store_order_change_submit", "store_order_change_preview",
                     "store_order_change_withdraw"},
    "order.view": {"store_order_list", "store_order_detail", "store_order_change_detail"},
    "procurement.view": {"procurement_store", "procurement_hub"},
    "stock.outbound.view": {"outbound_list"},
    "wms.view": {"wms_stock_list", "wms_stock_summary", "wms_documents_list"},
}
POLICY_TOOL_GRANTS = {
    "routing.view": ("routing_item_status", "routing.read"),
    "routing.pause": ("routing_pause_item", "routing.pause"),
    "routing.restore": ("routing_restore_item", "routing.restore"),
    "production.consumption.view": ("production_consumption", "production_consumption.read"),
    "wms.document.lines": ("wms_document_lines", "wms.document_lines.read"),
}
# Original dispatch and the reviewed variant that adds managed classic dispatch.
POLICY_DISPATCH_BLOBS = {
    "ac9b1f6aea8c58b4eec6e8866595c7e769812e73",
    "26fd62969c1517727e5e338b55464fa26f2b3a0b",
}
CATALOG_CONFIG = "permission_catalog.py"
TOOL_CONFIG = "mcp_server/protocol/tool_grants.py"
REGISTRY = "mcp_server/protocol/registry.py"
POLICY_DISPATCH = "mcp_server/protocol/policy.py"
POLICY_SERVICE = "mcp_server/service/policy.py"
FIELD_SERVICE = "mcp_server/service/item_lifecycle.py"
FIELD_HANDLERS = "mcp_server/protocol/tools/item_lifecycle.py"
AUTH_PARSER = "mcp_server/service/auth.py"
PROTOCOL_SERVER = "mcp_server/protocol/server.py"
ACCESS_PACKAGES = "access_packages.py"
FIELD_ACTOR = "mcp_server/service/store_order_writes.py"
TOOL_PACKAGE = "mcp_server/protocol/tools/__init__.py"
SERVICE_PACKAGE = "mcp_server/service/__init__.py"
REGISTRY_CORE = "13eaabc6e06e0c251e4fad13f7fa815401806141f6f824c396e57b70ead346ed"
# Exact app 5bf1a51. These files bind the reviewed path checks, service calls,
# both field polarities and the shared legacy/managed credential parser.
FIELD_RUNTIME = {
    FIELD_HANDLERS: "bcc17a2e87663790cb1eff21b1c9be736e524291",
    FIELD_SERVICE: "5bcaa9ac6c6d45a87ce7083a7eed1d69d20c276f",
    AUTH_PARSER: "991c4fff059d72d29322335d22f448faa6a0f1c1",
    PROTOCOL_SERVER: "29a5ae2dc831fa5e805818128e9f8ba9d58ac6dd",
    POLICY_DISPATCH: "26fd62969c1517727e5e338b55464fa26f2b3a0b",
    ACCESS_PACKAGES: "a8bb6925c63b853e6dfc5d5e45c7d36fa54ff931",
    FIELD_ACTOR: "8b433a339aefc03a102babac5220a38b615273da",
    TOOL_PACKAGE: "bde8a8b135448f15557b84bfb425865e1bf73db5",
    SERVICE_PACKAGE: "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
}
FIELD_PATHS = {
    "item_lifecycle_list": ("GET", "/api/v1/item-lifecycle"),
    "item_lifecycle_detail": ("GET", "/api/v1/item-lifecycle/<id>"),
    "item_lifecycle_update": ("POST", "/api/v1/item-lifecycle/<id>/update"),
}
AUTH_CONFIG = {"WEB_CODES", "MCP_CODES", "ACTOR_CODES", "RD_SCOPED_CODES",
               "RD_SCOPED_ACTIONS", "ORDER_ACTOR_CODES", "FIELD_GRANTS",
               "POLICY_CODES", "DEPENDENCIES", "VERSION"}
SHARED_RUNTIME = {AUTH_PARSER, POLICY_DISPATCH, PROTOCOL_SERVER, ACCESS_PACKAGES, TOOL_PACKAGE, SERVICE_PACKAGE}
SHARED_AUTHORITY = SHARED_RUNTIME | {"permissions.py", "blueprints/agent_tokens.py",
                                     "blueprints/agent_token_policies.py"}
LIFECYCLE_TOOLS = {
    "item_lifecycle_list": ("item.lifecycle.view", {"read"}),
    "item_lifecycle_detail": ("item.lifecycle.view", {"read"}),
    "item_lifecycle_update": ("item.lifecycle.update", {"read", "write"}),
}
LIFECYCLE_FIELDS = {
    "item.lifecycle.unit_cost": ("unit_cost", "item.lifecycle.cost.view", "item.lifecycle.cost.edit"),
    "item.lifecycle.store_supply_price": (
        "selling_price", "item.lifecycle.store_supply.view", "item.lifecycle.store_supply.edit",
    ),
}
PLACEHOLDERS = impact.PLACEHOLDERS

# Heuristic boundary tokens. These are a conservative static scan, not a proof of
# absence; see the documented detector limits.
SENSITIVE_TOKENS = (
    "unit_cost", "unit_price", "selling_price", "sale_price", "purchase_price",
    "procurement.cost", "report.cost.view", "item.price", "成本", "售价", "进价",
)
WAREHOUSE_TOKENS = (
    "warehouse_id", "warehouse_code", "allowed_warehouses", "warehouse_scope",
    "_current_warehouse_code", "current_warehouse", "warehouse_users",
    "participating", "跨仓", "隔离",
)

ROUTE_DECORATORS = {"route", "get", "post", "put", "delete", "patch", "head", "options"}
ADD_URL_RULE = re.compile(r"\badd_url_rule\s*\(")


def meaningful(value: Any) -> bool:
    return impact.meaningful(value)


def _git(root: Path, *args: str) -> str:
    return impact.git(root, *args)


# ---------------------------------------------------------------------------
# Restricted, data-only reading of permissions_manifest.py (no import/exec).
# ---------------------------------------------------------------------------

class _ManifestError(ValueError):
    pass


def _eval(node: ast.AST, env: dict[str, Any]) -> Any:
    """Evaluate the manifest's closed data DSL; fail closed on anything else."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (str, int, float, bool)) or node.value is None:
            return node.value
        raise _ManifestError(f"unsupported constant: {node.value!r}")
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise _ManifestError(f"unknown name: {node.id}")
    if isinstance(node, ast.Dict):
        return {_eval(k, env): _eval(v, env) for k, v in zip(node.keys, node.values, strict=True)}
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return [_eval(e, env) for e in node.elts]
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            elif isinstance(value, ast.FormattedValue):
                parts.append(str(_eval(value.value, env)))
            else:
                raise _ManifestError("unsupported f-string part")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = _eval(node.left, env), _eval(node.right, env)
        return frozenset(left) | frozenset(right)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.keywords:
            raise _ManifestError("unsupported call")
        name = node.func.id
        args = [_eval(a, env) for a in node.args]
        if name == "frozenset":
            if len(args) > 1:
                raise _ManifestError("frozenset arity")
            return frozenset(args[0]) if args else frozenset()
        if name == "ToolGrant":
            if len(args) not in {1, 2} or not isinstance(args[0], list):
                raise _ManifestError("ToolGrant arity")
            return tuple(args[0]), args[1] if len(args) == 2 else "all"
        if name == "perm":
            if len(args) != 1:
                raise _ManifestError("perm arity")
            return f"perm:{args[0]}"
        if name == "anyperm":
            return "any:" + "|".join(args)
        raise _ManifestError(f"unsupported call: {name}")
    raise _ManifestError(f"unsupported syntax: {type(node).__name__}")


def load_manifest(root: Path, ref: str) -> dict[str, Any]:
    """Read the data-only manifest at ``ref`` as data (AST), never importing it."""
    if not _git(root, "ls-tree", "--name-only", ref, "--", MANIFEST).strip():
        raise _ManifestError(f"missing {MANIFEST} at {ref}")
    source = _git(root, "show", f"{ref}:{MANIFEST}")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise _ManifestError(f"cannot parse {MANIFEST} at {ref}: {exc}") from exc
    env: dict[str, Any] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 \
                and isinstance(stmt.targets[0], ast.Name):
            env[stmt.targets[0].id] = _eval(stmt.value, env)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                and stmt.value is not None:
            env[stmt.target.id] = _eval(stmt.value, env)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Expr,
                               ast.Import, ast.ImportFrom)):
            continue
        else:
            raise _ManifestError(f"unsupported top-level statement: {type(stmt).__name__}")
    required = ("ROUTE_MATRIX", "PERMISSION_CATALOG", "ROLE_PACKAGES", "PLATFORM_ONLY_PERMS")
    for key in required:
        if key not in env:
            raise _ManifestError(f"manifest missing {key} at {ref}")
    return {
        "route_matrix": env["ROUTE_MATRIX"],
        "catalog": env["PERMISSION_CATALOG"],
        "packages": env["ROLE_PACKAGES"],
        "platform_only": frozenset(env["PLATFORM_ONLY_PERMS"]),
    }


def _authorization_values(root: Path, ref: str, file: str, names: set[str], *, strict: bool = False) -> dict:
    if not _git(root, "ls-tree", "--name-only", ref, "--", file).strip():
        return {}
    tree = ast.parse(_git(root, "show", f"{ref}:{file}"))
    if strict and file == TOOL_CONFIG:
        classes = [stmt for stmt in tree.body if isinstance(stmt, ast.ClassDef) and stmt.name == "ToolGrant"]
        if len(classes) != 1 or hashlib.sha256(ast.dump(classes[0]).encode()).hexdigest() != (
            "02a9048f8a7f00edda95ee0b62e18d06f7cf2c6f20fef69ca235570c02d080dc"
        ):
            raise _ManifestError("unsupported ToolGrant definition")
    values = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
        elif isinstance(statement, ast.AnnAssign):
            target, value = statement.target, statement.value
        else:
            if strict and not isinstance(statement, (
                ast.Import, ast.ImportFrom, ast.ClassDef, ast.FunctionDef,
            )) and not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)):
                raise _ManifestError(f"unsupported authorization declaration in {file}")
            continue
        if strict and not isinstance(target, ast.Name):
            raise _ManifestError(f"unsupported authorization assignment in {file}")
        if isinstance(target, ast.Name) and target.id in names:
            if strict and target.id in values:
                raise _ManifestError(f"duplicate authorization declaration: {target.id}")
            values[target.id] = _eval(value, values)
    return values


def intent_permissions(intent: str) -> frozenset[str]:
    """Mirror permissions_manifest.required_permissions without importing it."""
    core = intent.split(">", 1)[1] if intent.startswith("dc>") else intent
    if core.startswith("perm:"):
        return frozenset({core[len("perm:"):]})
    if core.startswith("any:"):
        return frozenset(core[len("any:"):].split("|"))
    return frozenset()


# ---------------------------------------------------------------------------
# Independent discovery from the B...H diff.
# ---------------------------------------------------------------------------

def _added_lines_by_file(root: Path, merge_base: str, head: str) -> dict[str, list[str]]:
    """Added lines per touched implementation file (blueprints/, mcp_server/, app.py)."""
    patch = _git(root, "diff", "--no-renames", "-U0", merge_base, head,
                 "--", "blueprints", "mcp_server", "app.py")
    result: dict[str, list[str]] = {}
    current: str | None = None
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            current = line[len("+++ b/"):]
            result.setdefault(current, [])
        elif line.startswith("+") and not line.startswith("+++"):
            if current is not None:
                result[current].append(line[1:])
    return result


def _file_routes(root: Path, ref: str, source_path: str) -> set[tuple[str, str]]:
    if not _git(root, "ls-tree", "--name-only", ref, "--", source_path).strip():
        return set()
    tree = ast.parse(_git(root, "show", f"{ref}:{source_path}"))
    receivers = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not isinstance(call.func, ast.Name) or call.func.id not in {"Blueprint", "Flask"}:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                if call.func.id == "Flask":
                    receivers[target.id] = ""
                elif call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                    receivers[target.id] = call.args[0].value + "."
    routes = set()
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in function.decorator_list:
            if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
                continue
            receiver = decorator.func.value
            if not isinstance(receiver, ast.Name) or decorator.func.attr not in ROUTE_DECORATORS:
                continue
            if receiver.id not in receivers:
                # Dot-names on non-Flask decorators are not an entrypoint.
                continue
            endpoint = next((keyword.value for keyword in decorator.keywords
                             if keyword.arg == "endpoint"), ast.Constant(function.name))
            name = endpoint.value if isinstance(endpoint, ast.Constant) else None
            key = receivers[receiver.id] + name if isinstance(name, str) else "<dynamic endpoint>"
            routes.add((key, ast.dump(decorator, include_attributes=False)))
    return routes


def _registry_bindings(root: Path, ref: str, *, require_grants: bool) -> tuple[dict, dict, str | None]:
    """Read only the two registry forms used by the baseline and the app."""
    if not _git(root, "ls-tree", "--name-only", ref, "--", REGISTRY).strip():
        return {}, {}, None
    module = ast.parse(_git(root, "show", f"{ref}:{REGISTRY}"))
    assignments = {}
    core = []
    for stmt in module.body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id in {"REGISTRY", "_REGISTRY_BASE"}):
            name = stmt.targets[0].id
            if name in assignments:
                raise _ManifestError(f"duplicate MCP registry declaration: {name}")
            assignments[name] = stmt.value
        else:
            core.append(stmt)
    core_digest = hashlib.sha256(ast.dump(ast.Module(body=core, type_ignores=[])).encode()).hexdigest()
    registrations = assignments.get("REGISTRY")
    if isinstance(registrations, ast.Call) and ast.dump(registrations) == ast.dump(
        ast.parse("_apply_permission_grants(_REGISTRY_BASE)", mode="eval").body
    ):
        appliers = [stmt for stmt in module.body
                    if isinstance(stmt, ast.FunctionDef) and stmt.name == "_apply_permission_grants"]
        # The reviewed 487b6fd applier uses TOOL_GRANTS as the only source of
        # classic codes/match and rejects nonempty grants on policy-only tools.
        if len(appliers) != 1 or hashlib.sha256(ast.dump(appliers[0]).encode()).hexdigest() != (
            "849d27b17f92a7e34a1d560da3b51809e358c547b20e133fafe611044c6ad4c1"
        ):
            raise _ManifestError("unsupported MCP registry grant applier")
        registrations = assignments.get("_REGISTRY_BASE")
    elif require_grants:
        raise _ManifestError("MCP registry does not apply TOOL_GRANTS")
    if not isinstance(registrations, ast.Tuple):
        raise _ManifestError("unsupported static MCP registry")
    routing_factory = next((stmt for stmt in module.body
                            if isinstance(stmt, ast.FunctionDef) and stmt.name == "_routing_entry"), None)
    field_imports = [item for stmt in module.body if isinstance(stmt, ast.ImportFrom)
                     and stmt.level == 0 and stmt.module == "mcp_server.protocol.tools"
                     for item in stmt.names if (item.asname or item.name) == "item_lifecycle"]
    field_import = len(field_imports) == 1 and field_imports[0].name == "item_lifecycle"
    bindings = {}
    field_routes = {}
    for call in registrations.elts:
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
            raise _ManifestError("unsupported MCP registration")
        if call.func.id == "_routing_entry" and routing_factory and len(call.args) >= 2:
            name, operation = (_eval(arg, {}) for arg in call.args[:2])
            action = f"routing.{operation}"
            policy_only = True
            factory = ast.dump(routing_factory)
        elif call.func.id == "ToolRegistration":
            values = {keyword.arg: keyword.value for keyword in call.keywords}
            tool = values.get("tool")
            if not isinstance(tool, ast.Call) or not isinstance(tool.func, ast.Name) or tool.func.id != "Tool":
                raise _ManifestError("unsupported MCP Tool declaration")
            name = _eval(next((kw.value for kw in tool.keywords if kw.arg == "name"), None), {})
            action = _eval(values.get("policy_action", ast.Constant(None)), {
                "WMS_LINES_ACTION": "wms.document_lines.read",
                "PRODUCTION_CONSUMPTION_READ": "production_consumption.read",
            })
            policy_only = _eval(values.get("policy_only", ast.Constant(False)), {})
            factory = None
            access = values.get("access")
            if (field_import and name in FIELD_PATHS and "handler" in values
                    and isinstance(access, ast.Call) and isinstance(access.func, ast.Name)
                    and access.func.id == "AccessContract" and len(access.args) >= 3):
                field_routes[name] = (ast.unparse(values["handler"]),
                                      *(_eval(arg, {}) for arg in access.args[:3]))
        else:
            raise _ManifestError("unsupported MCP registration factory")
        if not isinstance(name, str) or name in bindings or type(policy_only) is not bool:
            raise _ManifestError("invalid or duplicate MCP registration")
        bindings[name] = (ast.dump(call), factory, action, policy_only)
    return bindings, field_routes, core_digest


def discover(root: Path, merge_base: str, head: str, *, extended: bool = False) -> dict[str, Any]:
    before = load_manifest(root, merge_base)
    after = load_manifest(root, head)
    ledger_before = impact.ledger(root, merge_base, allow_missing=True)
    ledger_after = impact.ledger(root, head)
    after["configurable"] = _authorization_values(
        root, head, CATALOG_CONFIG, {"WEB_CODES", "MCP_CODES", "RD_SCOPED_CODES", "RD_SCOPED_ACTIONS"},
    )
    added = _added_lines_by_file(root, merge_base, head)

    new_endpoints = set(after["route_matrix"]) - set(before["route_matrix"])
    new_tools = set(ledger_after) - set(ledger_before)
    new_perms = set(after["catalog"]) - set(before["catalog"])

    changed = impact.changed_paths(root, merge_base, head)
    new_decorators: set[str] = set()
    dynamic = False
    for path in changed:
        if not path.endswith(".py") or not (path.startswith("blueprints/") or path == "app.py"):
            continue
        new_decorators.update(
            endpoint for endpoint, _ in _file_routes(root, head, path) - _file_routes(root, merge_base, path)
        )
        dynamic |= any(ADD_URL_RULE.search(line) is not None for line in added.get(path, ()))
    scoped_codes = set(LEGACY_TOOL_GRANTS) | set(POLICY_TOOL_GRANTS) | {
        code for _, read, write in LIFECYCLE_FIELDS.values() for code in (read, write)
    }
    # A missing declaration cannot switch off discovery for an applicable code.
    authority_change = bool(scoped_codes & (before["catalog"].keys() | after["catalog"].keys()))
    authority_change = authority_change and impact.requires_assessment(changed)
    if not (extended or authority_change) and new_perms:
        # New field codes outside the reviewed map must fail closed too.
        point_config = _authorization_values(root, head, CATALOG_CONFIG, {"FIELD_GRANTS"})
        after.update(point_config)
    if extended or authority_change:
        for snapshot, ref in ((before, merge_base), (after, head)):
            snapshot.update(_authorization_values(root, ref, CATALOG_CONFIG, AUTH_CONFIG, strict=True))
            snapshot["grants"] = _authorization_values(
                root, ref, TOOL_CONFIG, {"TOOL_GRANTS"}, strict=True
            ).get("TOOL_GRANTS")
            snapshot["registry_bindings"], snapshot["field_routes"], snapshot["registry_core"] = _registry_bindings(
                root, ref, require_grants=ref == head
            )
        after.update(_authorization_values(
            root, head, FIELD_SERVICE, {"_PRICE_READ_CODES", "_PRICE_WRITE_CODES"}, strict=True
        ))
        present = set(_git(root, "ls-tree", "-r", "--name-only", head, "--", *FIELD_RUNTIME).splitlines())
        after["runtime_blobs"] = {path: _blob(root, head, path) for path in FIELD_RUNTIME if path in present}
        grants = after["grants"] or {}
    else:
        grants = _authorization_values(root, head, TOOL_CONFIG, {"TOOL_GRANTS"}).get("TOOL_GRANTS", {})
    after["tool_codes"] = {tool: codes for tool, (codes, _) in grants.items()}
    return {
        "before": before, "after": after,
        "base": merge_base, "head": head,
        "ledger_before": ledger_before, "ledger_after": ledger_after,
        "new_endpoints": new_endpoints, "new_tools": new_tools, "new_perms": new_perms,
        "new_decorators": new_decorators, "dynamic_registration": dynamic,
        "added_lines": added,
        "changed_paths": changed,
    }


def _impl_lines_for(action: str, channel: str, disc: dict[str, Any]) -> list[str] | None:
    """Best-effort added implementation lines for an action; None if unscannable."""
    added = disc["added_lines"]
    files: list[str] = []
    if channel in {"web", "web+mcp"} and "." in action:
        files.append(f"blueprints/{action.split('.', 1)[0]}.py")
    if channel in {"mcp", "web+mcp"}:
        record = disc["ledger_after"].get(action) or {}
        handler = record.get("handler", "")
        module = handler.split(":", 1)[0]
        if module:
            files.append(module.replace(".", "/") + ".py")
    lines: list[str] = []
    scanned = False
    for file in files:
        if file in added:
            scanned = True
            lines.extend(added[file])
    return lines if scanned else None


# ---------------------------------------------------------------------------
# PR declaration parsing (narrowly typed; mirrors the MCP impact contract).
# ---------------------------------------------------------------------------

def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _nodeids(value: Any) -> bool:
    return (isinstance(value, list) and bool(value)
            and all(isinstance(n, str) and n.startswith("tests/") and "::" in n
                    and n.split("::", 1)[0].endswith(".py")
                    and all(character.isprintable() for character in n) for n in value))


def _boundary(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != {"required", "tests", "reason"}:
        return False
    if type(value["required"]) is not bool:
        return False
    if value["required"]:
        return _nodeids(value["tests"])
    return value["tests"] == [] and meaningful(value["reason"])


def _test_pair(tests: Any) -> bool:
    return (isinstance(tests, dict) and set(tests) == {"positive", "negative"}
            and all(_nodeids(nodes) for nodes in tests.values()))


def _extended(entry: dict) -> bool:
    return "field_conditions" in entry or "existing_authority" in entry


def _field_conditions(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(
        isinstance(field, dict) and set(field) == {"field", "operation", "permission", "tests"}
        and meaningful(field["field"]) and meaningful(field["permission"])
        and field["operation"] in ("read", "write") and _test_pair(field["tests"])
        for field in value
    )


def declaration(body: str) -> list[dict[str, Any]] | None:
    if START not in body and END not in body:
        return None
    if body.count(START) != 1 or body.count(END) != 1:
        raise ValueError("permission-coverage declaration requires exactly one start/end marker")
    if body.index(END) < body.index(START):
        raise ValueError("permission-coverage declaration markers are reversed")
    region = body.split(START)[1].split(END)[0]
    match = re.fullmatch(r"\s*```json\s*\n(.*?)\n```\s*", region, re.S)
    if not match:
        raise ValueError("permission-coverage declaration must contain one JSON fenced block")
    data = json.loads(match[1], object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or set(data) != {"version", "actions"} \
            or type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("permission-coverage declaration requires version=1 and actions")
    actions = data["actions"]
    if not isinstance(actions, list) or not actions:
        raise ValueError("permission-coverage actions must be a nonempty array")
    required = {"action", "channel", "permission", "web_endpoint", "mcp_tool",
                "absent_channel_reason", "admin_configurable", "tests",
                "sensitive_fields", "warehouse_isolation", "evidence"}
    for entry in actions:
        if not isinstance(entry, dict) or set(entry) - {
            "non_delegable_reason", "field_conditions", "existing_authority",
        } != required:
            raise ValueError("permission-coverage entry has missing/unknown fields")
        if not isinstance(entry["action"], str) or not entry["action"].strip():
            raise ValueError("permission-coverage action must be a nonempty string")
        if entry["channel"] not in CHANNELS:
            raise ValueError("permission-coverage channel must be web/mcp/web+mcp")
        if not isinstance(entry["permission"], str) or not entry["permission"].strip():
            raise ValueError("permission-coverage permission must be a nonempty string")
        if type(entry["admin_configurable"]) is not bool:
            raise ValueError("permission-coverage admin_configurable must be a boolean")
        for key in ("web_endpoint", "mcp_tool", "absent_channel_reason"):
            if entry[key] is not None and not isinstance(entry[key], str):
                raise ValueError(f"permission-coverage {key} must be a string or null")
        reason = entry.get("non_delegable_reason")
        if reason is not None and not meaningful(reason):
            raise ValueError("permission-coverage non-delegable reason must be explicit")
        if not _test_pair(entry["tests"]):
            raise ValueError("permission-coverage requires positive/negative test nodeids")
        if "field_conditions" in entry and not _field_conditions(entry["field_conditions"]):
            raise ValueError("permission-coverage invalid field_conditions")
        if "existing_authority" in entry:
            authority = entry["existing_authority"]
            if (not isinstance(authority, dict) or set(authority) != {"kind", "policy_action"}
                    or not (authority == {"kind": "legacy_tool_grant", "policy_action": None}
                            or (authority["kind"] == "policy_only"
                                and meaningful(authority["policy_action"])))):
                raise ValueError("permission-coverage invalid existing_authority")
        if not _boundary(entry["sensitive_fields"]) or not _boundary(entry["warehouse_isolation"]):
            raise ValueError("permission-coverage boundary requires required/tests/reason")
        evidence = entry["evidence"]
        if not isinstance(evidence, list) or not evidence or not all(meaningful(e) for e in evidence):
            raise ValueError("permission-coverage evidence must list concrete commands/results")
    return actions


# ---------------------------------------------------------------------------
# Test-execution verification against the same-run evidence + trusted selection.
# ---------------------------------------------------------------------------

def exception_review_marker(body: str) -> str | None:
    entries = declaration(body) or []
    exceptions = [entry for entry in entries if entry["channel"] != "web+mcp" or _extended(entry)]
    if not exceptions:
        return None
    payload = json.dumps(exceptions, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "Permission-Coverage-Review: " + hashlib.sha256(payload.encode()).hexdigest()


def has_exception_review(reviews, head: str, author_id: int, marker: str) -> bool:
    decisions = {}
    for review in reviews:
        user = review.get("user") or {}
        if type(user.get("id")) is not int or user["id"] == author_id:
            continue
        if user.get("type") != "User" or review.get("author_association") not in {
            "OWNER", "MEMBER", "COLLABORATOR"
        }:
            continue
        if review.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            decisions[user["id"]] = review
    return any(
        review["state"] == "APPROVED" and review.get("commit_id") == head
        and marker in (review.get("body") or "").splitlines()
        for review in decisions.values()
    )


def requested_coverage_tests(bodies) -> list[str]:
    nodeids: set[str] = set()
    for body in bodies:
        for entry in declaration(body) or ():
            for tests in [entry["tests"], *(f["tests"] for f in entry.get("field_conditions", ()))]:
                nodeids.update(tests["positive"])
                nodeids.update(tests["negative"])
            for key in ("sensitive_fields", "warehouse_isolation"):
                nodeids.update(entry[key]["tests"])
    return sorted(nodeids)


def _evidence_context(root: Path, merge_base: str, head: str, reports_dir: Path) -> dict[str, Any]:
    from scripts.check_known_failures import load_known_ids
    from scripts.ci import select_affected_tests as selector

    selection = selector.select(root, merge_base, head)
    if selection.get("status") not in {"ok", "empty_diff"}:
        raise ValueError(f"coverage selection not attest-ready: {selection.get('error') or selection.get('status')}")
    evidence_path = reports_dir / "pytest-evidence.json"
    if not evidence_path.exists():
        raise ValueError("missing pytest evidence for coverage tests (reports/pytest-evidence.json)")
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    session = evidence.get("session", evidence)
    if session.get("completed") != session.get("selected") or session.get("uncompleted"):
        raise ValueError("coverage pytest evidence is incomplete")
    return {
        "selected_paths": selection.get("selected_paths") or [],
        "suite_mode": selection.get("suite_mode"),
        "known_ids": set(load_known_ids()),
        "passed_nodeids": set(session.get("passed_nodeids", [])),
        "failed_files": {n.split("::", 1)[0] for n in session.get("failed_nodeids", [])}
        | {n.split("::", 1)[0] for n in session.get("error_nodeids", [])},
    }


def _test_ok(nodeid: str, ctx: dict[str, Any], root: Path) -> str | None:
    file = nodeid.split("::", 1)[0]
    if not (root / file).is_file():
        return f"coverage test file missing at head: {file}"
    selected = ctx["selected_paths"]
    covered = (selected == ["tests/"] or file in selected
               or any(p.endswith("/") and file.startswith(p) for p in selected))
    if not covered:
        return f"coverage test not selected by trusted selection: {nodeid}"
    base = nodeid.split("[", 1)[0]
    if base in ctx["known_ids"]:
        return f"coverage test is a known failure (cannot count as coverage): {nodeid}"
    if "member_head" in ctx:
        # Native merge group evidence is from the aggregate. Require the exact
        # declared test file to be present and identical on both revisions.
        refs = ctx["member_head"], ctx["tested_head"]
        if any(not _git(root, "ls-tree", "--name-only", ref, "--", file).strip() for ref in refs):
            return f"coverage test file missing at declared or tested revision: {file}"
        if _blob(root, refs[0], file) != _blob(root, refs[1], file):
            return f"coverage test file differs at declared and tested revision: {file}"
    if file in ctx["failed_files"]:
        return f"coverage test file failed in this run: {file}"
    if nodeid not in ctx["passed_nodeids"]:
        return f"coverage test has no exact passed node in this run: {nodeid}"
    return None


# ---------------------------------------------------------------------------
# Pure policy.
# ---------------------------------------------------------------------------

def _scoped_web_permission(endpoint: str | None, after: dict[str, Any]) -> str | None:
    config = after["configurable"]
    code = config.get("RD_SCOPED_ACTIONS", {}).get(endpoint)
    return code if code in config.get("RD_SCOPED_CODES", ()) else None


def _web_permission_matches(endpoint: str, permission: str, after: dict[str, Any]) -> bool:
    intent = after["route_matrix"][endpoint]
    return (
        permission == intent or permission in intent_permissions(intent)
        or permission == _scoped_web_permission(endpoint, after)
    )


def _admin_configurable(permission: str, channel: str, after: dict[str, Any], web_endpoint: str | None) -> bool:
    config = after["configurable"]
    web = permission in config.get("WEB_CODES", ()) or permission == _scoped_web_permission(web_endpoint, after)
    mcp = permission in config.get("MCP_CODES", ())
    return permission in after["catalog"] and {"web": web, "mcp": mcp, "web+mcp": web and mcp}[channel]


def _field_route_matches(tool: str, disc: dict) -> bool:
    record = disc["ledger_after"].get(tool, {})
    access = record.get("access", {})
    method, path = FIELD_PATHS[tool]
    handler = f"{tool}_impl"
    return (
        disc["after"]["runtime_blobs"] == FIELD_RUNTIME
        and disc["after"]["registry_core"] == REGISTRY_CORE
        and disc["after"]["field_routes"].get(tool) == (f"item_lifecycle.{handler}", method, path, "handler")
        and record.get("handler") == f"mcp_server.protocol.tools.item_lifecycle:{handler}"
        and record.get("mode") == ("read" if method == "GET" else "write")
        and (access.get("method"), access.get("path"), access.get("path_enforcement")) == (method, path, "handler")
    )


def _field_codes(config: dict) -> set[str]:
    return {value for key in ("read", "write", "managed_actor_read", "managed_actor_write")
            if (value := config.get(key)) is not None}


def _code_authority(code: str, snapshot: dict) -> tuple:
    return (
        snapshot["catalog"].get(code), code in snapshot["platform_only"], snapshot.get("VERSION"),
        tuple(key for key in ("WEB_CODES", "MCP_CODES", "ACTOR_CODES", "RD_SCOPED_CODES")
              if code in snapshot.get(key, ())),
        tuple(key for key, value in snapshot.get("RD_SCOPED_ACTIONS", {}).items() if value == code),
        tuple(key for key, value in snapshot.get("POLICY_CODES", {}).items() if value == code),
        tuple(key for key, codes in snapshot.get("ORDER_ACTOR_CODES", {}).items() if code in codes),
        tuple(key for key, codes in snapshot["packages"].items() if code in codes),
        tuple((key, intent) for key, intent in snapshot["route_matrix"].items() if code in intent_permissions(intent)),
        tuple((key, config) for key, config in snapshot.get("FIELD_GRANTS", {}).items() if code in _field_codes(config)),
        snapshot.get("DEPENDENCIES", {}).get(code),
        {tool: grant for tool, grant in (snapshot.get("grants") or {}).items() if code in grant[0]},
    )


def _required_mappings(disc: dict) -> tuple[set, set, set]:
    """Find applicability independently of the PR body, including existing codes."""
    before, after = disc["before"], disc["after"]
    changes = set(disc["changed_paths"])
    registered_codes = before["catalog"].keys() | after["catalog"].keys()
    shared_changed = (bool(SHARED_AUTHORITY & changes)
                      or before.get("registry_core") != after.get("registry_core"))
    field_changed = shared_changed or bool(FIELD_RUNTIME.keys() & changes)
    policy_changed = shared_changed or POLICY_SERVICE in changes

    def code_changed(code):
        return code in disc["new_perms"] or _code_authority(code, before) != _code_authority(code, after)

    def tool_changed(tool):
        old = disc.get("ledger_before", {}).get(tool)
        current = disc["ledger_after"].get(tool)
        handlers = {(r.get("handler") or "").split(":", 1)[0].replace(".", "/") + ".py"
                    for r in (old, current) if r}
        return (
            bool(handlers & changes) or old != current
            or before.get("registry_bindings", {}).get(tool) != after.get("registry_bindings", {}).get(tool)
            or (before.get("grants") or {}).get(tool) != (after.get("grants") or {}).get(tool)
        )

    fields = {(tool, field, operation, code)
              for field, (_, read, write) in LIFECYCLE_FIELDS.items()
              for operation, code in (("read", read), ("write", write)) if code in registered_codes
              for tool, (_, operations) in LIFECYCLE_TOOLS.items() if operation in operations
              and (field_changed or code_changed(code) or tool_changed(tool))}
    legacy = {(tool, code, "legacy_tool_grant")
              for code, tools in LEGACY_TOOL_GRANTS.items() if code in registered_codes
              for tool in tools if shared_changed or code_changed(code) or tool_changed(tool)}
    policy = {(tool, code, "policy_only")
              for code, (tool, _) in POLICY_TOOL_GRANTS.items() if code in registered_codes
              and (policy_changed or code_changed(code) or tool_changed(tool))}
    known_fields = {(field, operation, code) for field, (_, read, write) in LIFECYCLE_FIELDS.items()
                    for operation, code in (("read", read), ("write", write))}
    known_codes = {code for _, _, code in known_fields}
    unsupported = {
        (field, operation, code)
        for field, config in after.get("FIELD_GRANTS", {}).items()
        for operation in ("read", "write")
        for code in (config.get(operation), config.get(f"managed_actor_{operation}"))
        if (field, operation, code) not in known_fields
        and (code in disc["new_perms"] or (code in known_codes
             and config != before.get("FIELD_GRANTS", {}).get(field)))
    }
    return fields, legacy | policy, unsupported


def _field_matches(entry: dict, condition: dict, disc: dict) -> bool:
    after = disc["after"]
    tool = entry["mcp_tool"]
    field, operation, code = (condition[key] for key in ("field", "operation", "permission"))
    field_config = after.get("FIELD_GRANTS", {}).get(field, {})
    service_field, read, write = LIFECYCLE_FIELDS.get(field, (None, None, None))
    base_code, operations = LIFECYCLE_TOOLS.get(tool, (None, set()))
    service_codes = after.get(f"_PRICE_{operation.upper()}_CODES", {})
    registration = after["registry_bindings"].get(tool)
    return (
        entry["channel"] == "mcp" and entry["admin_configurable"]
        and code == {"read": read, "write": write}[operation] and operation in operations
        and registration is not None and registration[2:] == (None, False)
        and _field_route_matches(tool, disc)
        and entry["permission"] == base_code
        and after["grants"].get(tool) == ((base_code,), "all")
        and field_config.get("channels") == ["mcp"]
        and field_config.get(operation) == field_config.get(f"managed_actor_{operation}") == code
        and service_codes.get(service_field) == code
        and code in after.get("ACTOR_CODES", ())
        and base_code in after.get("DEPENDENCIES", {}).get(code, ())
        and _admin_configurable(code, "mcp", after, None)
        and all(code not in codes for codes in after["tool_codes"].values())
        and all(code not in intent_permissions(intent) for intent in after["route_matrix"].values())
    )


def _frozen_tool(tool: str, disc: dict) -> bool:
    before = disc["ledger_before"].get(tool)
    after = disc["ledger_after"].get(tool)
    binding = disc["before"]["registry_bindings"].get(tool)
    return (bool(before and before.get("mode") in {"read", "write"} and before == after)
            and binding is not None and binding == disc["after"]["registry_bindings"].get(tool))


def _blob(root: Path, ref: str, path: str) -> str:
    return _git(root, "rev-parse", "--verify", f"{ref}:{path}").strip()


def _existing_authority_matches(entry: dict, disc: dict, root: Path) -> bool:
    code, tool = entry["permission"], entry["mcp_tool"]
    authority = entry["existing_authority"]
    before, after = disc["before"], disc["after"]
    if (entry["channel"] != "mcp" or entry["admin_configurable"]
            or after["registry_core"] != REGISTRY_CORE
            or any(after["runtime_blobs"].get(path) != FIELD_RUNTIME[path]
                   for path in SHARED_RUNTIME)
            or not meaningful(entry.get("non_delegable_reason")) or code not in after["catalog"]
            or code in after["platform_only"]
            or any(code in after.get(key, ()) for key in ("WEB_CODES", "MCP_CODES", "ACTOR_CODES",
                                                         "RD_SCOPED_CODES"))
            or code in after.get("RD_SCOPED_ACTIONS", {}).values()
            or any(code in codes for codes in after.get("ORDER_ACTOR_CODES", {}).values())
            or any(code in codes for codes in after["packages"].values())
            or any(code in intent_permissions(intent) for intent in after["route_matrix"].values())
            or any(code in (value.get("read"), value.get("write"), value.get("managed_actor_read"),
                            value.get("managed_actor_write"))
                   for value in after.get("FIELD_GRANTS", {}).values())):
        return False

    mapped = {name for name, codes in after["tool_codes"].items() if code in codes}
    policy_codes = after.get("POLICY_CODES", {})
    baseline = before["grants"]
    if authority["kind"] == "legacy_tool_grant":
        expected = LEGACY_TOOL_GRANTS.get(code, set())
        grant = ((code,), "all")
        return (
            tool in expected and mapped == expected and code not in policy_codes.values()
            and all(_frozen_tool(name, disc)
                    and not after["registry_bindings"][name][3]
                    and after["grants"].get(name) == grant
                    and (baseline is None or baseline.get(name) == grant)
                    for name in expected)
        )

    action = authority["policy_action"]
    empty = ((), "all")
    return (
        POLICY_TOOL_GRANTS.get(code) == (tool, action) and not mapped
        and {name for name, value in policy_codes.items() if value == code} == {tool}
        and _frozen_tool(tool, disc) and after["registry_bindings"][tool][2:] == (action, True)
        and after["grants"].get(tool) == empty and (baseline is None or baseline.get(tool) == empty)
        and all(_blob(root, disc[ref], POLICY_DISPATCH) in POLICY_DISPATCH_BLOBS for ref in ("base", "head"))
        and not _git(root, "diff", "--name-only", disc["base"], disc["head"], "--", POLICY_SERVICE,
                     disc["ledger_after"][tool]["handler"].split(":")[0].replace(".", "/") + ".py")
    )


def _pair_findings(tests: dict, subject: str, ctx: dict | None, root: Path) -> list[str]:
    positive, negative = tests["positive"], tests["negative"]
    findings = []
    if set(positive) & set(negative):
        findings.append(f"positive and negative tests overlap: {subject}")
    if ctx is None:
        return findings + [f"missing test evidence context for coverage tests: {subject}"]
    for nodeid in positive + negative:
        problem = _test_ok(nodeid, ctx, root)
        if problem:
            findings.append(problem)
    return findings


def assess(body: str, disc: dict[str, Any], ctx: dict[str, Any] | None,
           root: Path) -> tuple[list[str], list[str]]:
    findings: list[str] = []
    limits: list[str] = []
    after = disc["after"]
    matrix = after["route_matrix"]
    ledger = disc["ledger_after"]

    try:
        entries = declaration(body)
    except (ValueError, TypeError, RecursionError) as exc:
        return [str(exc)], limits
    if entries is None:
        entries = []

    declared: dict[str, dict] = {}
    for entry in entries:
        action = entry["action"]
        if action in declared:
            findings.append(f"action declared more than once: {action}")
        declared[action] = entry

    # Independent discovery must be covered by the declaration (not vice versa).
    # A web+mcp entry covers both its endpoint and its tool identity.
    covered = set(declared)
    for entry in entries:
        if entry["web_endpoint"]:
            covered.add(entry["web_endpoint"])
        if entry["mcp_tool"]:
            covered.add(entry["mcp_tool"])
    for endpoint in sorted(disc["new_endpoints"]):
        if endpoint not in covered:
            findings.append(f"new Web endpoint lacks coverage declaration: {endpoint}")
    for tool in sorted(disc["new_tools"]):
        if tool not in covered:
            findings.append(f"new MCP tool lacks coverage declaration: {tool}")
    for endpoint in sorted(disc["new_decorators"]):
        if endpoint not in matrix:
            findings.append(f"new route decorator not registered in ROUTE_MATRIX: {endpoint}")
        elif endpoint not in covered:
            findings.append(f"new Web entrypoint lacks coverage declaration: {endpoint}")
    if disc["dynamic_registration"]:
        limits.append("add_url_rule dynamic registration cannot be statically resolved; "
                      "declare the endpoint explicitly and verify registration by review")
        findings.append("add_url_rule added; static coverage cannot confirm registration")
    covered_perms = {e["permission"] for e in entries}
    required_fields, required_authority, unsupported_fields = _required_mappings(disc)
    covered_fields = set()
    covered_authority = set()

    for action, entry in declared.items():
        channel = entry["channel"]
        permission = entry["permission"]
        web_endpoint = entry["web_endpoint"]
        mcp_tool = entry["mcp_tool"]

        if action not in matrix and action not in ledger:
            findings.append(f"unknown action (not registered at head): {action}")
            continue

        # Channel shape + coherent Web/MCP mapping.
        if channel == "web":
            if web_endpoint != action or mcp_tool is not None:
                findings.append(f"incoherent Web/MCP mapping for web action: {action}")
            if action not in matrix:
                findings.append(f"web action not in ROUTE_MATRIX: {action}")
            elif not _web_permission_matches(action, permission, after):
                findings.append(f"declared permission contradicts route intent: {action}")
        elif channel == "mcp":
            if mcp_tool != action or web_endpoint is not None:
                findings.append(f"incoherent Web/MCP mapping for mcp action: {action}")
            if action not in ledger:
                findings.append(f"mcp action not in registry ledger: {action}")
            else:
                access = ledger[action].get("access") or {}
                if not access.get("path") or not access.get("warehouse_scope"):
                    findings.append(f"mcp action lacks access contract (path/warehouse_scope): {action}")
        else:  # web+mcp
            if not web_endpoint or not mcp_tool:
                findings.append(f"web+mcp action requires both web_endpoint and mcp_tool: {action}")
            if web_endpoint not in matrix:
                findings.append(f"web+mcp web_endpoint not in ROUTE_MATRIX: {web_endpoint}")
            elif not _web_permission_matches(web_endpoint, permission, after):
                findings.append(f"declared permission contradicts route intent: {web_endpoint}")
            if mcp_tool not in ledger:
                findings.append(f"web+mcp mcp_tool not in registry ledger: {mcp_tool}")
            if web_endpoint != action and mcp_tool != action:
                findings.append(f"web+mcp action identity must match an endpoint or tool: {action}")

        existing_authority = "existing_authority" in entry
        if existing_authority:
            if _existing_authority_matches(entry, disc, root):
                covered_authority.add((mcp_tool, permission, entry["existing_authority"]["kind"]))
            else:
                findings.append(f"existing MCP authority does not match frozen authority: {action} ({permission})")
        if (not existing_authority and mcp_tool in ledger
                and permission not in after["tool_codes"].get(mcp_tool, ())):
            findings.append(f"declared permission contradicts MCP tool authorization: {mcp_tool}")

        # Absent channel needs an explicit reviewed reason.
        if channel != "web+mcp" and not meaningful(entry["absent_channel_reason"]):
            findings.append(f"absent channel without explicit reason: {action}")

        # Runtime admin configurability (not a mere test declaration).
        platform_control = (
            channel == "web" and web_endpoint in PLATFORM_CONTROL_ENDPOINTS
            and permission == "platform" and matrix.get(web_endpoint) == "platform"
            and meaningful(entry.get("non_delegable_reason"))
        )
        if entry["admin_configurable"]:
            if not _admin_configurable(permission, channel, after, web_endpoint):
                findings.append(f"permission not admin-configurable at runtime: {action} ({permission})")
        elif not (platform_control or existing_authority):
            findings.append(f"missing admin configurability: {action}")

        entry_ctx = ctx
        if ctx is not None and "extended_context" in ctx and _extended(entry):
            entry_ctx = ctx["extended_context"]
        findings.extend(_pair_findings(entry["tests"], action, entry_ctx, root))

        fields = entry.get("field_conditions", ())
        if fields and not entry["sensitive_fields"]["required"]:
            findings.append(f"sensitive_fields tests required for field_conditions: {action}")
        if (fields or entry.get("existing_authority", {}).get("kind") == "policy_only") \
                and not entry["warehouse_isolation"]["required"]:
            findings.append(f"warehouse_isolation tests required for this declaration: {action}")
        seen = set()
        for field in fields:
            identity = field["field"], field["operation"]
            subject = f"{action} {identity[0]} {identity[1]}"
            if identity in seen:
                findings.append(f"duplicate field condition: {subject}")
            seen.add(identity)
            if _field_matches(entry, field, disc):
                covered_perms.add(field["permission"])
                covered_fields.add((mcp_tool, *identity, field["permission"]))
            else:
                findings.append(f"field condition does not match runtime authorization: {subject}")
            findings.extend(f"{subject}: {problem}"
                            for problem in _pair_findings(field["tests"], subject, entry_ctx, root))

        # Sensitive-field / warehouse-isolation boundaries.
        impl = _impl_lines_for(action, channel, disc)
        if impl is None:
            limits.append(f"implementation lines unscannable for {action}; boundary absence "
                          "relies on the explicit reviewed reason, not a static proof")
        for key, tokens in (("sensitive_fields", SENSITIVE_TOKENS),
                            ("warehouse_isolation", WAREHOUSE_TOKENS)):
            boundary = entry[key]
            if boundary["required"]:
                if entry_ctx is None:
                    findings.append(f"missing test evidence context for {key}: {action}")
                else:
                    for nodeid in boundary["tests"]:
                        problem = _test_ok(nodeid, entry_ctx, root)
                        if problem:
                            findings.append(problem)
            elif impl is not None and any(tok in line for tok in tokens for line in impl):
                findings.append(f"{key} boundary touched but declared not required: {action}")

        if not meaningful(entry["evidence"]) and not entry["evidence"]:
            findings.append(f"missing test evidence: {action}")

    for tool, field, operation, code in sorted(required_fields - covered_fields):
        findings.append(f"missing applicable field condition: {tool} {field} {operation} ({code})")
    for tool, code, kind in sorted(required_authority - covered_authority):
        findings.append(f"missing applicable MCP authority: {tool} ({code}, {kind})")
    for field, operation, code in sorted(unsupported_fields):
        findings.append(f"field permission lacks a trusted applicability mapping: {field} {operation} ({code})")
    for perm in sorted(disc["new_perms"] - covered_perms):
        findings.append(f"new permission code not covered by any declared action: {perm}")
    return findings, limits


def check(root: Path, base: str, head: str, body: str,
          reports_dir: Path, *, tested_sha: str | None = None) -> tuple[str, list[str], list[str]]:
    base_sha = _git(root, "rev-parse", "--verify", f"{base}^{{commit}}").strip()
    head_sha = _git(root, "rev-parse", "--verify", f"{head}^{{commit}}").strip()
    merge_base = _git(root, "merge-base", base_sha, head_sha).strip()
    if not re.fullmatch(r"[0-9a-f]{40,64}", merge_base):
        raise ValueError("cannot determine a unique main merge-base")

    # A malformed declaration fails closed even on a docs-only change (mirrors the
    # MCP impact contract: "填了仍须有效").
    try:
        entries = declaration(body)
    except (ValueError, TypeError, RecursionError) as exc:
        return merge_base, [str(exc)], []

    paths = impact.changed_paths(root, merge_base, head_sha)
    # Scope exactly like the MCP impact gate: only business/permission/MCP surfaces
    # (or an explicit declaration) engage admission. A compatible baseline or a
    # docs/tests-only change without a declaration has nothing to admit and must not
    # be forced to load a manifest it never touched.
    if entries is None and not impact.requires_assessment(paths):
        return merge_base, [], []

    extended_entries = [entry for entry in entries or () if _extended(entry)]
    extended = bool(extended_entries)
    disc = discover(root, merge_base, head_sha, extended=extended)
    if extended and tested_sha and tested_sha != head_sha:
        from scripts.ci import select_affected_tests as selector

        # The aggregate cannot change conftest, indirect helpers or test data.
        # Apply the producer's docs/process boundary outside the test tree.
        changed = [path for path in impact.changed_paths(root, head_sha, tested_sha)
                   if path.startswith("tests/")
                   or not (selector.is_docs_path(path) or selector.is_process_path(path))]
        if changed:
            return merge_base, [
                "coverage authority inputs or shared test dependencies differ at declared and tested revision: "
                + ", ".join(sorted(changed))
            ], []
    ctx: dict[str, Any] | None = None
    needs_tests = bool(disc["new_endpoints"] or disc["new_tools"] or disc["new_perms"])
    if needs_tests or entries:
        ctx = _evidence_context(root, merge_base, head_sha, reports_dir)
        if extended:
            ctx["extended_context"] = {**ctx, "member_head": head_sha,
                                       "tested_head": tested_sha or head_sha}
    findings, limits = assess(body, disc, ctx, root)
    return merge_base, findings, limits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("BASE_SHA") or "origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--body-file", default=os.environ.get("PR_BODY_FILE"))
    parser.add_argument("--reports-dir", default=os.environ.get("REPORTS_DIR") or "reports")
    args = parser.parse_args(argv)
    try:
        body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file \
            else os.environ.get("PR_BODY", "")
        merge_base, findings, limits = check(
            Path.cwd(), args.base, args.head, body, Path(args.reports_dir))
    except (OSError, ValueError, SyntaxError, RecursionError) as exc:
        print(f"[permission_coverage] ERROR: {exc}")
        return 2
    print(f"[permission_coverage] merge-base={merge_base}; findings={len(findings)}")
    for finding in findings:
        print(f"  {finding}")
    for limit in limits:
        print(f"  [detector-limit] {limit}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
