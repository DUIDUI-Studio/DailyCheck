"""Contract: P1 Carl headless browser verify keeps envelope-only secrets."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rd_p1_carl_browser_verify.mjs"


def test_p1_browser_verify_requires_envelope_and_avoids_literal_passwords():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "missing --envelope" in text
    assert "chromium" in text
    assert "passwords" in text
    assert not re.search(r'password\s*=\s*["\'][^"\']+["\']', text, flags=re.I)
    assert "--out" in text
    assert "--base" in text
    # Isolated synth only — never point at shared wdg-systemd mount by default.
    assert "/opt/dailycheck" not in text
