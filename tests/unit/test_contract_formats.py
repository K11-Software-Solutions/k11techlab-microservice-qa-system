# -*- coding: utf-8 -*-
"""
Contract coverage beyond OpenAPI paths (issue #8): gRPC and GraphQL field changes,
AsyncAPI 2.x/3.x, content-based detection, several files per PR, and auth changes.
"""
import pytest
import yaml

import agents.contract_extractor_agent as cea
from agents.contract_extractor_agent import ContractExtractorAgent
from analyzer.contract_extractor import detect_contract_format, extract_contract
from contracts.diff import diff_contracts
from contracts.models import ContractFormat


def _diff(name, base_src, head_src):
    base = extract_contract(name, base_src, "svc", "o/svc", "s1")
    head = extract_contract(name, head_src, "svc", "o/svc", "s2")
    return diff_contracts(base, head)


def _summary(diff):
    return sorted((c.change_type.value, c.is_breaking, c.endpoint, c.field) for c in diff.changes)


# ── gRPC ──────────────────────────────────────────────────────────────────────

PROTO = """
syntax = "proto3";
// comment with a { brace
service Orders {
  rpc Get(GetReq) returns (Order) { option deprecated = false; }
  rpc List(ListReq) returns (stream Order);
}
message GetReq { string id = 1; }
message ListReq { int32 page = 1; }
message Order {
  string id = 1;
  int32 total = 2;
  repeated string items = 3;
  message Line { string sku = 1; }
}
"""


def test_grpc_rpcs_parsed_with_options_and_streams():
    c = extract_contract("orders.proto", PROTO, "svc", "o/svc", "s")
    assert sorted(e.path for e in c.endpoints) == ["/Orders/Get", "/Orders/List"]


def test_grpc_response_field_type_change_is_breaking():
    d = _diff("orders.proto", PROTO, PROTO.replace("int32 total = 2", "string total = 2"))
    assert ("field_type_changed", True, "RPC /Orders/Get", "total") in _summary(d)


def test_grpc_response_field_removed_is_breaking():
    d = _diff("orders.proto", PROTO, PROTO.replace("repeated string items = 3;", ""))
    assert ("field_removed", True, "RPC /Orders/Get", "items") in _summary(d)


def test_grpc_field_number_change_is_breaking():
    d = _diff("orders.proto", PROTO, PROTO.replace("int32 total = 2", "int32 total = 4"))
    assert ("incompatible_change", True, "RPC /Orders/Get", "total") in _summary(d)


def test_grpc_one_line_message():
    p1 = 'syntax="proto3"; service S { rpc Get(R) returns (Order); } message Order { string id = 1; int32 total = 2; }'
    d = _diff("o.proto", p1, p1.replace("int32 total", "string total"))
    assert _summary(d) == [("field_type_changed", True, "RPC /S/Get", "total")]


def test_grpc_new_field_is_not_breaking():
    d = _diff("orders.proto", PROTO, PROTO.replace("repeated string items = 3;",
                                                     "repeated string items = 3;\n  string note = 5;"))
    assert all(not c.is_breaking for c in d.changes)


def test_grpc_rpc_removed_still_breaking():
    d = _diff("orders.proto", PROTO, PROTO.replace("rpc List(ListReq) returns (stream Order);", ""))
    assert ("endpoint_removed", True, "RPC /Orders/List", "") in _summary(d)


# ── GraphQL ───────────────────────────────────────────────────────────────────

SDL = '''
"""The order root"""
type Query {
  order(id: ID!): Order
  orders(first: Int = 10): [Order!]!
}
type Mutation { createOrder(input: NewOrder!): Order }
type Order { id: ID! total: Int customer: String! }
input NewOrder { sku: String! }
'''


def test_graphql_return_type_field_type_change():
    d = _diff("schema.graphql", SDL, SDL.replace("total: Int", "total: String"))
    assert ("field_type_changed", True, "QUERY /Query/order", "total") in _summary(d)


