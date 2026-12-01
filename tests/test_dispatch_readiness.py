"""Writer-fence dispatch_readiness probe: applicability, fence, no attempt mutation."""
from __future__ import annotations

import errno
import fcntl
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import routing_writer_fence as writer
from scripts.blue_green import deploy_state as ds
from scripts.prod_agent import dispatch_readiness_adapter as adapter
from scripts.prod_agent import relay_git
from scripts.prod_agent.relay_pipeline import RelayPipeline
from scripts.prod_agent.relay_protocol import RoutingSwitchBlocked
from scripts.prod_agent.relay_vps import Server

ROOT = Path(__file__).resolve().parents[1]


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _commit(repo, message, *, stockout):
    migrations = repo / "migrations"
    migrations.mkdir(exist_ok=True)
    (repo / "README").write_text(message + "\n")
    path = migrations / "routing_stockout.py"
    if stockout:
        path.write_text("# fixture stockout migration\n")
    elif path.exists():
        path.unlink()
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")


def _seed_pair(tmp_path, *, base_stockout, head_stockout, include_head_in_seed):
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "--template=")
    base, _ = _commit(repo, "base", stockout=base_stockout)
    head, tree = _commit(repo, "head", stockout=head_stockout)
    seed = relay_git.make_store(tmp_path / "seed.git")
    tip = head if include_head_in_seed else base
    relay_git.git(repo, "pack-objects", "--revs", str(seed / "objects/pack/pack"),
                  input=(tip + "\n").encode())
    expected = {
        "pr": 64, "pr_id": 1, "pr_node": "synthetic64", "head": head, "base": base,
        "ref": "refs/heads/candidate", "tree": tree, "attempt": "a" * 32,
        "generation": 21, "source": "b" * 64,
    }
    return seed, expected


def _server(tmp_path, seed, expected):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    ds.save_state(state, ds._empty_state())
    vps = object.__new__(Server)
    # Readiness uses protected local seed objects only (no anonymous fetch).
    vps.profile = {}
    vps.fixture = None
    vps.expected = expected
    vps.directory = state
    vps.seed = seed
    vps.work = state / ("relay-" + expected["attempt"])
    vps.source = lambda: None
    return vps


def _binding(expected):
    return {
        "pr": expected["pr"], "head": expected["head"], "base": expected["base"],
        "generation": expected["generation"], "attempt": expected["attempt"],
        "tree": expected["tree"],
    }


def test_stockout_helper_distinguishes_missing_objects(tmp_path):
    seed, expected = _seed_pair(tmp_path, base_stockout=True, head_stockout=True,
                                include_head_in_seed=False)
    assert relay_git.stockout_release(seed, expected["base"]) is True
    assert relay_git.stockout_release(seed, expected["head"]) is None
    assert relay_git.stockout_release(seed, "0" * 40) is None


def test_ready_when_base_applicable_and_fence_disabled(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=True, head_stockout=True,
                                include_head_in_seed=False)
    vps = _server(tmp_path, seed, expected)
    fence = tmp_path / "routing-writes.lock"
    fence.write_text("disabled\n")
    monkeypatch.setattr(writer, "_open_fence", lambda _: os.open(fence, os.O_RDONLY))
    before = ds.load_state(vps.directory, strict=True)
    started = time.perf_counter()
    row = vps.dispatch_readiness()
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert row["readiness"] == "ready"
    assert "binding" not in row
    assert row["target"] == expected
    assert adapter.project(row, expected=expected)["target"] == _binding(expected)
    assert "reason" not in row
    assert not vps.work.exists()
    assert ds.load_state(vps.directory, strict=True) == before
    assert elapsed_ms < 500, elapsed_ms


@pytest.mark.parametrize("fence_state", ["enabled", "missing", "locked"])
def test_applicable_fence_failures_block_safely(tmp_path, monkeypatch, fence_state):
    seed, expected = _seed_pair(tmp_path, base_stockout=True, head_stockout=False,
                                include_head_in_seed=False)
    vps = _server(tmp_path, seed, expected)
    path = tmp_path / "routing-writes.lock"
    if fence_state == "enabled":
        path.write_text("enabled\n")
        monkeypatch.setattr(writer, "_open_fence", lambda _: os.open(path, os.O_RDONLY))
    elif fence_state == "missing":
        monkeypatch.setattr(writer, "_open_fence",
                            lambda _: (_ for _ in ()).throw(OSError("missing")))
    else:
        path.write_text("disabled\n")
        monkeypatch.setattr(writer, "_open_fence", lambda _: os.open(path, os.O_RDONLY))

        def locked(fd, op):
            if op & fcntl.LOCK_EX:
                raise BlockingIOError(errno.EWOULDBLOCK, "fence held")
            raise AssertionError(op)

        monkeypatch.setattr(writer.fcntl, "flock", locked)
    before = ds.load_state(vps.directory, strict=True)
    row = vps.dispatch_readiness()
    assert row["readiness"] == "blocked"
    assert row["reason"] == "writer_unfenced"
    assert row["target"] == expected
    assert ds.load_state(vps.directory, strict=True) == before


