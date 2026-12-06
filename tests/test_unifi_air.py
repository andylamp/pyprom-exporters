# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Exercise UniFi configuration, parsing, publication and isolated session failures."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.metrics_core import GaugeMetricFamily

from pyprom_exporters.exporters import unifi_air as air

if TYPE_CHECKING:
    from prometheus_client.metrics_core import Metric


def payload(*sensors: dict[str, object]) -> bytes:
    """Encode a synthetic Protect bootstrap without real device identities.

    Returns
    -------
    bytes
        JSON response bytes.
    """
    return json.dumps({"sensors": list(sensors)}).encode()


def sensor(sensor_id: str = "sensor-one", *, connected: bool = True, value: object = 650) -> dict[str, object]:
    """Create the supported private API shape using documentation-only data.

    Returns
    -------
    dict[str, object]
        One simulated air-quality sensor.
    """
    return {
        "id": sensor_id,
        "type": "UP-AirQuality",
        "name": "Office",
        "isConnected": connected,
        "airQuality": {"co2": {"value": value}, "temperature": {"value": 22.5}},
    }


def values(collector: air.UniFiAirCollector, name: str) -> list[float]:
    """Read one family from the cached collector.

    Returns
    -------
    list[float]
        Its numeric samples in iteration order.
    """
    return [float(sample.value) for family in collector.collect() for sample in family.samples if sample.name == name]


def fake_client(collector: air.UniFiAirCollector, monkeypatch: pytest.MonkeyPatch, body: bytes) -> Mock:
    """Replace acquisition only, retaining the real bounded parser and publication path.

    Returns
    -------
    Mock
        Fake client whose responses can be changed by a test.
    """
    client = Mock(spec=air.UniFiProtectClient)
    client.fetch_bootstrap = AsyncMock(return_value=(body, "identity"))
    client.close = AsyncMock()
    monkeypatch.setattr(collector, "_client", client)
    return client


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("enabled", "yes"),
        ("host", "https://example.test"),
        ("host", "user:password@example.test"),
        ("host", "example.test/path"),
        ("host", "example.test:443"),
        ("port", True),
        ("port", 0),
        ("port", 65536),
        ("refresh_interval", True),
        ("refresh_interval", 0),
        ("refresh_interval", 0.5),
        ("request_timeout", True),
        ("request_timeout", 0),
        ("request_timeout", float("inf")),
        ("request_timeout", float("nan")),
        ("username_env_key", ""),
        ("password_env_key", "invalid-key"),
        ("ca_file", ""),
    ],
)
def test_options_reject_ambiguous_or_unbounded_values(field: str, value: object) -> None:
    """Validate configuration before any environment access or I/O."""
    with pytest.raises((TypeError, ValueError)):
        replace(air.UniFiAirOptions(), **{field: value})


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "controller.example.test"])
def test_bare_host_variants_are_valid(host: str) -> None:
    """IPv4, IPv6 and hostname inputs share the separate-port contract."""
    assert air.UniFiAirOptions(enabled=True, host=host).host == host