def test_graphql_field_removed_and_nullability():
    d = _diff("schema.graphql", SDL, SDL.replace(" customer: String!", ""))
    assert ("field_removed", True, "QUERY /Query/order", "customer") in _summary(d)
    d = _diff("schema.graphql", SDL, SDL.replace("customer: String!", "customer: String"))
    # no longer guaranteed (required → optional)
    assert ("field_removed", True, "QUERY /Query/order", "customer") in _summary(d)


def test_graphql_new_required_argument_is_breaking():
    d = _diff("schema.graphql", SDL, SDL.replace("order(id: ID!)", "order(id: ID!, tenant: ID!)"))
    assert ("required_field_added", True, "QUERY /Query/order", "tenant") in _summary(d)


def test_graphql_new_optional_or_defaulted_argument_is_not_breaking():
    d = _diff("schema.graphql", SDL, SDL.replace("order(id: ID!)", "order(id: ID!, tenant: ID, limit: Int! = 5)"))
    assert all(not c.is_breaking for c in d.changes)


# ── AsyncAPI ──────────────────────────────────────────────────────────────────

ASYNC2 = {
    "asyncapi": "2.6.0",
    "info": {"title": "orders", "version": "1.0.0"},
    "channels": {
        "order.created": {"subscribe": {"message": {"$ref": "#/components/messages/Created"}}},
        "order.cancel": {"publish": {"message": {"payload": {
            "type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}}}},
    },
    "components": {"messages": {"Created": {"payload": {
        "type": "object", "required": ["id", "total"],
        "properties": {"id": {"type": "string"}, "total": {"type": "number"}}}}}},
}


def _async2(mutate=None) -> str:
    import copy
    d = copy.deepcopy(ASYNC2)
    if mutate:
        mutate(d)
    return yaml.safe_dump(d)


def test_asyncapi2_parsed():
    c = extract_contract("asyncapi.yaml", _async2(), "svc", "o/svc", "s")
    assert c.format == ContractFormat.ASYNCAPI
    assert sorted((e.method, e.path) for e in c.endpoints) == [
        ("PUBLISH", "order.cancel"), ("SUBSCRIBE", "order.created")]


def test_asyncapi2_channel_removed_is_breaking():
    d = _diff("asyncapi.yaml", _async2(), _async2(lambda d: d["channels"].pop("order.cancel")))
    assert ("endpoint_removed", True, "PUBLISH order.cancel", "") in _summary(d)


def test_asyncapi2_sent_payload_field_removed_is_breaking():
    def drop_total(d):
        p = d["components"]["messages"]["Created"]["payload"]
        p["properties"].pop("total"); p["required"].remove("total")
    d = _diff("asyncapi.yaml", _async2(), _async2(drop_total))
    assert ("field_removed", True, "SUBSCRIBE order.created", "total") in _summary(d)


def test_asyncapi2_received_payload_new_required_field_is_breaking():
    def add_reason(d):
        p = d["channels"]["order.cancel"]["publish"]["message"]["payload"]
        p["properties"]["reason"] = {"type": "string"}; p["required"].append("reason")
    d = _diff("asyncapi.yaml", _async2(), _async2(add_reason))
    assert ("required_field_added", True, "PUBLISH order.cancel", "reason") in _summary(d)


ASYNC3 = """
asyncapi: 3.0.0
info: {title: orders, version: 1.0.0}
channels:
  created:
    address: order.created
    messages:
      Created:
        payload: {type: object, properties: {id: {type: string}, total: {type: number}}}
operations:
  sendCreated:
    action: send
    channel: {$ref: '#/channels/created'}
"""


def test_asyncapi3_send_payload_type_change_is_breaking():
    d = _diff("events.yaml", ASYNC3, ASYNC3.replace("total: {type: number}", "total: {type: string}"))
    assert ("field_type_changed", True, "SEND order.created", "total") in _summary(d)


# ── Detection by content ──────────────────────────────────────────────────────

def test_detect_contract_format_is_strict():
    assert detect_contract_format('{"openapi": "3.0.0", "paths": {}}') == ContractFormat.OPENAPI
    assert detect_contract_format("asyncapi: 2.6.0\nchannels: {}\n") == ContractFormat.ASYNCAPI
    # Mentions the word but isn't a spec
    assert detect_contract_format("services:\n  docs:\n    image: openapi: latest\n") is None
    assert detect_contract_format("name: build\non: push\n") is None


# ── Authentication ────────────────────────────────────────────────────────────

def _oas(security_top=None, op_security=None) -> str:
    op = {"responses": {"200": {"description": "ok"}}}
    if op_security is not None:
        op["security"] = op_security
    doc = {"openapi": "3.0.0", "info": {"title": "t", "version": "1"},
           "paths": {"/things": {"get": op}}}
    if security_top is not None:
        doc["security"] = security_top
    return yaml.safe_dump(doc)


def test_auth_newly_required_is_critical_breaking():
    d = _diff("openapi.yaml", _oas(), _oas(security_top=[{"bearerAuth": []}]))
    [c] = d.breaking
    assert c.change_type.value == "auth_scheme_changed" and c.severity == "critical"


def test_auth_scheme_replaced_is_breaking_but_added_alternative_is_not():
    d = _diff("openapi.yaml", _oas(security_top=[{"apiKey": []}]), _oas(security_top=[{"oauth2": []}]))
    assert [c.change_type.value for c in d.breaking] == ["auth_scheme_changed"]
    d = _diff("openapi.yaml", _oas(security_top=[{"apiKey": []}]),
              _oas(security_top=[{"apiKey": []}, {"oauth2": []}]))
    assert d.breaking == []


def test_auth_optional_or_removed_is_not_breaking():
    d = _diff("openapi.yaml", _oas(), _oas(op_security=[{}, {"bearerAuth": []}]))
    assert d.breaking == []
    d = _diff("openapi.yaml", _oas(security_top=[{"bearerAuth": []}]), _oas())
    assert d.breaking == []


def test_auth_not_compared_when_base_security_unknown():
    base = extract_contract("openapi.yaml", _oas(), "svc", "o/svc", "s1")
    head = extract_contract("openapi.yaml", _oas(security_top=[{"bearerAuth": []}]), "svc", "o/svc", "s2")
    base.endpoints[0].security = None   # e.g. loaded from a registry row written before this field
    assert diff_contracts(base, head).breaking == []


# ── Pipeline agent: non-standard names and several files ─────────────────────

@pytest.mark.asyncio
async def test_agent_finds_spec_by_content_and_combines_files(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTRACT_REGISTRY_DB", str(tmp_path / "registry.db"))
    users_v1 = yaml.safe_dump({"openapi": "3.0.0", "info": {"version": "1"}, "paths": {
        "/users/{id}": {"get": {"responses": {"200": {"description": "ok"}}}}}})
    users_v2 = yaml.safe_dump({"openapi": "3.0.0", "info": {"version": "2"}, "paths": {}})
    files = {
        ("spec/api.json", "head"): users_v2, ("spec/api.json", "base"): users_v1,
        ("orders.proto", "head"): PROTO.replace("rpc List(ListReq) returns (stream Order);", ""),
        ("orders.proto", "base"): PROTO,
        ("ci/workflow.yaml", "head"): "name: build\non: push\n",
    }

    async def fake_files(repo, pr, log):
        return ["spec/api.json", "orders.proto", "ci/workflow.yaml", "README.md"]

    async def fake_fetch(self, repo, path, ref="HEAD"):
        return files.get((path, "head" if ref == "h" else "base"), "")

    monkeypatch.setattr(cea, "_github_pr_files", fake_files)
    monkeypatch.setattr(ContractExtractorAgent, "_fetch_file", fake_fetch)

    out = await ContractExtractorAgent().run({
        "repo_name": "org/svc", "pr_number": 1, "pr_diff": "", "head_sha": "h", "base_sha": "b"})
    removed = sorted(c["endpoint"] for c in out["breaking_changes"])
    assert removed == ["GET /users/{id}", "RPC /Orders/List"]
