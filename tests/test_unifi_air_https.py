# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Verify HTTPS trust, IP cookies and bounded session renewal using local fixtures."""

from __future__ import annotations

import asyncio
import ipaddress
import secrets
import ssl
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Self
from unittest.mock import Mock

import aiohttp
import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from pyprom_exporters.exporters import unifi_air as air
from tests.test_unifi_air import payload, sensor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path
    from types import TracebackType


@dataclass
class FakeResponse:
    """A response whose context closure and streamed body are observable."""

    status: int
    body: bytes = b"{}"
    headers: dict[str, str] = field(default_factory=dict)
    closed: bool = False

    @property
    def content(self) -> Self:
        """Expose the response as a minimal streaming content fixture."""
        return self

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        """Yield bounded chunks, matching the HTTP client's streaming interface.

        Yields
        ------
        bytes
            One fixture chunk.
        """
        for offset in range(0, len(self.body), size):
            yield self.body[offset : offset + size]

    async def __aenter__(self) -> Self:
        """Enter the fake response context.

        Returns
        -------
        Self
            This response.
        """
        return self

    async def __aexit__(
        self, _kind: type[BaseException] | None, _error: BaseException | None, _traceback: TracebackType | None
    ) -> None:
        """Release the fake response on success, error or cancellation."""
        self.closed = True


class FakeSession:
    """Supply scripted HTTPS responses without making any external request."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        """Store response order and request observations."""
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.cookie_jar = Mock()
        self.close_calls = 0

    def post(self, url: str, **kwargs: object) -> FakeResponse:
        """Record the credential submission without sending it.

        Returns
        -------
        FakeResponse
            Next scripted response.
        """
        self.calls.append(("POST", url, kwargs))
        return self.responses.pop(0)

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        """Record a bootstrap request without sending it.

        Returns
        -------
        FakeResponse
            Next scripted response.
        """
        self.calls.append(("GET", url, kwargs))
        return self.responses.pop(0)

    async def close(self) -> None:
        """Record asynchronous session cleanup."""
        self.close_calls += 1


@pytest.mark.parametrize("expired_status", [401, 403])
def test_session_renewal_is_bounded_and_redirects_are_disabled(
    monkeypatch: pytest.MonkeyPatch, expired_status: int
) -> None:
    """A rejected session can trigger only one login and retry sequence."""
    responses = [
        FakeResponse(200),
        FakeResponse(expired_status),
        FakeResponse(200),
        FakeResponse(200, payload(sensor())),
    ]
    session = FakeSession(responses)
    monkeypatch.setattr(air, "_create_session", lambda _options: session)

    async def exercise() -> None:
        client = air.UniFiProtectClient(air.UniFiAirOptions(host="::1", port=8443), "fixture-user", "fixture-password")
        body, encoding = await client.fetch_bootstrap()
        assert air.parse_bootstrap(body, encoding)[0].sensor_id == "sensor-one"
        assert [method for method, _url, _options in session.calls] == ["POST", "GET", "POST", "GET"]
        assert all(url.startswith("https://[::1]:8443/") for _method, url, _options in session.calls)
        assert all(options["allow_redirects"] is False for _method, _url, options in session.calls)
        assert all(response.closed for response in responses)
        await client.close()
        assert session.close_calls == 1
        assert not client._password

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("responses", "reason"),
    [
        ([FakeResponse(401, b"private-password")], air.FailureReason.AUTHENTICATION),
        ([FakeResponse(200), FakeResponse(403), FakeResponse(200), FakeResponse(403)], air.FailureReason.PERMISSION),
        (
            [FakeResponse(200), FakeResponse(401), FakeResponse(200), FakeResponse(401)],
            air.FailureReason.AUTHENTICATION,
        ),
        ([FakeResponse(200), FakeResponse(302)], air.FailureReason.RESPONSE),
    ],
)
def test_auth_and_permission_failures_are_distinct_without_raw_bodies(
    monkeypatch: pytest.MonkeyPatch, responses: list[FakeResponse], reason: air.FailureReason
) -> None:
    """Authentication, authorization and redirects expose fixed diagnostic messages."""
    session = FakeSession(responses)
    monkeypatch.setattr(air, "_create_session", lambda _options: session)

    async def exercise() -> None:
        client = air.UniFiProtectClient(
            air.UniFiAirOptions(host="controller.test"), "fixture-user", "fixture-password"
        )
        try:
            with pytest.raises(air.UniFiAirError) as caught:
                await client.fetch_bootstrap()
            assert caught.value.reason is reason
            assert "private-password" not in str(caught.value)
            assert len(session.calls) <= 4
        finally:
            await client.close()

    asyncio.run(exercise())


def test_streamed_response_cap_closes_the_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """An oversized response stops before JSON parsing and releases its connection."""
    response = FakeResponse(200, b"x" * 200)
    session = FakeSession([FakeResponse(200), response])
    monkeypatch.setattr(air, "_create_session", lambda _options: session)
    monkeypatch.setattr(air, "MAX_RESPONSE_BYTES", 100)

    async def exercise() -> None:
        client = air.UniFiProtectClient(
            air.UniFiAirOptions(host="controller.test"), "fixture-user", "fixture-password"
        )
        try:
            with pytest.raises(air.UniFiAirError) as caught:
                await client.fetch_bootstrap()
            assert caught.value.reason is air.FailureReason.SIZE_LIMIT
            assert response.closed
        finally:
            await client.close()

    asyncio.run(exercise())


def certificate_files(tmp_path: Path) -> tuple[Path, Path]:
    """Create an ephemeral loopback certificate without using an account or external CA.

    Returns
    -------
    tuple[Path, Path]
        Temporary certificate and private-key files.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "UniFi test fixture")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "certificate.pem", tmp_path / "private-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_path, key_path


