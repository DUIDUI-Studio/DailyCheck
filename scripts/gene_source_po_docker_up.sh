#!/usr/bin/env bash
# Same-SHA isolated Docker for gene_source_po (no-cost) acceptance.
# Ports 5301/5302 — does not collide with gene-procurement 5291/5292.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TICKET="${GENE_SOURCE_PO_TICKET:-28D297E5}"
BASE="${GENE_SOURCE_PO_DOCKER_BASE:-$HOME/.local/share/dailycheck-dev/W2-261209-${TICKET}-gene-source-po}"
APP_SRC="${1:-$ROOT}"
NET="dailycheck-gene-source-po-${TICKET}-isolated"
APP="dailycheck-gene-source-po-${TICKET}-app"
FWD="dailycheck-gene-source-po-${TICKET}-forwarder"
IMG="${GENE_SOURCE_PO_DOCKER_IMAGE:-wdg-data-foundation-systemd-stack:latest}"
VENV="${GENE_SOURCE_PO_VENV:-/Users/ericmr/Documents/GitHub/DailyCheck/.venv}"
USER_NS="${GENE_SOURCE_PO_USER_NS:-501:20}"
HOST_WEB_PORT="${GENE_SOURCE_PO_HOST_WEB_PORT:-5301}"
HOST_MCP_PORT="${GENE_SOURCE_PO_HOST_MCP_PORT:-5302}"

test -d "$APP_SRC"
test -d "$VENV"
mkdir -p "$BASE/docker-acceptance/db" "$BASE/docker-acceptance/runtime" "$BASE/private"
chmod 700 "$BASE/private"

if [[ ! -f "$BASE/session-key.local" ]]; then
  openssl rand -hex 16 >"$BASE/session-key.local"
  chmod 600 "$BASE/session-key.local"
fi

if [[ ! -f "$BASE/docker-acceptance/db/master.db" ]]; then
  export ACCEPT_GENE_PASS="${ACCEPT_GENE_PASS:-$(openssl rand -hex 8)}"
  export ACCEPT_STAFF_PASS="${ACCEPT_STAFF_PASS:-$(openssl rand -hex 8)}"
  export ACCEPT_ADMIN_PASS="${ACCEPT_ADMIN_PASS:-$(openssl rand -hex 8)}"
  export DAILYCHECK_SECRET_KEY
  DAILYCHECK_SECRET_KEY="$(cat "$BASE/session-key.local")"
  export DAILYCHECK_SECRET_KEY ROOT BASE
  PYBIN="${GENE_SOURCE_PO_PYTHON:-}"
  if [[ -z "$PYBIN" ]]; then
    if [[ -x "$VENV/bin/python3.12" ]]; then PYBIN="$VENV/bin/python3.12"
    elif [[ -x "$VENV/bin/python" ]]; then PYBIN="$VENV/bin/python"
    else PYBIN="python3"; fi
  fi
  "$PYBIN" - <<'PY'
import json, os
from pathlib import Path
import importlib.util

