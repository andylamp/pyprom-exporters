# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0
"""Concurrent snapshot rendering and strict polling-option regressions."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock

import pytest

import pyprom_exporters.exporters.tapo as tapo_module
from pyprom_exporters.exporters.tapo import TapoPrometheusOptions
from tests.conftest import FakeDevice, make_features
from tests.test_tapo_operational import make_exporter, running_loop, sample_values

if TYPE_CHECKING:
    from prometheus_client.metrics_core import Metric

    from pyprom_exporters.exporters.tapo import TapoMetricsSnapshot


@pytest.mark.parametrize("operation", ["update", "update_and_collect", "cleanup"])
def test_late_render_cannot_lose_new_publication_or_restore_closed_metrics(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """A blocked renderer releases the writer lock and cannot replace a newer cache generation."""
    device = FakeDevice("simulated-0", "plug", make_features())
    rendering = threading.Event()
    release = threading.Event()
    with running_loop() as loop:
        exporter = make_exporter(loop, [device])
        assert exporter.options.prometheus_options is not None
        exporter.options.prometheus_options.refresh_interval = 15
        asyncio.run_coroutine_threadsafe(exporter.update(), loop).result(timeout=5)
        original_render = exporter._render_metrics

        def blocked_render(snapshot: TapoMetricsSnapshot) -> list[Metric]:
            if not rendering.is_set():
                rendering.set()
                assert release.wait(5)
            return original_render(snapshot)

        monkeypatch.setattr(exporter, "_render_metrics", blocked_render)

        async def publish() -> None:
            device.features["current_consumption"].value = 42.0
            exporter._last_successful_updates.pop(device.host, None)
            await getattr(exporter, operation)()

        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(lambda: list(exporter.collect()))
                assert rendering.wait(5)
                writer = asyncio.run_coroutine_threadsafe(publish(), loop)
                try:
                    # The writer must finish while the old renderer is still blocked.
                    writer.result(timeout=1)
                finally:
                    release.set()
                first_metrics = first.result(timeout=5)
            if operation == "cleanup":
                assert not first_metrics
                assert not exporter._latest_metrics
                assert not list(exporter.collect())
            else:
                first_value = 5 if operation == "update" else 42
                assert sample_values(first_metrics, "current_consumption") == {device.host: first_value}
                assert sample_values(exporter.collect(), "current_consumption") == {device.host: 42}
                assert not exporter._metrics_dirty
        finally:
            release.set()
            asyncio.run_coroutine_threadsafe(exporter.cleanup(), loop).result(timeout=5)


@pytest.mark.parametrize("operation", ["discover", "update_and_collect"])
def test_completed_refresh_renders_off_the_sdk_loop(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    """SDK operations stay on their owning loop while completed-snapshot aggregation runs elsewhere."""

    async def exercise() -> None:
        device = FakeDevice("simulated-0", "plug", make_features())
        exporter = make_exporter(asyncio.get_running_loop(), [device])
        exporter.options.devices = [device.host]
        monkeypatch.setattr(tapo_module.Discover, "discover_single", AsyncMock(return_value=device))
        original_render = exporter._render_metrics
        original_update = device.update
        render_threads: list[int] = []
        update_threads: list[int] = []

        def render(snapshot: TapoMetricsSnapshot) -> list[Metric]:
            render_threads.append(threading.get_ident())
            return original_render(snapshot)

        async def update() -> None:
            update_threads.append(threading.get_ident())
            await original_update()

        monkeypatch.setattr(exporter, "_render_metrics", render)
        monkeypatch.setattr(device, "update", update)
        try:
            await getattr(exporter, operation)()
            assert len(render_threads) == 1
            assert render_threads[0] != threading.get_ident()
            assert update_threads == [threading.get_ident()]
            assert sample_values(exporter._latest_metrics, "current_consumption") == {device.host: 5}
        finally:
            await exporter.cleanup()

    asyncio.run(exercise())


def test_joining_a_shared_refresh_does_not_add_more_completion_callbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Additional scrape waiters reuse the one callback registered with their shared refresh."""
    device = FakeDevice("simulated-0", "plug", make_features())
    release = asyncio.Event()

    async def update() -> None:
        await release.wait()

    monkeypatch.setattr(device, "update", update)
    with running_loop() as loop:
        exporter = make_exporter(loop, [device], update_timeout=5)
        try:
            list(exporter.collect())
            shared = exporter._refresh_future
            assert shared is not None
            assert not shared.done()
            callback = Mock(wraps=shared.add_done_callback)
            monkeypatch.setattr(shared, "add_done_callback", callback)
            for _ in range(3):
                list(exporter.collect())
                assert exporter._refresh_future is shared
            callback.assert_not_called()
            loop.call_soon_threadsafe(release.set)
            shared.result(timeout=5)
        finally:
            loop.call_soon_threadsafe(release.set)
            asyncio.run_coroutine_threadsafe(exporter.cleanup(), loop).result(timeout=5)


@pytest.mark.parametrize("interval", [False, True, 0.5, 1.0, float("nan"), float("inf"), "1"])
def test_refresh_interval_rejects_boolean_fractional_and_nonnumeric_values(interval: object) -> None:
    """Configured polling accepts positive integers or None, never implicit numeric lookalikes."""
    with pytest.raises(ValueError, match="refresh_interval"):
        TapoPrometheusOptions(refresh_interval=cast("int", interval))


@pytest.mark.parametrize("timeout", [False, True, "1", None])
def test_scrape_timeout_rejects_boolean_and_nonnumeric_values(timeout: object) -> None:
    """A scrape wait must be an explicitly supplied finite positive number."""
    with pytest.raises(ValueError, match="scrape_timeout"):
        TapoPrometheusOptions(scrape_timeout=cast("float", timeout))


def test_positive_fractional_scrape_timeout_remains_supported() -> None:
    """Subsecond HTTP wait budgets remain valid despite stricter polling interval types."""
    options = TapoPrometheusOptions(refresh_interval=15, scrape_timeout=0.25)
    assert options.scrape_timeout == pytest.approx(0.25)