def test_disabled_registration_and_collection_have_no_environment_or_network_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Schema construction and registration must be safe for an unselected exporter."""
    environment = Mock(side_effect=AssertionError)
    session = Mock(side_effect=AssertionError)
    monkeypatch.setattr(air.os, "getenv", environment)
    monkeypatch.setattr(air, "_create_session", session)
    collector = air.UniFiAirCollector(air.UniFiAirOptions())
    registry = CollectorRegistry(auto_describe=True)
    registry.register(collector)
    assert values(collector, "unifi_air_controller_up") == [0]
    assert values(collector, "unifi_air_sensors") == [0]
    asyncio.run(collector.start())
    asyncio.run(collector.cleanup())
    environment.assert_not_called()
    session.assert_not_called()


def test_readings_are_finite_optional_and_frozen() -> None:
    """Unknown units, booleans, strings and nonfinite values must not become measurements."""
    device = sensor()
    device["airQuality"] = {
        "co2": {"value": 0},
        "temperature": {"value": 22.5},
        "humidity": {"value": None},
        "voc": {"value": True},
        "nox": {"value": "10"},
        "pm1p0": {"value": float("nan")},
        "pm2p5": {"value": float("inf")},
        "tvoc": {"value": 12},
    }
    parsed = air.parse_bootstrap(payload(device))
    assert dict(parsed[0].readings) == {"unifi_air_co2_ppm": 0, "unifi_air_temperature_celsius": 22.5}
    field_name = "name"
    with pytest.raises(FrozenInstanceError):
        setattr(parsed[0], field_name, "changed")


def test_duplicate_ids_and_other_models_are_omitted() -> None:
    """Neither duplicate observations nor unrelated Protect devices produce duplicate samples."""
    unrelated = sensor("other")
    unrelated["type"] = "USL-Environmental"
    parsed = air.parse_bootstrap(payload(sensor("duplicate"), sensor("keep"), sensor("duplicate"), unrelated))
    assert [item.sensor_id for item in parsed] == ["keep"]


def test_explicit_offline_and_unknown_connectivity_remain_distinct() -> None:
    """Offline inventory remains visible, with readings omitted; unknown state is not invented."""
    unknown = sensor("unknown")
    unknown.pop("isConnected")
    unknown["state"] = {}
    parsed = air.parse_bootstrap(payload(sensor("offline", connected=False), unknown))
    assert parsed[0].connected is False
    assert parsed[0].readings == ()
    assert parsed[1].connected is None
    assert dict(parsed[1].readings)["unifi_air_co2_ppm"] == 650


@pytest.mark.parametrize("body", [b"not-json", b"[]", b"{}", b'{"sensors":null}', b'{"sensors":{}}'])
def test_malformed_documents_fail_closed(body: bytes) -> None:
    """A schema change must not appear as a successful empty inventory."""
    with pytest.raises(air.UniFiAirError, match="valid bootstrap"):
        air.parse_bootstrap(body)


def test_encoded_decoded_and_sensor_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compression cannot bypass the decoded-size bound or the inventory cap."""
    monkeypatch.setattr(air, "MAX_RESPONSE_BYTES", 128)
    with pytest.raises(air.UniFiAirError, match="limit"):
        air.parse_bootstrap(b" " * 129)
    compressed = gzip.compress(b" " * 1000)
    assert len(compressed) < 128
    with pytest.raises(air.UniFiAirError, match="limit"):
        air.parse_bootstrap(compressed, "gzip")
    assert air.parse_bootstrap(gzip.compress(payload()), "gzip") == ()
    with pytest.raises(air.UniFiAirError):
        air.parse_bootstrap(compressed[:-2], "gzip")
    with pytest.raises(air.UniFiAirError, match="encoding"):
        air.parse_bootstrap(payload(), "br")
    monkeypatch.setattr(air, "MAX_SENSORS", 1)
    with pytest.raises(air.UniFiAirError, match="sensor limit"):
        air.parse_bootstrap(b'{"sensors":[{},{}]}')


