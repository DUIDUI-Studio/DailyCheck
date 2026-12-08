"""Real loopback and /proc under disposable Linux with a systemd/Nginx fixture."""
from __future__ import annotations

import contextlib
import http.client
import http.server
import os
import pwd
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.ci.relay_exact import offline
from scripts.prod_agent import native_pipeline
from scripts.prod_agent import relay_pipeline as port
from scripts.prod_agent.native_pipeline import (
    SHIPMENT_EXPORT_MCP_GID_KEY,
    SHIPMENT_EXPORT_MCP_KEY,
    SHIPMENT_EXPORT_MCP_PROFILE,
    SHIPMENT_EXPORT_MCP_SOURCE,
    SHIPMENT_EXPORT_PROFILE_KEY,
    SHIPMENT_EXPORT_PROFILE_SOURCE,
    SHIPMENT_EXPORT_WEB_PROFILE,
    literal_tree,
    write_literal_release,
)
from scripts.prod_agent.relay_git import git
from scripts.prod_agent.relay_vps import Server, StageFailure

UID, GID = 4001, 4002
PREVIEW_UID = 4003
PREVIEW_NAME = "dc-relay-verify"
TOKEN = "synthetic_fixture_token_" + "a" * 32
ROOT = Path(__file__).resolve().parents[1]


def _ensure_unix_user(name: str, uid: int, gid: int) -> None:
    try:
        grp = __import__("grp").getgrgid(gid)
    except KeyError:
        subprocess.check_call(["groupadd", "-f", "-g", str(gid), f"dc-relay-g{gid}"])
        grp = __import__("grp").getgrgid(gid)
    assert grp.gr_gid == gid
    try:
        account = pwd.getpwnam(name)
        if account.pw_uid != uid or account.pw_gid != gid:
            subprocess.check_call(["userdel", "-f", name])
            raise KeyError(name)
    except KeyError:
        subprocess.check_call([
            "useradd", "-u", str(uid), "-g", str(gid), "-M",
            "-s", "/usr/sbin/nologin", name,
        ])
    account = pwd.getpwnam(name)
    assert account.pw_uid == uid and account.pw_gid == gid
    assert account.pw_shell == "/usr/sbin/nologin"
    assert os.getgrouplist(name, gid) == [gid]


def test_relay_write_paths_include_only_the_pinned_external_warehouse_parent(tmp_path):
    root = tmp_path.resolve()
    source = root / "source"
    warehouses = source / "warehouses"
    warehouses.mkdir(parents=True)
    (source / "master.db").touch()
    external = root / "warehouse-volume" / "wh_002.db"
    external.parent.mkdir()
    external.touch()
    (warehouses / external.name).symlink_to(external)
    green = root / "green"
    registration = {external.name: str(external)}
    pipeline = object.__new__(port.RelayPipeline)
    pipeline.value = {"source_db": str(source), "green_db": str(green)}
    pipeline.server = SimpleNamespace(
        authority=root / "authority", directory=root / "state", seed=root / "seed",
        profile={"external_warehouse_dbs": registration,
                 "source_db_identity": port.database_identity(source, registration)},
    )
    assert pipeline._database_write_paths() == (green, source, external.parent)
    pipeline.server.seed = external.parent
    with pytest.raises(ValueError, match="overlaps control paths"):
        pipeline._database_write_paths()
    pipeline.server.seed = root / "seed"
    external.rename(external.with_suffix(".previous"))
    external.touch()
    with pytest.raises(ValueError, match="approved external warehouse identity changed"):
        pipeline._database_write_paths()


