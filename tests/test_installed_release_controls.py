from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.prod_agent import relay_pipeline, relay_vps


def test_document_only_base_preserves_verified_runtime(monkeypatch):
    server = object.__new__(relay_vps.Server)
    server.expected = {"base": "a" * 40}
    server.profile = {"runtime_base": "b" * 40, "ci_maintenance": {"pin": "synthetic"}}
    server.seed = Path("/synthetic-seed")
    calls = []
    monkeypatch.setattr(relay_vps, "verify_document_history", lambda *args: calls.append(args))
    assert server.runtime_base == "b" * 40
    server.verify_runtime_base()
    assert calls == [(server.seed, "b" * 40, "a" * 40, {"pin": "synthetic"})]


def test_unavailable_stockout_objects_fail_closed(monkeypatch):
    pipeline = object.__new__(relay_pipeline.RelayPipeline)
    pipeline.policy = SimpleNamespace(location=lambda _: Path("/synthetic-seed"))
    monkeypatch.setattr(relay_pipeline.relay_git, "stockout_release", lambda *_args, **_kwargs: None)
    with pytest.raises(ValueError, match="stockout object lookup failed"):
        pipeline._stockout_release("a" * 40)


@pytest.mark.parametrize(
    ("base_available", "head_available", "readiness"),
    [(True, None, "not_applicable"), (False, True, "not_applicable"),
     (False, None, "unavailable"), (None, True, "unavailable")],
)
def test_dispatch_readiness_checks_objects_without_a_writer_fence(
    base_available, head_available, readiness
):
    server = object.__new__(relay_vps.Server)
    server.expected = {"base": "a" * 40, "head": "b" * 40, "tree": "c" * 40}
    server.seed = Path("/synthetic-seed")
    server.source = lambda: None
    server._stockout_at = lambda _, sha, **kwargs: (
        base_available if sha == server.expected["base"] else head_available
    )
    expected = {"target": server.expected, "readiness": readiness}
    if readiness == "unavailable":
        expected["reason"] = "objects_unavailable"
    assert server.dispatch_readiness() == expected
