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
analyzer/contract_extractor.py
────────────────────────────────
Extracts API contracts from a PR branch.

Supports:
  - OpenAPI 3.x / Swagger 2.0  (.yaml / .json)
  - gRPC protobuf               (*.proto)
  - GraphQL                     (schema.graphql / *.graphql)
  - AsyncAPI 2.x / 3.x          (asyncapi.yaml, or any .json/.yaml with an asyncapi root key)

Files are found by name (detect_contract_files) and, for other changed .json/.yaml
files, by content (detect_contract_format).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from contracts.models import (
    ContractFormat,
    Endpoint,
    ServiceContract,
)

logger = logging.getLogger(__name__)

# ── File patterns per contract format ────────────────────────────────────────
_OPENAPI_NAMES = {
    "openapi.yaml", "openapi.yml", "openapi.json",
    "swagger.yaml", "swagger.yml", "swagger.json",
}
_PROTO_SUFFIX   = ".proto"
_GRAPHQL_SUFFIX = ".graphql"
_ASYNCAPI_NAMES = {"asyncapi.yaml", "asyncapi.yml", "asyncapi.json"}

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


# ── Public helpers ────────────────────────────────────────────────────────────

def detect_contract_files(file_paths: list[str]) -> dict[ContractFormat, list[str]]:
    """
    Given a list of file paths (from a PR diff), return a mapping of
    ContractFormat → [matching paths].
    """
    result: dict[ContractFormat, list[str]] = {f: [] for f in ContractFormat}
    for p in file_paths:
        name = Path(p).name.lower()
        if name in _OPENAPI_NAMES:
            result[ContractFormat.OPENAPI].append(p)
        elif name in _ASYNCAPI_NAMES:
            result[ContractFormat.ASYNCAPI].append(p)
        elif p.endswith(_PROTO_SUFFIX):
            result[ContractFormat.GRPC].append(p)
        elif p.endswith(_GRAPHQL_SUFFIX):
            result[ContractFormat.GRAPHQL].append(p)
    return {k: v for k, v in result.items() if v}


def _resolve_ref(schema: Any, doc: dict, _depth: int = 0) -> Any:
    """
    Recursively resolve JSON Schema $ref pointers within an OpenAPI document.
    Supports local references only (#/components/schemas/Foo).
    Stops at depth 5 to avoid circular reference loops.
    """
    if _depth > 5 or not isinstance(schema, dict):
        return schema
    if "$ref" in schema:
        ref = schema["$ref"]
        if ref.startswith("#/"):
            parts = ref.lstrip("#/").split("/")
            node = doc
            for part in parts:
                node = node.get(part, {})
            return _resolve_ref(node, doc, _depth + 1)
        return schema
    return {k: _resolve_ref(v, doc, _depth + 1) for k, v in schema.items()}


def extract_openapi_contract(
    raw_content: str,
    service_name: str,
    repo: str,
    sha: str,
) -> ServiceContract:
    """Parse an OpenAPI / Swagger document into a ServiceContract."""
    from datetime import datetime, timezone

    try:
        data: dict = yaml.safe_load(raw_content) if not raw_content.lstrip().startswith("{") \
                     else json.loads(raw_content)
    except Exception as exc:
        raise ValueError(f"Failed to parse OpenAPI contract: {exc}") from exc

    version = (
        data.get("info", {}).get("version", "unknown")
        or data.get("openapi", data.get("swagger", "unknown"))
    )
    endpoints: list[Endpoint] = []

    paths = data.get("paths", {})
    for path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        for method, operation in path_item.items():
            if method.lower() not in HTTP_METHODS:
                continue
            if not isinstance(operation, dict):
                continue
            params       = operation.get("parameters", [])
            request_body = _resolve_ref(operation.get("requestBody"), data)
            responses    = _resolve_ref(operation.get("responses", {}), data)
            endpoints.append(Endpoint(
                path=path,
                method=method.upper(),
                summary=operation.get("summary", ""),
                params=params,
                request_body=request_body,
                responses=responses,
                security=_required_security(
                    operation["security"] if "security" in operation else data.get("security")
                ),
            ))

    return ServiceContract(
        service_name=service_name,
        repo=repo,
        format=ContractFormat.OPENAPI,
        version=version,
        sha=sha,
        recorded_at=datetime.now(timezone.utc),
        endpoints=endpoints,
        raw=data,
    )


