from contextlib import contextmanager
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


@pytest.mark.parametrize("writer_fenced", [False, True])
def test_dispatch_readiness_uses_writer_fence(monkeypatch, writer_fenced):
    server = object.__new__(relay_vps.Server)
    server.expected = {"head": "a" * 40}
    server.source = lambda: None
    server._dispatch_readiness_applicability = lambda: ("applicable", None)

    @contextmanager
    def fence(*, switching):
        assert switching
        if not writer_fenced:
            raise OSError("synthetic fence unavailable")
        yield

    monkeypatch.setattr(relay_vps, "routing_writer_fence", fence)
    expected = {"target": server.expected, "readiness": "ready"}
    if not writer_fenced:
        expected.update(readiness="blocked", reason="writer_unfenced")
    assert server.dispatch_readiness() == expected
