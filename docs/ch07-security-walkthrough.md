# Chapter 7 local security walkthrough

Run the secured application, the existing diagnostic client, and representative
refusals without an external account. The application uses its real JWT
verifier and read-only corpus policy. An ephemeral signing key and a controlled
JWKS response provide repeatable credentials. They are test fixtures, not an
OAuth authorization server or a login flow.

## Run

From the repository root, with the project's pinned uv version (0.11.33):

```text
uv sync --frozen --extra dev
uv run --frozen python examples/ch07/security_walkthrough.py
```

The walkthrough creates a synthetic corpus and approval record in a temporary
directory. It ignores inherited MCP settings, binds the secured application to
an OS-assigned port on `127.0.0.1`, and runs the existing diagnostic client as a
child process. The credential is supplied only in that child's environment.
The walkthrough also compares an allowed raw read with the expected content,
byte count and digest before testing refusals with the same request shape.
It stops its server and removes its temporary corpus when it finishes.

A successful run exits with code 0 and prints:

```json
{
  "evidence_kind": "controlled_signer_and_jwks_over_loopback_mcp",
  "diagnostic_read": "passed",
  "exact_canary_read": "passed",
  "refusals": {
    "missing_token": 401,
    "malformed_token": 401,
    "expired_token": 401,
    "wrong_resource": 401,
    "missing_scope": 403
  },
  "read_after_refusals": "passed",
  "external_oauth_flow": "not_exercised"
}
```

Do not reuse the signer or controlled key transport in a deployed launcher.
They are confined to this example; `build-an-mcp-server-secure` continues to
require configured HTTPS issuer, resource and JWKS identities.

## Check the boundaries

```text
uv run --frozen --extra dev python -m pytest -q tests/security/test_security_walkthrough.py tests/security/test_parser_boundaries.py
uv run --frozen --extra dev python scripts/verify.py
```

The walkthrough tests pair each refusal with an instrumented assertion that
the workspace reader was never entered. They run an allowed control before
the denial and another allowed read after it. The end-to-end test crosses the
loopback network and checks temporary-data cleanup even with conflicting MCP
environment settings. The parser-boundary tests remain separate regressions.

The secured server runs inside the walkthrough process. The diagnostic client
runs separately. This is not a positive run of the secured console entry point
from an installed wheel. The installed-package probe independently checks the
packaged application through ASGI transport and rejects incomplete console
configuration. Keep these observations distinct.

Record the source revision (`git rev-parse HEAD`), lockfile SHA-256, interpreter,
command and result with any retained execution evidence. The example prints
outcomes only; it does not claim to record those identities automatically.

## Before external deployment

A real issuer/client integration remains required. Select and document a
compatible issuer and client, registration method, exact resource identifier,
token profile and approved scopes. Exercise discovery, actual token acquisition
and an authenticated MCP read, then representative wrong-resource and scope
refusals. For an authorization-code flow, verify PKCE and callback protections
at the client. The resource server must enforce its token contract throughout.

Repeat the relevant probes through the deployed HTTPS edge. Controlled tokens
do not establish user authentication, consent, token issuance, public discovery,
TLS, proxy trust or service-account confinement. An unexecuted external flow
remains open; this walkthrough does not close it.

The role separation follows the [MCP authorization specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization).
JWT validation follows the application's explicit acceptance contract; see
[RFC 8725](https://www.rfc-editor.org/rfc/rfc8725.html).
Client authorization flows require their own [OAuth security checks](https://www.rfc-editor.org/rfc/rfc9700.html).
