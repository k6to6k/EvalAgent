"""Integration guard for the A+B unified serve_agent entry."""
from __future__ import annotations

from pathlib import Path

import pytest

from openkb_eval.evolve.management.api_app import create_management_app

import serve_agent


def test_default_entry_uses_single_formal_store_and_wiki_profile(tmp_path: Path) -> None:
    service = serve_agent.build_service(tmp_path / "mgmt.sqlite")
    try:
        assert type(service).__name__ == "FormalManagementService"
        assert service._proposals is None
        assert service._formal_store is not None
        assert set(service._formal_router._executors) == {"judge", "retrieval"}
        retrieval = service._formal_router._executors["retrieval"]
        assert retrieval.target_id == "wiki_zh"
        assert serve_agent.DEFAULT_CONFIG.name == "agent.wiki.yaml"
        app = create_management_app(service, web_dir=str(serve_agent.WEB), identity=lambda _r: ("reviewer_a", "operator"))
        assert app is not None
    finally:
        service.close()


def test_legacy_independent_proposal_db_is_rejected_not_silently_mixed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="已废止 --proposal-db"):
        serve_agent.build_service(tmp_path / "mgmt.sqlite", tmp_path / "proposals.sqlite")


def test_main_refuses_demo_identity_on_non_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib
    import io
    import sys
    monkeypatch.setattr(sys, "argv", ["serve_agent.py", "--host", "0.0.0.0"])
    with contextlib.redirect_stderr(io.StringIO()):
        assert serve_agent.main() == 2


def test_main_refuses_legacy_proposal_db(monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib
    import io
    import sys
    monkeypatch.setattr(sys, "argv", [
        "serve_agent.py", "--proposal-db", "results/proposals.sqlite",
    ])
    with contextlib.redirect_stderr(io.StringIO()):
        assert serve_agent.main() == 2
