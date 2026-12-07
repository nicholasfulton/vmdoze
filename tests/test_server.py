from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from starlette.testclient import TestClient

from tests.fakes import make_service
from vmdoze.auth import CloudflareAccessVerifier
from vmdoze.config import AuthConfig, AuthMode
from vmdoze.server import build_app, build_mcp

TOKEN = "t" * 40
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


# --------------------------------------------------------------------------- MCP tools


async def test_tools_listed_with_guidance(tmp_path: Path) -> None:
    service, _, _ = make_service(tmp_path)
    async with Client(build_mcp(service)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {
        "vm_list",
        "vm_status",
        "vm_wake",
        "vm_sleep",
        "vm_shutdown",
        "vm_hold",
        "vm_release",
    }
    assert "last step" in (tools["vm_wake"].description or "")
    assert "LAST step" in (tools["vm_sleep"].description or "")
    for name in tools:
        assert not any(bad in name for bad in ("destroy", "reset", "define", "xml", "disk"))


async def test_full_workflow_over_mcp(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    async with Client(build_mcp(service)) as client:
        status = await client.call_tool("vm_status", {"vm": "executor"})
        assert status.structured_content is not None
        assert status.structured_content["state"] == "shut off"

        woke = await client.call_tool("vm_wake", {"vm": "executor"})
        assert woke.structured_content is not None
        assert woke.structured_content["guest_ready"] is True

        slept = await client.call_tool("vm_sleep", {"vm": "executor"})
        assert slept.structured_content is not None
        assert slept.structured_content["action"] == "hibernated"
    assert "secret-vm" not in hv.touched()


async def test_tool_errors_are_reported_to_agent(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    async with Client(build_mcp(service)) as client:
        result = await client.call_tool("vm_wake", {"vm": "secret-vm"})
        assert result.is_error
        text = " ".join(getattr(c, "text", "") for c in result.content)
        assert "Unknown VM" in text
        assert "Available VMs: executor" in text
    assert hv.calls == []


# --------------------------------------------------------------------------- HTTP + auth


def http_client(tmp_path: Path, auth: AuthConfig, **kw: Any) -> TestClient:
    service, _, _ = make_service(tmp_path, auth=auth, **kw)
    return TestClient(build_app(service))


def test_healthz_is_public_and_minimal(tmp_path: Path) -> None:
    with http_client(tmp_path, AuthConfig(mode=AuthMode.BEARER, tokens=(TOKEN,))) as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "libvirt": True}


def test_healthz_reports_libvirt_down(tmp_path: Path) -> None:
    service, hv, _ = make_service(tmp_path)
    hv.alive = False
    with TestClient(build_app(service)) as c:
        assert c.get("/healthz").status_code == 503


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": f"Basic {TOKEN}"},
        {"authorization": "Bearer "},
        {"authorization": "Bearer wrong-token-wrong-token-wrong-token"},
        {"authorization": f"Bearer {TOKEN}x"},
        {"x-api-key": TOKEN},
    ],
)
def test_bearer_rejects(tmp_path: Path, headers: dict[str, str]) -> None:
    with http_client(tmp_path, AuthConfig(mode=AuthMode.BEARER, tokens=(TOKEN,))) as c:
        r = c.post("/mcp", json=INIT, headers={**HEADERS, **headers})
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


def test_bearer_token_in_query_string_is_ignored(tmp_path: Path) -> None:
    with http_client(tmp_path, AuthConfig(mode=AuthMode.BEARER, tokens=(TOKEN,))) as c:
        r = c.post(f"/mcp?token={TOKEN}&access_token={TOKEN}", json=INIT, headers=HEADERS)
    assert r.status_code == 401


@pytest.mark.parametrize("token", [TOKEN, "u" * 40])
def test_bearer_accepts_any_configured_token(tmp_path: Path, token: str) -> None:
    auth = AuthConfig(mode=AuthMode.BEARER, tokens=(TOKEN, "u" * 40))
    with http_client(tmp_path, auth) as c:
        r = c.post("/mcp", json=INIT, headers={**HEADERS, "authorization": f"bearer {token}"})
    assert r.status_code == 200, r.text
    assert r.json()["result"]["serverInfo"]["name"] == "vmdoze"


