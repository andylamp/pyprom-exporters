# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0
"""Ensure SDK metadata cannot corrupt UTF-8 Prometheus responses."""

from __future__ import annotations

import asyncio

import pytest
from prometheus_client import CollectorRegistry, generate_latest

from pyprom_exporters.exporters.tapo import TapoDeviceFamilyMetrics, TapoPerPlugMetricType, TapoPlugGaugeMetric
from tests.conftest import FakeDevice, make_features
from tests.test_tapo_stability import make_exporter


@pytest.mark.parametrize("field", ["host", "alias", "model", "firmware_version", "hardware_version"])
@pytest.mark.parametrize("value", ["plain-ascii", "Café 空气", "bad\ud800name"])
def test_metadata_labels_preserve_unicode_and_replace_unpaired_surrogates(field: str, value: str) -> None:
    """Measurement and operational samples remain serializable when SDK metadata is malformed."""

    async def exercise() -> None:
        device = FakeDevice("simulated-0", "plug", make_features())
        if field in {"firmware_version", "hardware_version"}:
            setattr(device.device_info, field, value)
        else:
            setattr(device, field, value)
        labels = ["host", "alias", "model", "firmware_version", "hardware_version"]
        definitions = TapoDeviceFamilyMetrics(
            plug={TapoPerPlugMetricType.CURRENT_CONSUMPTION: TapoPlugGaugeMetric("power", labels=labels)}
        )
        exporter = make_exporter(asyncio.get_running_loop(), [device], per_device_family_metrics=definitions)
        try:
            await exporter.update_and_collect()
            registry = CollectorRegistry()
            registry.register(exporter)
            exposition = generate_latest(registry).decode("utf-8")
            assert "power" in exposition
            expected = "unknown" if "\ud800" in value else value
            metrics = {metric.name: metric for metric in exporter.collect()}
            assert metrics["power"].samples[0].labels[field] == expected
            if field in {"host", "alias"}:
                assert metrics["tapo_device_update_success"].samples[0].labels[field] == expected
        finally:
            await exporter.cleanup()

    asyncio.run(exercise())
