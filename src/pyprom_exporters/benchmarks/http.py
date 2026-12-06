# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Measure overlapping loopback HTTP scrapes using simulated Protect and Kasa inventories."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import secrets
import statistics
import sys
import time
import tracemalloc
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession

from pyprom_exporters.benchmarks.scalability import Activity, Fleet, exporter_for, positive_integer, write_reports
from pyprom_exporters.exporters.unifi_air import UniFiAirCollector, UniFiAirOptions, UniFiProtectClient
from pyprom_exporters.metrics_http import TAPO_PATH, UNIFI_AIR_PATH, register_exporters
from pyprom_exporters.worker import CollectorWorker, start_workers


def _bootstrap(count: int) -> bytes:
    """Build a synthetic controller inventory including unrelated cameras.

    Returns
    -------
    bytes
        JSON payload consumed by the production parser.
    """
    return json.dumps(
        {
            "sensors": [
                {
                    "id": f"sensor-{index}",
                    "name": f"Room {index}",
                    "type": "UP-AirQuality",
                    "isConnected": True,
                    "airQuality": {"co2": {"value": 650}, "temperature": {"value": 22.5}},
                }
                for index in range(count)
            ],
            "cameras": [{"name": f"camera-{index}", "padding": "x" * 1024} for index in range(1000)],
        }
    ).encode()


async def _request(session: ClientSession, port: int, path: str) -> tuple[float, int]:
    start = time.perf_counter()
    async with session.get(f"http://127.0.0.1:{port}{path}") as response:
        response.raise_for_status()
        payload = await response.read()
    return (time.perf_counter() - start) * 1000, len(payload)


async def _request_batch(session: ClientSession, port: int, paths: list[str]) -> list[tuple[float, int]]:
    # Keep all HTTP requests inside the measurement, including cleanup when a peer fails.
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(_request(session, port, path)) for path in paths]
    return [task.result() for task in tasks]


async def _sample_lag(samples: list[float]) -> None:
    while True:
        start = time.perf_counter()
        await asyncio.sleep(0.01)
        samples.append(max(0.0, (time.perf_counter() - start - 0.01) * 1000))


async def _measure(count: int, paths: list[str], repeats: int, clients: int) -> list[dict[str, object]]:
    before = asyncio.all_tasks()
    body = _bootstrap(count) if UNIFI_AIR_PATH in paths else b""
    polls = 0
    warmed = asyncio.Event()
    air = None
    workers: list[CollectorWorker] = []
    fleet = Fleet(Activity(0.001))

    async def receive() -> tuple[bytes, str]:
        nonlocal polls
        polls += 1
        if polls > 1:
            warmed.set()
        await asyncio.sleep(0.001)
        return body, "identity"

    with ExitStack() as mocks:
        async with ClientSession() as session:
            mocks.enter_context(patch("pyprom_exporters.exporters.tapo.Discover.discover_single", fleet.discover))
            mocks.enter_context(patch.object(UniFiProtectClient, "fetch_bootstrap", side_effect=receive))
            mocks.enter_context(
                patch.dict(
                    "os.environ", {"UNIFI_PROTECT_USERNAME": "fixture", "UNIFI_PROTECT_PASSWORD": secrets.token_hex()}
                )
            )
            if TAPO_PATH in paths:
                tapo = exporter_for(count, 10)
                workers.append(CollectorWorker(TAPO_PATH, tapo, tapo.discover))
            if UNIFI_AIR_PATH in paths:
                air = UniFiAirCollector(
                    UniFiAirOptions(
                        enabled=True,
                        host="localhost",
                        refresh_interval=1,
                    )
                )
                workers.append(CollectorWorker(UNIFI_AIR_PATH, air, air.start))

            try:
                await start_workers(workers)
                await asyncio.gather(*(worker.task for worker in workers if worker.task is not None))
                if air is not None:
                    await asyncio.wait_for(warmed.wait(), 10)
                    if not any(metric.name == "unifi_air_co2_ppm" and metric.samples for metric in air.collect()):
                        message = "Synthetic controller did not produce CO2 readings"
                        raise RuntimeError(message)
                server, thread = register_exporters(0, workers, address="127.0.0.1")
                try:
                    rows = await _measure_paths(session, server.server_port, paths, repeats, clients)
                finally:
                    await asyncio.to_thread(server.shutdown)
                    server.server_close()
                    thread.join(2)
            finally:
                await asyncio.gather(*(worker.cleanup() for worker in workers))
    await asyncio.sleep(0)
    remaining_tasks = len(asyncio.all_tasks() - before)
    for row in rows:
        row.update(
            remaining_tasks=remaining_tasks,
            fleet=count,
            scenario="mixed" if len(paths) > 1 else "single",
            controller_requests=polls,
            bootstrap_bytes=len(body),
        )
    return rows


async def _measure_paths(
    session: ClientSession, port: int, paths: list[str], repeats: int, clients: int
) -> list[dict[str, object]]:
    samples: dict[str, list[tuple[float, int]]] = {path: [] for path in paths}
    lag: list[float] = []
    monitor = asyncio.create_task(_sample_lag(lag))
    try:
        for _ in range(repeats):
            requests = [path for _ in range(clients) for path in paths]
            responses = await _request_batch(session, port, requests)
            for path, result in zip(requests, responses, strict=True):
                samples[path].append(result)
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
    # Sample traced allocations separately from both latency and loop lag.
    if tracemalloc.is_tracing():
        message = "Allocation tracing is already active"
        raise RuntimeError(message)
    tracemalloc.start()
    try:
        await _request_batch(session, port, paths)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    rows: list[dict[str, object]] = []
    for path, timings in samples.items():
        times = sorted(duration for duration, _ in timings)
        rows.append(
            {
                "path": path,
                "samples": len(times),
                "p50_ms": statistics.median(times),
                "p95_ms": times[math.ceil(len(times) * 0.95) - 1],
                "response_bytes": timings[-1][1],
                "peak_bytes": peak,
                "max_loop_lag_ms": max(lag, default=0.0),
            }
        )
    return rows


async def _run(sizes: list[int], repeats: int, clients: int) -> dict[str, object]:
    rows = []
    for size in sizes:
        for paths in ([TAPO_PATH], [UNIFI_AIR_PATH], [TAPO_PATH, UNIFI_AIR_PATH]):
            rows.extend(await _measure(size, paths, repeats, clients))
    return {"http_routes": rows, "settings": {"sizes": sizes, "repeats": repeats, "clients_per_path": clients}}


def main() -> None:
    """Run the loopback benchmark and publish both JSON and HTML reports."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=positive_integer, nargs="+", default=[1, 10, 100, 1000])
    parser.add_argument("--repeats", type=positive_integer, default=10)
    parser.add_argument("--clients", type=positive_integer, default=2)
    parser.add_argument("--output-dir", type=Path, default=Path("report"))
    args = parser.parse_args()
    directory = write_reports(asyncio.run(_run(args.sizes, args.repeats, args.clients)), args.output_dir)
    sys.stdout.write(f"HTML report: {directory / 'report.html'}\nMetrics JSON: {directory / 'metrics.json'}\n")
