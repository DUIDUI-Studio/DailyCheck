"""First-enable while active route=green: serving units follow fingerprint, candidate follows opt-in."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.prod_agent import native_ports
from scripts.prod_agent.native_pipeline import (
    SHIPMENT_EXPORT_MCP_GID_KEY,
    SHIPMENT_EXPORT_MCP_KEY,
    SHIPMENT_EXPORT_MCP_PROFILE,
    SHIPMENT_EXPORT_MCP_SOURCE,
    SHIPMENT_EXPORT_PROFILE_KEY,
    SHIPMENT_EXPORT_WEB_PROFILE,
)
from scripts.prod_agent.relay_pipeline import UNITS


def _legacy_mcp_unit(app_gid: int = 988) -> str:
    return (
        "[Service]\n"
        f"ExecStart=/usr/bin/env -i PATH=/usr/bin /usr/bin/setpriv --reuid=996 "
        f"--regid={app_gid} --clear-groups /usr/bin/python3 -B -m mcp_server\n"
    )


def _enabled_mcp_unit(app_gid: int = 988, mcp_gid: int = 990) -> str:
    return (
        "[Service]\n"
        f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:{SHIPMENT_EXPORT_MCP_PROFILE}\n"
        f"ExecStart=/usr/bin/env -i PATH=/usr/bin "
        f"{SHIPMENT_EXPORT_PROFILE_KEY}={SHIPMENT_EXPORT_MCP_PROFILE} "
        f"/usr/bin/setpriv --reuid=996 --regid={mcp_gid} --groups={app_gid} "
        "/usr/bin/python3 -B -m mcp_server\n"
    )


def _policy(tmp_path: Path, *, units, env_bytes: bytes, state: dict, app_gid: int = 988):
    units_dir = tmp_path / "units"
    units_dir.mkdir(exist_ok=True)
    env_path = tmp_path / "application.env"
    env_path.write_bytes(env_bytes)
    directory = tmp_path / "state"
    directory.mkdir(exist_ok=True)
    (directory / "state.json").write_text(json.dumps(state))
    pipeline = {
        "app_gid": app_gid,
        "app_environment_file": str(env_path),
        "unit_directory": str(units_dir),
    }
    return SimpleNamespace(
        value={"units": list(units), "pipeline": pipeline, "app_uid": 996},
        owner=0,
        anchor=None,
        fixture=None,
        location=lambda key: directory if key == "directory" else tmp_path / key,
    ), units_dir


def _opt_in_env() -> bytes:
    rows = [
        "DAILYCHECK_SECRET_KEY=" + "A" * 40,
        "DAILYCHECK_MCP_TOKEN=" + "B" * 40,
        f"{SHIPMENT_EXPORT_PROFILE_KEY}='{SHIPMENT_EXPORT_WEB_PROFILE}'",
        f"{SHIPMENT_EXPORT_MCP_KEY}='true'",
        f"{SHIPMENT_EXPORT_MCP_GID_KEY}='990'",
    ]
    return ("\n".join(rows) + "\n").encode()


def test_serving_green_first_enable_keeps_empty_groups_until_fingerprint(
        tmp_path, monkeypatch):
    green = list(UNITS["green"])
    blue = list(UNITS["blue"])
    policy, units_dir = _policy(
        tmp_path, units=green, env_bytes=_opt_in_env(),
        state={"native_queue": None, "outcomes": {}})
    for unit in (*green, *blue):
        content = _legacy_mcp_unit() if unit.endswith("mcp.service") else "[Service]\n"
        (units_dir / unit).write_text(content)

    monkeypatch.setattr(native_ports, "read_protected",
                        lambda path, *_a, **_kw: Path(path).read_bytes())
    monkeypatch.setattr(native_ports, "protected_path", lambda path, *_a, **_kw: Path(path))
    monkeypatch.setattr("scripts.prod_agent.relay_pipeline.read_protected",
                        lambda path, *_a, **_kw: Path(path).read_bytes())
    monkeypatch.setattr("scripts.prod_agent.relay_pipeline.protected_path",
                        lambda path, *_a, **_kw: Path(path))
    monkeypatch.setattr("scripts.prod_agent.relay_pipeline.shipment_export_web_gid",
                        lambda *_a, **_kw: 989)

    captured = {}

    class Capture:
        def observe(self, observed):
            captured["expected_groups"] = {
                unit: frozenset(groups)
                for unit, groups in (observed.value.get("expected_groups") or {}).items()
            }
            return [{"unit": unit, "pid": index + 2, "uid": 996, "cwd": "/release",
                     "exe": "/usr/bin/python3", "start_ticks": "1", "cgroup": unit}
                    for index, unit in enumerate(observed.value["units"])]

    # Active route=green serving old units: opt-in env must not invent Groups.
    old_sha = "a" * 40
    native_ports.observe_processes(policy, Capture(), old_sha)
    assert captured["expected_groups"][UNITS["green"][0]] == frozenset()
    assert captured["expected_groups"][UNITS["green"][1]] == frozenset()

    # Old blue rollback fingerprint likewise stays empty.
    policy.value["units"] = blue
    native_ports.observe_processes(policy, Capture(), old_sha)
    assert captured["expected_groups"][UNITS["blue"][1]] == frozenset()

    # Executing candidate green for this sha requires the approved lock group.
    candidate_sha = "b" * 40
    policy.value["units"] = green
    policy.location("directory").joinpath("state.json").write_text(json.dumps({
        "native_queue": {"active": {"candidate": {"manifest": {"group_sha": candidate_sha}}}},
        "outcomes": {},
    }))
    native_ports.observe_processes(policy, Capture(), candidate_sha)
    assert captured["expected_groups"][UNITS["green"][0]] == frozenset()
    assert captured["expected_groups"][UNITS["green"][1]] == frozenset({988})

    # After the new green lands, rollback/observe follows installed fingerprint.
    (units_dir / UNITS["green"][1]).write_text(_enabled_mcp_unit())
    policy.location("directory").joinpath("state.json").write_text(json.dumps({
        "native_queue": None, "outcomes": {},
    }))
    native_ports.observe_processes(policy, Capture(), old_sha)
    assert captured["expected_groups"][UNITS["green"][1]] == frozenset({988})


def test_candidate_green_missing_groups_is_rejected_by_systemd_observer(monkeypatch):
    from scripts.prod_agent.native_ports import SystemdObserver, _parse_status_groups
    from scripts.prod_agent.relay_pipeline import _expected_supplementary_groups

    status_empty = "Uid:\t996\t996\t996\t996\nGid:\t990\t990\t990\t990\nGroups:\t\n"
    status_with = "Uid:\t996\t996\t996\t996\nGid:\t990\t990\t990\t990\nGroups:\t988 \n"
    assert _parse_status_groups(status_empty) == set()
    assert _parse_status_groups(status_with) == {988}
    expected = _expected_supplementary_groups("green", mcp_enabled=True, app_gid=988)
    assert expected[UNITS["green"][1]] == frozenset({988})
    observer = SystemdObserver(
        exact_unit=True,
        expected_gids={UNITS["green"][0]: 989, UNITS["green"][1]: 990},
        expected_groups=expected,
    )
    # Missing Groups on the MCP unit must fail closed for the executing candidate.
    assert observer._expected_groups_for(UNITS["green"][1], SimpleNamespace(value={})) == {988}
    with pytest.raises(ValueError, match="supplementary groups mismatch"):
        if _parse_status_groups(status_empty) != observer._expected_groups_for(
                UNITS["green"][1], SimpleNamespace(value={})):
            raise ValueError("runtime supplementary groups mismatch")
