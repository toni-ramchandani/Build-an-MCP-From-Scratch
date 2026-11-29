from __future__ import annotations

import base64
from pathlib import Path

import httpx2
import jwt
import pytest

from build_an_mcp_server import secure_http
from build_an_mcp_server.auth_verifier import JwtVerifier
from build_an_mcp_server.models import TextFileRead
from build_an_mcp_server.workspace import WorkspaceAdapter
from tests.security.secure_helpers import SigningFixture, settings_for
from tests.security.test_http_auth import (
    BASE_URL,
    _headers,  # pyright: ignore[reportPrivateUsage]
    _request,  # pyright: ignore[reportPrivateUsage]
)


def nested_document(depth: int) -> bytes:
    return b"[" * depth + b"0" + b"]" * depth


@pytest.mark.anyio
async def test_nested_approval_uses_the_safe_startup_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = settings_for(tmp_path)
    assert settings.corpus_approval_file is not None
    assert (settings.workspace_roots[0] / "canary.txt").read_bytes() == b"approved\n"
    # A valid generation reaches construction before the one changed input.
    app = secure_http.create_secure_app(settings)
    async with app.router.lifespan_context(app):
        pass
    malformed = nested_document(32_000)
    assert len(malformed) <= 65_536
    settings.corpus_approval_file.write_bytes(malformed)
    monkeypatch.setattr(secure_http, "SecuritySettings", lambda: settings)

    def unexpected_listener(*args: object, **kwargs: object) -> None:
        pytest.fail("A rejected corpus must not start a listener")

    monkeypatch.setattr(secure_http.uvicorn, "run", unexpected_listener)
    with pytest.raises(SystemExit) as stopped:
        secure_http.main()
    assert stopped.value.code == 2
    assert caplog.text.count("security_configuration_rejected") == 1
    assert str(tmp_path) not in caplog.text
    assert "Traceback (most recent call last)" not in caplog.text


@pytest.mark.anyio
async def test_nested_jwks_refuses_before_read_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    signer = SigningFixture()
    settings = settings_for(tmp_path)
    now = [0.0]
    dependency_healthy = [True]
    visits: list[str] = []
    reads: list[str] = []
    original_read = WorkspaceAdapter.read_text

    def observed(
        self: WorkspaceAdapter, root_id: str, relative_path: str, *, offset_bytes: int
    ) -> TextFileRead:
        reads.append(relative_path)
        return original_read(self, root_id, relative_path, offset_bytes=offset_bytes)

    def keys(request: httpx2.Request) -> httpx2.Response:
        visits.append(str(request.url))
        if dependency_healthy[0]:
            return httpx2.Response(200, json=signer.jwks())
        return httpx2.Response(200, content=nested_document(32_000))

    def verifier(selected: object, client: httpx2.AsyncClient) -> JwtVerifier:
        assert selected is settings
        return JwtVerifier(settings, client, clock=lambda: now[0])

    monkeypatch.setattr(WorkspaceAdapter, "read_text", observed)
    monkeypatch.setattr(secure_http, "JwtVerifier", verifier)
    app = secure_http.create_secure_app(settings, transport=httpx2.MockTransport(keys))
    token = signer.token()
    request = _request(
        "tools/call",
        {
            "name": "read_workspace_text",
            "arguments": {"root_id": "root-1", "relative_path": "canary.txt"},
        },
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE_URL) as http,
    ):

        async def read() -> httpx2.Response:
            return await http.post(
                "/mcp",
                headers=_headers("tools/call", token=token, name="read_workspace_text"),
                json=request,
            )

        allowed = await read()
        assert allowed.status_code == 200
        assert allowed.json()["result"]["structuredContent"]["content"] == "approved\n"
        assert reads == ["canary.txt"]
        reads.clear()
        dependency_healthy[0] = False
        now[0] = settings.jwks_cache_seconds + 1
        denied = await read()
        assert denied.status_code == 401
        assert reads == []
        assert len(visits) == 2
        evidence = denied.text + str(denied.headers) + caplog.text
        for value in (token, str(tmp_path), "approved", "Traceback (most recent call last)"):
            assert value not in evidence
        assert caplog.text.count("verification_dependency_unavailable") == 1

        dependency_healthy[0] = True
        assert (await read()).status_code == 401
        assert len(visits) == 2  # The refresh cooldown still applies after failure.
        now[0] += settings.jwks_refresh_seconds + 1
        recovered = await read()
        assert recovered.status_code == 200
        assert recovered.json()["result"]["structuredContent"]["content"] == "approved\n"
        assert reads == ["canary.txt"]
        assert len(visits) == 3


@pytest.mark.anyio
@pytest.mark.parametrize("region", ["header", "payload"])
async def test_nested_token_refuses_without_protected_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    region: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    signer = SigningFixture()
    reads: list[str] = []
    original_read = WorkspaceAdapter.read_text

    def observed(
        self: WorkspaceAdapter, root_id: str, relative_path: str, *, offset_bytes: int
    ) -> TextFileRead:
        reads.append(relative_path)
        return original_read(self, root_id, relative_path, offset_bytes=offset_bytes)

    monkeypatch.setattr(WorkspaceAdapter, "read_text", observed)
    app = secure_http.create_secure_app(
        settings_for(tmp_path),
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=signer.jwks())),
    )
    valid = signer.token()
    if region == "header":
        encoded = base64.urlsafe_b64encode(nested_document(5_000)).rstrip(b"=").decode()
        malformed = encoded + "." + valid.split(".", 1)[1]
    else:
        # The signature is real; the decoded payload is an invalid nested array.
        malformed = jwt.api_jws.encode(
            nested_document(5_000),
            signer.key,
            algorithm="RS256",
            headers={"typ": "at+jwt", "kid": signer.kid},
        )
    assert len(malformed) <= 16_384
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE_URL) as http,
    ):

        async def read(token: str) -> httpx2.Response:
            return await http.post(
                "/mcp",
                headers=_headers("tools/call", token=token, name="read_workspace_text"),
                json=_request(
                    "tools/call",
                    {
                        "name": "read_workspace_text",
                        "arguments": {"root_id": "root-1", "relative_path": "canary.txt"},
                    },
                ),
            )

        allowed = await read(valid)
        assert allowed.status_code == 200
        assert allowed.json()["result"]["structuredContent"]["content"] == "approved\n"
        assert reads == ["canary.txt"]
        reads.clear()
        denied = await read(malformed)
        assert denied.status_code == 401
        assert reads == []
        evidence = denied.text + str(denied.headers) + caplog.text
        for value in (
            valid,
            malformed,
            str(tmp_path),
            "approved",
            "Traceback (most recent call last)",
        ):
            assert value not in evidence
        assert (await read(valid)).status_code == 200
        assert reads == ["canary.txt"]
