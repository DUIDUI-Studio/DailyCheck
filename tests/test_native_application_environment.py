"""Behavioral contract for the protected application EnvironmentFile boundary.

The synthetic file below is the only credential-shaped data in this module.
Values are quoted into the unit's fixed ``env -i`` word list as ``${KEY}``
references, which systemd expands to exactly one argument (including embedded
whitespace and punctuation); absence removes the word entirely so application
source defaults are preserved.  App units receive the full measured business
projection; MCP units receive only the six observed WMS keys.  The macOS child
observation executes the real ``env -i``/lower-process boundary with setpriv
removed; it does not claim that a local fixture ran systemd itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.prod_agent import native_prepare
from scripts.prod_agent.native_pipeline import (
    APP_APPLICATION_KEYS,
    APPLICATION_CREDENTIAL_KEYS,
    MCP_APPLICATION_KEYS,
    OPTIONAL_APPLICATION_KEYS,
    REQUIRED_APPLICATION_KEYS,
    SHIPMENT_EXPORT_MCP_GID_KEY,
    SHIPMENT_EXPORT_MCP_KEY,
    SHIPMENT_EXPORT_PROFILE_KEY,
    WMS_APPLICATION_KEYS,
    ProtectedPipeline,
    ensure_shipment_export_mcp_projection,
    parse_application_environment,
    render_unit,
    shipment_export_mcp_gid,
    shipment_export_web_gid,
    validate_application_environment,
)

SECRET = "s" * 40
TOKEN = "t" * 40
APP_ONLY_KEYS = tuple(key for key in APP_APPLICATION_KEYS if key not in MCP_APPLICATION_KEYS)
SYNTHETIC = {
    "DAILYCHECK_MULTI_WAREHOUSE": "1",
    "DAILYCHECK_ORDER_CHANGES": "true",
    "DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH": "/run/dailycheck-web/shipment_export_profile.json",
    "DAILYCHECK_WMS_HOST": "wms.internal",
    "DAILYCHECK_WMS_PORT": "1433",
    "DAILYCHECK_WMS_USER": "dc_reader",
    "DAILYCHECK_WMS_PASSWORD": "p@ss w0rd!#%&*()_+[]{};:,.<>?/|~`",
    "DAILYCHECK_WMS_DATABASE": "DailyCheck",
    "DAILYCHECK_WMS_CUSTOMER_ID": "42",
    "FEEDBACK_GITEA_TOKEN": "gitea-issue-token_0123456789abcdef",
    "FEEDBACK_LLM_API_KEY": "sk-feedback-llm_0123456789abcdef",
    "FEEDBACK_LLM_BASE_URL": "https://llm.example.invalid/api/v1?region=cn&mode=fast",
    "FEEDBACK_LLM_MODEL": "MiniMax-M3.1-Flash",
    "WECOM_FEEDBACK_WEBHOOK":
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=00000000-aaaa-bbbb-cccc-111111111111",
    "WECOM_STORE_ORDER_WEBHOOK":
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=22222222-dddd-eeee-ffff-333333333333",
}
CONTROL_ENVIRONMENT = ("PATH", "PYTHONPATH", "PYTHONHOME", "LD_PRELOAD", "BASH_ENV",
                       "GITHUB_TOKEN", "GITEA_TOKEN", "DAILYCHECK_GITEA_TOKEN",
                       "DAILYCHECK_APP_PRIVATE_KEY", "DAILYCHECK_DEPLOY_ATTEMPT",
                       "DC_NATIVE_POLICY", "LLM_API_KEY", "PUBLIC_BASE_URL",
                       "FEEDBACK_GITHUB_TOKEN", "DAILYCHECK_WMS_TDS_VERSION")
NON_LF_RECORD_SEPARATORS = {"CR": b"\r", "VT": b"\x0b", "FF": b"\x0c",
                            "FS": b"\x1c", "GS": b"\x1d", "RS": b"\x1e"}


def environment_bytes(optional: dict[str, str] | None = None, *,
                      required: bool = True) -> bytes:
    selected = SYNTHETIC if optional is None else optional
    lines = []
    if required:
        lines.extend((f"DAILYCHECK_SECRET_KEY={SECRET}", f"DAILYCHECK_MCP_TOKEN={TOKEN}"))
    lines.extend(f"{key}='{value}'" for key, value in selected.items())
    return ("\n".join(lines) + "\n").encode("ascii")


def test_lf_and_crlf_records_are_supported():
    lf = environment_bytes()
    crlf = lf.replace(b"\n", b"\r\n")
    assert parse_application_environment(lf) == parse_application_environment(crlf)
    assert validate_application_environment(crlf, mcp_health_token=TOKEN,
                                            read_token="r" * 40)["DAILYCHECK_WMS_PASSWORD"] == \
        SYNTHETIC["DAILYCHECK_WMS_PASSWORD"]


@pytest.mark.parametrize("separator", NON_LF_RECORD_SEPARATORS.values(),
                         ids=NON_LF_RECORD_SEPARATORS)
def test_non_lf_record_separators_are_denied_between_and_within(separator):
    valid = environment_bytes()
    broken = valid.replace(b"DAILYCHECK_WMS_USER='dc_reader'\nDAILYCHECK_WMS_PASSWORD=",
                           b"DAILYCHECK_WMS_USER='dc_reader'" + separator
                           + b"DAILYCHECK_WMS_PASSWORD=")
    assert not any(line.startswith(b"DAILYCHECK_WMS_PASSWORD=") for line in broken.split(b"\n"))
    with pytest.raises(ValueError) as raised:
        parse_application_environment(broken)
    assert SYNTHETIC["DAILYCHECK_WMS_PASSWORD"] not in str(raised.value)
    with pytest.raises(ValueError):
        validate_application_environment(broken, mcp_health_token=TOKEN,
                                         read_token="r" * 40)
    within = environment_bytes({**SYNTHETIC, "DAILYCHECK_WMS_PASSWORD":
                                "synthetic" + separator.decode("ascii") + "pass"})
    with pytest.raises(ValueError):
        parse_application_environment(within)


def _render(*, role: str = "app", optional: tuple[str, ...] | None = None,
            shipment_export_mcp: bool = False) -> str:
    selected = (APP_APPLICATION_KEYS if role == "app" else WMS_APPLICATION_KEYS)
    if role == "mcp" and shipment_export_mcp:
        selected = (*selected, SHIPMENT_EXPORT_PROFILE_KEY)
    return render_unit(
        description="contract fixture", working_directory="/opt/release",
        environment_file="/etc/dailycheck-native/application.env",
        environment_lines=[("PATH", "/usr/bin:/bin"), ("PYTHONDONTWRITEBYTECODE", "1"),
                           ("DAILYCHECK_ENV", "production"), ("DRY_RUN", "true"),
                           ("DAILYCHECK_DB_DIR", "/var/lib/dailycheck-green")],
        read_write_paths="/var/lib/dailycheck-green", inaccessible_paths="/etc/dailycheck-native",
        module="dailycheck", python="/opt/app/bin/python3", app_uid=996,
        app_gid=990 if role == "mcp" and shipment_export_mcp else 988,
        application_role=role,
        application_inputs=selected if optional is None else optional,
        shipment_export_mcp=shipment_export_mcp,
        shipment_export_mcp_gid=990 if role == "mcp" and shipment_export_mcp else None,
        shipment_export_lock_gid=988 if role == "mcp" and shipment_export_mcp else None,
    )


def _execstart_assignments(unit: str, application_environment: bytes | None = None) -> dict[str, str]:
    """Expand the fixed ``env -i`` word list per documented systemd semantics.

    ``${FOO}`` is replaced by the exact value as one argument and by an empty
    string when unset; it is never word-split and the value is never re-parsed
    as shell syntax.  This emulates the documented contract, not systemd.
    """
    line = next(item for item in unit.splitlines() if item.startswith("ExecStart="))
    prefix = "ExecStart=/usr/bin/env -i "
    assert line.startswith(prefix) and " /usr/bin/setpriv " in line
    words = line[len(prefix):].split(" /usr/bin/setpriv ", 1)[0].split(" ")
    environment = {row.split("=", 1)[0]: row.split("=", 1)[1]
                   for row in unit.splitlines()
                   if row.startswith("Environment=") and "${" not in row}
    environment.update(parse_application_environment(
        environment_bytes() if application_environment is None else application_environment))
    expanded = {}
    for word in words:
        value = re.sub(r"\$\{([A-Z_]+)\}",
                       lambda match: environment.get(match.group(1), ""), word)
        key, separator, item = value.partition("=")
        assert separator
        expanded[key] = item
        environment[key] = item
    return expanded


def _portable_lower(monkeypatch, tmp_path):
    port = object.__new__(ProtectedPipeline)
    port.policy = SimpleNamespace(value={"app_uid": os.geteuid()})
    port.value = {"app_gid": os.getegid()}
    port.python = Path(sys.executable)
    monkeypatch.setattr(port, "_owned", lambda: object())
    monkeypatch.setattr(port, "_release", lambda _candidate: tmp_path)
    original = subprocess.Popen

    def portable(command, **kwargs):
        # Keep the real cwd/env/close_fds/stdio contract; only the unavailable
        # Linux identity helper is removed.  No production constructor allows it.
        return original(command[command.index(str(sys.executable)):], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", portable)
    return port


def _observe_lower(monkeypatch, tmp_path, unit: str) -> dict:
    port = _portable_lower(monkeypatch, tmp_path)
    fd = os.open(tmp_path / "control", os.O_CREAT | os.O_WRONLY, 0o600)
    monkeypatch.setenv("SIGNING_TOKEN", "control-only")
    monkeypatch.setenv("DAILYCHECK_DEPLOY_ATTEMPT", "control-only")
    try:
        code = ("import json,os; "
                f"print(json.dumps({{'env':dict(os.environ),"
                f"'fence':os.path.exists('/dev/fd/{fd}')}}))")
        result = port._lower(["-c", code], db=tmp_path / "db", scratch=tmp_path,
                             extra=_execstart_assignments(unit))
    finally:
        os.close(fd)
    assert result.returncode == 0
    observed = json.loads(result.stdout)
    assert observed["fence"] is False
    assert not {"SIGNING_TOKEN", "DAILYCHECK_DEPLOY_ATTEMPT"} & observed["env"].keys()
    return observed["env"]


def test_original_two_key_file_still_parses():
    values = parse_application_environment(environment_bytes(optional={}))
    assert values == {"DAILYCHECK_SECRET_KEY": SECRET, "DAILYCHECK_MCP_TOKEN": TOKEN}


def test_complete_file_preserves_values_verbatim():
    values = parse_application_environment(environment_bytes())
    assert values["DAILYCHECK_SECRET_KEY"] == SECRET
    assert values["DAILYCHECK_MCP_TOKEN"] == TOKEN
    assert {key: values[key] for key in OPTIONAL_APPLICATION_KEYS} == SYNTHETIC


def test_app_render_propagates_only_present_optional_inputs():
    present = _render()
    absent = _render(optional=())
    assert "DAILYCHECK_SECRET_KEY=${DAILYCHECK_SECRET_KEY}" in present
    assert "DAILYCHECK_MCP_TOKEN=${DAILYCHECK_MCP_TOKEN}" in present
    for key in APP_APPLICATION_KEYS:
        assert f"{key}=${{{key}}}" in present
        assert key not in absent
    assert absent.count("DAILYCHECK_SECRET_KEY=${DAILYCHECK_SECRET_KEY}") == 1


def test_mcp_render_projects_only_observed_wms_inputs():
    unit = _render(role="mcp")
    for key in WMS_APPLICATION_KEYS:
        assert f"{key}=${{{key}}}" in unit
    for key in APP_ONLY_KEYS:
        assert key not in unit
    assert "DAILYCHECK_MULTI_WAREHOUSE" not in unit
    assert SHIPMENT_EXPORT_PROFILE_KEY not in unit
    assert "FEEDBACK_GITEA_TOKEN" not in unit
    assert "BindReadOnlyPaths=" not in unit


def test_shipment_profile_mount_is_off_by_default_and_explicit_for_mcp():
    source = "/etc/dailycheck-application/shipment_export_profile.json"
    profile = SYNTHETIC["DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH"]
    assert f"BindReadOnlyPaths={source}:{profile}\n" in _render()
    assert "BindReadOnlyPaths=" not in _render(optional=())
    assert source not in _render(role="mcp")
    enabled = _render(role="mcp", shipment_export_mcp=True)
    mcp_source = "/etc/dailycheck-application/shipment_export_profile.mcp.json"
    mcp_target = "/run/dailycheck-mcp/shipment_export_profile.json"
    assert f"BindReadOnlyPaths={mcp_source}:{mcp_target}\n" in enabled
    assert f"{SHIPMENT_EXPORT_PROFILE_KEY}={mcp_target}" in enabled
    assert "--regid=990 --groups=988 " in enabled
    assert "--clear-groups" not in enabled
    assert profile not in enabled and source not in enabled
    assert "FEEDBACK_GITEA_TOKEN" not in enabled
    assert "DAILYCHECK_MULTI_WAREHOUSE" not in enabled
    assert "--clear-groups" in _render(role="mcp")
    with pytest.raises(ValueError):
        _render(role="mcp", optional=("DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH",))
    with pytest.raises(ValueError):
        _render(role="mcp", shipment_export_mcp=True, optional=WMS_APPLICATION_KEYS)


def test_mcp_shipment_switch_requires_exact_profile_and_isolated_gid():
    parsed_default = parse_application_environment(environment_bytes())
    assert {key: parsed_default[key] for key in SYNTHETIC} == SYNTHETIC
    enabled = {**SYNTHETIC, SHIPMENT_EXPORT_MCP_KEY: "true", SHIPMENT_EXPORT_MCP_GID_KEY: "990"}
    parsed = parse_application_environment(environment_bytes(enabled))
    assert parsed[SHIPMENT_EXPORT_MCP_KEY] == "true"
    assert shipment_export_mcp_gid(parsed, app_gid=988, web_gid=989) == 990
    with pytest.raises(ValueError, match="profile and isolated GID"):
        parse_application_environment(environment_bytes({**SYNTHETIC, SHIPMENT_EXPORT_MCP_KEY: "true"}))
    with pytest.raises(ValueError):
        shipment_export_mcp_gid(parsed, app_gid=988, web_gid=990)
    for value in ("TRUE", "yes", "1", "true;anything", ""):
        with pytest.raises(ValueError):
            parse_application_environment(environment_bytes({**SYNTHETIC,
                                                              SHIPMENT_EXPORT_MCP_KEY: value}))


@pytest.mark.parametrize(("group", "parent_mode", "parent_gid", "expected"), [
    (989, 0o700, 0, 989),
    (988, 0o700, 0, None),
    (0, 0o700, 0, None),
    (989, 0o710, 988, 989),
    (989, 0o710, 987, None),
    (989, 0o711, 988, None),
])
def test_shipment_profile_requires_a_private_separate_web_group(
        monkeypatch, group, parent_mode, parent_gid, expected):
    from scripts.prod_agent import native_pipeline

    profile = SimpleNamespace(
        stat=lambda: SimpleNamespace(st_mode=0o100440, st_uid=0, st_gid=group, st_nlink=1),
        parent=SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=0o040000 | parent_mode,
                                                              st_uid=0, st_gid=parent_gid)),
    )
    monkeypatch.setattr(native_pipeline, "protected_path", lambda *_args, **_kwargs: profile)
    assert shipment_export_web_gid({}, 988) == 988
    if expected is None:
        with pytest.raises(ValueError):
            shipment_export_web_gid(SYNTHETIC, 988)
    else:
        assert shipment_export_web_gid(SYNTHETIC, 988) == expected


@pytest.mark.parametrize(("parent_mode", "parent_gid", "allowed"), [
    (0o700, 0, True), (0o710, 988, True), (0o711, 988, False), (0o710, 987, False),
])
@pytest.mark.skipif(os.geteuid() != 0, reason="requires real chown to separate groups")
def test_mcp_projection_uses_only_the_exact_protected_directory_modes(
        monkeypatch, tmp_path, parent_mode, parent_gid, allowed):
    from scripts.prod_agent import native_pipeline

    parent = tmp_path / "etc/dailycheck-application"
    parent.mkdir(parents=True)
    os.chmod(parent, parent_mode)
    os.chown(parent, os.geteuid(), parent_gid)
    source = parent / "shipment_export_profile.json"
    source.write_bytes(b'{"fixture":"synthetic"}')
    os.chmod(source, 0o440)
    os.chown(source, os.geteuid(), 989)
    projection = parent / "shipment_export_profile.mcp.json"
    monkeypatch.setattr(native_pipeline, "SHIPMENT_EXPORT_PROFILE_SOURCE", source)
    monkeypatch.setattr(native_pipeline, "SHIPMENT_EXPORT_MCP_SOURCE", projection)
    monkeypatch.setattr(native_pipeline, "protected_path", lambda path, *_args, **_kwargs: path)
    monkeypatch.setattr(native_pipeline, "read_protected",
                        lambda path, *_args, **_kwargs: Path(path).read_bytes())
    values = {SHIPMENT_EXPORT_PROFILE_KEY: str(native_pipeline.SHIPMENT_EXPORT_WEB_PROFILE),
              SHIPMENT_EXPORT_MCP_KEY: "true", SHIPMENT_EXPORT_MCP_GID_KEY: "990"}
    if not allowed:
        with pytest.raises(ValueError, match="protected shipment profile"):
            ensure_shipment_export_mcp_projection(values, 988, owner=os.geteuid())
        return
    record = ensure_shipment_export_mcp_projection(values, 988, owner=os.geteuid())
    info = projection.lstat()
    assert record["gid"] == 990 and record["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert (info.st_uid, info.st_gid, info.st_nlink, info.st_mode & 0o777) == (
        os.geteuid(), 990, 1, 0o440)
    assert info.st_gid not in {988, 989}
    source.chmod(0o640)
    source.write_bytes(b'{"fixture":"next synthetic revision"}')
    source.chmod(0o440)
    refreshed = ensure_shipment_export_mcp_projection(values, 988, owner=os.geteuid())
    assert refreshed["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert projection.read_bytes() == source.read_bytes()


@pytest.mark.skipif(os.geteuid() != 0, reason="requires real chown to separate groups")
def test_mcp_projection_rejects_symlink_hardlink_and_unrelated_source(monkeypatch, tmp_path):
    from scripts.prod_agent import native_pipeline

    parent = tmp_path / "etc/dailycheck-application"
    parent.mkdir(parents=True)
    os.chmod(parent, 0o700)
    source = parent / "shipment_export_profile.json"
    source.write_text("synthetic only")
    source.chmod(0o440)
    os.chown(source, os.geteuid(), 989)
    projection = parent / "shipment_export_profile.mcp.json"
    monkeypatch.setattr(native_pipeline, "SHIPMENT_EXPORT_PROFILE_SOURCE", source)
    monkeypatch.setattr(native_pipeline, "SHIPMENT_EXPORT_MCP_SOURCE", projection)
    monkeypatch.setattr(native_pipeline, "protected_path", lambda path, *_args, **_kwargs: path)
    monkeypatch.setattr(native_pipeline, "read_protected",
                        lambda path, *_args, **_kwargs: Path(path).read_bytes())
    values = {SHIPMENT_EXPORT_PROFILE_KEY: str(native_pipeline.SHIPMENT_EXPORT_WEB_PROFILE),
              SHIPMENT_EXPORT_MCP_KEY: "true", SHIPMENT_EXPORT_MCP_GID_KEY: "990"}
    ensure_shipment_export_mcp_projection(values, 988, owner=os.geteuid())
    outside = tmp_path / "outside.json"
    outside.write_text("synthetic only")
    projection.unlink()
    projection.symlink_to(outside)
    with pytest.raises(ValueError):
        ensure_shipment_export_mcp_projection(values, 988, owner=os.geteuid())
    projection.unlink()
    hardlink_source = tmp_path / "hardlink-source.json"
    hardlink_source.write_text("synthetic unrelated")
    hardlink_source.chmod(0o440)
    os.chown(hardlink_source, os.geteuid(), 990)
    os.link(hardlink_source, projection)
    with pytest.raises(ValueError, match="unsafe identity"):
        ensure_shipment_export_mcp_projection(values, 988, owner=os.geteuid())

def test_render_rejects_role_crossing_and_unknown_roles():
    with pytest.raises(ValueError):
        _render(role="mcp", optional=("FEEDBACK_GITEA_TOKEN",))
    with pytest.raises(ValueError):
        _render(role="mcp", optional=("WECOM_STORE_ORDER_WEBHOOK",))
    with pytest.raises(ValueError):
        _render(role="mcp", optional=("DAILYCHECK_MULTI_WAREHOUSE",))
    with pytest.raises(ValueError):
        _render(role="controller")
    for key in CONTROL_ENVIRONMENT:
        with pytest.raises(ValueError):
            _render(role="app", optional=(key,))
        with pytest.raises(ValueError):
            _render(role="mcp", optional=(key,))
    with pytest.raises(ValueError):
        _render(optional=("DAILYCHECK_WMS_HOST", "DAILYCHECK_WMS_HOST"))


def test_render_never_embeds_application_values():
    for role in ("app", "mcp"):
        unit = _render(role=role)
        for value in (SECRET, TOKEN, SYNTHETIC["DAILYCHECK_WMS_PASSWORD"],
                      SYNTHETIC["DAILYCHECK_WMS_HOST"], SYNTHETIC["DAILYCHECK_WMS_DATABASE"],
                      SYNTHETIC["FEEDBACK_GITEA_TOKEN"], SYNTHETIC["FEEDBACK_LLM_BASE_URL"],
                      SYNTHETIC["WECOM_FEEDBACK_WEBHOOK"]):
            assert value not in unit


@pytest.mark.parametrize("line", [f"{key}='{SECRET}'" for key in CONTROL_ENVIRONMENT])
def test_unknown_or_control_keys_are_denied(line):
    raw = environment_bytes() + (line + "\n").encode()
    with pytest.raises(ValueError) as raised:
        parse_application_environment(raw)
    assert SECRET not in str(raised.value)


@pytest.mark.parametrize("raw", [
    environment_bytes().replace(f"DAILYCHECK_SECRET_KEY={SECRET}\n".encode(), b""),
    environment_bytes(required=False),
    environment_bytes().replace(b"DAILYCHECK_WMS_HOST='wms.internal'\n",
                                b"DAILYCHECK_WMS_HOST='wms.internal'\n"
                                b"DAILYCHECK_WMS_HOST='wms.internal'\n"),
    b"DAILYCHECK_SECRET_KEY=" + b"short\n" + b"DAILYCHECK_MCP_TOKEN=" + TOKEN.encode() + b"\n",
    b"DAILYCHECK_SECRET_KEY=" + SECRET.encode() + b"\n"
    b"DAILYCHECK_MCP_TOKEN=" + TOKEN.encode() + b"\n\n",
    b"not-an-assignment\n",
    b" DAILYCHECK_SECRET_KEY=" + SECRET.encode() + b"\nDAILYCHECK_MCP_TOKEN=" + TOKEN.encode() + b"\n",
    b"DAILYCHECK_SECRET_KEY=" + SECRET.encode() + b"\nDAILYCHECK_MCP_TOKEN=" + TOKEN.encode()
    + b"\nDAILYCHECK_WMS_HOST=wms.internal\n",
    environment_bytes().replace(b"DAILYCHECK_WMS_HOST='wms.internal'",
                                b"DAILYCHECK_WMS_HOST=\xff"),
    environment_bytes().replace(b"DAILYCHECK_WMS_HOST='wms.internal'",
                                b"DAILYCHECK_WMS_HOST='wms.internal"),
])
def test_malformed_or_duplicate_files_are_denied(raw):
    with pytest.raises(ValueError) as raised:
        parse_application_environment(raw)
    assert SECRET not in str(raised.value) and TOKEN not in str(raised.value)


@pytest.mark.parametrize("key,value", [
    ("DAILYCHECK_MULTI_WAREHOUSE", "sometimes"),
    ("DAILYCHECK_ORDER_CHANGES", "always"),
    ("DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH", "/etc/unrelated.json"),
    (SHIPMENT_EXPORT_MCP_KEY, "enabled"),
    ("DAILYCHECK_WMS_PORT", "0"),
    ("DAILYCHECK_WMS_PORT", "65536"),
    ("DAILYCHECK_WMS_PORT", "1433x"),
    ("DAILYCHECK_WMS_CUSTOMER_ID", "1" * 11),
    ("DAILYCHECK_WMS_DATABASE", "db name"),
    ("DAILYCHECK_WMS_PASSWORD", "x" * 257),
    ("DAILYCHECK_WMS_PASSWORD", "has'quote"),
    ("DAILYCHECK_WMS_HOST", "host name"),
    ("FEEDBACK_GITEA_TOKEN", "short"),
    ("FEEDBACK_LLM_API_KEY", "x" * 257),
    ("FEEDBACK_LLM_BASE_URL", "has space"),
    ("FEEDBACK_LLM_MODEL", "model name"),
    ("WECOM_FEEDBACK_WEBHOOK", "not a url"),
    ("WECOM_STORE_ORDER_WEBHOOK", "has'quote"),
])
def test_value_boundaries_are_enforced_without_echoing_values(key, value):
    raw = environment_bytes({**SYNTHETIC, key: value})
    with pytest.raises(ValueError) as raised:
        parse_application_environment(raw)
    assert value not in str(raised.value)


def test_mcp_health_equality_and_read_token_separation():
    values = validate_application_environment(environment_bytes(),
                                              mcp_health_token=TOKEN,
                                              read_token="r" * 40)
    assert values["DAILYCHECK_MCP_TOKEN"] == TOKEN
    with pytest.raises(ValueError) as mismatch:
        validate_application_environment(environment_bytes(), mcp_health_token="u" * 40,
                                         read_token="r" * 40)
    assert TOKEN not in str(mismatch.value)
    for key in APPLICATION_CREDENTIAL_KEYS:
        leaked = environment_bytes({**SYNTHETIC, key: "r" * 40})
        with pytest.raises(ValueError) as overlap:
            validate_application_environment(leaked, mcp_health_token=TOKEN,
                                             read_token="r" * 40)
        assert "r" * 40 not in str(overlap.value)
    reused = environment_bytes({**SYNTHETIC, "FEEDBACK_GITEA_TOKEN": TOKEN})
    with pytest.raises(ValueError) as health_reuse:
        validate_application_environment(reused, mcp_health_token=TOKEN,
                                         read_token="r" * 40)
    assert TOKEN not in str(health_reuse.value)


def test_app_projection_reaches_real_lower_child(monkeypatch, tmp_path):
    environment = _observe_lower(monkeypatch, tmp_path, _render())
    expected = {"DAILYCHECK_SECRET_KEY": SECRET, "DAILYCHECK_MCP_TOKEN": TOKEN, **SYNTHETIC}
    for key in (*REQUIRED_APPLICATION_KEYS, *APP_APPLICATION_KEYS):
        assert environment[key] == expected[key]


def test_mcp_projection_excludes_app_only_inputs_in_real_child(monkeypatch, tmp_path):
    environment = _observe_lower(monkeypatch, tmp_path, _render(role="mcp"))
    for key in WMS_APPLICATION_KEYS:
        assert environment[key] == SYNTHETIC[key]
    assert not set(APP_ONLY_KEYS) & environment.keys()
    assert "DAILYCHECK_MULTI_WAREHOUSE" not in environment


def test_absent_optional_inputs_do_not_reach_the_child(monkeypatch, tmp_path):
    unit = _render(optional=())
    environment = _observe_lower(monkeypatch, tmp_path, unit)
    assert environment["DAILYCHECK_SECRET_KEY"] == SECRET
    assert not set(APP_APPLICATION_KEYS) & environment.keys()


@pytest.mark.parametrize(("mount_mode", "projected_gid", "expected"), [
    ("ro", 990, True), ("rw", 990, False), ("ro", 989, False),
])
@pytest.mark.skipif(os.geteuid() != 0, reason="requires real chown to separate groups")
def test_relay_mcp_projection_is_digest_bound_and_group_isolated(
        monkeypatch, tmp_path, mount_mode, projected_gid, expected):
    from scripts.prod_agent import native_pipeline, relay_pipeline

    source = tmp_path / "shipment_export_profile.json"
    projection = tmp_path / "shipment_export_profile.mcp.json"
    payload = b'{"fixture":"synthetic only"}'
    source.write_bytes(payload)
    projection.write_bytes(payload)
    os.chmod(source, 0o440)
    os.chmod(projection, 0o440)
    os.chown(source, os.geteuid(), 989)
    os.chown(projection, os.geteuid(), projected_gid)
    env_values = {SHIPMENT_EXPORT_PROFILE_KEY: str(native_pipeline.SHIPMENT_EXPORT_WEB_PROFILE),
                  SHIPMENT_EXPORT_MCP_KEY: "true", SHIPMENT_EXPORT_MCP_GID_KEY: "990"}
    target_path = Path(str(tmp_path / "proc/root" / native_pipeline.SHIPMENT_EXPORT_MCP_PROFILE.relative_to("/")))
    target_path.parent.mkdir(parents=True)
    target_path.write_bytes(payload)
    os.chmod(target_path, 0o440)
    proc = tmp_path / "proc"
    (proc / "environ").write_bytes(
        f"{SHIPMENT_EXPORT_PROFILE_KEY}={native_pipeline.SHIPMENT_EXPORT_MCP_PROFILE}\0".encode())
    (proc / "mountinfo").write_text(
        f"41 30 0:40 / {native_pipeline.SHIPMENT_EXPORT_MCP_PROFILE} "
        f"{mount_mode},nosuid,nodev - ext4 /dev/synthetic {mount_mode}\n")
    monkeypatch.setattr(relay_pipeline, "SHIPMENT_EXPORT_PROFILE_SOURCE", source)
    monkeypatch.setattr(relay_pipeline, "SHIPMENT_EXPORT_MCP_SOURCE", projection)
    monkeypatch.setattr(relay_pipeline, "SHIPMENT_EXPORT_MCP_PROFILE",
                        native_pipeline.SHIPMENT_EXPORT_MCP_PROFILE)
    monkeypatch.setattr(relay_pipeline, "protected_path", lambda path, *_args, **_kwargs: path)
    monkeypatch.setattr(relay_pipeline, "read_protected",
                        lambda path, *_args, **_kwargs: Path(path).read_bytes())
    monkeypatch.setattr(relay_pipeline.os, "statvfs",
                        lambda _path: SimpleNamespace(f_flag=os.ST_RDONLY))
    monkeypatch.setattr(relay_pipeline.os.path, "samefile", lambda _a, _b: True)
    if expected:
        result = relay_pipeline._verify_shipment_profile_process(
            proc, "mcp", env_values, app_gid=988, web_gid=989, mcp_gid=990,
            mcp_enabled=True)
        assert result == hashlib.sha256(payload).hexdigest()
        with (proc / "mountinfo").open("a") as mounts:
            mounts.write(f"42 30 0:41 / {native_pipeline.SHIPMENT_EXPORT_WEB_PROFILE} "
                         "ro,nosuid,nodev - ext4 /dev/synthetic ro\n")
        with pytest.raises(ValueError, match="approved read-only projection"):
            relay_pipeline._verify_shipment_profile_process(
                proc, "mcp", env_values, app_gid=988, web_gid=989, mcp_gid=990,
                mcp_enabled=True)
    else:
        with pytest.raises(ValueError):
            relay_pipeline._verify_shipment_profile_process(
                proc, "mcp", env_values, app_gid=988, web_gid=989, mcp_gid=990,
                mcp_enabled=True)


def test_relay_mcp_projection_rejects_unrelated_paths_and_default_stays_closed(
        monkeypatch, tmp_path):
    from scripts.prod_agent import native_pipeline, relay_pipeline

    source = tmp_path / "profile.json"
    source.write_text("synthetic")
    source.chmod(0o440)
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "environ").write_bytes(b"")
    (proc / "mountinfo").write_text("")
    monkeypatch.setattr(relay_pipeline, "SHIPMENT_EXPORT_PROFILE_SOURCE", source)
    monkeypatch.setattr(relay_pipeline, "protected_path", lambda path, *_args, **_kwargs: path)
    assert relay_pipeline._verify_shipment_profile_process(
        proc, "mcp", {}, app_gid=988, web_gid=989, mcp_gid=None,
        mcp_enabled=False) is None
    (proc / "mountinfo").write_text(
        f"41 30 0:40 / {native_pipeline.SHIPMENT_EXPORT_WEB_PROFILE} "
        "ro,nosuid,nodev - ext4 /dev/synthetic ro\n")
    with pytest.raises(ValueError, match="profile mount appeared"):
        relay_pipeline._verify_shipment_profile_process(
            proc, "mcp", {}, app_gid=988, web_gid=989, mcp_gid=None,
            mcp_enabled=False)
    with pytest.raises(ValueError):
        parse_application_environment(environment_bytes({**SYNTHETIC,
            SHIPMENT_EXPORT_PROFILE_KEY: "/etc/unrelated/shipment.json"}))


def test_mcp_enabled_keeps_routing_lock_without_widening_web_profile():
    """Match production 0710 app-group parent: mcp_gid primary + app_gid groups."""
    if os.geteuid() != 0 or not Path("/usr/bin/setpriv").is_file():
        pytest.skip("requires root setpriv identity probes")
    import grp
    import pwd
    import shutil

    app_gid, web_gid, mcp_gid = 1988, 1989, 1990
    uid = 1996
    for gid, name in ((app_gid, "dc-ship-app"), (web_gid, "dc-ship-web"),
                      (mcp_gid, "dc-ship-mcp")):
        try:
            grp.getgrgid(gid)
        except KeyError:
            subprocess.check_call(["groupadd", "-f", "-g", str(gid), name])
    try:
        account = pwd.getpwuid(uid)
        if account.pw_gid != app_gid:
            subprocess.check_call(["userdel", "-f", account.pw_name])
            raise KeyError(uid)
    except KeyError:
        subprocess.check_call([
            "useradd", "-u", str(uid), "-g", str(app_gid), "-M",
            "-s", "/usr/sbin/nologin", "dc-ship-probe",
        ])

    # Ancestors stay world-traversable like /etc; only the app directory is 0710.
    root = Path("/var/tmp/dc-ship-probe")
    if root.exists():
        shutil.rmtree(root)
    parent = root / "etc" / "dailycheck-application"
    parent.mkdir(parents=True)
    for path in (root, root / "etc"):
        os.chmod(path, 0o755)
    os.chown(parent, 0, app_gid)
    os.chmod(parent, 0o710)
    lock = parent / "routing-writes.lock"
    lock.write_text("lock")
    os.chown(lock, 0, 0)
    os.chmod(lock, 0o644)
    lock_before = lock.stat()
    web = parent / "shipment_export_profile.json"
    mcp = parent / "shipment_export_profile.mcp.json"
    payload = b'{"fixture":"synthetic-only"}'
    for path, gid in ((web, web_gid), (mcp, mcp_gid)):
        path.write_bytes(payload)
        os.chown(path, 0, gid)
        os.chmod(path, 0o440)
    extra = parent / "extra-secret"
    extra.write_text("deny")
    os.chown(extra, 0, web_gid)
    os.chmod(extra, 0o440)

    def probe(regid: int, *group_flags: str, target: Path) -> tuple[int, str]:
        script = (
            "import os,stat,sys\n"
            f"path={str(target)!r}\n"
            "try:\n"
            "    fd=os.open(path, os.O_RDONLY|os.O_NOFOLLOW)\n"
            "    info=os.fstat(fd); os.close(fd)\n"
            "    print(info.st_ino, oct(stat.S_IMODE(info.st_mode))); raise SystemExit(0)\n"
            "except OSError as exc:\n"
            "    print(type(exc).__name__, getattr(exc,'errno',None)); raise SystemExit(13)\n"
        )
        command = ["/usr/bin/setpriv", f"--reuid={uid}", f"--regid={regid}",
                   *group_flags, "--bounding-set=-all", "--inh-caps=-all",
                   "--ambient-caps=-all", "--no-new-privs",
                   sys.executable, "-c", script]
        result = subprocess.run(command, capture_output=True, text=True)
        return result.returncode, result.stdout.strip()

    try:
        # Positive: enabled MCP recipe can read lock and MCP projection.
        assert probe(app_gid, "--clear-groups", target=lock)[0] == 0
        assert probe(mcp_gid, f"--groups={app_gid}", target=lock)[0] == 0
        ok, body = probe(mcp_gid, f"--groups={app_gid}", target=mcp)
        assert ok == 0 and body.startswith(f"{mcp.stat().st_ino} ")
        # Negative: clear-groups / unused gid cannot traverse 0710 parent (prod evidence).
        assert probe(mcp_gid, "--clear-groups", target=lock)[0] == 13
        assert probe(63999, "--clear-groups", target=lock)[0] == 13
        # Negative: Web-only profile and unrelated group files stay denied.
        assert probe(mcp_gid, f"--groups={app_gid}", target=web)[0] == 13
        assert probe(mcp_gid, f"--groups={app_gid}", target=extra)[0] == 13
        # Lock inode/mode unchanged after probes; order-change env remains Web/MCP policy.
        after = lock.stat()
        assert (after.st_ino, after.st_mode, after.st_uid, after.st_gid) == (
            lock_before.st_ino, lock_before.st_mode, lock_before.st_uid, lock_before.st_gid)
        unit = _render(role="mcp", shipment_export_mcp=True)
        assert "DAILYCHECK_ORDER_CHANGES" not in unit
        assert "--groups=988" in unit and "--regid=990" in unit
        from scripts.prod_agent import relay_pipeline as relay
        enabled = {
            SHIPMENT_EXPORT_PROFILE_KEY: "/run/dailycheck-web/shipment_export_profile.json",
            SHIPMENT_EXPORT_MCP_KEY: "true",
            SHIPMENT_EXPORT_MCP_GID_KEY: "990",
        }
        assert relay._observe_mcp_projection("green", enabled) is True
        assert relay._observe_mcp_projection(
            "previous", enabled, baseline_mcp_projection=True) is True
        assert relay._observe_mcp_projection(
            "blue", enabled, baseline_mcp_projection=False) is False
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_both_renderers_share_the_single_unit_recipe():
    assert native_prepare.render_unit is render_unit