def test_not_applicable_only_when_both_trees_lack_migration(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=False, head_stockout=False,
                                include_head_in_seed=True)
    vps = _server(tmp_path, seed, expected)
    fence = tmp_path / "routing-writes.lock"
    fence.write_text("enabled\n")
    opened = []

    def tracking_open(path):
        opened.append(path)
        return os.open(fence, os.O_RDONLY)

    monkeypatch.setattr(writer, "_open_fence", tracking_open)
    row = vps.dispatch_readiness()
    assert row["readiness"] == "not_applicable"
    assert "reason" not in row
    assert opened == []


def test_base_absence_without_head_proof_is_unavailable(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=False, head_stockout=True,
                                include_head_in_seed=False)
    vps = _server(tmp_path, seed, expected)
    called = []
    fetched = []

    def boom(*_a, **_k):
        called.append(True)
        raise AssertionError("fence must not run without H proof")

    def no_fetch(*_a, **_k):
        fetched.append(True)
        raise AssertionError("readiness must not anonymous-fetch")

    # Patch the name bound inside relay_vps after import.
    monkeypatch.setattr("scripts.prod_agent.relay_vps.routing_writer_fence", boom)
    monkeypatch.setattr("scripts.prod_agent.relay_vps.objects.fetch", no_fetch)
    row = vps.dispatch_readiness()
    assert row["readiness"] == "unavailable"
    assert row["reason"] == "objects_unavailable"
    assert called == []
    assert fetched == []


def test_proven_head_only_stockout_is_applicable(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=False, head_stockout=True,
                                include_head_in_seed=True)
    vps = _server(tmp_path, seed, expected)
    fence = tmp_path / "routing-writes.lock"
    fence.write_text("disabled\n")
    monkeypatch.setattr(writer, "_open_fence", lambda _: os.open(fence, os.O_RDONLY))
    assert vps.dispatch_readiness()["readiness"] == "ready"


def test_missing_local_head_is_unavailable_without_fetch(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=False, head_stockout=True,
                                include_head_in_seed=False)
    vps = _server(tmp_path, seed, expected)
    vps.profile["anonymous_proxy"] = "http://127.0.0.1:9"
    fetched = []

    def no_fetch(*_a, **_k):
        fetched.append(True)
        return False

    monkeypatch.setattr("scripts.prod_agent.relay_vps.objects.fetch", no_fetch)
    row = vps.dispatch_readiness()
    assert row["readiness"] == "unavailable"
    assert row["reason"] == "objects_unavailable"
    assert fetched == []


def test_inconsistent_configured_head_tree_is_unavailable(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=False, head_stockout=True,
                                include_head_in_seed=True)
    expected = {**expected, "tree": "0" * 40}
    vps = _server(tmp_path, seed, expected)
    monkeypatch.setattr("scripts.prod_agent.relay_vps.routing_writer_fence",
                        lambda **_k: (_ for _ in ()).throw(AssertionError("no fence")))
    row = vps.dispatch_readiness()
    assert row["readiness"] == "unavailable"
    assert row["reason"] == "objects_unavailable"


def test_damaged_head_migration_subtree_is_unavailable(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=False, head_stockout=True,
                                include_head_in_seed=True)
    vps = _server(tmp_path, seed, expected)
    real_git = relay_git.git

    def broken(repo, *args, **kwargs):
        if args[:1] == ("ls-tree",):
            raise subprocess.CalledProcessError(128, args, stderr=b"bad object")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr("scripts.prod_agent.relay_vps.objects.git", broken)
    monkeypatch.setattr("scripts.prod_agent.relay_vps.routing_writer_fence",
                        lambda **_k: (_ for _ in ()).throw(AssertionError("no fence")))
    row = vps.dispatch_readiness()
    assert row["readiness"] == "unavailable"
    assert row["reason"] == "objects_unavailable"


def test_unsupported_operation_fails_closed(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=True, head_stockout=True,
                                include_head_in_seed=False)
    vps = _server(tmp_path, seed, expected)
    vps.profile["worker_signers"] = str(tmp_path / "signers")
    monkeypatch.setattr("scripts.prod_agent.relay_vps.checked_file",
                        lambda *a, **k: tmp_path / "signers")
    monkeypatch.setattr("scripts.prod_agent.relay_vps.verify", lambda *a, **k: None)
    with pytest.raises(ValueError, match="unsupported relay operation"):
        vps.dispatch({"op": "not_a_real_op", "target": expected}, b"")


