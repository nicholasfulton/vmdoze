"""ASGI authentication middleware.

* bearer:     ``Authorization: Bearer <token>`` compared in constant time against AUTH_TOKENS.
* cloudflare: validates the ``Cf-Access-Jwt-Assertion`` header Cloudflare Access adds, so
              requests that bypass Access (e.g. from another container) are rejected.
* none:       pass-through (only with ALLOW_NO_AUTH=true; a warning is logged at startup).

The health endpoint is always exempt. Tokens are never read from the query string.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from typing import Any

import jwt
from starlette.types import ASGIApp, Receive, Scope, Send

from vmdoze.config import AuthConfig, AuthMode

log = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({"/healthz"})


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return bytes(value).decode("latin-1")
    return None


def _client(scope: Scope) -> str:
    ip = _header(scope, b"cf-connecting-ip")
    if ip:
        return ip
    client = scope.get("client")
    return str(client[0]) if client else "?"


class BearerVerifier:
    def __init__(self, tokens: tuple[str, ...]) -> None:
        self._tokens = [t.encode() for t in tokens]

    async def verify(self, scope: Scope) -> bool:
        header = _header(scope, b"authorization") or ""
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return False
        presented = token.strip().encode()
        # Compare against every token so timing does not reveal which one matched.
        matched = False
        for candidate in self._tokens:
            matched |= hmac.compare_digest(presented, candidate)
        return matched


class CloudflareAccessVerifier:
    def __init__(self, team_domain: str, aud: str, jwks_client: Any = None) -> None:
        self._issuer = f"https://{team_domain}"
        self._aud = aud
        self._jwks = jwks_client or jwt.PyJWKClient(
            f"{self._issuer}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600
        )

    def _verify_sync(self, token: str) -> bool:
        try:
            key = self._jwks.get_signing_key_from_jwt(token)
            jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                audience=self._aud,
                issuer=self._issuer,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
            return True
        except jwt.PyJWTError as exc:
            log.debug("Cloudflare Access JWT rejected: %s", exc)
            return False

    async def verify(self, scope: Scope) -> bool:
        token = _header(scope, b"cf-access-jwt-assertion")
        if not token:
            return False
        return await asyncio.to_thread(self._verify_sync, token)


class AuthMiddleware:
    def __init__(self, app: ASGIApp, auth: AuthConfig, verifier: Any = None) -> None:
        self.app = app
        self.mode = auth.mode
        if verifier is not None:
            self.verifier = verifier
        elif auth.mode is AuthMode.BEARER:
            self.verifier = BearerVerifier(auth.tokens)
        elif auth.mode is AuthMode.CLOUDFLARE:
            self.verifier = CloudflareAccessVerifier(auth.cf_team_domain, auth.cf_aud)
        else:
            self.verifier = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] not in {"http", "websocket"}
            or self.verifier is None
            or scope.get("path") in PUBLIC_PATHS
        ):
            await self.app(scope, receive, send)
            return
        if await self.verifier.verify(scope):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        log.warning(
            "rejected unauthenticated %s %s from %s",
            scope.get("method", ""),
            scope.get("path", ""),
            _client(scope),
        )
        body = json.dumps({"error": "unauthorized"}).encode()
        challenge = (
            b'Bearer realm="vmdoze", error="invalid_token"'
            if self.mode is AuthMode.BEARER
            else b'Bearer realm="vmdoze"'
        )
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", challenge),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
