#!/usr/bin/env bash
# Isolated P1 synth entry — does NOT use shared wdg-systemd / shared dev mount.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DB_DIR="${RD_P1_DB_DIR:-$ROOT/synth_p1_db}"
ENVELOPE="${RD_P1_ENVELOPE:-$ROOT/synth_p1_db/credentials.envelope.json}"
PORT="${RD_P1_SYNTH_PORT:-5108}"

mkdir -p "$DB_DIR"
export DAILYCHECK_DB_DIR="$DB_DIR"
export RD_P1_SYNTH_PORT="$PORT"
export FLASK_APP=app
export DAILYCHECK_SECRET_KEY="${DAILYCHECK_SECRET_KEY:-rd-p1-synth-only-not-prod}"

cd "$ROOT"
PY="${RD_P1_PYTHON:-}"
if [[ -z "$PY" ]]; then
  if [[ -x /Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130/.venv/bin/python ]]; then
    PY=/Users/ericmr/orca/workspaces/DailyCheck-GitHub/rd-center-remediation-20261130/.venv/bin/python
  elif [[ -x "$ROOT/.venv/bin/python" ]]; then
    PY="$ROOT/.venv/bin/python"
  else
    PY=python3
  fi
fi
if [[ "${1:-}" == "--reseed" ]] || [[ ! -f "$DB_DIR/master.db" ]]; then
  "$PY" -m scripts.rd_p1_synth_seed --db-dir "$DB_DIR" --envelope "$ENVELOPE"
fi

echo "P1 synth listening on http://127.0.0.1:${PORT}"
echo "DB: $DB_DIR"
echo "Credentials envelope: $ENVELOPE (chmod 600; do not paste passwords publicly)"
exec "$PY" -m flask --app app run --host 127.0.0.1 --port "$PORT" --debug