def test_no_auth_mode_passes_through(tmp_path: Path) -> None:
    with http_client(tmp_path, AuthConfig(mode=AuthMode.NONE)) as c:
        r = c.post("/mcp", json=INIT, headers=HEADERS)
    assert r.status_code == 200


def test_allowed_hosts_enforced(tmp_path: Path) -> None:
    auth = AuthConfig(mode=AuthMode.NONE)
    with http_client(tmp_path, auth, allowed_hosts=("vm.example.com",)) as c:
        bad = c.post("/mcp", json=INIT, headers={**HEADERS, "host": "evil.example"})
        good = c.post("/mcp", json=INIT, headers={**HEADERS, "host": "vm.example.com"})
    assert bad.status_code in {400, 421}
    assert good.status_code == 200


# --------------------------------------------------------------------------- Cloudflare Access


TEAM = "myteam.cloudflareaccess.com"
AUD = "aud-tag-123"


class StaticJWKS:
    def __init__(self, public_key: Any) -> None:
        self.key = public_key

    def get_signing_key_from_jwt(self, _token: str) -> Any:
        return type("K", (), {"key": self.key})()


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def cf_token(key: rsa.RSAPrivateKey, **claims: Any) -> str:
    now = int(time.time())
    payload = {"iss": f"https://{TEAM}", "aud": [AUD], "iat": now, "exp": now + 300}
    payload.update(claims)
    return jwt.encode(payload, key, algorithm="RS256")


def cf_client(tmp_path: Path, key: rsa.RSAPrivateKey) -> TestClient:
    from vmdoze.auth import AuthMiddleware

    service, _, _ = make_service(tmp_path)
    app = build_app(service)
    verifier = CloudflareAccessVerifier(TEAM, AUD, jwks_client=StaticJWKS(key.public_key()))
    return TestClient(
        AuthMiddleware(app.app, AuthConfig(mode=AuthMode.CLOUDFLARE), verifier=verifier)
    )


def test_cloudflare_valid_jwt(tmp_path: Path, rsa_key: rsa.RSAPrivateKey) -> None:
    with cf_client(tmp_path, rsa_key) as c:
        r = c.post(
            "/mcp",
            json=INIT,
            headers={**HEADERS, "cf-access-jwt-assertion": cf_token(rsa_key)},
        )
    assert r.status_code == 200


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": ["other-app"]},
        {"iss": "https://evil.cloudflareaccess.com"},
        {"exp": int(time.time()) - 60},
    ],
)
def test_cloudflare_rejects_bad_claims(
    tmp_path: Path, rsa_key: rsa.RSAPrivateKey, claims: dict[str, Any]
) -> None:
    with cf_client(tmp_path, rsa_key) as c:
        token = cf_token(rsa_key, **claims)
        r = c.post("/mcp", json=INIT, headers={**HEADERS, "cf-access-jwt-assertion": token})
    assert r.status_code == 401


def test_cloudflare_rejects_wrong_key_and_missing_header(
    tmp_path: Path, rsa_key: rsa.RSAPrivateKey
) -> None:
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with cf_client(tmp_path, rsa_key) as c:
        forged = c.post(
            "/mcp", json=INIT, headers={**HEADERS, "cf-access-jwt-assertion": cf_token(other)}
        )
        missing = c.post("/mcp", json=INIT, headers=HEADERS)
        hs256 = c.post(
            "/mcp",
            json=INIT,
            headers={
                **HEADERS,
                "cf-access-jwt-assertion": jwt.encode(
                    {"iss": f"https://{TEAM}", "aud": AUD, "exp": 9999999999, "iat": 0},
                    "secret" * 10,
                    algorithm="HS256",
                ),
            },
        )
    assert forged.status_code == missing.status_code == hs256.status_code == 401