def test_positive_readiness_does_not_weaken_later_writer_unfenced(tmp_path, monkeypatch):
    seed, expected = _seed_pair(tmp_path, base_stockout=True, head_stockout=True,
                                include_head_in_seed=True)
    vps = _server(tmp_path, seed, expected)
    fence = tmp_path / "routing-writes.lock"
    fence.write_text("disabled\n")
    monkeypatch.setattr(writer, "_open_fence", lambda _: os.open(fence, os.O_RDONLY))
    assert vps.dispatch_readiness()["readiness"] == "ready"
    fence.write_text("enabled\n")
    # Independent runtime recheck still maps fence failure to writer_unfenced.
    with pytest.raises(OSError):
        with writer.routing_writer_fence(switching=True):
            pass
    port = object.__new__(RelayPipeline)
    port.server = vps
    port.policy = SimpleNamespace(location=lambda _: seed)
    port.value = {"source_db": str(tmp_path / "db"), "nginx_conf": str(tmp_path / "nginx.conf")}
    vps.profile["source_db_identity"] = "c" * 64
    (tmp_path / "db").mkdir()
    (tmp_path / "nginx.conf").write_text("set $dc_active_upstream blue;\n")
    with pytest.raises(RoutingSwitchBlocked, match="writer_unfenced"):
        with port._routing_switch_guard("switch"):
            pass


def _expected_fixture():
    return {"pr": 1, "head": "a" * 40, "base": "b" * 40, "generation": 2,
            "attempt": "c" * 32, "tree": "e" * 40, "ref": "refs/heads/x",
            "source": "d" * 64, "pr_id": 3, "pr_node": "n"}


def test_adapter_projects_contract_and_exit_codes(capsys):
    expected = _expected_fixture()
    public = _binding(expected)
    row = {
        "readiness": "blocked",
        "reason": "writer_unfenced",
        "target": expected,
    }
    assert adapter.project(row, expected=expected) == {
        "readiness": "blocked",
        "reason": "writer_unfenced",
        "target": public,
    }
    assert adapter.present(row, expected=expected) == 0
    assert '"readiness":"blocked"' in capsys.readouterr().out
    unavailable = {"readiness": "unavailable", "reason": "objects_unavailable",
                   "target": expected}
    assert adapter.present(unavailable, expected=expected) == 0
    worker = SimpleNamespace(
        expected=expected,
        dispatch_readiness=lambda: {"readiness": "ready", "target": expected},
    )
    assert adapter.invoke(worker)["readiness"] == "ready"
    assert adapter.LOCAL_ARGV == "readiness"
    assert 'choices += ("readiness",)' in adapter.ADOPTION_SNIPPET
    assert 'args.command == "readiness"' in adapter.ADOPTION_SNIPPET
    assert "expected=worker.expected" in adapter.ADOPTION_SNIPPET


def test_contradictory_ready_with_error_is_denied():
    expected = _expected_fixture()
    with pytest.raises(ValueError, match="dispatch readiness shape"):
        adapter.project(
            {"readiness": "ready", "error": "relay_denied_or_unconfirmed",
             "target": expected},
            expected=expected,
        )


def test_crossed_reason_codes_are_denied():
    expected = _expected_fixture()
    with pytest.raises(ValueError, match="dispatch readiness reason"):
        adapter.project(
            {"readiness": "unavailable", "reason": "writer_unfenced",
             "target": expected},
            expected=expected,
        )
    with pytest.raises(ValueError, match="dispatch readiness reason"):
        adapter.project(
            {"readiness": "blocked", "reason": "objects_unavailable",
             "target": expected},
            expected=expected,
        )


def test_reasonless_blocked_and_unavailable_exit_zero(capsys):
    expected = _expected_fixture()
    public = _binding(expected)
    assert adapter.project({"readiness": "blocked", "target": expected},
                           expected=expected) == {
        "readiness": "blocked", "target": public,
    }
    assert adapter.present({"readiness": "blocked", "target": expected},
                           expected=expected) == 0
    assert adapter.present({"readiness": "unavailable", "target": expected},
                           expected=expected) == 0
    out = capsys.readouterr().out
    assert '"readiness":"blocked"' in out and '"readiness":"unavailable"' in out
    assert "reason" not in out


def test_status_shaped_reply_is_denied():
    expected = _expected_fixture()
    with pytest.raises(ValueError, match="dispatch readiness shape"):
        adapter.project({"phase": "absent", "target": expected}, expected=expected)


def test_extra_binding_or_ok_fields_are_denied():
    expected = _expected_fixture()
    with pytest.raises(ValueError, match="dispatch readiness shape"):
        adapter.project(
            {"readiness": "ready", "target": expected, "binding": _binding(expected)},
            expected=expected,
        )
    with pytest.raises(ValueError, match="dispatch readiness shape"):
        adapter.project(
            {"readiness": "blocked", "target": expected, "ok": True},
            expected=expected,
        )


def test_worker_wrapper_allowlist_includes_local_readiness_argv():
    text = (ROOT / "deploy/scripts/dailycheck-relay-worker").read_text()
    assert "|readiness|" in text.replace("\n", "") or "readiness|" in text
    assert "dispatch_readiness" not in text
    assert adapter.LOCAL_ARGV == "readiness"
    assert adapter.OPERATION == "dispatch_readiness"
