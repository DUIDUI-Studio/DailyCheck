"""Exercise the Carl replay through Flask and four independent SQLite files."""

from scripts.rd_center_carl_replay import run_replay


def test_carl_replay(tmp_path, monkeypatch):
    run_replay(tmp_path, monkeypatch.setattr)