def _required_security(requirements: Any) -> list[str]:
    """
    Scheme names required by an OpenAPI/Swagger security requirement list.
    Missing, [] or a list containing {} (anonymous allowed) mean no auth is required.
    """
    if not isinstance(requirements, list) or not requirements:
        return []
    if any(isinstance(r, dict) and not r for r in requirements):
        return []
    names: set[str] = set()
    for r in requirements:
        if isinstance(r, dict):
            names.update(r.keys())
    return sorted(names)


def _json_body(schema: dict) -> dict:
    """Wrap a JSON schema the way an OpenAPI requestBody does, so the same diff rules apply."""
    return {"content": {"application/json": {"schema": schema}}}


def _json_response(schema: dict) -> dict:
    """Wrap a JSON schema as an OpenAPI 200 response, so the same diff rules apply."""
    return {"200": {"content": {"application/json": {"schema": schema}}}}


def _strip_proto_comments(src: str) -> str:
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", "", src)


def _top_level_blocks(src: str, keyword: str) -> list[tuple[str, str]]:
    """(name, body) for each `keyword Name { ... }` block, matching nested braces."""
    blocks = []
    for m in re.finditer(rf"\b{keyword}\s+(\w+)\s*\{{", src):
        depth, i = 1, m.end()
        while i < len(src) and depth:
            depth += {"{": 1, "}": -1}.get(src[i], 0)
            i += 1
        blocks.append((m.group(1), src[m.end():i - 1]))
    return blocks


# One field statement (fields are matched per ';'-separated statement, so one-line
# messages work too). Reserved/option/extensions statements don't match.
_PROTO_FIELD = re.compile(
    r"^\s*(repeated\s+|optional\s+|required\s+)?([\w.]+|map\s*<[^>]+>)\s+(\w+)\s*=\s*(\d+)"
)


def _proto_message_schema(body: str) -> dict:
    """JSON-schema-like view of a protobuf message's direct fields (nested messages skipped)."""
    # Drop nested message/enum/oneof-group bodies' braces but keep oneof fields
    flat = re.sub(r"\b(message|enum)\s+\w+\s*\{[^{}]*\}", "", body)
    flat = re.sub(r"\boneof\s+\w+\s*\{", "", flat).replace("}", "")
    props: dict[str, dict] = {}
    required: list[str] = []
    for statement in flat.split(";"):
        m = _PROTO_FIELD.match(statement)
        if not m or m.group(2) in ("option", "reserved", "extensions"):
            continue
        label, ftype, name, number = m.groups()
        label = label or ""
        ftype = re.sub(r"\s+", "", ftype)
        label = label.strip()
        props[name] = {
            "type": f"array<{ftype}>" if label == "repeated" else ftype,
            "x-field-number": int(number),
        }
        if label == "required":          # proto2
            required.append(name)
    return {"type": "object", "properties": props, "required": required}


def extract_grpc_contract(
    proto_content: str,
    service_name: str,
    repo: str,
    sha: str,
) -> ServiceContract:
    """
    Lightweight proto parser — not a full protobuf compiler, but enough for diffing:
    each rpc becomes an endpoint (/Service/Method, method "RPC") whose request and
    response schemas are the direct fields of its request and response messages, so
    field removals and type changes are classified by the same rules as OpenAPI.
    Messages from imports and nested messages are not resolved.
    """
    from datetime import datetime, timezone

    src = _strip_proto_comments(proto_content)
    messages = {name: _proto_message_schema(body) for name, body in _top_level_blocks(src, "message")}

    endpoints: list[Endpoint] = []
    for svc_name, block in _top_level_blocks(src, "service"):
        rpcs = re.findall(
            r"rpc\s+(\w+)\s*\(\s*(stream\s+)?([\w.]+)\s*\)\s*returns\s*\(\s*(stream\s+)?([\w.]+)\s*\)",
            block,
        )
        for rpc_name, req_stream, request_type, resp_stream, response_type in rpcs:
            req_schema  = messages.get(request_type.split(".")[-1], {})
            resp_schema = messages.get(response_type.split(".")[-1], {})
            endpoints.append(Endpoint(
                path=f"/{svc_name}/{rpc_name}",
                method="RPC",
                summary=(
                    f"{rpc_name}({req_stream}{request_type}) → {resp_stream}{response_type}"
                ),
                request_body=_json_body(req_schema) if req_schema else None,
                responses=_json_response(resp_schema) if resp_schema else {},
            ))

    # Extract package version from proto option or comment
    ver_match = re.search(r'option\s+java_package\s*=\s*"[^"]*\.v(\d+)"', proto_content)
    version = f"v{ver_match.group(1)}" if ver_match else "v1"

    return ServiceContract(
        service_name=service_name,
        repo=repo,
        format=ContractFormat.GRPC,
        version=version,
        sha=sha,
        recorded_at=datetime.now(timezone.utc),
        endpoints=endpoints,
        raw={"proto_source": proto_content},
    )


