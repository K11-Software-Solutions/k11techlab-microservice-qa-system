# Contract Formats

The K11tech Microservice QA System supports four API contract formats for cross-repository impact analysis.
Every format is turned into endpoints with request and response schemas, so the same breaking-change rules
apply to all of them.

**Finding contract files in a PR.** Files named `openapi.*`, `swagger.*` or `asyncapi.*` (`.yaml`, `.yml`,
`.json`), any `*.proto` and any `*.graphql` are contracts. Other changed `.json`/`.yaml` files (up to 20 per PR)
are opened and treated as contracts if their root has an `openapi`/`swagger` key with `paths`, or an `asyncapi`
key — so `spec/api.json` is found too. Every contract file in the PR is analysed, and their endpoints combined.

## OpenAPI 3.x / Swagger 2.0

The primary and most feature-complete format.

**Detected breaking changes:**
- Endpoint removed (`DELETE /api/v2/users/{id}` disappears from paths)
- Required field added to request body, or a request field became required
- Field removed from request or response; field type changed in request/response schema
- Response field no longer required (required → optional); response enum value removed
- Required parameter added (path, query or header); parameter removed
- Success response code removed (2xx codes only)
- Authentication newly required, or the accepted security schemes no longer overlap
  (`security` at operation or document level; `[{}]` means anonymous access is allowed)

**Example contract file:**
```yaml
openapi: 3.0.0
info:
  title: User Service
  version: 2.1.0
paths:
  /api/v2/users/{id}:
    get:
      summary: Get user by ID
      parameters:
        - name: id
          in: path
          required: true
          schema:
            type: string
      responses:
        "200":
          description: OK
        "404":
          description: Not Found
```

## gRPC / Protocol Buffers

Detected from `.proto` files. A lightweight parser (no protobuf compiler needed) reads `service` and `message`
blocks. Each rpc becomes an endpoint `RPC /Service/Method` whose request and response schemas are the direct
fields of its request and response messages.

**Detected breaking changes:**
- RPC method removed from a service
- Field removed from a request or response message
- Field type changed (e.g. `int32 total` → `string total`)
- Field number changed for a field with the same name
- `required` field added (proto2)

Not resolved: messages from imported files, and fields of nested messages.

**Example:**
```proto
syntax = "proto3";
package users.v2;

service UserService {
  rpc GetUser (GetUserRequest) returns (UserResponse);
  rpc CreateUser (CreateUserRequest) returns (UserResponse);
}
```

## GraphQL

Detected from `.graphql` files. Each `Query`, `Mutation` and `Subscription` field becomes an endpoint whose
request schema is its arguments and whose response schema is the fields of the type it returns (one level deep).

**Detected breaking changes:**
- Field removed from Query/Mutation/Subscription
- Field removed from, or type changed in, the returned type
- Field of the returned type became nullable (`String!` → `String`)
- New required argument (non-null with no default)

**Example:**
```graphql
type Query {
  user(id: ID!): User
  users(page: Int): [User]
}

type Mutation {
  createUser(email: String!, name: String!): User
  updateUser(id: ID!, name: String): User
}
```

## AsyncAPI 2.x / 3.x

Each channel operation becomes an endpoint, with the message payload as its schema (`$ref`s to
`components/messages` are resolved; for `oneOf`, the first message is used):

| AsyncAPI | Endpoint | Payload treated as |
|---|---|---|
| 2.x `subscribe` (this service sends) | `SUBSCRIBE <channel>` | response — consumers read it |
| 2.x `publish` (this service receives) | `PUBLISH <channel>` | request — producers send it |
| 3.x operation `action: send` | `SEND <channel address>` | response |
| 3.x operation `action: receive` | `RECEIVE <channel address>` | request |

**Detected breaking changes:** channel operation removed; payload field removed or type changed in a message
this service sends; new required field in a message it receives.

---

## Registration

Register your service and its contract path:

```bash
curl -X POST http://localhost:9001/services/register \
  -H "Content-Type: application/json" \
  -d '{
    "name":          "user-service",
    "repo":          "org/user-service",
    "contract_path": "openapi.yaml",
    "team":          "platform",
    "slack_channel": "#team-platform"
  }'
```

The pipeline will automatically detect changes to this file in future PRs.