def test_https_requires_trust_and_retains_ip_literal_session_cookies(tmp_path: Path) -> None:
    """Verified TLS rejects an unknown certificate and accepts an explicitly configured CA."""
    cert_path, key_path = certificate_files(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    calls = {"login": 0, "bootstrap": 0}
    password = secrets.token_urlsafe()

    async def login(request: web.Request) -> web.Response:
        assert request.scheme == "https"
        assert await request.json() == {"username": "fixture-user", "password": password}
        calls["login"] += 1
        response = web.json_response({"ok": True})
        response.set_cookie("TOKEN", "fixture-session", secure=True, httponly=True)
        return response

    async def bootstrap(request: web.Request) -> web.Response:
        await request.read()
        assert request.cookies.get("TOKEN") == "fixture-session"
        calls["bootstrap"] += 1
        return web.Response(body=payload(sensor()), content_type="application/json")

    async def exercise() -> None:
        app = web.Application()
        app.router.add_post("/api/auth/login", login)
        app.router.add_get("/proxy/protect/api/bootstrap", bootstrap)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context)
        await site.start()
        port = runner.addresses[0][1]
        options = air.UniFiAirOptions(enabled=True, host="127.0.0.1", port=port, request_timeout=2)
        untrusted = air.UniFiProtectClient(options, "fixture-user", password)
        try:
            with pytest.raises(aiohttp.ClientSSLError):
                await untrusted.fetch_bootstrap()
        finally:
            await untrusted.close()
        trusted = air.UniFiProtectClient(replace(options, ca_file=str(cert_path)), "fixture-user", password)
        try:
            first, encoding = await trusted.fetch_bootstrap()
            second, _encoding = await trusted.fetch_bootstrap()
            assert air.parse_bootstrap(first, encoding) == air.parse_bootstrap(second)
            assert calls == {"login": 1, "bootstrap": 2}
        finally:
            await trusted.close()
            await runner.cleanup()

    asyncio.run(exercise())


@pytest.mark.parametrize("status", [429, 500, 503])
def test_non_auth_http_failure_does_not_discard_a_valid_session(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """A retry after controller throttling or an outage should not resend account credentials."""
    session = FakeSession([FakeResponse(200), FakeResponse(status), FakeResponse(200, payload(sensor()))])
    monkeypatch.setattr(air, "_create_session", lambda _options: session)

    async def exercise() -> None:
        client = air.UniFiProtectClient(
            air.UniFiAirOptions(host="controller.test"), "fixture-user", "fixture-password"
        )
        try:
            with pytest.raises(air.UniFiAirError) as caught:
                await client.fetch_bootstrap()
            assert caught.value.reason is air.FailureReason.RESPONSE
            body, encoding = await client.fetch_bootstrap()
            assert air.parse_bootstrap(body, encoding)[0].sensor_id == "sensor-one"
            assert [method for method, _url, _options in session.calls] == ["POST", "GET", "GET"]
            session.cookie_jar.clear.assert_called_once()
        finally:
            await client.close()

    asyncio.run(exercise())
