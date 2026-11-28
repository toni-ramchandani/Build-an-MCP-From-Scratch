from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import pytest

from build_an_mcp_server.models import TextFileRead
from build_an_mcp_server.secure_http import create_secure_app
from build_an_mcp_server.workspace import WorkspaceAdapter
from examples.ch07 import live_auth
from examples.ch07.live_auth import (
    LabRejected,
    callback_code,
    checked_url,
    discover,
    obtain_token,
    pinned_endpoint,
)
from tests.security.secure_helpers import SigningFixture, settings_for

ISSUER = "https://book.example.auth0.com/"
RESOURCE = "https://mcp.example.com/mcp"


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.example/mcp",
        "https://u:p@example.com/mcp",
        "https://example.com/?x=1",
        "https://example.com/#token",
        "http://localhost:8000/mcp",
    ],
)
def test_bearer_target_rejects_unsafe_destination(url: str) -> None:
    with pytest.raises(LabRejected):
        checked_url(url, loopback=True)


def test_callback_rejects_mixup_and_duplicate_code() -> None:
    valid = {"code": "one-use-code", "state": "expected", "iss": ISSUER}
    assert callback_code("/callback?" + urlencode(valid), "expected", ISSUER) == "one-use-code"
    for change in (
        {"iss": "https://different.example/"},
        {"iss": ISSUER.rstrip("/")},
        {"state": "different"},
        {"state": ""},
        {"code": ""},
    ):
        with pytest.raises(LabRejected):
            callback_code("/callback?" + urlencode(valid | change), "expected", ISSUER)
    with pytest.raises(LabRejected):
        callback_code("/callback?" + urlencode(valid) + "&code=second", "expected", ISSUER)
    with pytest.raises(LabRejected):
        callback_code("//attacker.example/callback?" + urlencode(valid), "expected", ISSUER)


def test_endpoints_remain_pinned_to_the_selected_issuer() -> None:
    assert pinned_endpoint(ISSUER + "oauth/token", ISSUER) == ISSUER + "oauth/token"
    with pytest.raises(LabRejected):
        pinned_endpoint("https://attacker.example/token", ISSUER)


def test_wrong_resource_metadata_does_not_trigger_issuer_requests() -> None:
    visits: list[str] = []

    def transport(request: httpx2.Request) -> httpx2.Response:
        visits.append(str(request.url))
        if request.url.path == "/mcp":
            return httpx2.Response(
                401,
                headers={
                    "www-authenticate": (
                        'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'
                    )
                },
            )
        return httpx2.Response(
            200,
            json={
                "resource": RESOURCE,
                "authorization_servers": ["https://attacker.example/"],
                "scopes_supported": ["workspace:read"],
            },
        )

    async def scenario() -> None:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(transport)) as client:
            with pytest.raises(LabRejected, match="protected_resource_identity"):
                await discover(client, "http://127.0.0.1:8000/mcp", RESOURCE, ISSUER)

    asyncio.run(scenario())
    assert len(visits) == 2
    assert all(url.startswith("http://127.0.0.1:8000/") for url in visits)


def test_pkce_resource_and_no_token_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    authorization: dict[str, list[str]] = {}
    token_form: dict[str, list[str]] = {}

    def browser(url: str, state: str, issuer: str) -> str:
        authorization.update(parse_qs(urlsplit(url).query))
        assert authorization["state"] == [state]
        assert issuer == ISSUER
        return "one-use-code"

    def transport(request: httpx2.Request) -> httpx2.Response:
        token_form.update(parse_qs(request.content.decode()))
        return httpx2.Response(
            200, json={"access_token": "secret-bearer-canary", "token_type": "Bearer"}
        )

    monkeypatch.setattr("examples.ch07.live_auth.browser_code", browser)

    async def scenario() -> None:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(transport)) as client:
            token = await obtain_token(
                client,
                ISSUER,
                "reader-client",
                RESOURCE,
                "workspace:read",
                ISSUER + "authorize",
                ISSUER + "oauth/token",
            )
            assert token == "secret-bearer-canary"

    asyncio.run(scenario())
    assert authorization["resource"] == token_form["resource"] == [RESOURCE]
    assert authorization["code_challenge_method"] == ["S256"]
    assert token_form["grant_type"] == ["authorization_code"]
    assert "client_secret" not in token_form
    assert len(token_form["code_verifier"][0]) >= 43
    import base64
    import hashlib

    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(token_form["code_verifier"][0].encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    assert authorization["code_challenge"] == [expected]
    output = capsys.readouterr()
    assert "secret-bearer-canary" not in output.out + output.err
    assert "one-use-code" not in output.out + output.err


@pytest.mark.anyio
async def test_refusal_template_has_an_allowed_control_and_denies_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = SigningFixture()
    reads: list[str] = []
    responses: list[tuple[int, httpx2.Headers, bytes]] = []
    original_read = WorkspaceAdapter.read_text
    original_response = live_auth.bounded_response

    def observed(
        self: WorkspaceAdapter, root_id: str, relative_path: str, *, offset_bytes: int
    ) -> TextFileRead:
        reads.append(relative_path)
        return original_read(self, root_id, relative_path, offset_bytes=offset_bytes)

    async def record_response(
        client: httpx2.AsyncClient, method: str, url: str, **kwargs: Any
    ) -> tuple[int, httpx2.Headers, bytes]:
        result = await original_response(client, method, url, **kwargs)
        responses.append(result)
        return result

    monkeypatch.setattr(WorkspaceAdapter, "read_text", observed)
    monkeypatch.setattr(live_auth, "bounded_response", record_response)
    app = create_secure_app(
        settings_for(tmp_path),
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=signer.jwks())),
    )
    server = "http://127.0.0.1:8000/mcp"
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http,
    ):
        # This deliberately valid token must defeat the expected-refusal assertion.
        with pytest.raises(LabRejected, match="refusal_outcome"):
            await live_auth.refusal(http, server, signer.token(), 401)
        status, _, body = responses[-1]
        assert status == 200
        assert json.loads(body)["result"]["structuredContent"]["content"] == "approved\n"
        assert reads == ["canary.txt"]
        reads.clear()

        assert (
            await live_auth.refusal(http, server, signer.token(scope="workspace:probe"), 403) == 403
        )
        assert (
            await live_auth.refusal(
                http, server, signer.token(aud="https://mcp.example.com/other"), 401
            )
            == 401
        )
        assert reads == []
        assert [status for status, _, _ in responses] == [200, 403, 401]
        assert all(b"approved" not in body for _, _, body in responses[1:])
