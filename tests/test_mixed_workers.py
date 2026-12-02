# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Verify independence of the real Tapo and UniFi workers through their HTTP endpoints."""

from __future__ import annotations

import asyncio
import secrets
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import pytest
from aiohttp import ClientSession
from kasa import Credentials

from pyprom_exporters import prom_exporter as runtime
from pyprom_exporters.config import ExportersConfig
from pyprom_exporters.exporters import tapo as tapo_module
from pyprom_exporters.exporters.tapo import TapoDiscoveryOptions, TapoExporterOptions
from pyprom_exporters.exporters.unifi_air import UniFiAirOptions, UniFiProtectClient
from pyprom_exporters.metrics_http import register_exporters
from pyprom_exporters.worker import start_workers
from tests.conftest import FakeDevice, make_features


def _options(
    monkeypatch: pytest.MonkeyPatch,
    update: Callable[[], Awaitable[None]],
    fetch: Callable[[], Awaitable[tuple[bytes, str]]],
) -> ExportersConfig:
    device = FakeDevice("192.0.2.10", "plug", make_features())
    device.update = AsyncMock(side_effect=update)
    monkeypatch.setattr(tapo_module.Discover, "discover_single", AsyncMock(return_value=device))
    monkeypatch.setattr(UniFiProtectClient, "fetch_bootstrap", AsyncMock(side_effect=fetch))
    return ExportersConfig(
        tapo=TapoExporterOptions(
            devices=[device.host],
            discovery_options=TapoDiscoveryOptions(
                credentials=Credentials(),
                perform_discovery=False,
                with_update=False,
            ),
        ),
        unifi_air=UniFiAirOptions(enabled=True, host="localhost", refresh_interval=1),
    )


async def _check_air(session: ClientSession, base: str) -> None:
    async with session.get(base + "/metrics/unifi-air-quality") as response:
        assert response.status == 200
        air = await response.text()
        assert "unifi_air_co2_ppm{" in air
        assert "current_consumption{" not in air


def test_mixed_worker_http_under_independent_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finish each healthy HTTP request while its peer's SDK operation is deliberately held open."""
    monkeypatch.setenv("UNIFI_PROTECT_USERNAME", "test-viewer")
    monkeypatch.setenv("UNIFI_PROTECT_PASSWORD", secrets.token_urlsafe())

    async def exercise() -> None:
        plug_started, release_plug = asyncio.Event(), asyncio.Event()
        protect_started, release_protect = asyncio.Event(), asyncio.Event()
        calls = 0

        async def fetch() -> tuple[bytes, str]:
            nonlocal calls
            calls += 1
            if calls > 1:
                protect_started.set()
                await release_protect.wait()
            return (
                b'{"sensors":[{"type":"UP-AirQuality","id":"office","airQuality":{"co2":{"value":650}}}]}',
                "identity",
            )

        async def update() -> None:
            plug_started.set()
            await release_plug.wait()

        options = _options(monkeypatch, update, fetch)
        workers = runtime._make_workers(asyncio.get_running_loop(), options)
        await start_workers(workers)
        server, thread = register_exporters(0, workers, address="127.0.0.1")
        try:
            async with asyncio.timeout(6), ClientSession() as session:
                await protect_started.wait()
                base = f"http://127.0.0.1:{server.server_port}"
                pending = asyncio.create_task(session.get(base + "/metrics/tapo"))
                try:
                    await plug_started.wait()
                    await _check_air(session, base)
                    assert not pending.done()
                    release_plug.set()
                    async with await pending as response:
                        assert response.status == 200
                        tapo = await response.text()
                        assert "current_consumption{" in tapo
                        assert "unifi_air_co2_ppm{" not in tapo
                    assert calls == 2
                    assert not release_protect.is_set()
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
        finally:
            release_plug.set()
            release_protect.set()
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            thread.join(3)
            await asyncio.gather(*(worker.cleanup() for worker in workers))

    asyncio.run(exercise())
