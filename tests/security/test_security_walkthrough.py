from __future__ import annotations

import json
import time
from pathlib import Path

import httpx2
import pytest

from build_an_mcp_server.models import TextFileRead
from build_an_mcp_server.secure_http import create_secure_app
from build_an_mcp_server.security_config import SecuritySettings
from build_an_mcp_server.workspace import WorkspaceAdapter
from examples.ch07 import security_walkthrough as walkthrough


@pytest.mark.anyio
@pytest.mark.runtime
async def test_walkthrough_crosses_network_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots: list[Path] = []
    prepare = walkthrough.prepare_settings

    def observed(directory: Path) -> SecuritySettings:
        roots.append(directory)
        return prepare(directory)

    monkeypatch.setattr(walkthrough, "prepare_settings", observed)
    # The earlier development environment must not disable authentication here.
    monkeypatch.setenv("MCP_HTTP_REQUIRE_AUTH", "false")
    monkeypatch.setenv("MCP_ENABLE_MUTATION", "true")
    monkeypatch.setenv("MCP_AUTH_ISSUER_URL", "https://untrusted.example/")
    result = await walkthrough.run_walkthrough()
    assert result == {
        "evidence_kind": "controlled_signer_and_jwks_over_loopback_mcp",
        "diagnostic_read": "passed",
        "exact_canary_read": "passed",
        "refusals": {
            "missing_token": 401,
            "malformed_token": 401,
            "expired_token": 401,
            "wrong_resource": 401,
            "missing_scope": 403,
        },
        "read_after_refusals": "passed",
        "external_oauth_flow": "not_exercised",
    }
    assert roots and all(not root.exists() for root in roots)
    assert "synthetic-reader" not in json.dumps(result)
    assert walkthrough.CANARY.decode() not in json.dumps(result)


@pytest.mark.parametrize("fault", ["missing", "malformed", "expired", "resource", "scope"])
@pytest.mark.anyio
async def test_walkthrough_denials_precede_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    signer = walkthrough.LocalSigner()
    reads: list[str] = []
    original = WorkspaceAdapter.read_text

    def observed(
        self: WorkspaceAdapter, root_id: str, relative_path: str, *, offset_bytes: int
    ) -> TextFileRead:
        reads.append(relative_path)
        return original(self, root_id, relative_path, offset_bytes=offset_bytes)

    monkeypatch.setattr(WorkspaceAdapter, "read_text", observed)
    app = create_secure_app(
        walkthrough.prepare_settings(tmp_path),
        transport=httpx2.MockTransport(signer.keys),
    )
    now = int(time.time())
    tokens = {
        "missing": None,
        "malformed": "invalid.fixture.token",
        "expired": signer.token(iat=now - 301, exp=now - 1),
        "resource": signer.token(aud="https://mcp.example.com/other"),
        "scope": signer.token(scope="workspace:probe"),
    }
    url = "http://127.0.0.1:8000/mcp"
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http,
    ):
        walkthrough.require_read(await walkthrough.read_request(http, url, signer.token()))
        assert reads == ["canary.txt"]
        reads.clear()
        token = tokens[fault]
        response = await walkthrough.read_request(http, url, token)
        assert response.status_code == (403 if fault == "scope" else 401)
        assert reads == []
        assert walkthrough.CANARY not in response.content
        if token is not None:
            assert token not in response.text + str(response.headers)
        walkthrough.require_read(await walkthrough.read_request(http, url, signer.token()))
        assert reads == ["canary.txt"]


def test_success_status_cannot_hide_wrong_read_content() -> None:
    with pytest.raises(walkthrough.WalkthroughRejected, match="allowed_read_content"):
        walkthrough.require_read(
            httpx2.Response(200, json={"result": {"structuredContent": {"content": "wrong"}}})
        )