def test_success_failure_and_cache_expiry_preserve_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failed or stalled polling removes measurements while retaining last-known inventory metadata."""
    clock = SimpleNamespace(monotonic=Mock(return_value=100.0), time=Mock(return_value=1000.0))
    monkeypatch.setattr(air, "time", clock)
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    client = fake_client(collector, monkeypatch, payload(sensor()))

    async def exercise() -> None:
        await collector._refresh()
        original = list(collector.collect())
        assert values(collector, "unifi_air_controller_up") == [1]
        assert values(collector, "unifi_air_co2_ppm") == [650]
        clock.monotonic.return_value = 171.0
        assert values(collector, "unifi_air_controller_up") == [0]
        assert values(collector, "unifi_air_co2_ppm") == []
        assert values(collector, "unifi_air_last_success_timestamp_seconds") == [1000]
        client.fetch_bootstrap.return_value = (payload(sensor(value=800)), "identity")
        await collector._refresh()
        assert values(collector, "unifi_air_co2_ppm") == [800]
        assert [s.value for metric in original for s in metric.samples if s.name == "unifi_air_co2_ppm"] == [650]
        client.fetch_bootstrap.side_effect = OSError("private transport response")
        await collector._refresh()
        assert values(collector, "unifi_air_co2_ppm") == []
        assert values(collector, "unifi_air_controller_up") == [0]
        assert values(collector, "unifi_air_sensors") == [1]
        assert values(collector, "unifi_air_sensor_info") == [1]
        assert values(collector, "unifi_air_sensor_connected") == []
        assert values(collector, "unifi_air_refresh_failures_total") == [1]
        await collector.cleanup()
        await collector.cleanup()
        client.close.assert_awaited_once()
        assert list(collector.collect()) == []

    asyncio.run(exercise())


def test_whole_cycle_deadline_cancels_acquisition_and_redacts_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Timeout diagnostics must reflect the whole attempt and never copy private error text."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test", request_timeout=0.01))
    client = fake_client(collector, monkeypatch, payload())
    cancelled = asyncio.Event()

    async def hang() -> tuple[bytes, str]:
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        return payload(), "identity"

    async def exercise() -> None:
        client.fetch_bootstrap.side_effect = hang
        await collector._refresh()
        assert cancelled.is_set()
        assert values(collector, "unifi_air_refresh_timeouts_total") == [1]
        client.fetch_bootstrap.side_effect = aiohttp.ClientConnectionError("fixture-secret-password")
        await collector._refresh()
        assert values(collector, "unifi_air_refresh_failures_total") == [2]
        assert "fixture-secret-password" not in caplog.text
        await collector.cleanup()

    with caplog.at_level(logging.WARNING):
        asyncio.run(exercise())
    assert "whole-cycle deadline" in caplog.text
    assert "transport request failed" in caplog.text


def test_parsing_runs_off_loop_and_cannot_accumulate_after_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow parser cannot block the event loop or enqueue repeated executor work."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test", request_timeout=0.01))
    client = fake_client(collector, monkeypatch, payload(sensor()))
    release = threading.Event()
    owner_thread = threading.get_ident()
    threads = []
    original = air.parse_bootstrap

    def blocked_parser(body: bytes, encoding: str) -> tuple[air.UniFiAirSensorSnapshot, ...]:
        threads.append(threading.get_ident())
        assert release.wait(timeout=5)
        return original(body, encoding)

    monkeypatch.setattr(air, "parse_bootstrap", blocked_parser)

    async def exercise() -> None:
        try:
            await collector._refresh()
            await collector._refresh()
            assert threads
            assert threads[0] != owner_thread
            assert len(threads) == 1
            assert client.fetch_bootstrap.await_count == 1
            release.set()
            assert collector._parse_task is not None
            await collector._parse_task
            await collector._refresh()
            assert values(collector, "unifi_air_co2_ppm") == [650]
        finally:
            release.set()
            await collector.cleanup()

    asyncio.run(exercise())


def test_start_resolves_credentials_once_and_cleanup_joins_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only selected startup reads credentials; shutdown closes the session and polling task."""
    monkeypatch.setenv("FIXTURE_USERNAME", "fixture-user")
    monkeypatch.setenv("FIXTURE_PASSWORD", "fixture-password")
    keys = ("FIXTURE_USERNAME", "FIXTURE_PASSWORD")
    options = air.UniFiAirOptions(
        enabled=True, host="controller.test", username_env_key=keys[0], password_env_key=keys[1]
    )
    collector = air.UniFiAirCollector(options)
    options.host = "changed.example"
    client = Mock(spec=air.UniFiProtectClient)
    client.close = AsyncMock()
    factory = Mock(return_value=client)
    monkeypatch.setattr(air, "UniFiProtectClient", factory)
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def poll() -> None:
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(collector, "_poll_loop", poll)

    async def exercise() -> None:
        await collector.start()
        await collector.start()
        await asyncio.wait_for(entered.wait(), timeout=5)
        task = collector._task
        await collector.cleanup()
        await collector.cleanup()
        assert task is not None
        assert task.done()
        assert cancelled.is_set()
        assert collector.options.host == "controller.test"
        client.close.assert_awaited_once()
        factory.assert_called_once_with(collector.options, "fixture-user", "fixture-password")

    asyncio.run(exercise())


def test_failure_backoff_has_jitter_and_a_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Transient errors avoid synchronized retries without unbounded waits."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(refresh_interval=30))
    monkeypatch.setattr(air.random, "random", lambda: 0.5)
    assert collector._poll_delay() == 30
    collector._consecutive_failures = 1
    assert collector._poll_delay() == 45
    collector._consecutive_failures = 2
    assert collector._poll_delay() == 90
    collector._consecutive_failures = 100
    assert 30 <= collector._poll_delay() <= 300
    monkeypatch.setattr(air.random, "random", lambda: 0.9)
    assert 225 < collector._poll_delay() <= 300


