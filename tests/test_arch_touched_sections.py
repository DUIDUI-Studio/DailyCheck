"""Contract: arch_touched_sections keeps machine-checkable subsystem → § mapping."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "arch_touched_sections.py"


def _load():
    spec = importlib.util.spec_from_file_location("arch_touched_sections", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_subsystem_patterns_compile_and_cover_rd_p1():
    module = _load()
    assert module.SUBSYSTEM_TO_SECTIONS, "mapping must not be empty"
    for pattern, sections in module.SUBSYSTEM_TO_SECTIONS:
        re.compile(pattern)
        assert isinstance(sections, list)

    assert "4. 数据架构" in module.match_subsystem("blueprints/rd_p1_pure.py")
    assert "5. 应用层模块图" in module.match_subsystem("scripts/rd_p1_route_probe.py")
    assert "12. 测试架构" in module.match_subsystem("tests/test_rd_p1_route_probe.py")
    assert module.match_subsystem("docs/ARCHITECTURE.md") == []


def test_cli_paths_mode_emits_suggested_sections(tmp_path):
    module = _load()
    # Direct API (no git): path mode via match_subsystem aggregation mirrors CLI.
    paths = ["blueprints/recipe_cost.py", "scripts/rd_p1_synth_seed.py"]
    sections = {s for p in paths for s in module.match_subsystem(p)}
    assert "5. 应用层模块图" in sections
    assert "6. 蓝图依赖关系" in sections
