"""Exercise the secured MCP application locally with controlled signed tokens.

The signer and JWKS response are fixtures, not an OAuth authorization server.
The MCP requests cross a real loopback socket. No account or login is needed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx2
import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from pydantic import AnyHttpUrl
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

from build_an_mcp_server.secure_http import create_secure_app
from build_an_mcp_server.security_config import SecuritySettings

PROTOCOL = "2026-07-28"
ISSUER = "https://issuer.example.com/tenant"
RESOURCE = "https://mcp.example.com/mcp"
JWKS = "https://issuer.example.com/keys"
CANARY = b"chapter-seven-security-canary\n"


class WalkthroughRejected(Exception):
    """A fixed diagnostic category; never include a token or response body."""


class WalkthroughSettings(SecuritySettings):
    """Keep an inherited development environment out of this synthetic fixture."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def prepare_settings(directory: Path) -> SecuritySettings:
    root = directory / "corpus"
    root.mkdir()
    (root / "canary.txt").write_bytes(CANARY)
    approval = directory / "approval.json"
    approval.write_text(
        json.dumps(
            {
                "generation": "synthetic-g1",
                "files": {"canary.txt": hashlib.sha256(CANARY).hexdigest()},
                "excluded": ["private.txt"],
            }
        ),
        encoding="utf-8",
    )
    return WalkthroughSettings(
        workspace_roots=(root,),
        enable_github=False,
        enable_browser=False,
        enable_mutation=False,
        http_require_auth=True,
        security_profile="read-only",
        auth_issuer_url=AnyHttpUrl(ISSUER),
        auth_resource_url=AnyHttpUrl(RESOURCE),
        auth_required_scopes=("workspace:read",),
        jwks_url=AnyHttpUrl(JWKS),
        allowed_client_ids=("walkthrough-client",),
        corpus_approval_file=approval,
    )


class LocalSigner:
    """An ephemeral signing fixture used only by this local exercise."""

    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def keys(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "GET" or str(request.url) != JWKS:
            raise WalkthroughRejected("unexpected_key_request")
        key: dict[str, object] = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
        key.update(kid="walkthrough-key", alg="RS256", use="sig", key_ops=["verify"])
        return httpx2.Response(200, json={"keys": [key]})

    def token(self, **changes: object) -> str:
        now = int(time.time())
        claims: dict[str, object] = {
            "iss": ISSUER,
            "aud": RESOURCE,
            "sub": "synthetic-reader",
            "client_id": "walkthrough-client",
            "iat": now,
            "exp": now + 300,
            "scope": "workspace:read",
        }
        claims.update(changes)
        return jwt.encode(
            claims,
            self.key,
            algorithm="RS256",
            headers={"typ": "at+jwt", "kid": "walkthrough-key"},
        )


async def read_request(http: httpx2.AsyncClient, url: str, token: str | None) -> httpx2.Response:
    """Use one valid request shape for the positive control and every refusal."""
    headers = {
        "MCP-Protocol-Version": PROTOCOL,
        "MCP-Method": "tools/call",
        "MCP-Name": "read_workspace_text",
        "Accept": "application/json, text/event-stream",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await http.post(
        url,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 71,
            "method": "tools/call",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": PROTOCOL,
                    "io.modelcontextprotocol/clientCapabilities": {},
                    "io.modelcontextprotocol/clientInfo": {
                        "name": "chapter-seven-security-walkthrough",
                        "version": "0.2.0",
                    },
                },
                "name": "read_workspace_text",
                "arguments": {"root_id": "root-1", "relative_path": "canary.txt"},
            },
        },
    )


def require_read(response: httpx2.Response) -> None:
    if response.status_code != 200:
        raise WalkthroughRejected("allowed_read_status")
    result: dict[str, Any] = response.json().get("result", {})
    data: dict[str, Any] = result.get("structuredContent", {})
    if (
        result.get("isError", False)
        or data.get("content") != CANARY.decode()
        or data.get("bytes_read") != len(CANARY)
        or data.get("sha256") != hashlib.sha256(CANARY).hexdigest()
        or data.get("truncated") is not False
    ):
        raise WalkthroughRejected("allowed_read_content")


async def diagnostic_read(url: str, token: str) -> None:
    """Run the existing diagnostic client; keep the credential out of argv."""
    script = Path(__file__).resolve().parents[2] / "scripts" / "diagnostic_client.py"
    environment = {k: v for k, v in os.environ.items() if not k.startswith("MCP_")}
    environment["MCP_DIAGNOSTIC_ACCESS_TOKEN"] = token
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        "--transport",
        "http",
        "--url",
        url,
        "--read",
        "canary.txt",
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    lines = stdout.decode("utf-8").splitlines()
    required = {
        "tools: list_workspace_directory, read_workspace_text",
        "resources: workspace://manifest",
        "prompts: review_workspace_file",
        "read.is_error: False",
        "read.relative_path: canary.txt",
        f"read.bytes_read: {len(CANARY)}",
        "read.truncated: False",
    }
    if process.returncode != 0 or not required.issubset(lines) or token.encode() in stdout + stderr:
        raise WalkthroughRejected("diagnostic_read")


async def run_walkthrough() -> dict[str, object]:
    with TemporaryDirectory(prefix="mcp-ch07-") as directory:
        settings = prepare_settings(Path(directory))
        signer = LocalSigner()
        app = create_secure_app(settings, transport=httpx2.MockTransport(signer.keys))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    access_log=False,
                    log_config=None,
                    proxy_headers=False,
                    timeout_graceful_shutdown=2,
                )
            )
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if serving.done() or time.monotonic() >= deadline:
                        raise WalkthroughRejected("server_startup")
                    await asyncio.sleep(0.01)
                allowed = signer.token()
                await diagnostic_read(url, allowed)
                async with httpx2.AsyncClient(
                    trust_env=False, follow_redirects=False, timeout=5
                ) as http:
                    require_read(await read_request(http, url, allowed))
                    cases = {
                        "missing_token": (None, 401),
                        "malformed_token": ("invalid.fixture.token", 401),
                        "expired_token": (
                            signer.token(iat=int(time.time()) - 301, exp=int(time.time()) - 1),
                            401,
                        ),
                        "wrong_resource": (signer.token(aud="https://mcp.example.com/other"), 401),
                        "missing_scope": (signer.token(scope="workspace:probe"), 403),
                    }
                    observed: dict[str, int] = {}
                    for label, (token, expected) in cases.items():
                        response = await read_request(http, url, token)
                        evidence = response.content + str(response.headers).encode()
                        if (
                            response.status_code != expected
                            or CANARY in evidence
                            or (token is not None and token.encode() in evidence)
                        ):
                            raise WalkthroughRejected("refusal_outcome")
                        observed[label] = response.status_code
                    # Refusals must leave the same server usable by an admitted reader.
                    require_read(await read_request(http, url, allowed))
            finally:
                server.should_exit = True
                await asyncio.wait_for(serving, timeout=5)
    return {
        "evidence_kind": "controlled_signer_and_jwks_over_loopback_mcp",
        "diagnostic_read": "passed",
        "exact_canary_read": "passed",
        "refusals": observed,
        "read_after_refusals": "passed",
        "external_oauth_flow": "not_exercised",
    }


def main() -> int:
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(run_walkthrough())
    except Exception:
        print("security_walkthrough_failed", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