def test_invalid_utf8_identity_cannot_break_healthy_sensor_exposition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Escaped lone surrogates must never reach Prometheus label serialization."""
    bad_name = sensor("bad-name")
    bad_name["name"] = "invalid\ud800name"
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    fake_client(collector, monkeypatch, payload(sensor("invalid\ud800id"), sensor("healthy"), bad_name))

    async def exercise() -> None:
        try:
            await collector._refresh()
            registry = CollectorRegistry(auto_describe=True)
            registry.register(collector)
            text = generate_latest(registry).decode("utf-8")
            assert 'sensor_id="healthy"' in text
            assert 'name="Unknown sensor"' in text
            assert values(collector, "unifi_air_co2_ppm") == [650, 650]
            assert values(collector, "unifi_air_sensors") == [2]
        finally:
            await collector.cleanup()

    asyncio.run(exercise())


def test_concurrent_cleanup_waits_for_the_same_session_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second cleanup caller must not return while the first is still closing the session."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    client = fake_client(collector, monkeypatch, payload())
    entered, release = asyncio.Event(), asyncio.Event()

    async def close() -> None:
        entered.set()
        await release.wait()

    client.close.side_effect = close

    async def exercise() -> None:
        first = asyncio.create_task(collector.cleanup())
        await entered.wait()
        second = asyncio.create_task(collector.cleanup())
        await asyncio.sleep(0)
        assert not second.done()
        release.set()
        await asyncio.gather(first, second)
        client.close.assert_awaited_once()

    asyncio.run(exercise())


@pytest.mark.parametrize("pending", [True, False])
def test_cleanup_distinguishes_pending_and_delivered_cancellation(
    monkeypatch: pytest.MonkeyPatch, *, pending: bool
) -> None:
    """An undelivered cancellation propagates; a previously handled one still permits cleanup."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions())
    client = fake_client(collector, monkeypatch, payload())
    entered = asyncio.Event()

    async def polling() -> None:
        entered.set()
        await asyncio.Future()

    async def exercise() -> None:
        collector._task = asyncio.create_task(polling())
        await entered.wait()
        owner = asyncio.current_task()
        assert owner is not None
        initial_cancellations = owner.cancelling()
        owner.cancel()
        if not pending:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.sleep(0)
        try:
            if pending:
                with pytest.raises(asyncio.CancelledError):
                    await collector.cleanup()
                assert not collector._task.done()
                client.close.assert_not_awaited()
            else:
                await collector.cleanup()
                client.close.assert_awaited_once()
        finally:
            while owner.cancelling() > initial_cancellations:
                owner.uncancel()
            await collector.cleanup()
        client.close.assert_awaited_once()

    asyncio.run(exercise())


