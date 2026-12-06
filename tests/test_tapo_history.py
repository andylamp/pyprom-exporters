# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0
"""Bounded alias-history maintenance and unexpected-failure regressions."""

from __future__ import annotations

import asyncio
from collections import UserDict
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock

import pytest

import pyprom_exporters.exporters.tapo as tapo_module
from tests.conftest import FakeDevice, make_features
from tests.test_tapo_operational import make_exporter

if TYPE_CHECKING:
    from typing import Never

    from kasa import Device


class NoScanningAliases(UserDict[str, str]):
    """Reject a fleet-wide scan when a single device moves."""

    def items(self) -> Never:
        """Fail if host migration enumerates all unrelated targets."""
        pytest.fail(f"Moving one device attempted to scan all {len(self.data)} configured aliases")


def test_host_migration_only_visits_related_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Moving a known host preserves its aliases without inspecting the rest of a large fleet."""

    async def exercise() -> None:
        exporter = make_exporter(asyncio.get_running_loop(), [])
        try:
            for index in range(1000):
                device = FakeDevice(f"old-{index}", "plug", make_features())
                monkeypatch.setattr(device, "mac", f"{index + 1:012x}", raising=False)
                exporter._seed_missing_host(f"plug-{index}.example.test")
                exporter._retain_health_target(f"plug-{index}.example.test", cast("Device", device))
                exporter._record_device_snapshot(cast("Device", device), 0, success=True)
            exporter._retain_health_target("second-alias.example.test", cast("Device", device))
            exporter._health_hosts = cast("dict[str, str]", NoScanningAliases(exporter._health_hosts))
            moved = FakeDevice("new-host", "plug", make_features())
            monkeypatch.setattr(moved, "mac", f"{1000:012x}", raising=False)
            exporter._retain_health_target("plug-999.example.test", cast("Device", moved))
            assert exporter._health_hosts["second-alias.example.test"] == moved.host
            assert exporter._health_hosts["plug-0.example.test"] == "old-0"
            assert exporter._health_aliases[moved.host] == {"plug-999.example.test", "second-alias.example.test"}
            assert "old-999" not in exporter._health_aliases
            assert len(exporter._health_aliases) == 1000
            assert sum(map(len, exporter._health_aliases.values())) == 1001
        finally:
            await exporter.cleanup()
        assert not exporter._health_aliases

    asyncio.run(exercise())


def test_rediscovery_prunes_removed_aliases_and_bounds_the_reverse_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated IP changes and configuration removal retain only current alias bindings."""
    address = Mock(return_value="192.0.2.1")

    def discover_single(host: str, **_kwargs: object) -> FakeDevice:
        removed = host == "removed.example.test"
        device = FakeDevice("192.0.2.2" if removed else address(), "plug", make_features())
        monkeypatch.setattr(device, "mac", "00:11:22:33:44:66" if removed else "00:11:22:33:44:55", raising=False)
        return device

    monkeypatch.setattr(tapo_module.Discover, "discover_single", AsyncMock(side_effect=discover_single))

    async def exercise() -> None:
        exporter = make_exporter(asyncio.get_running_loop(), [])
        exporter.options.devices = ["a.example.test", "b.example.test", "removed.example.test"]
        try:
            await exporter.discover()
            assert exporter._health_aliases == {
                "192.0.2.1": {"a.example.test", "b.example.test"},
                "192.0.2.2": {"removed.example.test"},
            }
            exporter.options.devices = ["b.example.test"]
            for index in range(4):
                address.return_value = f"192.0.2.{index + 10}"
                await exporter.discover()
                assert exporter._health_hosts == {"b.example.test": address.return_value}
                assert exporter._health_aliases == {address.return_value: {"b.example.test"}}
                assert set(exporter._device_snapshots) == {address.return_value}
        finally:
            await exporter.cleanup()
        assert not exporter._health_aliases
        assert not exporter._health_hosts

    asyncio.run(exercise())


def test_unexpected_snapshot_failure_waits_for_healthy_sibling_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected publisher error is visible only after independent healthy readings finish."""

    async def exercise() -> None:
        bad = FakeDevice("simulated-bad", "bad", make_features())
        good = FakeDevice("simulated-good", "good", make_features())
        exporter = make_exporter(asyncio.get_running_loop(), [bad, good])
        failure = ValueError("Simulated publication failure")
        started = asyncio.Event()
        release = asyncio.Event()
        original_bad_update = bad.update
        original_good_update = good.update
        original_publish = exporter._record_device_snapshot

        async def bad_update() -> None:
            await started.wait()
            asyncio.get_running_loop().call_soon(release.set)
            await original_bad_update()

        async def good_update() -> None:
            started.set()
            await release.wait()
            await original_good_update()

        def publish(device: Device, started: float, *, success: bool, timed_out: bool = False) -> None:
            if device is bad:
                raise failure
            original_publish(device, started, success=success, timed_out=timed_out)

        monkeypatch.setattr(bad, "update", bad_update)
        monkeypatch.setattr(good, "update", good_update)
        monkeypatch.setattr(exporter, "_record_device_snapshot", publish)
        try:
            with pytest.RaisesGroup(pytest.RaisesExc(RuntimeError, check=lambda error: error.__cause__ is failure)):
                await exporter.update_and_collect()
            assert bad.update_calls == good.update_calls == 1
            samples = next(metric.samples for metric in exporter.collect() if metric.name == "current_consumption")
            assert [sample.labels["host"] for sample in samples] == [good.host]
            assert not exporter._refresh_in_progress
        finally:
            await exporter.cleanup()

    asyncio.run(exercise())
