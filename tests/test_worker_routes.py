# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Exercise exact routing, readiness and concurrent HTTP collection on loopback."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from unittest.mock import AsyncMock

import pytest
from prometheus_client.metrics_core import GaugeMetricFamily

from pyprom_exporters.exporters.base import BasePrometheusCollector
from pyprom_exporters.metrics_http import register_exporters
from pyprom_exporters.worker import CollectorWorker, start_workers

TAPO = "/metrics/tapo"
UNIFI = "/metrics/unifi-air-quality"


class Sample(BasePrometheusCollector):
    """Expose a single sample and optionally hold a request open."""

    def __init__(self, name: str, entered: threading.Event, release: threading.Event) -> None:
        self.name = name
        self.entered = entered
        self.release = release

    def describe(self) -> list[GaugeMetricFamily]:
        """Describe the sample without entering collection.

        Returns
        -------
        list[GaugeMetricFamily]
            Metric family descriptor.
        """
        return [GaugeMetricFamily(self.name, "Fixture")]

    def collect(self) -> list[GaugeMetricFamily]:
        """Return the sample after the test releases the route.

        Returns
        -------
        list[GaugeMetricFamily]
            One populated family.
        """
        self.entered.set()
        assert self.release.wait(5)
        return [GaugeMetricFamily(self.name, "Fixture", value=1)]


def get(port: int, path: str) -> tuple[int, bytes]:
    """Read an HTTP metrics response in full and release its connection.

    Returns
    -------
    tuple[int, bytes]
        Status and body.
    """
    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("slow_path", [TAPO, UNIFI])
def test_independent_paths_during_blocked_scrape(slow_path: str) -> None:
    """Read a healthy registry before releasing a blocked request to another path."""
    entered, release, available = (threading.Event() for _ in range(3))
    available.set()
    slow = CollectorWorker(slow_path, Sample("slow_sample", entered, release), AsyncMock())
    fast = CollectorWorker(
        UNIFI if slow_path == TAPO else TAPO, Sample("fast_sample", threading.Event(), available), AsyncMock()
    )
    server, thread = register_exporters(0, [slow, fast], address="127.0.0.1")
    try:
        port = server.server_port
        assert get(port, slow.path)[0] == 503
        for path in ("/metrics", "/metrics/tapo/", "/other"):
            assert get(port, path)[0] == 404
        assert not entered.is_set()
        slow.ready.set()
        fast.ready.set()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(get, port, slow.path)
            try:
                assert entered.wait(3)
                status, body = get(port, fast.path)
                assert status == 200
                assert b"fast_sample 1" in body
                assert b"slow_sample" not in body
                assert b"python_info" in body
                assert not pending.done()
            finally:
                release.set()
            assert pending.result()[0] == 200
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(3)


def test_workers_start_independently_and_join_pending_initialization() -> None:
    """A healthy route becomes ready while the other worker is still discovering."""

    async def exercise() -> None:
        blocked = asyncio.Event()
        never = asyncio.Event()

        async def initialize() -> None:
            blocked.set()
            await never.wait()

        sample = Sample("example", threading.Event(), threading.Event())
        slow = CollectorWorker(TAPO, sample, initialize)
        fast = CollectorWorker(UNIFI, sample, AsyncMock())
        await asyncio.wait_for(start_workers([slow, fast]), 2)
        assert blocked.is_set()
        assert fast.ready.is_set()
        assert not slow.ready.is_set()
        await asyncio.gather(slow.cleanup(), fast.cleanup())
        assert slow.task is not None
        assert slow.task.cancelled()
        assert not fast.ready.is_set()

    asyncio.run(exercise())
