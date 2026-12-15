"""The existing zero-argument Worker SSH boundary, with an exact command set."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

from scripts.prod_agent.relay_protocol import (
    STATE_PATH,
    checked_file,
    hex_id,
    read_file,
    require,
)

ENTRY = Path("/usr/local/sbin/dailycheck-relay-ssh")
RECEIPT = STATE_PATH.with_name("worker-ingress-cutover.json")
OLD_COPY = STATE_PATH.with_name("worker-ingress-cutover.original")
INGRESS_SOURCE = "deploy/scripts/lightweight-release-worker-ingress"
OWNER = "dailycheck-release-owner-session-v1"
BRIDGE_MODULE = "lightweight_release_bridge"
RECEIPT_PINS = {
    "plan_sha256", "inspection_sha256", "old_sha256", "new_sha256",
    "bridge_sha256",
}


def receipt(path=RECEIPT, *, anchor=None):
    value = read_file(checked_file(path, anchor=anchor))
    require(type(value) is dict and set(value) == RECEIPT_PINS | {"version", "phase"}
            and type(value["version"]) is int and value["version"] == 1
            and value["phase"] in {"prepared", "committed"}
            and all(hex_id(value[key], 64) for key in RECEIPT_PINS), "invalid Worker cutover receipt")
    return value


def entry_file(path=ENTRY, *, anchor=None, pin=None):
    file = checked_file(path, anchor=anchor, private=False, pin=pin)
    info = file.stat()
    owner = os.geteuid() if anchor is not None else 0
    group = os.getegid() if anchor is not None else 0
    require((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (owner, group, 0o555),
            "Worker ForceCommand metadata differs")
    return file


def _module(name):
    module = "scripts.prod_agent." + name
    authority = Path(__file__).resolve().parents[2]
    spec = find_spec(module)
    require(spec is not None and spec.origin is not None
            and Path(spec.origin) == authority / (module.replace(".", "/") + ".py"),
            "Worker handler is outside the reviewed authority")
    return import_module(module)


def verify_contracts():
    """Imports only, suitable for a read-only isolated probe of the reviewed tree."""
    bridge = _module(BRIDGE_MODULE)
    require(bridge.SESSION_COMMAND == OWNER and callable(bridge.serve),
            "fixed Worker session contract differs")


def authorize():
    bridge = _module(BRIDGE_MODULE)
    evidence = receipt()
    require(evidence["phase"] == "committed", "Worker cutover has not committed")
    entry_file(pin=evidence["new_sha256"])
    checked_file(bridge.PROXY_PROFILE, pin=evidence["bridge_sha256"])
    bridge.relay_profile()
    verify_contracts()


def serve(command, stdin, stdout, *, authorize_route=authorize, load_module=_module):
    require(command == OWNER, "unrecognized Worker SSH command")
    authorize_route()
    return load_module(BRIDGE_MODULE).serve(["vps-session"], stdin, stdout)


def main():
    require(sys.platform == "linux" and os.geteuid() == 0 and os.getegid() == 0
            and sys.flags.isolated and sys.dont_write_bytecode and len(sys.argv) == 1,
            "installed zero-argument Worker ingress required")
    try:
        result = serve(os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin.buffer, sys.stdout.buffer)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise SystemExit(77) from None
    if result is True:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