def extract_graphql_contract(
    schema_content: str,
    service_name: str,
    repo: str,
    sha: str,
) -> ServiceContract:
    """
    Lightweight GraphQL SDL parser. Each Query / Mutation / Subscription field becomes
    an endpoint whose request schema is its arguments and whose response schema is the
    fields of the type it returns (one level deep), so removed fields, type changes,
    nullability changes and new required arguments use the same rules as OpenAPI.
    """
    from datetime import datetime, timezone

    sdl = re.sub(r'"""[\s\S]*?"""', "", schema_content)      # block descriptions
    sdl = re.sub(r'"(?:\\.|[^"\\])*"', '""', sdl)               # string literals
    sdl = re.sub(r"#[^\n]*", "", sdl)                           # comments

    types: dict[str, list[tuple[str, str, str]]] = {}
    for kind in ("type", "input", "interface"):
        for m in re.finditer(rf"\b(?:extend\s+)?{kind}\s+(\w+)[^{{]*\{{([^}}]*)\}}", sdl):
            fields = re.findall(r"(\w+)\s*(\([^)]*\))?\s*:\s*([\w!\[\]]+)", m.group(2))
            types.setdefault(m.group(1), []).extend(fields)

    def field_schema(fields) -> dict:
        props, required = {}, []
        for name, _args, ftype in fields:
            props[name] = {"type": ftype[:-1] if ftype.endswith("!") else ftype}
            if ftype.endswith("!"):
                required.append(name)
        return {"type": "object", "properties": props, "required": required}

    def args_schema(args: str) -> dict:
        props, required = {}, []
        for name, atype, default in re.findall(r"(\w+)\s*:\s*([\w!\[\]]+)\s*(=\s*[^,)\s]+)?", args or ""):
            props[name] = {"type": atype[:-1] if atype.endswith("!") else atype}
            if atype.endswith("!") and not default:
                required.append(name)
        return {"type": "object", "properties": props, "required": required}

    endpoints: list[Endpoint] = []
    for op_type in ("Query", "Mutation", "Subscription"):
        for field_name, args, return_type in types.get(op_type, []):
            base_type = re.sub(r"[!\[\]]", "", return_type)
            returned = types.get(base_type)
            endpoints.append(Endpoint(
                path=f"/{op_type}/{field_name}",
                method=op_type.upper(),
                summary=f"{field_name}: {return_type}",
                request_body=_json_body(args_schema(args)) if args else None,
                responses=_json_response(field_schema(returned)) if returned else {},
            ))

    return ServiceContract(
        service_name=service_name,
        repo=repo,
        format=ContractFormat.GRAPHQL,
        version="1",
        sha=sha,
        recorded_at=datetime.now(timezone.utc),
        endpoints=endpoints,
        raw={"schema": schema_content},
    )


def _looks_like_openapi(raw: str) -> bool:
    """Sniff: does the content appear to be an OpenAPI/Swagger spec?"""
    # Fast path: check common locations (first 4KB and last 2KB for large files)
    for chunk in (raw[:4096], raw[-2048:]):
        if '"openapi"' in chunk or '"swagger"' in chunk or "openapi:" in chunk or "swagger:" in chunk:
            return True
    # Slower path: parse root keys for large files where the version key may be buried
    try:
        import json as _json
        data = _json.loads(raw)
        return "openapi" in data or "swagger" in data
    except Exception:
        pass
    try:
        import yaml as _yaml
        data = _yaml.safe_load(raw)
        return isinstance(data, dict) and ("openapi" in data or "swagger" in data)
    except Exception:
        pass
    return False


def _load_doc(raw: str) -> Any:
    try:
        return json.loads(raw) if raw.lstrip().startswith("{") else yaml.safe_load(raw)
    except Exception:
        return None


def detect_contract_format(raw: str) -> ContractFormat | None:
    """
    Strict content check for a JSON/YAML document: OpenAPI/Swagger or AsyncAPI, judged by
    the document's root keys (not by substrings, so unrelated YAML isn't misdetected).
    """
    data = _load_doc(raw)
    if not isinstance(data, dict):
        return None
    if "asyncapi" in data:
        return ContractFormat.ASYNCAPI
    if ("openapi" in data or "swagger" in data) and "paths" in data:
        return ContractFormat.OPENAPI
    return None


