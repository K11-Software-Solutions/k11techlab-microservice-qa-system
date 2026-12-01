# -*- coding: utf-8 -*-
# Copyright 2026 Kavita Jadhav / K11 Software Solutions LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
graph/dependency_graph.py
──────────────────────────
Directed dependency graph over microservices.
Edge A → B means "service A consumes an API provided by service B".
When B changes a contract, A is a downstream consumer that may break.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Iterator

try:
    import networkx as nx
except ImportError:
    nx = None   # graceful degradation for environments without networkx

logger = logging.getLogger(__name__)


@dataclass
class ServiceNode:
    name:       str
    repo:       str
    team:       str = ""
    slack_channel: str = ""


@dataclass
class ConsumptionEdge:
    consumer:         str    # service that calls the API
    provider:         str    # service that owns the API
    endpoint_pattern: str    # e.g. "/api/v2/users/*"
    methods:          list[str] = field(default_factory=list)
    criticality:      str = "medium"   # low | medium | high | critical


class DependencyGraph:
    """
    Directed graph: consumer → provider (arrows point TO the dependency).
    "Who calls whom" — traversal finds all services that will break if
    a provider changes.
    """

    def __init__(self) -> None:
        if nx is None:
            raise ImportError("networkx is required: pip install networkx")
        self._g: nx.DiGraph = nx.DiGraph()

    def add_service(self, node: ServiceNode) -> None:
        self._g.add_node(node.name, **{
            "repo": node.repo, "team": node.team,
            "slack_channel": node.slack_channel,
        })

    def add_consumption(self, edge: ConsumptionEdge) -> None:
        """
        Record that `consumer` depends on `provider` through `edge.endpoint_pattern`.

        A consumer may call several endpoints of the same provider. Each call is kept
        as a separate "use" on the one consumer → provider edge, so recording a second
        endpoint adds to the first instead of replacing it. Recording the same
        endpoint pattern again replaces that use (to update its methods/criticality).

        The edge also keeps summary attributes for code that reads a single value:
          endpoint_pattern — the most critical use's pattern
          methods          — the union of all uses' methods
          criticality      — the highest criticality of any use
        """
        use = {
            "endpoint_pattern": edge.endpoint_pattern,
            "methods":          [m.upper() for m in (edge.methods or [])],
            "criticality":      edge.criticality,
        }
        uses = []
        if self._g.has_edge(edge.consumer, edge.provider):
            uses = [
                u for u in edge_uses(self._g.edges[edge.consumer, edge.provider])
                if u["endpoint_pattern"] != edge.endpoint_pattern
            ]
        uses.append(use)

        top = max(uses, key=lambda u: _CRIT_RANK.get(u["criticality"], 1))
        methods = sorted({m for u in uses for m in u["methods"]})
        self._g.add_edge(
            edge.consumer, edge.provider,
            endpoint_pattern=top["endpoint_pattern"],
            methods=methods,
            criticality=top["criticality"],
            uses=uses,
        )

    def uses(self, consumer: str, provider: str) -> list[dict]:
        """All recorded uses of `provider` by `consumer` ([] if no edge)."""
        if not self._g.has_edge(consumer, provider):
            return []
        return edge_uses(self._g.edges[consumer, provider])

    def downstream_consumers(self, provider: str) -> list[str]:
        """
        Return all services that directly or indirectly consume `provider`.
        Uses reverse traversal: find all nodes with a path TO `provider`.
        """
        if provider not in self._g:
            return []
        rev = self._g.reverse(copy=False)
        return [
            n for n in nx.descendants(rev, provider)
            if n != provider
        ]

    def direct_consumers(self, provider: str) -> list[str]:
        """Return only direct (one-hop) consumers of `provider`."""
        if provider not in self._g:
            return []   # unregistered provider: no known consumers
        rev = self._g.reverse(copy=False)
        return list(rev.successors(provider))

    def shortest_path_edges(self, source: str, target: str) -> list[dict]:
        """
        Return edge data dicts along the shortest path from source to target.
        For a transitive consumer C in chain C→B→A, call with source=C, target=A
        to get [edge_data(C→B), edge_data(B→A)].
        Returns [] if no path exists or either node is missing.
        """
        try:
            path = nx.shortest_path(self._g, source=source, target=target)
        except (nx.NetworkXNoPath, nx.NodeNotFound, nx.exception.NetworkXError):
            return []
        return [dict(self._g.edges[u, v]) for u, v in zip(path[:-1], path[1:])]

    def impact_radius(self, provider: str) -> int:
        """Count of all affected downstream consumers."""
        return len(self.downstream_consumers(provider))

    def impact_score(self, provider: str, changed_endpoints: list[str]) -> float:
        """
        Weighted impact score [0.0, 1.0] considering:
        - Number of downstream consumers
        - Criticality of consuming edges that touch changed endpoints
        """
        consumers = self.downstream_consumers(provider)
        if not consumers:
            return 0.0

        criticality_weights = {"critical": 1.0, "high": 0.75, "medium": 0.5, "low": 0.25}
        total_weight = 0.0
        for consumer in consumers:
            # Each consumer counts once, at the weight of its most critical use
            # that touches a changed endpoint.
            touching = [
                criticality_weights.get(u.get("criticality", "medium"), 0.5)
                for u in self.uses(consumer, provider)
                if any(u["endpoint_pattern"] in changed or changed in u["endpoint_pattern"]
                       for changed in changed_endpoints)
            ]
            if touching:
                total_weight += max(touching)

        # Normalise: max realistic impact = 10 critical consumers
        return min(1.0, total_weight / 10.0)

    def to_dict(self) -> dict:
        return nx.node_link_data(self._g)

    @classmethod
    def from_dict(cls, data: dict) -> "DependencyGraph":
        g = cls()
        g._g = nx.node_link_graph(data)
        return g


_CRIT_RANK = {"critical": 3, "high": 2, "medium": 1, "low": 0}


def edge_uses(edge_data: dict) -> list[dict]:
    """
    The endpoint uses recorded on an edge.

    Edges saved before multi-endpoint support have no "uses" list, only the single
    endpoint_pattern / methods / criticality attributes; treat those as one use.
    """
    if edge_data.get("uses"):
        return [
            {
                "endpoint_pattern": u.get("endpoint_pattern", ""),
                "methods":          [m.upper() for m in (u.get("methods") or [])],
                "criticality":      u.get("criticality", "medium"),
            }
            for u in edge_data["uses"]
        ]
    return [{
        "endpoint_pattern": edge_data.get("endpoint_pattern", ""),
        "methods":          [m.upper() for m in (edge_data.get("methods") or [])],
        "criticality":      edge_data.get("criticality", "medium"),
    }]
