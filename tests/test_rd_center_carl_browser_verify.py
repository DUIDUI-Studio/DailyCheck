"""Contract: Carl headless browser verify entry keeps envelope-only secrets."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rd_center_carl_browser_verify.mjs"


def test_browser_verify_script_requires_envelope_and_avoids_literal_passwords():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "missing --envelope" in text
    assert "chromium" in text
    assert "passwords" in text
    # No hardcoded password assignments in the acceptance driver.
    assert not re.search(r'password\s*=\s*["\'][^"\']+["\']', text, flags=re.I)
    assert "--out" in text