def _asyncapi_payload(message: Any, doc: dict) -> dict:
    """Payload schema of an AsyncAPI message (first message of a oneOf)."""
    message = _resolve_ref(message, doc)
    if isinstance(message, dict) and "oneOf" in message and message["oneOf"]:
        message = _resolve_ref(message["oneOf"][0], doc)
    if not isinstance(message, dict):
        return {}
    payload = _resolve_ref(message.get("payload", {}), doc)
    return payload if isinstance(payload, dict) else {}


def extract_asyncapi_contract(
    raw_content: str,
    service_name: str,
    repo: str,
    sha: str,
) -> ServiceContract:
    """
    AsyncAPI 2.x and 3.x. Each channel operation becomes an endpoint:
      2.x  subscribe (this service sends)  → method SUBSCRIBE, payload as the response schema
           publish   (this service receives) → method PUBLISH,  payload as the request schema
      3.x  action send    → method SEND,    payload as the response schema
           action receive → method RECEIVE, payload as the request schema
    Messages this service sends are read by consumers (removing a field breaks them);
    messages it receives are sent by others (a newly required field breaks them).
    """
    from datetime import datetime, timezone

    data = _load_doc(raw_content)
    if not isinstance(data, dict):
        raise ValueError("Failed to parse AsyncAPI contract")

    endpoints: list[Endpoint] = []

    def add(channel: str, method: str, payload: dict, outgoing: bool) -> None:
        endpoints.append(Endpoint(
            path=channel,
            method=method,
            summary=f"{method} {channel}",
            request_body=None if outgoing or not payload else _json_body(payload),
            responses=_json_response(payload) if outgoing and payload else {},
        ))

    major = str(data.get("asyncapi", "2")).split(".")[0]
    channels = data.get("channels", {}) or {}
    if major == "2":
        for name, item in channels.items():
            if not isinstance(item, dict):
                continue
            for op, method, outgoing in (("subscribe", "SUBSCRIBE", True), ("publish", "PUBLISH", False)):
                if isinstance(item.get(op), dict):
                    add(name, method, _asyncapi_payload(item[op].get("message"), data), outgoing)
    else:
        for op in (data.get("operations", {}) or {}).values():
            op = _resolve_ref(op, data)
            if not isinstance(op, dict):
                continue
            action = str(op.get("action", "")).lower()
            if action not in ("send", "receive"):
                continue
            channel = _resolve_ref(op.get("channel", {}), data)
            address = channel.get("address") if isinstance(channel, dict) else None
            ref = (op.get("channel") or {}).get("$ref", "") if isinstance(op.get("channel"), dict) else ""
            name = address or ref.split("/")[-1] or "unknown"
            messages = op.get("messages") or (
                list((channel.get("messages") or {}).values()) if isinstance(channel, dict) else []
            )
            payload = _asyncapi_payload(messages[0], data) if messages else {}
            add(name, action.upper(), payload, outgoing=(action == "send"))

    return ServiceContract(
        service_name=service_name,
        repo=repo,
        format=ContractFormat.ASYNCAPI,
        version=str((data.get("info") or {}).get("version", "unknown")),
        sha=sha,
        recorded_at=datetime.now(timezone.utc),
        endpoints=endpoints,
        raw=data,
    )


def extract_contract(
    file_path: str,
    raw_content: str,
    service_name: str,
    repo: str,
    sha: str,
) -> ServiceContract | None:
    """
    Dispatch to the appropriate extractor based on file path and content.
    Returns None if the file is not a recognised contract format.
    """
    name = Path(file_path).name.lower()
    if file_path.endswith(_PROTO_SUFFIX):
        return extract_grpc_contract(raw_content, service_name, repo, sha)
    if file_path.endswith(_GRAPHQL_SUFFIX):
        return extract_graphql_contract(raw_content, service_name, repo, sha)
    if name.endswith((".json", ".yaml", ".yml")):
        fmt = detect_contract_format(raw_content)
        if fmt is None and name in _ASYNCAPI_NAMES:
            fmt = ContractFormat.ASYNCAPI
        if fmt is None and (name in _OPENAPI_NAMES or _looks_like_openapi(raw_content)):
            fmt = ContractFormat.OPENAPI
        if fmt == ContractFormat.ASYNCAPI:
            return extract_asyncapi_contract(raw_content, service_name, repo, sha)
        if fmt == ContractFormat.OPENAPI:
            return extract_openapi_contract(raw_content, service_name, repo, sha)
    return None