root = Path(os.environ["ROOT"])
base = Path(os.environ["BASE"])
spec = importlib.util.spec_from_file_location(
    "gene_source_po_accept_headless",
    root / "scripts" / "gene_source_po_accept_headless.py",
)
mod = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(mod)
seed = mod.seed_synth_db(base / "docker-acceptance" / "db")
priv = {
    "admin_user": seed["admin_user"],
    "admin_pass": seed["admin_pass"],
    "gene_user": seed["gene_user"],
    "gene_pass": seed["gene_pass"],
    "staff_user": seed["staff_user"],
    "staff_pass": seed["staff_pass"],
    "item_id": seed["item_id"],
    "supplier_id": seed["supplier_id"],
    "pilot_id": seed["pilot_id"],
    "ctrl_id": seed["ctrl_id"],
    "gene_id": seed["gene_id"],
    "master": str(seed["master"]),
    "pilot": str(seed["pilot"]),
    "fixture": seed["fixture"],
    "audit_log": str(seed["audit_log"]),
}
path = base / "private" / "secrets.json"
path.write_text(json.dumps(priv, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.chmod(path, 0o600)
print("seeded", seed["master"])
PY
fi

cat >"$BASE/docker-acceptance/runtime/start-app.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export DAILYCHECK_DB_DIR=/acceptance/db
export DAILYCHECK_ADMIN_AUDIT_LOG=/acceptance/db/admin-audit.jsonl
export DAILYCHECK_SECRET_KEY="$(cat /acceptance/session-key.local)"
export DAILYCHECK_INBOUND_SOURCE_VERIFY=synthetic
export DAILYCHECK_INBOUND_SOURCE_FIXTURE=/acceptance/db/wms_fixture.json
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1
cd /acceptance/app
/opt/dc-venv/bin/python -m flask --app app run --host 0.0.0.0 --port 5171 --no-reload &
web=$!
/opt/dc-venv/bin/python -m mcp_server --transport http --host 0.0.0.0 --port 5172 &
mcp=$!
trap 'kill "$web" "$mcp" 2>/dev/null || true' EXIT
wait -n "$web" "$mcp"
EOF
chmod +x "$BASE/docker-acceptance/runtime/start-app.sh"

cat >"$BASE/docker-acceptance/runtime/loopback-forwarder.py" <<EOF
import asyncio
import socket

APP_HOST = "$APP"


async def pipe(reader, writer):
    while block := await reader.read(65536):
        writer.write(block)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def forward(reader, writer, port):
    upstream = None
    try:
        source, upstream = await asyncio.wait_for(
            asyncio.open_connection(APP_HOST, port, family=socket.AF_INET), 5
        )
        await asyncio.gather(pipe(reader, upstream), pipe(source, writer))
    except (ConnectionError, OSError, TimeoutError):
        pass
    finally:
        writer.close()
        if upstream is not None:
            upstream.close()


async def main():
    web = await asyncio.start_server(lambda r, w: forward(r, w, 5171), "0.0.0.0", 5171)
    mcp = await asyncio.start_server(lambda r, w: forward(r, w, 5172), "0.0.0.0", 5172)
    async with web, mcp:
        await asyncio.gather(web.serve_forever(), mcp.serve_forever())


asyncio.run(main())
EOF

docker network inspect "$NET" >/dev/null 2>&1 || docker network create \
  --driver bridge --internal "$NET"

docker rm -f "$APP" "$FWD" >/dev/null 2>&1 || true

docker run -d --name "$APP" --network "$NET" --user "$USER_NS" \
  --read-only \
  --tmpfs /tmp:rw,mode=1777 \
  -v "$APP_SRC:/acceptance/app:ro" \
  -v "$BASE/docker-acceptance/db:/acceptance/db:rw" \
  -v "$BASE/docker-acceptance/runtime:/acceptance/runtime:rw" \
  -v "$BASE/session-key.local:/acceptance/session-key.local:ro" \
  -v "$VENV:/opt/dc-venv:ro" \
  --workdir /acceptance/app \
  "$IMG" /bin/bash /acceptance/runtime/start-app.sh

docker run -d --name "$FWD" --user "$USER_NS" \
  -p "127.0.0.1:${HOST_WEB_PORT}:5171" -p "127.0.0.1:${HOST_MCP_PORT}:5172" \
  -v "$BASE/docker-acceptance/runtime/loopback-forwarder.py:/loopback-forwarder.py:ro" \
  "$IMG" /usr/bin/python3 /loopback-forwarder.py
docker network connect "$NET" "$FWD"

HEAD="$(git -C "$APP_SRC" rev-parse HEAD)"
python3 - <<PY
import json
from pathlib import Path
meta = {
  "url": "http://127.0.0.1:${HOST_WEB_PORT}/",
  "mcp": "http://127.0.0.1:${HOST_MCP_PORT}/api/mcp/",
  "head": "$HEAD",
  "app": "$APP",
  "forwarder": "$FWD",
  "network": "$NET",
  "db_dir": "$BASE/docker-acceptance/db",
  "private_delivery": "$BASE/private/secrets.json",
  "note": "credentials only in private_delivery; do not paste into chat/PR",
}
Path("$BASE/public-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
print(json.dumps(meta, ensure_ascii=False, indent=2))
PY
