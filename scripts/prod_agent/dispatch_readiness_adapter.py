"""Tracked adoption bridge for the private operator ``release.py`` wrapper.

The Lucy / Mac operator keeps a task-private ``release.py`` outside this
repository. That wrapper must not gain a second control plane: after the
protected relay authority ships the signed ``dispatch_readiness`` SSH
operation, adopt it by adding one fixed no-argument local choice ``readiness``
that reuses the installed Worker profile, SSH transport key, and authority
signing key already used for ``start`` / ``status``.

Do not edit a live operator install from an engineering assignment. Copy the
snippet below during a separately authorized operator refresh, or invoke the
installed ``dailycheck-relay-worker readiness`` entry once the authority and
worker allowlists include the local argv.

Split (preserve exactly):

- Local protected argv / Lucy entry: ``readiness``
- Signed SSH op: ``dispatch_readiness``

Exact allowed reply key sets (fail closed):

- ``ready`` / ``not_applicable``: exactly ``{readiness, target}``
- ``blocked``: exactly ``{readiness, target}`` or
  ``{readiness, target, reason}`` with ``reason == writer_unfenced``
- ``unavailable``: exactly ``{readiness, target}`` or
  ``{readiness, target, reason}`` with ``reason == objects_unavailable``

``target`` must equal the authenticated full expected pin; the public subset is
projected from that pin only. Unexpected fields (``error``, ``ok``, ``binding``,
etc.), crossed reasons, and ``ready``+denial contradictions fail closed.

Exit codes: any valid readiness document exits 0 (including reasonless
blocked/unavailable). Non-zero remains for transport loss, deny, or malformed
output.

Positive readiness is point-in-time only. Later switch/rollback still rechecks
the live writer fence. Local-only B/H proof (no readiness fetch) keeps Lucy's
~8s caller bound as an external supervisor limit on the healthy path.
"""
from __future__ import annotations

from scripts.prod_agent.relay_protocol import canonical, require

LOCAL_ARGV = "readiness"
OPERATION = "dispatch_readiness"
PUBLIC_KEYS = ("pr", "head", "base", "generation", "attempt", "tree")
READINESS_VALUES = frozenset({"ready", "not_applicable", "blocked", "unavailable"})
REASON_BY_READINESS = {
    "blocked": "writer_unfenced",
    "unavailable": "objects_unavailable",
}

ADOPTION_SNIPPET = """
# Private release.py — add to the fixed argv allowlist (no mutable args):
#   choices += ("readiness",)
# Then map local readiness → Worker.dispatch_readiness → SSH dispatch_readiness:
elif args.command == "readiness":
    from scripts.prod_agent.dispatch_readiness_adapter import present
    raise SystemExit(present(worker.dispatch_readiness(), expected=worker.expected))
""".strip()


def public_target_from_expected(expected):
    require(isinstance(expected, dict) and all(key in expected for key in PUBLIC_KEYS),
            "dispatch readiness target incomplete")
    return {key: expected[key] for key in PUBLIC_KEYS}


def project(row, *, expected):
    """Validate a readiness SSH reply against the Worker-verified identity."""
    require(isinstance(row, dict), "dispatch readiness shape")
    require(row.get("readiness") in READINESS_VALUES, "dispatch readiness shape")
    require(row.get("target") == expected, "SSH receipt binding mismatch")
    status = row["readiness"]
    keys = set(row)
    if status in {"ready", "not_applicable"}:
        require(keys == {"readiness", "target"}, "dispatch readiness shape")
    elif "reason" in row:
        require(keys == {"readiness", "target", "reason"}, "dispatch readiness shape")
        require(row["reason"] == REASON_BY_READINESS[status], "dispatch readiness reason")
    else:
        require(keys == {"readiness", "target"}, "dispatch readiness shape")
    out = {"readiness": status, "target": public_target_from_expected(expected)}
    if "reason" in row:
        out["reason"] = row["reason"]
    return out


def present(row, *, expected):
    """Print the public contract object; exit 0 for any valid readiness document."""
    out = project(row, expected=expected)
    print(canonical(out).decode())
    return 0


def invoke(worker):
    """Call the signed Worker op through an already-constructed Worker."""
    return project(worker.dispatch_readiness(), expected=worker.expected)
