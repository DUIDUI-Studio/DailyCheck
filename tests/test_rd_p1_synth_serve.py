"""Contract: P1 synth serve entry stays isolated from shared wdg-systemd mount."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rd_p1_synth_serve.sh"


def test_synth_serve_uses_isolated_db_envelope_and_local_bind():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "DAILYCHECK_DB_DIR" in text
    assert "RD_P1_ENVELOPE" in text or "credentials.envelope.json" in text
    assert "scripts.rd_p1_synth_seed" in text
    assert "--reseed" in text
    assert "127.0.0.1" in text
    assert "RD_P1_SYNTH_PORT" in text
    # Default DB stays under repo-local synth_p1_db (comment may mention wdg-systemd).
    assert 'DB_DIR="${RD_P1_DB_DIR:-$ROOT/synth_p1_db}"' in text
    assert "/opt/dailycheck" not in text.split("\n")[0]  # shebang only; body uses $ROOT
    assert "export DAILYCHECK_DB_DIR=\"$DB_DIR\"" in text
