"""Map protected relay denial reasons to a stable stage class.

Does not change write gates. Remote SSH rc=1 may emit a finite denial object;
Workers parse only the allowlisted stage token and never echo exception text.
"""
from __future__ import annotations

import http.client

from scripts.hosting import PayloadError, strict_json_loads

# Finite vocabulary shared by VPS denial stdout and Worker client parsing.
DENIED_STAGES = frozenset({
    "signature",
    "unsupported_op",
    "fence",
    "source",
    "stale_observation",
    "green_readback",
    "green_corroboration",
    "green_runtime_prehealth",
    "green_runtime_health",
    "green_runtime_transport",
    "green_runtime_http",
    "green_runtime",
    "stale_ci_or_phase",
    "routing_block",
    "settlement",
    "abort_gate",
    "unclassified",
})

DENIAL_ERROR = "relay_denied_or_unconfirmed"
DENIAL_MAX_BYTES = 512

# Ordered: first match wins. Phrases stay aligned to installed require() text.
_STAGE_HINTS = (
    ("signature", ("Worker signature absent", "ssh-keygen")),
    ("unsupported_op", ("unsupported relay operation", "unapproved target")),
    ("fence", ("relay fence mismatch", "relay process fence lost", "attempt inode",
               "fixed SSH command required", "control framing")),
    ("source", ("source binding changed",)),
    ("stale_observation", ("stale observation receipt",)),
    ("green_readback", ("green readback changed",)),
    ("green_corroboration", ("green readback could not corroborate observation",)),
    # Health probes (_http / public landing) — after process/unit/DB/shipment checks.
    ("green_runtime_health", (
        "direct app/MCP health failed",
        "direct MCP auth exclusion failed",
        "public MCP route landing unproven",
        "public route landing unproven",
        "public app route unhealthy",
        "public MCP auth exclusion failed",
        "public MCP route unhealthy",
        "fixture HTTP probe failed",
    )),
    # live_route work before the first _http health call (gen58 arm window had no probes).
    ("green_runtime_prehealth", (
        "serving processes are not the exact protected release",
        "runtime unit differs from the approved relay stage",
        "live candidate tree changed",
        "live release ownership or mode changed",
        "wrong live route",
        "candidate standby requires blue traffic",
        "approved live DB identity changed",
        "approved stage DB identity changed",
        "process stage DB identity changed",
        "runtime is not on the approved write route",
        "runtime changed during observation",
        "runtime route/version unproven",
        "shipment",
        "post-observation target changed",
        "settled candidate readback changed",
        "relay pipeline owner lost",
        "canonical external DB required",
        "nonroot runtime principal required",
        "live writes blocked",
    )),
    ("green_runtime", ("observation read failed",)),
    ("stale_ci_or_phase", ("already armed or stale CI",)),
    ("routing_block", ("rollback is blocked",)),
    ("settlement", ("remote settlement proof mismatch", "settlement readback mismatch")),
    ("abort_gate", ("rollback after write intent denied or remote changed",)),
)


def classify_relay_denial(exc: BaseException) -> str:
    # TimeoutError is an OSError subclass on Python 3 — check it first.
    if isinstance(exc, (http.client.HTTPException, TimeoutError)):
        return "green_runtime_http"
    if isinstance(exc, OSError):
        return "green_runtime_transport"
    text = str(exc)
    lowered = text.lower()
    for stage, hints in _STAGE_HINTS:
        for hint in hints:
            if hint.lower() in lowered:
                return stage
    return "unclassified"


def parse_relay_denial_stdout(raw: bytes | str) -> str:
    """Strict finite parse of VPS denial stdout. Never returns exception text."""
    try:
        payload = strict_json_loads(raw, max_bytes=DENIAL_MAX_BYTES)
    except (PayloadError, TypeError, ValueError):
        return "unclassified"
    if not isinstance(payload, dict):
        return "unclassified"
    if set(payload) != {"error", "denied_stage"}:
        return "unclassified"
    if payload.get("error") != DENIAL_ERROR:
        return "unclassified"
    stage = payload.get("denied_stage")
    if not isinstance(stage, str) or stage not in DENIED_STAGES:
        return "unclassified"
    return stage


def denial_receipt(exc: BaseException) -> dict[str, str]:
    """Remote/local denial object: fixed keys only, stage token only."""
    return {"error": DENIAL_ERROR, "denied_stage": classify_relay_denial(exc)}
