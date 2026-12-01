# -*- coding: utf-8 -*-
"""
A consumer that calls several endpoints of the same provider (issue #4).

Before: the DiGraph kept one edge per consumer → provider pair, so registering a
second endpoint silently replaced the first.
"""
import pytest

from graph.consumer_finder import find_affected_consumers
from graph.dependency_graph import ConsumptionEdge, DependencyGraph, ServiceNode, edge_uses
from graph.graph_store import GraphStore
from analyzer.impact_scorer import score_impact
from contracts.models import BreakingChangeType, ContractChange, ContractDiff


def _graph() -> DependencyGraph:
    g = DependencyGraph()
    for name in ("payment", "order"):
        g.add_service(ServiceNode(name=name, repo=f"org/{name}"))
    g.add_consumption(ConsumptionEdge("payment", "order", "/api/v1/orders/{id}", ["GET"], "critical"))
    g.add_consumption(ConsumptionEdge("payment", "order", "/api/v1/orders", ["POST"], "medium"))
    return g


def test_second_endpoint_is_added_not_replaced():
    g = _graph()
    uses = g.uses("payment", "order")
    assert [(u["endpoint_pattern"], u["methods"], u["criticality"]) for u in uses] == [
        ("/api/v1/orders/{id}", ["GET"], "critical"),
        ("/api/v1/orders", ["POST"], "medium"),
    ]
    data = g._g.edges["payment", "order"]
    # Summary attributes: most critical use, union of methods
    assert data["endpoint_pattern"] == "/api/v1/orders/{id}"
    assert data["criticality"] == "critical"
    assert data["methods"] == ["GET", "POST"]


def test_same_pattern_again_updates_that_use():
    g = _graph()
    g.add_consumption(ConsumptionEdge("payment", "order", "/api/v1/orders", ["POST", "PUT"], "high"))
    uses = g.uses("payment", "order")
    assert len(uses) == 2
    assert {"endpoint_pattern": "/api/v1/orders", "methods": ["POST", "PUT"], "criticality": "high"} in uses


@pytest.mark.parametrize("changed, expected_crit", [
    ("GET /api/v1/orders/{id}", "critical"),
    ("POST /api/v1/orders", "medium"),
])
def test_each_use_reaches_the_consumer(changed, expected_crit):
    found = find_affected_consumers(_graph(), "order", [changed])
    assert [c.consumer for c in found] == ["payment"]
    assert found[0].edge_criticality == expected_crit


def test_unused_method_still_filtered():
    assert find_affected_consumers(_graph(), "order", ["DELETE /api/v1/orders/{id}"]) == []


def test_impact_score_counts_consumer_once_at_highest_matching_weight():
    g = _graph()
    # Both uses' patterns are substrings of the changed endpoint → still one consumer
    assert g.impact_score("order", ["GET /api/v1/orders/{id}"]) == pytest.approx(0.1)


def test_critical_consumer_found_through_second_use():
    g = DependencyGraph()
    g.add_consumption(ConsumptionEdge("payment", "order", "/api/v1/orders", ["POST"], "low"))
    g.add_consumption(ConsumptionEdge("payment", "order", "/api/v1/refunds", ["POST"], "critical"))
    diff = ContractDiff(service="order", base_version="1", head_version="2", changes=[
        ContractChange(change_type=BreakingChangeType.ENDPOINT_REMOVED, is_breaking=True,
                       endpoint="POST /api/v1/refunds", severity="critical"),
    ])
    assert score_impact(diff, g, "order").critical_consumers == ["payment"]


def test_provider_not_in_graph_has_no_consumers():
    # Previously raised NetworkXError("The node ... is not in the digraph.")
    g = _graph()
    assert g.direct_consumers("unregistered") == []
    assert find_affected_consumers(g, "unregistered", ["GET /api/v1/x"]) == []


def test_legacy_single_edge_without_uses():
    data = {"endpoint_pattern": "/api/v2/users/{id}", "methods": ["get"], "criticality": "high"}
    assert edge_uses(data) == [{"endpoint_pattern": "/api/v2/users/{id}", "methods": ["GET"], "criticality": "high"}]


@pytest.mark.asyncio
async def test_uses_survive_persistence(tmp_path):
    db = str(tmp_path / "graph.db")
    async with GraphStore(db) as store:
        await store.record_consumption(ConsumptionEdge("payment", "order", "/api/v1/orders/{id}", ["GET"], "critical"))
        await store.record_consumption(ConsumptionEdge("payment", "order", "/api/v1/orders", ["POST"], "critical"))
    async with GraphStore(db) as store:
        g = await store.load_graph()
    assert len(g.uses("payment", "order")) == 2
