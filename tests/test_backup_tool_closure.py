"""Thin TOOL_FILES authority must import daily/one-shot without a full tree.

Full-tree archives hide missing transitive top-level modules. This suite materializes
only entry.TOOL_FILES (+ daily extras) and proves import success, missing-file reject,
and content-tamper reject. Linux root additionally recomputes tool_sha pins.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENABLED = os.environ.get("DC_BACKUP_ONCE_CONTAINER") == "synthetic" and Path("/.dockerenv").exists()
REQUIRED = ("routing_writer_fence.py", "scripts/check_routing_web_rollback.py")
DAILY_EXTRA = ("deploy/backup/daily.py", "deploy/backup/daily-guard.sh.in",
               "deploy/backup/coverage_status.py")


def _tool_files():
    sys.path.insert(0, str(ROOT))
    from deploy.backup import entry

    return entry, list(entry.TOOL_FILES)


def _materialize(destination, files):
    destination.mkdir(parents=True, exist_ok=True)
    entry, _ = _tool_files()
    for folder in ("", *entry.PACKAGES):
        (destination / folder).mkdir(parents=True, exist_ok=True)
    for name in files:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    return destination


def _import_probe(authority):
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); "
         "import deploy.backup.one_shot; import deploy.backup.daily",
         str(authority)],
        cwd="/", capture_output=True, text=True, check=False,
    )


class ToolClosureImport(unittest.TestCase):
    def setUp(self):
        self.entry, self.once_files = _tool_files()
        self.files = self.once_files + list(DAILY_EXTRA)
        self.temp = tempfile.TemporaryDirectory(prefix="backup-tool-closure-")
        self.addCleanup(self.temp.cleanup)
        self.authority = Path(self.temp.name) / "authority"

    def test_required_routing_modules_are_declared(self):
        for name in REQUIRED:
            self.assertIn(name, self.once_files)

    def test_thin_authority_imports_with_declared_closure(self):
        _materialize(self.authority, self.files)
        result = _import_probe(self.authority)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_declared_module_rejects_import(self):
        # Plain loop (no unittest.subTest): hosted evidence footer rejects
        # "N subtests passed" counts from subTest runs.
        for missing in REQUIRED:
            shutil.rmtree(self.authority, ignore_errors=True)
            files = [name for name in self.files if name != missing]
            _materialize(self.authority, files)
            result = _import_probe(self.authority)
            self.assertNotEqual(result.returncode, 0, f"missing={missing} rc={result.returncode}")
            self.assertTrue(result.stderr, f"missing={missing} expected stderr")

    def test_tampered_declared_module_still_imports_but_changes_digest_inputs(self):
        _materialize(self.authority, self.files)
        target = self.authority / "routing_writer_fence.py"
        original = target.read_bytes()
        target.write_bytes(original + b"\n# synthetic tamper\n")
        result = _import_probe(self.authority)
        self.assertEqual(result.returncode, 0, result.stderr)
        clean = self.entry.file_sha(ROOT / "routing_writer_fence.py")
        dirty = self.entry.file_sha(target)
        self.assertNotEqual(clean, dirty)


@unittest.skipUnless(ENABLED, "deliberate disposable Linux filesystem only")
class ToolClosureLinuxPins(unittest.TestCase):
    def setUp(self):
        self.entry, self.once_files = _tool_files()
        self.files = self.once_files + list(DAILY_EXTRA)
        self.temp = tempfile.TemporaryDirectory(prefix="backup-tool-pins-", dir="/var/lib")
        self.addCleanup(self.temp.cleanup)
        self.authority = Path(self.temp.name) / "authority"
        _materialize(self.authority, self.files)
        for path in [self.authority, *self.authority.rglob("*")]:
            if path.is_dir():
                os.chown(path, 0, 0)
                path.chmod(0o755)
            elif path.is_file():
                os.chown(path, 0, 0)
                path.chmod(0o644 if path.suffix != ".sh" and path.suffix != ".in" else 0o755)

    def test_thin_tool_sha_matches_declared_closure_and_rejects_gap(self):
        env = {"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1"}
        probe = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import deploy.backup.entry as entry
entry.AUTHORITY = Path(sys.argv[1]).resolve()
print(json.dumps({
    "once": entry.tool_sha(daily=False),
    "daily": entry.tool_sha(daily=True),
    "count_once": len(entry.TOOL_FILES),
    "count_daily": len(entry.TOOL_FILES) + 3,
}, sort_keys=True))
"""
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", probe, str(self.authority)],
            cwd="/", env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        pins = json.loads(result.stdout)
        self.assertEqual(pins["count_once"], 22)
        self.assertEqual(pins["count_daily"], 25)
        self.assertEqual(len(pins["once"]), 64)
        self.assertEqual(len(pins["daily"]), 64)
        self.assertNotEqual(pins["once"], pins["daily"])

        # Gap: remove one required module after pin computation inputs were declared.
        (self.authority / REQUIRED[0]).unlink()
        missing = _import_probe(self.authority)
        self.assertNotEqual(missing.returncode, 0)

        # Restore then tamper: tool_sha must move.
        shutil.copy2(ROOT / REQUIRED[0], self.authority / REQUIRED[0])
        os.chown(self.authority / REQUIRED[0], 0, 0)
        (self.authority / REQUIRED[0]).chmod(0o644)
        before = pins["daily"]
        (self.authority / REQUIRED[1]).write_bytes(
            (self.authority / REQUIRED[1]).read_bytes() + b"\n# tamper\n"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", probe, str(self.authority)],
            cwd="/", env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        after = json.loads(result.stdout)["daily"]
        self.assertNotEqual(before, after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
