#!/usr/bin/env python3
"""Same-candidate Docker acceptance: Web + MCP share one export profile.

Proves Gene-equivalent order_ops can obtain openable XLSX originals from both
entry points for the same synthetic batch (complete mapping and 资料待补), and
that cross-DC access returns no file. Credentials stay in a private directory.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Avoid host 5003/5103 (often occupied by other local stacks).
DEFAULT_WEB_PORT = int(os.environ.get("SHIPMENT_EXPORT_DOCKER_WEB_PORT", "5200"))
DEFAULT_MCP_PORT = int(os.environ.get("SHIPMENT_EXPORT_DOCKER_MCP_PORT", "5300"))
ISO_ROOT = Path(
    os.environ.get(
        "SHIPMENT_EXPORT_DOCKER_ROOT",
        str(ROOT / ".orca-tmp" / "shipment-export-docker"),
    )
)
PRIVATE_DIR = Path(
    os.environ.get(
        "SHIPMENT_EXPORT_DOCKER_PRIVATE",
        str(
            Path.home()
            / "Library/Application Support/orca/chat-scratch"
            / "shipment-export-docker-private"
        ),
    )
)
CONTAINER = os.environ.get("SHIPMENT_EXPORT_DOCKER_NAME", "dailycheck-shipment-export-accept")
IMAGE = os.environ.get("SHIPMENT_EXPORT_DOCKER_IMAGE", "python:3.12-slim")


def _git_head() -> str:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
    ).strip()


def _run(cmd: list[str], *, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, text=True, **kwargs)


def _seed_once(db_dir: Path) -> dict:
    env = os.environ.copy()
    env.update({
        "SHIPMENT_EXPORT_ISOLATE_ROOT": str(ISO_ROOT / "seed"),
        "SHIPMENT_EXPORT_PRIVATE_DIR": str(PRIVATE_DIR / "seed-secrets"),
        "SHIPMENT_EXPORT_ISOLATE_LAUNCH": "0",
        "SHIPMENT_EXPORT_ISOLATE_PORT": str(DEFAULT_WEB_PORT),
    })
    seed_root = ISO_ROOT / "seed"
    if seed_root.exists():
        shutil.rmtree(seed_root)
    _run([sys.executable, str(ROOT / "scripts" / "shipment_export_isolate_up.py")],
         cwd=str(ROOT), env=env, capture_output=True)
    meta = json.loads((seed_root / "public-meta.json").read_text(encoding="utf-8"))
    secrets_path = Path(meta["private_delivery"])
    creds = json.loads(secrets_path.read_text(encoding="utf-8"))
    # Copy seeded DB into the docker data dir (stable path).
    if db_dir.exists():
        shutil.rmtree(db_dir)
    shutil.copytree(seed_root / "db", db_dir)
    # Seed wrote host-absolute warehouse paths; rewrite to portable db/… forms
    # so the container resolves via DAILYCHECK_DB_DIR=/data.
    import sqlite3

    master = sqlite3.connect(str(db_dir / "master.db"))
    rows = master.execute("SELECT id, code FROM warehouses").fetchall()
    for wid, code in rows:
        master.execute(
            "UPDATE warehouses SET db_path=? WHERE id=?",
            (f"db/warehouses/{code}.db", wid),
        )
    master.commit()
    master.close()
    # Also copy complete + incomplete profiles into db_dir.
    complete = db_dir / "shipment_export_profile.json"
    incomplete = db_dir / "shipment_export_profile_incomplete.json"
    incomplete.write_text("{}\n", encoding="utf-8")
    assert complete.is_file()
    return {
        "meta": meta,
        "secrets": creds,
        "complete_profile": str(complete),
        "incomplete_profile": str(incomplete),
        "seed_secrets": str(secrets_path),
    }


def _wait_http(url: str, *, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except Exception as exc:  # noqa: BLE001 — readiness probe
            last = exc
            time.sleep(0.4)
    raise RuntimeError(f"service not ready: {url} ({last})")


def _docker_up(db_dir: Path, profile_path: Path) -> None:
    _run(["docker", "rm", "-f", CONTAINER], check=False, capture_output=True)
    profile_in_container = "/data/" + Path(profile_path).name
    cmd = [
        "docker", "run", "-d", "--name", CONTAINER,
        "-p", f"127.0.0.1:{DEFAULT_WEB_PORT}:5003",
        "-p", f"127.0.0.1:{DEFAULT_MCP_PORT}:5103",
        "-v", f"{ROOT}:/app:ro",
        "-v", f"{db_dir}:/data",
        "-e", "DAILYCHECK_DB_DIR=/data",
        "-e", f"DAILYCHECK_SHIPMENT_EXPORT_PROFILE_PATH={profile_in_container}",
        "-e", "DAILYCHECK_SECRET_KEY=iso-docker-accept",
        "-e", "PYTHONUNBUFFERED=1",
        "-w", "/app",
        IMAGE,
        "bash", "-lc",
        (
            "pip install -q -r requirements.txt "
            "&& (python -m flask --app app run --host 0.0.0.0 --port 5003 >/data/flask.log 2>&1 &) "
            "&& (python -m mcp_server --transport http --host 0.0.0.0 --port 5103 >/data/mcp.log 2>&1 &) "
            "&& sleep infinity"
        ),
    ]
    _run(cmd, capture_output=True)
    _wait_http(f"http://127.0.0.1:{DEFAULT_WEB_PORT}/health", timeout=180)
    # MCP health requires auth; wait until TCP accepts then probe 401.
    deadline = time.time() + 180
    while time.time() < deadline:
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{DEFAULT_MCP_PORT}/health")
            urllib.request.urlopen(req, timeout=1)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 200):
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("MCP not ready")


def _docker_switch_profile(db_dir: Path, profile_path: Path) -> None:
    """Recreate the container so both processes pick up a different profile path."""
    _docker_up(db_dir, profile_path)


def _login(ops_user: str, ops_pass: str, warehouse_id: int = 1) -> urllib.request.OpenerDirector:
    jar = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    login_page = opener.open(f"http://127.0.0.1:{DEFAULT_WEB_PORT}/login").read().decode()
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', login_page)
    token = csrf.group(1) if csrf else ""
    body = urllib.parse.urlencode({
        "username": ops_user,
        "password": ops_pass,
        "csrf_token": token,
    }).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{DEFAULT_WEB_PORT}/login",
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    opener.open(req)
    picker = opener.open(
        f"http://127.0.0.1:{DEFAULT_WEB_PORT}/select-warehouse"
    ).read().decode()
    csrf2 = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', picker)
    token2 = csrf2.group(1) if csrf2 else token
    body2 = urllib.parse.urlencode({"csrf_token": token2}).encode()
    req2 = urllib.request.Request(
        f"http://127.0.0.1:{DEFAULT_WEB_PORT}/select-warehouse/{warehouse_id}",
        data=body2,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    opener.open(req2)
    return opener


def _web_download(opener: urllib.request.OpenerDirector, path: str) -> tuple[int, dict, bytes]:
    url = f"http://127.0.0.1:{DEFAULT_WEB_PORT}{path}"
    try:
        resp = opener.open(url)
        headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, headers, resp.read()
    except urllib.error.HTTPError as exc:
        headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return exc.code, headers, exc.read() if exc.fp else b""


def _mcp_call(token: str, name: str, arguments: dict) -> dict:
    import httpx

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
    }
    with httpx.Client(base_url=f"http://127.0.0.1:{DEFAULT_MCP_PORT}", timeout=30) as client:
        init = client.post("/api/mcp/", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "shipment-export-docker-accept", "version": "1"},
            },
        })
        init.raise_for_status()
        headers = {
            **headers,
            "MCP-Protocol-Version": init.json()["result"]["protocolVersion"],
        }
        note = client.post("/api/mcp/", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })
        assert note.status_code in (200, 202), note.text
        call = client.post("/api/mcp/", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        call.raise_for_status()
        result = call.json()["result"]
        if result.get("isError"):
            text = result["content"][0]["text"]
            try:
                return {"error": True, **json.loads(text)}
            except json.JSONDecodeError:
                return {"error": True, "message": text}
        return json.loads(result["content"][0]["text"])


def _open_sheet(data: bytes):
    from openpyxl import load_workbook
    return load_workbook(BytesIO(data)).active


def _filename_from_cd(cd: str) -> str:
    raw = cd or ""
    starred = re.search(r"filename\*=(?:UTF-8''|utf-8'')([^;]+)", raw, re.I)
    if starred:
        return urllib.parse.unquote(starred.group(1).strip().strip('"'))
    plain = re.search(r'filename="([^"]+)"|filename=([^;]+)', raw, re.I)
    if not plain:
        return ""
    return (plain.group(1) or plain.group(2) or "").strip().strip('"')


def _compare_business(web_bytes: bytes, mcp_bytes: bytes) -> dict:
    web = _open_sheet(web_bytes)
    mcp = _open_sheet(mcp_bytes)
    web_row = [web.cell(2, c).value for c in range(1, 19)]
    mcp_row = [mcp.cell(2, c).value for c in range(1, 19)]
    return {
        "sheet_ok": web.title == mcp.title == "门店订货单模板",
        "headers_equal": [web.cell(1, c).value for c in range(1, 19)]
        == [mcp.cell(1, c).value for c in range(1, 19)],
        "row_equal": web_row == mcp_row,
        "web_row": web_row,
        "mcp_row": mcp_row,
    }


def _accept_case(
    *,
    label: str,
    opener,
    secrets: dict,
    export_path: str,
    out_dir: Path,
    expect_marker: bool,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    status, headers, web_bytes = _web_download(opener, export_path)
    web_name = _filename_from_cd(headers.get("content-disposition", ""))
    web_file = out_dir / f"{label}-web.xlsx"
    if status == 200:
        web_file.write_bytes(web_bytes)
    batch = secrets["batches"]["dc_a"]
    mcp = _mcp_call(
        secrets["mcp_token"],
        "store_order_shipment_export",
        {
            "order_id": batch["order_id"],
            "batch_id": batch["batch_id"],
            "operator_warehouse_code": "dc_a",
            "actor_id": secrets["ops_user_id"],
        },
    )
    mcp_file = out_dir / f"{label}-mcp.xlsx"
    mcp_name = None
    mcp_bytes = b""
    if not mcp.get("error"):
        mcp_bytes = base64.b64decode(mcp["content_base64"])
        mcp_file.write_bytes(mcp_bytes)
        mcp_name = mcp["filename"]
        # Open both workbooks to prove they are real files.
        _open_sheet(web_bytes)
        _open_sheet(mcp_bytes)
        compare = _compare_business(web_bytes, mcp_bytes)
    else:
        compare = {"error": mcp}
    return {
        "label": label,
        "web_status": status,
        "web_filename": web_name,
        "mcp_filename": mcp_name,
        "web_bytes": len(web_bytes),
        "mcp_bytes": len(mcp_bytes) if mcp_bytes else 0,
        "marker_web": ("资料待补" in (web_name or "")),
        "marker_mcp": ("资料待补" in (mcp_name or "")),
        "expect_marker": expect_marker,
        "compare": compare,
        "web_file": str(web_file) if status == 200 else None,
        "mcp_file": str(mcp_file) if mcp_bytes else None,
        "mcp_complete": None if mcp.get("error") else mcp.get("complete"),
    }


def main() -> int:
    head = _git_head()
    ISO_ROOT.mkdir(parents=True, exist_ok=True)
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PRIVATE_DIR, 0o700)
    db_dir = ISO_ROOT / "db"
    evidence = PRIVATE_DIR / f"evidence-{head[:12]}"
    evidence.mkdir(parents=True, exist_ok=True)

    seeded = _seed_once(db_dir)
    secrets = seeded["secrets"]
    try:
        _docker_up(db_dir, Path(seeded["complete_profile"]))
        opener = _login(secrets["ops_user"], secrets["ops_pass"], warehouse_id=1)

        complete = _accept_case(
            label="complete",
            opener=opener,
            secrets=secrets,
            export_path=secrets["web_paths"]["dc_a_export"],
            out_dir=evidence / "complete",
            expect_marker=False,
        )
        # Cross-DC denial (order_ops bound only to dc_a)
        deny_status, _, deny_body = _web_download(opener, secrets["web_paths"]["dc_b_export"])
        deny_mcp = _mcp_call(
            secrets["mcp_token"],
            "store_order_shipment_export",
            {
                "order_id": secrets["batches"]["dc_b"]["order_id"],
                "batch_id": secrets["batches"]["dc_b"]["batch_id"],
                "operator_warehouse_code": "dc_b",
                "actor_id": secrets["ops_user_id"],
            },
        )

        _docker_switch_profile(db_dir, Path(seeded["incomplete_profile"]))
        opener2 = _login(secrets["ops_user"], secrets["ops_pass"], warehouse_id=1)
        incomplete = _accept_case(
            label="incomplete",
            opener=opener2,
            secrets=secrets,
            export_path=secrets["web_paths"]["dc_a_export"],
            out_dir=evidence / "incomplete",
            expect_marker=True,
        )
    finally:
        _run(["docker", "rm", "-f", CONTAINER], check=False, capture_output=True)

    ok = True
    failures: list[str] = []
    if complete["web_status"] != 200:
        ok = False
        failures.append(f"complete web status {complete['web_status']}")
    if not complete["compare"].get("row_equal"):
        ok = False
        failures.append("complete web/mcp business rows differ")
    if complete["marker_web"] or complete["marker_mcp"] or complete["mcp_complete"] is not True:
        ok = False
        failures.append("complete case unexpectedly marked 资料待补")
    if complete["web_filename"] != complete["mcp_filename"]:
        ok = False
        failures.append("complete filenames differ")
    # mapped external fields present
    row = complete["compare"].get("web_row") or []
    if len(row) >= 15 and row[4] != "STORE-ISO":
        ok = False
        failures.append(f"complete store code not mapped: {row[4]!r}")
    if len(row) >= 15 and row[11] != "EXT-101":
        ok = False
        failures.append(f"complete item code not mapped: {row[11]!r}")
    if len(row) >= 15 and row[14] != 2:  # 4件 / 2 = 2箱
        ok = False
        failures.append(f"complete qty not converted: {row[14]!r}")

    if incomplete["web_status"] != 200:
        ok = False
        failures.append(f"incomplete web status {incomplete['web_status']}")
    if not (incomplete["marker_web"] and incomplete["marker_mcp"]):
        ok = False
        failures.append("incomplete missing 资料待补 marker")
    if incomplete["web_filename"] != incomplete["mcp_filename"]:
        ok = False
        failures.append("incomplete filenames differ")
    if not incomplete["compare"].get("row_equal"):
        ok = False
        failures.append("incomplete web/mcp business rows differ")

    if deny_status not in (403, 404):
        ok = False
        failures.append(f"cross-dc web expected 403/404 got {deny_status}")
    if not deny_body == b"" and deny_status == 200:
        ok = False
        failures.append("cross-dc web returned file content")
    if not deny_mcp.get("error"):
        ok = False
        failures.append("cross-dc mcp unexpectedly succeeded")

    public = {
        "head": head,
        "ok": ok,
        "failures": failures,
        "web_url": f"http://127.0.0.1:{DEFAULT_WEB_PORT}/",
        "mcp_url": f"http://127.0.0.1:{DEFAULT_MCP_PORT}/api/mcp/",
        "container": CONTAINER,
        "image": IMAGE,
        "db_dir": str(db_dir),
        "evidence_dir": str(evidence),
        "private_delivery": seeded["seed_secrets"],
        "complete": {
            k: complete[k]
            for k in (
                "web_status", "web_filename", "mcp_filename", "marker_web",
                "marker_mcp", "mcp_complete", "web_bytes", "mcp_bytes",
            )
        },
        "incomplete": {
            k: incomplete[k]
            for k in (
                "web_status", "web_filename", "mcp_filename", "marker_web",
                "marker_mcp", "mcp_complete", "web_bytes", "mcp_bytes",
            )
        },
        "deny": {
            "web_status": deny_status,
            "web_body_len": len(deny_body),
            "mcp_error": bool(deny_mcp.get("error")),
            "mcp_message": deny_mcp.get("message") or deny_mcp.get("error"),
        },
        "mapped_sample": {
            "store_code": (complete["compare"].get("web_row") or [None] * 5)[4],
            "item_code": (complete["compare"].get("web_row") or [None] * 12)[11],
            "order_qty": (complete["compare"].get("web_row") or [None] * 15)[14],
        },
        "note": "xlsx paths and credentials only under private evidence/delivery; not for chat/PR",
    }
    (ISO_ROOT / "public-accept.json").write_text(
        json.dumps(public, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    (evidence / "accept-summary.json").write_text(
        json.dumps({**public, "compare_complete": complete["compare"],
                    "compare_incomplete": incomplete["compare"]},
                   ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(public, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