def test_overlapping_cached_scrapes_share_one_render(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent consumers reuse sample objects while each completed update invalidates them."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    client = fake_client(collector, monkeypatch, payload(sensor()))
    describe = Mock(wraps=collector.describe)
    monkeypatch.setattr(collector, "describe", describe)

    def collect_together() -> tuple[Metric, ...]:
        barrier.wait(timeout=5)
        return tuple(collector.collect())

    async def exercise() -> None:
        try:
            await collector._refresh()
            with ThreadPoolExecutor(max_workers=4) as pool:
                readers = [pool.submit(collect_together) for _ in range(4)]
                previous = [reader.result(timeout=5) for reader in readers]
            describe.assert_called_once()
            assert values(collector, "unifi_air_co2_ppm") == [650]
            describe.assert_called_once()
            client.fetch_bootstrap.return_value = (payload(sensor("replacement", value=900)), "identity")
            await collector._refresh()
            assert values(collector, "unifi_air_co2_ppm") == [900]
            assert describe.call_count == 2
            assert all(
                sample.labels["sensor_id"] == "replacement"
                for family in collector.collect()
                for sample in family.samples
                if sample.name == "unifi_air_co2_ppm"
            )
            assert all(
                sample.value == 650
                for metrics in previous
                for family in metrics
                for sample in family.samples
                if sample.name == "unifi_air_co2_ppm"
            )
        finally:
            await collector.cleanup()
        assert collector._rendered_metrics == ()

    barrier = threading.Barrier(4)
    asyncio.run(exercise())


@pytest.mark.parametrize("refresh_failure", [False, True])
def test_refresh_publication_does_not_wait_for_a_superseded_render(
    monkeypatch: pytest.MonkeyPatch, *, refresh_failure: bool
) -> None:
    """A cold scrape cannot block polling or replace a newer cache generation when it finishes."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    client = fake_client(collector, monkeypatch, payload(sensor()))
    entered, release = threading.Event(), threading.Event()
    render = collector._render_metrics

    def blocked_render(snapshot: air._MetricSnapshot) -> tuple[Metric, ...]:
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=5)
        return render(snapshot)

    monkeypatch.setattr(collector, "_render_metrics", blocked_render)

    async def exercise() -> None:
        pending = None
        try:
            await collector._refresh()
            pending = asyncio.create_task(asyncio.to_thread(lambda: tuple(collector.collect())))
            assert await asyncio.to_thread(entered.wait, 5)
            if refresh_failure:
                client.fetch_bootstrap.side_effect = OSError("unavailable")
            else:
                client.fetch_bootstrap.return_value = (payload(sensor(value=900)), "identity")
            await asyncio.wait_for(collector._refresh(), timeout=2)
            release.set()
            previous = await pending
            assert [
                sample.value for family in previous for sample in family.samples if sample.name == "unifi_air_co2_ppm"
            ] == [650]
            assert values(collector, "unifi_air_co2_ppm") == ([] if refresh_failure else [900])
            assert values(collector, "unifi_air_controller_up") == ([0] if refresh_failure else [1])
        finally:
            release.set()
            if pending is not None:
                await pending
            await collector.cleanup()

    asyncio.run(exercise())


def test_completed_parse_is_not_retained_through_later_transport_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failed parser traceback frames must not keep the previous bootstrap body alive."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    client = fake_client(collector, monkeypatch, b'{"sensors":[')

    async def exercise() -> None:
        try:
            await collector._refresh()
            assert collector._parse_task is None
            client.fetch_bootstrap.side_effect = OSError("unavailable")
            await collector._refresh()
            assert collector._parse_task is None
            assert values(collector, "unifi_air_refresh_failures_total") == [2]
        finally:
            await collector.cleanup()

    asyncio.run(exercise())


@pytest.mark.parametrize("missing_credentials", [True, False])
def test_startup_logs_only_fixed_actionable_configuration_reasons(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, *, missing_credentials: bool
) -> None:
    """Type-only worker errors still have a safe diagnostic distinguishing credentials and TLS."""
    monkeypatch.delenv("UNIFI_PROTECT_USERNAME", raising=False)
    monkeypatch.delenv("UNIFI_PROTECT_PASSWORD", raising=False)
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    factory = Mock(side_effect=OSError("fixture-sensitive-error-detail"))
    monkeypatch.setattr(air, "UniFiProtectClient", factory)
    expected = "credential environment variables"
    if not missing_credentials:
        monkeypatch.setenv("UNIFI_PROTECT_USERNAME", "fixture-user")
        monkeypatch.setenv("UNIFI_PROTECT_PASSWORD", "fixture-sensitive-password")
        expected = "HTTPS trust store"

    async def exercise() -> None:
        with pytest.raises(ValueError, match=expected):
            await collector.start()
        await collector.cleanup()

    with caplog.at_level(logging.WARNING):
        asyncio.run(exercise())
    assert expected in caplog.text
    assert "fixture-sensitive" not in caplog.text


def test_refresh_defers_cached_sample_disposal_to_the_scrape_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replacing a large render must not deallocate it under the SDK publication lock."""
    collector = air.UniFiAirCollector(air.UniFiAirOptions(enabled=True, host="controller.test"))
    fake_client(collector, monkeypatch, payload(sensor()))
    loop_thread = threading.get_ident()
    disposed: list[tuple[int, bool]] = []
    state_lock = collector._lock

    class TrackedMetric(GaugeMetricFamily):
        """Record where the final render reference is released."""

        def __del__(self) -> None:
            """Capture thread and lock ownership without retaining the collector."""
            disposed.append((threading.get_ident(), state_lock.locked()))

    async def exercise() -> None:
        try:
            await collector._refresh()
            collector._rendered_metrics = (TrackedMetric("old_render", "fixture"),)
            await collector._refresh()
            assert not disposed
            await asyncio.to_thread(lambda: tuple(collector.collect()))
            assert len(disposed) == 1
            thread, locked = disposed[0]
            assert thread != loop_thread
            assert not locked
        finally:
            await collector.cleanup()

    asyncio.run(exercise())
