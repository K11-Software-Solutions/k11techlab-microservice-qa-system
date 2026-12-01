# -*- coding: utf-8 -*-
"""
Issue #6: new contract versions reach the SQLite registry when no MCP client is set.
Issue #5: settings documented in .env.example are read, with the documented defaults.
"""
import importlib
from datetime import datetime, timedelta, timezone

import pytest
import yaml

import agents.contract_extractor_agent as cea
from agents.contract_extractor_agent import ContractExtractorAgent
from contracts.registry import ContractRegistry


def _spec(version: str, with_by_id: bool) -> str:
    paths = {"/api/v1/things": {"get": {"responses": {"200": {"description": "ok"}}}}}
    if with_by_id:
        paths["/api/v1/things/{id}"] = {"get": {"responses": {"200": {"description": "ok"}}}}
    return yaml.safe_dump({"openapi": "3.0.0", "info": {"title": "t", "version": version}, "paths": paths})


@pytest.mark.asyncio
async def test_head_contract_stored_in_sqlite_without_mcp(monkeypatch, tmp_path):
    db = str(tmp_path / "registry.db")
    monkeypatch.setenv("CONTRACT_REGISTRY_DB", db)

    async def fake_files(repo, pr, log):
        return ["openapi.yaml"]

    async def fake_fetch(self, repo, path, ref="HEAD"):
        return _spec("2.0.0", with_by_id=False) if ref == "head-sha" else _spec("1.0.0", with_by_id=True)

    monkeypatch.setattr(cea, "_github_pr_files", fake_files)
    monkeypatch.setattr(ContractExtractorAgent, "_fetch_file", fake_fetch)

    out = await ContractExtractorAgent().run({
        "repo_name": "org/svc-a", "pr_number": 1, "pr_diff": "",
        "head_sha": "head-sha", "base_sha": "base-sha",
    })
    assert len(out["breaking_changes"]) == 1

    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    async with ContractRegistry(db) as reg:
        stored = await reg.get_contract("svc-a")
        history = await reg.get_contract_history_since("svc-a", since)
    assert stored is not None and stored.sha == "head-sha"
    assert len(history) == 1


def test_hitl_thresholds_read_from_environment(monkeypatch):
    import analyzer.impact_scorer as scorer
    monkeypatch.setenv("IMPACT_HITL_THRESHOLD", "0.45")
    monkeypatch.setenv("BREAKING_CONSUMER_HITL_COUNT", "1")
    try:
        importlib.reload(scorer)
        assert scorer.IMPACT_HITL_THRESHOLD == 0.45
        assert scorer.BREAKING_CONSUMER_HITL_COUNT == 1
    finally:
        monkeypatch.delenv("IMPACT_HITL_THRESHOLD")
        monkeypatch.delenv("BREAKING_CONSUMER_HITL_COUNT")
        importlib.reload(scorer)
    assert scorer.IMPACT_HITL_THRESHOLD == 0.60
    assert scorer.BREAKING_CONSUMER_HITL_COUNT == 2


def test_default_llm_is_anthropic_haiku(monkeypatch):
    from agents.contract_compliance_agent import _default_llm
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    llm = _default_llm()
    assert type(llm).__name__ == "ChatAnthropic"
    assert llm.model == "claude-haiku-4-5"


def test_depth_decay_default(monkeypatch):
    import pipeline.phase3 as phase3
    monkeypatch.delenv("DEPTH_DECAY", raising=False)
    try:
        importlib.reload(phase3)
        assert phase3.DEPTH_DECAY == 0.70
    finally:
        importlib.reload(phase3)
