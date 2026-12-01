# -*- coding: utf-8 -*-
"""
Human-review gate through the webhook API (issues #2 and #3).

Runs the real FastAPI app and the real LangGraph pipeline, with the agents
replaced by offline fakes, and checks that:
  - a run that hits the gate is reported as "paused", with an honest verdict;
  - /hitl/approve resumes it to Phase 4 (instead of restarting from Phase 1);
  - /hitl/reject ends it at pipeline_rejected, with a rejection report;
  - only paused runs can be approved or rejected.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import api.webhook as webhook
import pipeline.phase1 as phase1
import pipeline.phase2 as phase2
import pipeline.phase3 as phase3
import pipeline.uncertainty_classifier as uncertainty_classifier
from agents.contract_compliance_agent import ComplianceResult


CONSUMERS = ["svc-b", "svc-c"]


class _FakeExtractor:
    calls = 0

    def __init__(self, *a, **kw):
        pass

    async def run(self, state):
        _FakeExtractor.calls += 1
        return {
            "current_contract": None,
            "previous_contract": None,
            "contract_diff": {"changes": [], "breaking_count": 1},
            "changed_endpoints": [{"endpoint": "GET /api/v1/things/{id}"}],
            "breaking_changes": [{
                "change_type": "endpoint_removed", "endpoint": "GET /api/v1/things/{id}",
                "field": "", "before": "", "after": "", "severity": "critical",
                "description": "Endpoint GET /api/v1/things/{id} was removed",
            }],
        }


class _FakeGraphAgent:
    def __init__(self, *a, **kw):
        pass

    async def run(self, state):
        return {
            "dependency_graph": {"nodes": [], "links": []},
            "downstream_consumers": [
                {"consumer": c, "repo": f"org/{c}", "team": "", "slack_channel": "",
                 "consuming_endpoints": ["/api/v1/things/{id}"], "edge_methods": ["GET"],
                 "edge_criticality": "medium", "is_direct": True, "hop_depth": 1}
                for c in CONSUMERS
            ],
            "impact_radius": len(CONSUMERS),
            "impact_score": 0.3,
            "affected_services": CONSUMERS,
            "hitl_required": False,
        }


def _fake_compliance(verdict: str, confidence: float):
    class _FakeCompliance:
        def __init__(self, *a, **kw):
            pass

        async def run(self, consumer, contract_diff, usage_patterns, hop_depth=1):
            return ComplianceResult(consumer=consumer, verdict=verdict,
                                    reasoning="fake", confidence=confidence)
    return _FakeCompliance


async def _no_classification(*a, **kw):
    return {}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("CALIBRATION_ENABLED", "false")
    monkeypatch.setenv("CONTRACT_REGISTRY_DB", str(tmp_path / "registry.db"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(webhook, "CALIBRATION_ENABLED", False)
    monkeypatch.setattr(webhook, "GITHUB_WEBHOOK_SECRET", "")
    monkeypatch.setattr(webhook, "MONITORED_REPOS", set())
    monkeypatch.setattr(webhook, "_runs", {})
    monkeypatch.setattr(phase1, "ContractExtractorAgent", _FakeExtractor)
    monkeypatch.setattr(phase2, "DependencyGraphAgent", _FakeGraphAgent)
    monkeypatch.setattr(uncertainty_classifier, "classify_all_low_confidence", _no_classification)
    _FakeExtractor.calls = 0
    return TestClient(webhook.app)


def _open_pr(client) -> str:
    r = client.post(
        "/webhook/github",
        json={
            "action": "opened",
            "pull_request": {"number": 7, "head": {"sha": "h"}, "base": {"sha": "b", "ref": "main"}},
            "repository": {"full_name": "org/svc-a"},
        },
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert r.status_code == 200, r.text
    return r.json()["run_id"]


def test_breaking_run_pauses_then_approve_resumes_to_report(client, monkeypatch):
    monkeypatch.setattr(phase3, "ContractComplianceAgent", _fake_compliance("BREAKING", 0.9))
    run_id = _open_pr(client)

    run = client.get(f"/runs/{run_id}").json()
    assert run["status"] == "paused"
    assert run["summary"]["hitl_required"] is True
    assert run["summary"]["overall_verdict"] == "BREAKING"
    assert run["summary"]["breaking_consumers"] == 2
    assert run["final_report"] is None
    assert _FakeExtractor.calls == 1

    r = client.post(f"/hitl/approve/{run_id}", json={"decision": "approve", "reviewer": "qa-lead"})
    assert r.status_code == 200
    assert r.json()["status"] == "resumed"

    run = client.get(f"/runs/{run_id}").json()
    assert run["status"] == "completed"
    assert "# Cross-Repo Impact Report" in run["final_report"]
    assert run["summary"]["overall_verdict"] == "BREAKING"
    # Resumed from the gate, not restarted from Phase 1
    assert _FakeExtractor.calls == 1


def test_uncertainty_pause_is_not_reported_as_breaking(client, monkeypatch):
    # Model unreachable: every consumer UNCERTAIN at confidence 0 → uncertainty trigger
    monkeypatch.setattr(phase3, "ContractComplianceAgent", _fake_compliance("UNCERTAIN", 0.0))
    run_id = _open_pr(client)

    run = client.get(f"/runs/{run_id}").json()
    assert run["status"] == "paused"
    assert run["summary"]["hitl_required"] is True
    assert run["summary"]["breaking_consumers"] == 0
    assert run["summary"]["overall_verdict"] == "UNCERTAIN"


def test_reject_ends_run_with_rejection_report(client, monkeypatch):
    monkeypatch.setattr(phase3, "ContractComplianceAgent", _fake_compliance("BREAKING", 0.9))
    run_id = _open_pr(client)

    r = client.post(f"/hitl/reject/{run_id}",
                    json={"decision": "reject", "reviewer": "qa-lead", "comment": "keep v1"})
    assert r.status_code == 200

    run = client.get(f"/runs/{run_id}").json()
    assert run["status"] == "completed"
    assert run["final_report"].startswith("# Cross-Repo Pipeline Rejected")
    assert "keep v1" in run["final_report"]
    state = webhook._runs[run_id]["state"]
    assert state["hitl_decision"] == "reject"
    assert state["hitl_reviewer"] == "qa-lead"
    assert _FakeExtractor.calls == 1


def test_only_paused_runs_can_be_resumed(client, monkeypatch):
    monkeypatch.setattr(phase3, "ContractComplianceAgent", _fake_compliance("BREAKING", 0.9))
    run_id = _open_pr(client)
    assert client.post(f"/hitl/approve/{run_id}", json={"decision": "approve", "reviewer": "a"}).status_code == 200
    # Already completed: a second decision is refused
    again = client.post(f"/hitl/approve/{run_id}", json={"decision": "approve", "reviewer": "a"})
    assert again.status_code == 409
    assert client.post("/hitl/approve/nope", json={"decision": "approve", "reviewer": "a"}).status_code == 404


def test_monitored_repos_allow_list(client, monkeypatch):
    monkeypatch.setattr(webhook, "MONITORED_REPOS", {"org/other"})
    r = client.post(
        "/webhook/github",
        json={"action": "opened",
              "pull_request": {"number": 7, "head": {"sha": "h"}, "base": {"sha": "b", "ref": "main"}},
              "repository": {"full_name": "org/svc-a"}},
        headers={"X-GitHub-Event": "pull_request"},
    )
    assert r.json() == {"status": "ignored", "repo": "org/svc-a", "reason": "not in MONITORED_REPOS"}
