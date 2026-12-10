"""Map protected relay denial reasons to a stable stage class.

Does not change write gates. Used by isolated diagnostics and an optional
opt-in denial receipt field so SSH rc=1 is no longer opaque.
"""
from __future__ import annotations

# Ordered: first match wins. Keep phrases exact to installed require() reasons.
_STAGE_HINTS = (
    ("signature", ("Worker signature absent", "ssh-keygen")),
    ("unsupported_op", ("unsupported relay operation", "unapproved target")),
    ("fence", ("relay fence mismatch", "relay process fence lost", "attempt inode",
               "fixed SSH command required", "control framing")),
    ("source", ("source binding changed",)),
    ("stale_observation", ("stale observation receipt",)),
    ("green_readback", ("green readback changed",)),
    ("green_corroboration", ("green readback could not corroborate observation",)),
    ("green_runtime", (
        "runtime route/version unproven",
        "public MCP route landing unproven",
        "public route landing unproven",
        "public app route unhealthy",
        "direct app/MCP health failed",
        "runtime changed during observation",
        "shipment",
        "observation read failed",
        "fixture HTTP probe failed",
    )),
    ("stale_ci_or_phase", ("already armed or stale CI",)),
    ("routing_block", ("rollback is blocked",)),
    ("settlement", ("remote settlement proof mismatch", "settlement readback mismatch")),
    ("abort_gate", ("rollback after write intent denied or remote changed",)),
)


def classify_relay_denial(exc: BaseException) -> str:
    text = str(exc)
    lowered = text.lower()
    for stage, hints in _STAGE_HINTS:
        for hint in hints:
            if hint.lower() in lowered:
                return stage
    return "unclassified"