def test_relay_preview_and_live_units_use_separate_database_and_access_log(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    source, green, external = (root / name for name in ("source", "green", "warehouse-volume"))
    audit, access = root / "logs" / "admin_audit.log", root / "logs" / "green-access.log"
    live_env = root / "control" / "live.env"
    pipeline = object.__new__(port.RelayPipeline)
    pipeline.server = SimpleNamespace(work=root / "control" / "attempt", profile={})
    pipeline.policy = SimpleNamespace(value={"app_uid": 996}, owner=0, anchor=None)
    pipeline.python = Path("/usr/bin/python3")
    pipeline.value = {"source_db": str(source), "green_db": str(green), "app_gid": 988,
                      "green_access_log": str(access), "app_environment_file": str(live_env)}
    pipeline.app_env = {
        SHIPMENT_EXPORT_PROFILE_KEY: str(SHIPMENT_EXPORT_WEB_PROFILE),
        SHIPMENT_EXPORT_MCP_KEY: "true",
        SHIPMENT_EXPORT_MCP_GID_KEY: "990",
        "DAILYCHECK_ORDER_CHANGES": "true",
    }
    monkeypatch.setattr(port, "shipment_export_web_gid", lambda *_args, **_kwargs: 989)
    monkeypatch.setattr(native_pipeline, "shipment_export_web_gid", lambda *_args, **_kwargs: 989)
    monkeypatch.setattr(pipeline, "_release", lambda _: root / "literal-release")
    monkeypatch.setattr(pipeline, "_preview_uid", lambda: 993)
    monkeypatch.setattr(pipeline, "_admin_audit_log", lambda: audit)
    monkeypatch.setattr(pipeline, "_private_paths", lambda: [str(root / "control")])
    monkeypatch.setattr(pipeline, "_database_write_paths", lambda: (green, source, external))
    preview = dict(pipeline._candidate_units({}))
    live = dict(pipeline._candidate_units({}, promoted=True))
    for key, content in preview.items():
        assert "ProtectProc=invisible" in content
        assert f"InaccessiblePaths={root / 'control'} {source} {external}" in content
        assert f"Environment=DAILYCHECK_DB_DIR={green}" in content
        assert "Environment=DRY_RUN=true" in content and "--reuid=993" in content
        assert f"EnvironmentFile={pipeline.server.work / 'preview.env'}" in content
        assert f"ReadWritePaths={green} {access.with_name('dailycheck-relay-preview-access.log')}" in content
        assert str(live_env) not in content and str(audit) not in content
        if key == port.UNITS["green"][0]:
            assert "--access-logfile " + str(pipeline._candidate_access_log(promoted=False)) in content
            assert f"BindReadOnlyPaths={SHIPMENT_EXPORT_PROFILE_SOURCE}:{SHIPMENT_EXPORT_WEB_PROFILE}" in content
            assert "--regid=989" in content
            assert "DAILYCHECK_ORDER_CHANGES=${DAILYCHECK_ORDER_CHANGES}" in content
        else:
            assert f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:{SHIPMENT_EXPORT_MCP_PROFILE}" in content
            assert "--regid=990" in content and "--groups=988" in content
            assert "--clear-groups" not in content
            assert str(SHIPMENT_EXPORT_WEB_PROFILE) not in content
            assert "DAILYCHECK_ORDER_CHANGES" not in content
    for key, content in live.items():
        assert f"EnvironmentFile={live_env}" in content
        assert f"Environment=DAILYCHECK_DB_DIR={source}" in content
        assert "Environment=DRY_RUN=false" in content and "--reuid=996" in content
        assert f"ReadWritePaths={source} {external} {access}" in content
        assert str(green) not in content
        assert (str(audit) in content) == (key == port.UNITS["green"][0])
        if key == port.UNITS["green"][0]:
            assert f"BindReadOnlyPaths={SHIPMENT_EXPORT_PROFILE_SOURCE}:{SHIPMENT_EXPORT_WEB_PROFILE}" in content
            assert "--regid=989" in content
        else:
            assert f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:{SHIPMENT_EXPORT_MCP_PROFILE}" in content
            assert "--regid=990" in content and "--groups=988" in content
            assert str(SHIPMENT_EXPORT_WEB_PROFILE) not in content

    assert all("LoadCredential=" not in content for content in (*preview.values(), *live.values()))
    pipeline.policy.python = Path("/usr/bin/python3")
    monkeypatch.setattr(pipeline, "_candidate_routing_proof", lambda: b"synthetic-proof")
    opted_in = dict(pipeline._candidate_units({}, promoted=True))
    assert dict(pipeline._candidate_units({})) == preview
    for unit, content in opted_in.items():
        assert f"LoadCredential={port.ROUTING_PROOF_CREDENTIAL}:{port.ROUTING_PROOF_FILE}" in content
        assert "synthetic-proof" not in content
        assert "DAILYCHECK_MULTI_WAREHOUSE=true" in content
        assert f"DAILYCHECK_DB_DIR={source}" in content
        assert (f"DAILYCHECK_ROUTING_WEB_PORT={port.GREEN_WEB_PORT}" in content) == (
            unit == port.UNITS["green"][1]
        )

    head = "a" * 40
    base = "b" * 40
    pipeline.server.expected = {"head": head, "base": base}
    pipeline.server.runtime_base = base
    pipeline.server.profile = {"mcp_order_changes_releases": [head]}
    monkeypatch.setattr(pipeline, "_candidate_routing_proof", lambda: None)
    approved = dict(pipeline._candidate_units({}, promoted=True))
    mcp_unit = approved[port.UNITS["green"][1]]
    web_unit = approved[port.UNITS["green"][0]]
    assert "DAILYCHECK_ORDER_CHANGES=true /usr/bin/setpriv" in mcp_unit
    assert "DAILYCHECK_ORDER_CHANGES=true /usr/bin/setpriv" not in web_unit
    assert f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:{SHIPMENT_EXPORT_MCP_PROFILE}" in mcp_unit
    assert "--regid=990" in mcp_unit and "--groups=988" in mcp_unit


def test_runtime_observation_binds_candidate_standby_to_promoted_live_identity(tmp_path):
    source, green = tmp_path / "live-source", tmp_path / "isolated-green"
    pipeline = {"source_db": str(source), "green_db": str(green)}
    standby = port._runtime_observation_stage("candidate-standby", pipeline, 996, 993)
    promoted = port._runtime_observation_stage("green", pipeline, 996)
    expected = {"isolated": False, "app_uid": 996, "database": source,
                "dry_run": "false", "audit": None}
    assert standby == expected == promoted
    # Preview UID must not force isolation at observation time.
    assert port._runtime_observation_stage("candidate-standby", pipeline, 996, 996) == expected
    with pytest.raises(ValueError, match="unknown runtime observation role"):
        port._runtime_observation_stage("preview", pipeline, 996, 993)


def test_relay_stage_order_observes_promoted_candidate_before_switch():
    """Installed relay_vps keeps up→verify→promote→(observe)→switch; observe is promoted."""
    from scripts.prod_agent import relay_vps

    assert relay_vps.STAGES == ("up", "verify", "promote", "switch")
    source = Path(relay_vps.__file__).read_text()
    switch_idx = source.index('if stage == "switch" and not self.fixture:')
    observe_idx = source.index('self.observe_green("candidate-standby")', switch_idx)
    stage_idx = source.index("self.stage(stage)", observe_idx)
    assert switch_idx < observe_idx < stage_idx
    pipeline_source = Path(port.__file__).read_text()
    assert "def verify_preview_storage(self):" in pipeline_source
    assert 'isolated = role == "candidate-standby"' not in pipeline_source
    # Negative contract: observation helper never returns preview isolation.
    binding = port._runtime_observation_stage(
        "candidate-standby",
        {"source_db": "/var/lib/dailycheck/db", "green_db": "/var/lib/dailycheck/green-db"},
        1400, 1399)
    assert binding == {
        "isolated": False, "app_uid": 1400,
        "database": Path("/var/lib/dailycheck/db"),
        "dry_run": "false", "audit": None,
    }


def _synthetic_mcp_unit(*, enabled: bool, app_gid=1400, mcp_gid=1402) -> str:
    regid = mcp_gid if enabled else app_gid
    mount = ""
    profile = ""
    groups = "--clear-groups"
    if enabled:
        mount = (f"BindReadOnlyPaths={SHIPMENT_EXPORT_MCP_SOURCE}:"
                 f"{SHIPMENT_EXPORT_MCP_PROFILE}\n")
        profile = f" {SHIPMENT_EXPORT_PROFILE_KEY}={SHIPMENT_EXPORT_MCP_PROFILE}"
        groups = f"--groups={app_gid}"
    return (
        "[Service]\n"
        f"{mount}"
        f"ExecStart=/usr/bin/env -i PATH=/usr/bin{profile} "
        f"/usr/bin/setpriv --reuid=1450 --regid={regid} {groups} "
        "/usr/bin/python3 -B -m mcp_server\n"
    )


def test_observe_mcp_projection_distinguishes_legacy_and_enabled_baselines(
        tmp_path, monkeypatch):
    enabled = {
        SHIPMENT_EXPORT_PROFILE_KEY: str(SHIPMENT_EXPORT_WEB_PROFILE),
        SHIPMENT_EXPORT_MCP_KEY: "true",
        SHIPMENT_EXPORT_MCP_GID_KEY: "1402",
    }
    disabled = {
        SHIPMENT_EXPORT_PROFILE_KEY: str(SHIPMENT_EXPORT_WEB_PROFILE),
        SHIPMENT_EXPORT_MCP_KEY: "false",
    }
    monkeypatch.setattr(port, "shipment_export_web_gid", lambda *_a, **_kw: 1401)
    monkeypatch.setattr(port, "protected_path", lambda path, *_a, **_kw: Path(path))
    monkeypatch.setattr(port, "read_protected",
                        lambda path, *_a, **_kw: Path(path).read_bytes())
    units = tmp_path / "units"
    units.mkdir()
    pipeline = {"unit_directory": str(units), "app_gid": 1400}
    legacy = _synthetic_mcp_unit(enabled=False)
    projected = _synthetic_mcp_unit(enabled=True)
    for color in ("blue", "green"):
        (units / port.UNITS[color][1]).write_text(legacy)

    # First enable / rollback to legacy blue: env may be on, installed baseline is not.
    for role in ("previous", "standby", "blue"):
        assert port._protected_baseline_mcp_projection("blue", enabled, 1400, pipeline) is False
        assert port._observe_mcp_projection(role, enabled, baseline_mcp_projection=False) is False
        gids, *_rest = port._expected_runtime_gids(
            "blue", role, enabled, 1400, baseline_mcp_projection=False)
        assert gids == {port.UNITS["blue"][0]: 1401, port.UNITS["blue"][1]: 1400}

    # Subsequent release / rollback onto an already-enabled baseline.
    for color in ("blue", "green"):
        (units / port.UNITS[color][1]).write_text(projected)
        assert port._protected_baseline_mcp_projection(color, enabled, 1400, pipeline) is True
    for role in ("previous", "standby", "blue"):
        assert port._observe_mcp_projection(role, enabled, baseline_mcp_projection=True) is True
        gids, _web, mcp_gid, mcp_on = port._expected_runtime_gids(
            "blue", role, enabled, 1400, baseline_mcp_projection=True)
        assert mcp_on is True and mcp_gid == 1402
        assert gids == {port.UNITS["blue"][0]: 1401, port.UNITS["blue"][1]: 1402}
    gids, *_rest = port._expected_runtime_gids(
        "green", "previous", enabled, 1400, baseline_mcp_projection=True)
    assert gids == {port.UNITS["green"][0]: 1401, port.UNITS["green"][1]: 1402}

    # Candidate green always follows approved opt-in; default-off stays closed.
    for role in ("candidate-standby", "green"):
        assert port._observe_mcp_projection(role, enabled) is True
        assert port._observe_mcp_projection(role, disabled) is False
        assert port._observe_mcp_projection(role, {}) is False
        gids, _web, mcp_gid, mcp_on = port._expected_runtime_gids("green", role, enabled, 1400)
        assert mcp_on is True and mcp_gid == 1402
        assert gids == {port.UNITS["green"][0]: 1401, port.UNITS["green"][1]: 1402}
    assert port._protected_baseline_mcp_projection("blue", disabled, 1400, pipeline) is False

    incomplete = projected.replace("--regid=1402", "--regid=1400")
    (units / port.UNITS["blue"][1]).write_text(incomplete)
    with pytest.raises(ValueError, match="incomplete"):
        port._protected_baseline_mcp_projection("blue", enabled, 1400, pipeline)
    missing_lock_group = projected.replace("--groups=1400", "--clear-groups")
    (units / port.UNITS["blue"][1]).write_text(missing_lock_group)
    with pytest.raises(ValueError, match="incomplete"):
        port._protected_baseline_mcp_projection("blue", enabled, 1400, pipeline)


def test_order_changes_and_shipment_projection_coexist_across_release_stages():
    """Keep MCP order-change approval and shipment projection across first/next/rollback."""
    head = "a641049fd1aadaee341e4bc0b2aceab1aa8f1d14"
    base = "095b8a0d24c3764553fe99ac767a83be097f8101"
    next_head = "c" * 40
    enabled = {
        SHIPMENT_EXPORT_PROFILE_KEY: str(SHIPMENT_EXPORT_WEB_PROFILE),
        SHIPMENT_EXPORT_MCP_KEY: "true",
        SHIPMENT_EXPORT_MCP_GID_KEY: "1402",
        "DAILYCHECK_ORDER_CHANGES": "true",
    }

    # First enable: shipment env on / legacy baseline off; order-changes approved for head.
    first = SimpleNamespace(
        expected={"head": head, "base": base},
        runtime_base=base,
        profile={"mcp_order_changes_releases": [head]},
    )
    assert port._mcp_order_changes_enabled(first) is True
    assert port._mcp_order_changes_enabled(first, head) is True
    assert port._mcp_order_changes_enabled(first, base) is False
    assert port._observe_mcp_projection("blue", enabled, baseline_mcp_projection=False) is False
    assert port._observe_mcp_projection("green", enabled) is True
    port._verify_mcp_order_changes([b"DAILYCHECK_ORDER_CHANGES=true"], True)
    port._verify_mcp_order_changes([], False)

    # Next release: both head and serving baseline stay on the approved table.
    nxt = SimpleNamespace(
        expected={"head": next_head, "base": head},
        runtime_base=head,
        profile={"mcp_order_changes_releases": [next_head, head]},
    )
    assert port._mcp_order_changes_enabled(nxt) is True
    assert port._mcp_order_changes_enabled(nxt, head) is True
    assert port._observe_mcp_projection(
        "blue", enabled, baseline_mcp_projection=True) is True
    assert port._observe_mcp_projection("candidate-standby", enabled) is True

    # Rollback onto approved runtime_base keeps order-changes; shipment follows baseline.
    rollback = SimpleNamespace(
        expected={"head": next_head, "base": head},
        runtime_base=head,
        profile={"mcp_order_changes_releases": [head]},
    )
    assert port._mcp_order_changes_enabled(rollback, head) is True
    assert port._mcp_order_changes_enabled(rollback, next_head) is False
    assert port._observe_mcp_projection(
        "previous", enabled, baseline_mcp_projection=True) is True
    with pytest.raises(ValueError, match="runtime MCP order change input mismatch"):
        port._verify_mcp_order_changes([], True)
    with pytest.raises(ValueError, match="invalid protected MCP order change releases"):
        port._mcp_order_changes_enabled(SimpleNamespace(
            expected={"head": head, "base": base}, runtime_base=base,
            profile={"mcp_order_changes_releases": ["d" * 40]},
        ))


def test_baseline_units_and_observer_agree_for_enabled_and_legacy_baselines(
        tmp_path, monkeypatch):
    """Renderer + observer: first enable stays legacy; enabled baseline keeps projection."""
    from scripts.prod_agent import native_prepare

    root = tmp_path
    units = root / "units"
    units.mkdir()
    plan = SimpleNamespace(
        release_root=root / "releases",
        baseline=SimpleNamespace(public_sha="synthetic-upgraded"),
        private_paths=[root / "control"],
        app_environment_file=root / "application.env",
        app_uid=1450, app_gid=1400, unit_directory=units,
        source_db=root / "source-db", green_db=root / "candidate-db",
        source_db_device=1, source_db_inode=2,
        blue_access_log=root / "blue.log", green_access_log=root / "green.log",
        app_python=Path("/usr/bin/python3"),
        python=Path("/usr/bin/python3"),
    )
    rows = [
        "DAILYCHECK_SECRET_KEY=" + "A" * 40,
        "DAILYCHECK_MCP_TOKEN=" + "B" * 40,
        f"{SHIPMENT_EXPORT_PROFILE_KEY}='{SHIPMENT_EXPORT_WEB_PROFILE}'",
        f"{SHIPMENT_EXPORT_MCP_KEY}='true'",
        f"{SHIPMENT_EXPORT_MCP_GID_KEY}='1402'",
    ]
    environment_bytes = ("\n".join(rows) + "\n").encode()
    environment = port.parse_application_environment(environment_bytes)
    monkeypatch.setattr(native_prepare, "read_protected",
                        lambda *_a, **_kw: environment_bytes)
    monkeypatch.setattr(native_prepare, "shipment_export_web_gid", lambda *_a, **_kw: 1401)
    monkeypatch.setattr(port, "shipment_export_web_gid", lambda *_a, **_kw: 1401)
    monkeypatch.setattr(port, "protected_path", lambda path, *_a, **_kw: Path(path))
    monkeypatch.setattr(port, "read_protected",
                        lambda path, *_a, **_kw: Path(path).read_bytes())

    rendered = {unit["name"]: unit["content"] for unit in native_prepare._baseline_units(plan)}
    blue_mcp = port.UNITS["blue"][1]
    green_mcp = port.UNITS["green"][1]
    for unit in (blue_mcp, green_mcp):
        assert str(SHIPMENT_EXPORT_MCP_PROFILE) in rendered[unit]
        assert "--regid=1402" in rendered[unit]
        assert "--groups=1400" in rendered[unit]
        assert "--clear-groups" not in rendered[unit]
        (units / unit).write_text(_synthetic_mcp_unit(enabled=False))

    # First enable: installed baseline still Web-only while renderer already emits projection.
    for color, role, unit in (
        ("blue", "previous", blue_mcp), ("blue", "standby", blue_mcp),
        ("blue", "blue", blue_mcp), ("green", "previous", green_mcp),
    ):
        assert port._protected_baseline_mcp_projection(
            color, environment, 1400, {"unit_directory": str(units)}) is False
        expected, *_rest = port._expected_runtime_gids(
            color, role, environment, 1400, baseline_mcp_projection=False)
        assert expected[unit] == 1400

    # Subsequent release / rollback: install the enabled baseline fingerprint.
    for unit in (blue_mcp, green_mcp):
        (units / unit).write_text(rendered[unit])
    for color, role, unit in (
        ("blue", "previous", blue_mcp), ("blue", "standby", blue_mcp),
        ("blue", "blue", blue_mcp), ("green", "previous", green_mcp),
    ):
        assert port._protected_baseline_mcp_projection(
            color, environment, 1400, {"unit_directory": str(units)}) is True
        expected, *_rest = port._expected_runtime_gids(
            color, role, environment, 1400, baseline_mcp_projection=True)
        assert expected[unit] == 1402
    candidate, *_rest = port._expected_runtime_gids(
        "green", "candidate-standby", environment, 1400)
    assert candidate[green_mcp] == 1402


def test_relay_requires_the_confirmed_blue_runtime_before_stopping_green(monkeypatch):
    pipeline = object.__new__(port.RelayPipeline)
    calls = []
    state = {}
    standby = {"sha": "base", "route": "blue", "identity": "expected"}
    actual = {**standby, "identity": "different"}
    pipeline.server = SimpleNamespace(
        state=lambda: state,
        owned=lambda record: ({"rollback_runtime": standby}, None),
        runtime=lambda role: calls.append(role) or actual,
    )
    monkeypatch.setattr(pipeline, "_stop_green", lambda: calls.append("stop green"))
    with pytest.raises(ValueError, match="confirmed Web and MCP traffic"):
        pipeline._stop_green_on_blue()
    assert calls == ["blue"]
    actual.update(standby)
    pipeline._stop_green_on_blue()
    assert calls == ["blue", "blue", "stop green"]


APP = r"""
import http.server, os, sys
port, mcp, logfile = int(sys.argv[1]), sys.argv[2] == 'mcp', sys.argv[3]
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with open(logfile, 'a') as log:
            log.write(self.path + '\n')
        status = 200
        if mcp and self.headers.get('Authorization') != 'Bearer ' + os.environ['TOKEN']:
            status = 401
        self.send_response(status)
        self.end_headers()
    def log_message(self, *_):
        pass
http.server.HTTPServer(('127.0.0.1', port), Handler).serve_forever()
"""


@pytest.mark.skipif(os.environ.get("DAILYCHECK_RELAY_SSH_INTEGRATION") != "1",
                    reason="requires the isolated Linux/root relay lane")
def test_live_route_real_proc_and_http(monkeypatch):
    assert sys.platform == "linux" and os.geteuid() == 0
    assert offline()
    with tempfile.TemporaryDirectory(prefix="relay-live-", dir="/var/lib") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        exercise_live_route(monkeypatch, root)


def exercise_live_route(monkeypatch, root):
    _ensure_unix_user("dc-relay-app", UID, GID)
    _ensure_unix_user(PREVIEW_NAME, PREVIEW_UID, GID)
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "--template=")
    for name in ("base", "head"):
        (repo / "version").write_text(name)
        git(repo, "add", "version")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", name)
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    base = git(repo, "rev-parse", "HEAD^").decode().strip()
    release_root = root / "releases"
    release_root.mkdir()
    release = release_root / head
    baseline = release_root / base
    for sha, dest in ((head, release), (base, baseline)):
        tree, entries = literal_tree(repo, sha)
        write_literal_release(repo, sha, tree, dest, entries)
    tree = literal_tree(repo, head)[0]
    db = root / "db"
    (db / "warehouses").mkdir(parents=True)
    for path in (db / "master.db", db / "warehouses/store.db"):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE fixture(id INTEGER PRIMARY KEY)")
        os.chown(path, UID, GID)
        path.chmod(0o600)
    for directory in (db, db / "warehouses"):
        os.chown(directory, UID, GID)
        directory.chmod(0o700)
    external = root / "external" / "store.db"
    external.parent.mkdir()
    (db / "warehouses/store.db").rename(external)
    link = db / "warehouses/store.db"
    link.symlink_to(external)
    registration = {link.name: str(external)}
    green_db = root / "green-db"
    shutil.copytree(db, green_db, symlinks=True)
    green_link = green_db / "warehouses" / "store.db"
    if green_link.is_symlink() or green_link.exists():
        green_link.unlink()
    shutil.copy2(external, green_link)
    for path in [green_db, *green_db.rglob("*")]:
        if path.is_symlink():
            continue
        os.chown(path, PREVIEW_UID, GID)
        if path.is_dir():
            path.chmod(0o700)
        else:
            path.chmod(0o600)
    preview_audit = green_db / ".preview-admin-audit.log"
    preview_audit.touch(mode=0o600)
    os.chown(preview_audit, PREVIEW_UID, GID)
    units_dir = root / "units"
    units_dir.mkdir()
    os.chown(units_dir, 0, 0)
    units_dir.chmod(0o755)
    preview_units = {
        port.UNITS["green"][0]: "[Service]\n# approved preview web\n",
        port.UNITS["green"][1]: "[Service]\n# approved preview mcp\n",
    }
    live_units = {
        port.UNITS["green"][0]: "[Service]\n# approved live web\n",
        port.UNITS["green"][1]: "[Service]\n# approved live mcp\n",
    }

    def install_units(mapping):
        for name, content in mapping.items():
            path = units_dir / name
            path.write_text(content)
            os.chown(path, 0, 0)
            path.chmod(0o644)

    class StubRelay:
        def __init__(self, server):
            self.server = server

        def _owned(self, candidate=None):
            return {}

        def _candidate_units(self, candidate, *, promoted=False):
            return (live_units if promoted else preview_units).items()

    monkeypatch.setattr(port, "RelayPipeline", StubRelay)
    config = root / "nginx.conf"
    blue = (ROOT / "scripts/blue_green/nginx-site.conf").read_text()
    green = blue.replace("weight=100;", "TMP;").replace("down;", "weight=100;").replace("TMP;", "down;")
    config.write_text(blue)
    env = root / "application.env"
    env.write_text("DAILYCHECK_SECRET_KEY=" + "k" * 32 + "\nDAILYCHECK_MCP_TOKEN=" + TOKEN + "\n")
    env.chmod(0o600)
    log = {unit: root / (unit + ".log") for pair in port.UNITS.values() for unit in pair}
    for file in log.values():
        file.touch(mode=0o600)
        os.chown(file, UID, GID)
    audit = root / "audit" / "admin_audit.log"
    audit.parent.mkdir()
    audit.touch(mode=0o600)
    os.chown(audit, UID, GID)
    server = object.__new__(Server)
    server.fixture = None
    server.directory = root / "state"
    server.directory.mkdir(mode=0o700)
    server.seed = repo
    server.authority = ROOT
    server.expected = {"head": head, "base": base, "tree": tree}
    server.profile = {"control_python": sys.executable, "app_uid": UID,
                      "verification_uid": PREVIEW_UID,
                      "baseline_blue": str(baseline), "baseline_green": str(baseline),
                      "release_root": str(release_root), "admin_audit_log": str(audit),
                      "source_db_identity": port.database_identity(db, registration),
                      "external_warehouse_dbs": registration,
                      "pipeline": {"source_db": str(db), "green_db": str(green_db),
                                   "app_gid": GID, "nginx_conf": str(config),
                                   "app_environment_file": str(env),
                                   "unit_directory": str(units_dir),
                                   "blue_access_log": str(log[port.UNITS["blue"][0]]),
                                   "green_access_log": str(log[port.UNITS["green"][0]])}}
    monkeypatch.setattr(port.Policy, "location", lambda self, key: repo if key == "repo" else release_root)
    monkeypatch.setattr(server, "state", lambda: {"worker_relay": {"journal": [
        {"stage": "switch", "started_at": int(time.time()) - 1}]}})
    processes, override = {}, {}
    real_output = subprocess.check_output
    real_run = subprocess.run
    journal_error = {}

    def system_output(argv, **kwargs):
        if argv[0] == "/usr/bin/systemctl":
            unit = argv[2]
            proc, cwd = processes[unit]
            cgroup = Path("/proc", str(proc.pid), "cgroup").read_text().splitlines()[0].split(":", 2)[2]
            fields = {"Id": unit, "LoadState": "loaded", "ActiveState": "active",
                      "SubState": "running", "MainPID": proc.pid, "WorkingDirectory": cwd,
                      "ControlGroup": cgroup, "NoNewPrivileges": "yes"}
            fields.update(override.get(unit, {}))
            return "".join(f"{k}={v}\n" for k, v in fields.items())
        return real_output(argv, **kwargs)

    def journal_output(argv, **kwargs):
        if argv[0] == "/usr/bin/journalctl":
            unit = argv[3]
            return subprocess.CompletedProcess(argv, 0, log[unit].read_bytes(),
                                               journal_error.get(unit, b""))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", system_output)
    monkeypatch.setattr(subprocess, "run", journal_output)
    force_route = {}
    suppress_landing = set()

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            role = "mcp" if self.path.startswith("/api/mcp/") else "app"
            color = force_route.get(role) or port._route(config.read_text())
            index = int(role == "mcp")
            target = {"blue": (8090, 5100), "green": (8091, 5101)}[color][index]
            connection = http.client.HTTPConnection("127.0.0.1", target, timeout=3)
            try:
                headers = {"Authorization": self.headers["Authorization"]} if self.headers.get("Authorization") else {}
                path = self.path.split("?")[0] if role in suppress_landing else self.path
                connection.request("GET", path, headers=headers)
                response = connection.getresponse()
                self.send_response(response.status)
                self.end_headers()
                self.wfile.write(response.read())
            finally:
                connection.close()

        def log_message(self, *_):
            pass

    class Endpoint(http.server.HTTPServer):
        allow_reuse_address = True

    def stop(unit):
        process, _ = processes.pop(unit)
        process.terminate()
        process.wait(timeout=5)

    def launch(color, role, cwd, *, user=UID, group=GID, dry="false", mode="production",
               data=db, token=TOKEN, audit_path=None):
        index = int(role == "mcp")
        unit = port.UNITS[color][index]
        if unit in processes:
            stop(unit)
        number = ((8090, 5100) if color == "blue" else (8091, 5101))[index]
        args = ["/usr/bin/setpriv", f"--reuid={user}", f"--regid={group}", "--clear-groups",
                "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all",
                "--no-new-privs", sys.executable, "-I", "-B", "-c", APP,
                str(number), role, str(log[unit])]
        env = {"DAILYCHECK_ENV": mode, "DRY_RUN": dry, "DAILYCHECK_DB_DIR": str(data), "TOKEN": token}
        if color == "green" and role == "app" and cwd == release and audit_path is not None:
            env["DAILYCHECK_ADMIN_AUDIT_LOG"] = str(audit_path)
        child = subprocess.Popen(args, env=env, cwd=cwd)
        processes[unit] = child, cwd
        end = time.monotonic() + 5
        while time.monotonic() < end and child.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", number), timeout=.1):
                    return
            except OSError:
                time.sleep(.05)
        pytest.fail(f"fixture process failed to listen on {number}")

    def launch_preview_green():
        install_units(preview_units)
        for unit in port.UNITS["green"]:
            os.chown(log[unit], PREVIEW_UID, GID)
        launch("green", "app", release, user=PREVIEW_UID, dry="true", data=green_db,
               audit_path=preview_audit)
        launch("green", "mcp", release, user=PREVIEW_UID, dry="true", data=green_db)

    def launch_live_green(**app_changes):
        install_units(live_units)
        for unit in port.UNITS["green"]:
            os.chown(log[unit], UID, GID)
        cwd = app_changes.pop("cwd", release)
        opts = {"user": UID, "dry": "false", "data": db, "audit_path": audit}
        opts.update(app_changes)
        launch("green", "app", cwd, **opts)
        if not any(key in app_changes for key in ("user", "dry", "data", "mode", "audit_path")):
            launch("green", "mcp", release, user=UID, dry="false", data=db)

    with Endpoint(("127.0.0.1", 8080), Proxy) as endpoint:
        server_thread = threading.Thread(target=endpoint.serve_forever, daemon=True)
        server_thread.start()
        try:
            install_units({
                port.UNITS["blue"][0]: "[Service]\n# baseline blue web\n",
                port.UNITS["blue"][1]: "[Service]\n# baseline blue mcp\n",
            })
            launch("blue", "app", baseline)
            launch("blue", "mcp", baseline)
            launch("green", "app", baseline)
            launch("green", "mcp", baseline)
            ledger = server.directory / "state.json"
            ledger.write_bytes(b'{"generation":20,"last_attempt":{"pr":43},"lock":null}')
            before = ledger.read_bytes(), tuple(server.directory.iterdir())
            prior = server.runtime("previous")
            assert prior == server.runtime("standby") == server.runtime("blue")
            assert prior["route"] == "blue" and prior["sha"] == base
            config.write_text(green)
            assert server.runtime("previous")["sha"] == base
            assert server.runtime("standby") == prior
            assert before == (ledger.read_bytes(), tuple(server.directory.iterdir()))
            config.write_text(blue)
            # Negative: an isolated preview child is not the post-promote standby scene.
            launch_preview_green()
            with pytest.raises(StageFailure, match="observation read failed"):
                server.observe_green("candidate-standby")
            # Positive: after promote, candidate-standby proves blue traffic + live green.
            launch_live_green()
            standby = server.observe_green("candidate-standby")
            assert standby["sha"] == head and standby["route"] == "green"
            assert port._route(config.read_text()) == "blue"
            install_units(preview_units)
            with pytest.raises(ValueError, match="runtime unit differs"):
                server.runtime("candidate-standby")
            install_units(live_units)
            config.write_text(green)
            with pytest.raises(ValueError, match="candidate standby requires blue traffic"):
                server.runtime("candidate-standby")
            config.write_text(blue)
            real_statvfs = os.statvfs

            def readonly_external(path):
                text = str(path)
                markers = (str(external), str(external.parent))
                if text in markers or any(text.endswith("/root" + marker) for marker in markers):
                    return SimpleNamespace(f_flag=os.ST_RDONLY)
                return real_statvfs(path)

            with monkeypatch.context() as patch:
                patch.setattr(os, "statvfs", readonly_external)
                with pytest.raises(StageFailure, match="observation read failed") as failure:
                    server.observe_green("candidate-standby")
                assert "external warehouse mount is read-only" in str(failure.value.__cause__)
                assert port._route(config.read_text()) == "blue"
            # Promoted green keeps the existing admin-audit overlap rejection after switch.
            launch_live_green()
            config.write_text(green)
            server.profile["admin_audit_log"] = str(release / audit.name)
            with pytest.raises(ValueError, match="overlaps a protected or data domain"):
                server.runtime("green")
            server.profile["admin_audit_log"] = str(audit)
            observed = server.observe_green()
            assert observed == server.observe_green()
            assert observed["sha"] == standby["sha"] == head
            assert observed["route"] == "green" and standby["route"] == "green"
            green_unit = port.UNITS["green"][0]
            for fields, reason in (
                ({"ActiveState": "inactive", "MainPID": 0}, "not running"),
                ({"ActiveState": "failed", "SubState": "failed"}, "not running"),
                ({"Id": "dailycheck-app.service"}, "canonical unit"),
                ({"WorkingDirectory": baseline}, "checkout mismatch"),
            ):
                override[green_unit] = fields
                with pytest.raises(ValueError, match=reason):
                    server.runtime("green")
            override.clear()
            for changes, reason in (
                ({"user": 0}, "UID"),
                ({"group": 0}, "GID"),
                ({"cwd": baseline}, "exact protected release"),
                ({"dry": "true"}, "approved write route"),
                ({"mode": "development"}, "approved write route"),
                ({"data": root}, "approved write route"),
                ({"audit_path": root / "wrong.log"}, "approved write route"),
            ):
                launch_live_green(**changes)
                with pytest.raises(ValueError, match=reason):
                    server.runtime("green")
            launch_live_green()
            with pytest.raises(ValueError, match="routes diverged"):
                port._route(green.replace("5100 down;", "5100 weight=100;")
                            .replace("5101 weight=100;", "5101 down;"))
            with pytest.raises(ValueError, match="unexpected upstream"):
                port._route(green.replace("server 127.0.0.1:8090 down;",
                                          "server 127.0.0.1:8090 down; server example.invalid;"))
            config.write_text(blue)
            with pytest.raises(StageFailure):
                server.observe_green()
            config.write_text(green)
            force_route["mcp"] = "blue"
            with pytest.raises(ValueError, match="MCP route landing"):
                server.runtime("green")
            force_route.clear()
            suppress_landing.add("app")
            with pytest.raises(ValueError, match="public route landing"):
                server.runtime("green")
            suppress_landing.clear()
            launch("green", "mcp", release, token="wrong")
            with pytest.raises(ValueError, match="direct app/MCP health"):
                server.runtime("green")
            launch("green", "mcp", release)
            assert server.observe_green() != observed  # a restart breaks continuity
            journal_error[green_unit] = b"journal access denied"
            with pytest.raises(ValueError, match="journal unavailable"):
                server.runtime("green")
            journal_error.clear()
            log[green_unit].write_bytes(b"[dry_run] BLOCKED\n" + b"line\n" * 5000)
            with pytest.raises(ValueError, match="journal window overflow"):
                server.runtime("green")
            log[green_unit].write_bytes(b"[dry_run] BLOCKED\n")
            with pytest.raises(ValueError, match="live writes blocked"):
                server.runtime("green")
            log[green_unit].write_bytes(b"")
            link.unlink()
            link.symlink_to(db / "master.db")
            with pytest.raises(ValueError, match="warehouse target changed"):
                server.runtime("green")
            link.unlink()
            link.symlink_to(external)
            duplicate = db / "warehouses/duplicate.db"
            os.link(external, duplicate)
            with pytest.raises(ValueError, match="duplicate physical database"):
                server.runtime("green")
            duplicate.unlink()
            external.rename(external.with_suffix(".old"))
            external.touch()
            with pytest.raises(ValueError, match="DB identity changed"):
                server.runtime("green")
        finally:
            endpoint.shutdown()
            server_thread.join(timeout=5)
            for unit in list(processes):
                stop(unit)
