# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Bounded, cached air-quality collection through the UniFi Protect session API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import os
import random
import re
import ssl
import threading
import time
import zlib
from dataclasses import dataclass, replace
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING

import aiohttp
from prometheus_client.metrics_core import CounterMetricFamily, GaugeMetricFamily

from pyprom_exporters.exporters.base import BasePrometheusCollector

if TYPE_CHECKING:
    from collections.abc import Iterable

    from prometheus_client.metrics_core import Metric

logger = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SENSORS = 10_000
MAX_LABEL_LENGTH = 256
MAX_HOST_LENGTH = 253
MAX_TCP_PORT = 65535
MAX_BACKOFF_SECONDS = 300
ENVIRONMENT_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
MEASUREMENTS = (
    ("aqi", "unifi_air_quality_index", "Air quality index reported by Protect"),
    ("vape", "unifi_air_vape_index", "Vape detection index reported by Protect"),
    ("co2", "unifi_air_co2_ppm", "Carbon dioxide concentration in parts per million"),
    ("voc", "unifi_air_voc_index", "Volatile organic compound index"),
    ("nox", "unifi_air_nox_index", "Nitrogen oxide index"),
    ("pm1p0", "unifi_air_pm1_0_ugm3", "PM1 concentration in micrograms per cubic metre"),
    ("pm2p5", "unifi_air_pm2_5_ugm3", "PM2.5 concentration in micrograms per cubic metre"),
    ("pm4p0", "unifi_air_pm4_0_ugm3", "PM4 concentration in micrograms per cubic metre"),
    ("pm10p0", "unifi_air_pm10_0_ugm3", "PM10 concentration in micrograms per cubic metre"),
    ("temperature", "unifi_air_temperature_celsius", "Temperature in degrees Celsius"),
    ("humidity", "unifi_air_humidity_percent", "Relative humidity percentage"),
)
CONTROLLER_GAUGES = (
    ("unifi_air_controller_up", "Whether the latest controller refresh succeeded and its cache is current"),
    ("unifi_air_sensors", "Matched sensors in the last successful response, not an online count"),
    ("unifi_air_last_success_timestamp_seconds", "Unix timestamp of the last successful API receipt, not sensor time"),
    ("unifi_air_refresh_duration_seconds", "Duration of the latest complete controller refresh attempt"),
)
CONTROLLER_COUNTERS = (
    ("unifi_air_refresh_failures_total", "Failed controller refresh attempts"),
    ("unifi_air_refresh_timeouts_total", "Controller refresh attempts exceeding the whole-cycle deadline"),
)


def _positive_seconds(value: object, name: str) -> None:
    """Require a finite, positive timeout without accepting booleans.

    Raises
    ------
    ValueError
        If the setting is not a finite positive number.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        message = f"{name} must be finite and positive."
        raise ValueError(message)


def _valid_host(host: str) -> bool:
    """Validate a bare hostname or IP address without resolving it.

    Returns
    -------
    bool
        Whether the host is an unambiguous authority component.
    """
    if not host or len(host) > MAX_HOST_LENGTH or "%" in host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return all(HOST_LABEL.fullmatch(label) for label in host.removesuffix(".").split("."))
    return True


@dataclass
class UniFiAirOptions:
    """Persistable settings; resolved passwords and session cookies never belong here."""

    enabled: bool = False
    host: str = ""
    port: int = 443
    username_env_key: str = "UNIFI_PROTECT_USERNAME"
    password_env_key: str = "UNIFI_PROTECT_PASSWORD"  # ruff: ignore[hardcoded-password-string] - Environment key only.
    ca_file: str | None = None
    refresh_interval: int = 30
    request_timeout: float = 10.0

    def __post_init__(self) -> None:
        """Validate settings without reading credentials or contacting a controller.

        Raises
        ------
        ValueError
            If a setting is malformed or cannot be bounded safely.
        TypeError
            If the enabled setting is not a boolean.
        """
        if not isinstance(self.enabled, bool):
            message = "unifi_air.enabled must be a boolean."
            raise TypeError(message)
        if (
            not isinstance(self.host, str)
            or (self.host and not _valid_host(self.host))
            or (self.enabled and not self.host)
        ):
            message = "unifi_air.host must be a bare hostname or IP address when enabled."
            raise ValueError(message)
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 1 <= self.port <= MAX_TCP_PORT:
            message = "unifi_air.port must be an integer between 1 and 65535."
            raise ValueError(message)
        if (
            isinstance(self.refresh_interval, bool)
            or not isinstance(self.refresh_interval, int)
            or self.refresh_interval <= 0
        ):
            message = "unifi_air.refresh_interval must be a positive integer."
            raise ValueError(message)
        _positive_seconds(self.request_timeout, "unifi_air.request_timeout")
        for name in (self.username_env_key, self.password_env_key):
            if not isinstance(name, str) or ENVIRONMENT_KEY.fullmatch(name) is None:
                message = "UniFi credential environment keys must be valid nonempty variable names."
                raise ValueError(message)
        if self.ca_file is not None and (not isinstance(self.ca_file, str) or not self.ca_file):
            message = "unifi_air.ca_file must be a nonempty certificate path or null."
            raise ValueError(message)


@dataclass(frozen=True)
class UniFiAirSensorSnapshot:
    """Immutable device values detached from JSON and transport objects."""

    sensor_id: str
    name: str
    connected: bool | None
    readings: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class _MetricSnapshot:
    """One generation of state captured before rendering outside the publication lock."""

    generation: int
    host: str
    sensors: tuple[UniFiAirSensorSnapshot, ...]
    fresh: bool
    last_success: float
    duration: float
    failures: int
    timeouts: int

    @property
    def key(self) -> tuple[int, bool, str]:
        """Identify both published state and a time-based freshness transition."""
        return self.generation, self.fresh, self.host


class FailureReason(StrEnum):
    """Bounded diagnostics that cannot include URLs, credentials, or response content."""

    AUTHENTICATION = "Controller authentication failed."
    PERMISSION = "Controller account lacks Protect read permission."
    RESPONSE = "Controller bootstrap request failed."
    SIZE_LIMIT = "Controller response exceeds the encoded or decoded 4 MiB limit."
    SENSOR_LIMIT = "Controller response exceeds the sensor limit."
    ENCODING = "Controller response uses an unsupported encoding."
    PARSE = "Controller response is not a valid bootstrap document."
    PARSER_BUSY = "The previous controller response is still being parsed."
    TLS = "Controller TLS certificate verification or negotiation failed."
    TIMEOUT = "Controller refresh exceeded its whole-cycle deadline."
    TRANSPORT = "Controller transport request failed."


class UniFiAirError(ValueError):
    """A controller failure with a fixed message safe to report without response content."""

    def __init__(self, reason: FailureReason) -> None:
        """Restrict even unexpected callers to the fixed diagnostic vocabulary."""
        self.reason = reason if isinstance(reason, FailureReason) else FailureReason.RESPONSE
        super().__init__(self.reason.value)


def _decode_body(body: bytes, content_encoding: str) -> bytes:
    """Bound encoded and decoded bytes before parsing controller JSON.

    Returns
    -------
    bytes
        A complete uncompressed document within the configured source cap.

    Raises
    ------
    UniFiAirError
        If encoding, size, or compression framing is invalid.
    """
    if len(body) > MAX_RESPONSE_BYTES:
        raise UniFiAirError(FailureReason.SIZE_LIMIT)
    encoding = content_encoding.strip().lower()
    if encoding in {"", "identity"}:
        return body
    if encoding not in {"gzip", "deflate"}:
        raise UniFiAirError(FailureReason.ENCODING)
    decoder = zlib.decompressobj(31 if encoding == "gzip" else zlib.MAX_WBITS)
    try:
        decoded = decoder.decompress(body, MAX_RESPONSE_BYTES + 1)
    except zlib.error:
        raise UniFiAirError(FailureReason.PARSE) from None
    if len(decoded) > MAX_RESPONSE_BYTES or decoder.unconsumed_tail:
        raise UniFiAirError(FailureReason.SIZE_LIMIT)
    if not decoder.eof or decoder.unused_data:
        raise UniFiAirError(FailureReason.PARSE)
    return decoded


def _valid_utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _connected(sensor: dict[str, object]) -> bool | None:
    state = sensor.get("state")
    if isinstance(state, str) and state in {"DISCONNECTED", "OFFLINE"}:
        return False
    value = sensor.get("isConnected")
    if isinstance(value, bool):
        return value
    if sensor.get("state") == "CONNECTED":
        return True
    return None


def _readings(sensor: dict[str, object]) -> tuple[tuple[str, float], ...]:
    air = sensor.get("airQuality")
    if not isinstance(air, dict):
        return ()
    readings = []
    for key, metric, _documentation in MEASUREMENTS:
        reading = air.get(key)
        value = reading.get("value") if isinstance(reading, dict) else None
        if isinstance(value, (float, int)) and not isinstance(value, bool):
            try:
                number = float(value)
            except OverflowError:
                continue
            if math.isfinite(number):
                readings.append((metric, number))
    return tuple(readings)


def parse_bootstrap(body: bytes, content_encoding: str = "identity") -> tuple[UniFiAirSensorSnapshot, ...]:
    """Parse bounded Protect data, omitting ambiguous identities and unavailable readings.

    Returns
    -------
    tuple[UniFiAirSensorSnapshot, ...]
        Uniquely identified UP-AirQuality devices, including explicit offline inventory.

    Raises
    ------
    UniFiAirError
        If the response is not a bounded bootstrap document with a sensor list.
    """
    decoded = _decode_body(body, content_encoding)
    try:
        document = json.loads(decoded)
    except (ValueError, RecursionError):
        raise UniFiAirError(FailureReason.PARSE) from None
    if not isinstance(document, dict) or not isinstance(document.get("sensors"), list):
        raise UniFiAirError(FailureReason.PARSE)
    sensors = document["sensors"]
    if len(sensors) > MAX_SENSORS:
        raise UniFiAirError(FailureReason.SENSOR_LIMIT)
    found: dict[str, UniFiAirSensorSnapshot] = {}
    duplicates = set()
    for sensor in sensors:
        if not isinstance(sensor, dict) or sensor.get("type") != "UP-AirQuality":
            continue
        sensor_id = sensor.get("id")
        if (
            not isinstance(sensor_id, str)
            or not sensor_id
            or len(sensor_id) > MAX_LABEL_LENGTH
            or not _valid_utf8(sensor_id)
        ):
            continue
        if sensor_id in found or sensor_id in duplicates:
            found.pop(sensor_id, None)
            duplicates.add(sensor_id)
            continue
        name = sensor.get("name")
        name = name[:MAX_LABEL_LENGTH] if isinstance(name, str) and name else "Unknown sensor"
        if not _valid_utf8(name):
            name = "Unknown sensor"
        connected = _connected(sensor)
        found[sensor_id] = UniFiAirSensorSnapshot(
            sensor_id, name, connected, _readings(sensor) if connected is not False else ()
        )
    return tuple(found.values())


def _create_session(options: UniFiAirOptions) -> aiohttp.ClientSession:
    context = ssl.create_default_context(cafile=options.ca_file)
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(ssl=context, limit=1),
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        timeout=aiohttp.ClientTimeout(total=options.request_timeout),
        headers={"Accept-Encoding": "identity"},
        auto_decompress=False,
        trust_env=False,
    )


class UniFiProtectClient:
    """Own one verified HTTPS session and a bounded reauthentication sequence."""

    def __init__(self, options: UniFiAirOptions, username: str, password: str) -> None:
        """Create a session on its owning event loop without sending a request."""
        self._session = _create_session(options)
        authority = f"[{options.host}]" if ":" in options.host else options.host
        self._base_url = f"https://{authority}:{options.port}"
        self._username = username
        self._password: str | None = password
        self._authenticated = False

    @staticmethod
    async def _body(response: aiohttp.ClientResponse) -> tuple[bytes, str]:
        chunks = []
        size = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise UniFiAirError(FailureReason.SIZE_LIMIT)
            chunks.append(chunk)
        return b"".join(chunks), response.headers.get("Content-Encoding", "identity")

    async def _login(self) -> None:
        self._authenticated = False
        self._session.cookie_jar.clear()
        async with self._session.post(
            f"{self._base_url}/api/auth/login",
            json={"username": self._username, "password": self._password},
            allow_redirects=False,
        ) as response:
            if response.status != HTTPStatus.OK:
                raise UniFiAirError(FailureReason.AUTHENTICATION)
            await self._body(response)
        self._authenticated = True

    async def fetch_bootstrap(self) -> tuple[bytes, str]:
        """Read the bootstrap body, retrying an expired session once.

        Returns
        -------
        tuple[bytes, str]
            Bounded response bytes and their HTTP content encoding.

        Raises
        ------
        UniFiAirError
            If authentication or either bootstrap response fails.
        """
        if not self._authenticated:
            await self._login()
        for attempt in range(2):
            async with self._session.get(
                f"{self._base_url}/proxy/protect/api/bootstrap", allow_redirects=False
            ) as response:
                if response.status == HTTPStatus.OK:
                    return await self._body(response)
                expired = response.status in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}
            if not expired:
                raise UniFiAirError(FailureReason.RESPONSE)
            self._authenticated = False
            if response.status == HTTPStatus.FORBIDDEN and attempt:
                raise UniFiAirError(FailureReason.PERMISSION)
            if response.status == HTTPStatus.UNAUTHORIZED and attempt:
                raise UniFiAirError(FailureReason.AUTHENTICATION)
            await self._login()
        raise UniFiAirError(FailureReason.RESPONSE)

    async def close(self) -> None:
        """Close the owned HTTP session and discard authentication state."""
        await self._session.close()
        self._authenticated = False
        self._username = ""
        self._password = None


def _failure_reason(error: Exception) -> FailureReason:
    if isinstance(error, UniFiAirError):
        return error.reason
    if isinstance(error, TimeoutError):
        return FailureReason.TIMEOUT
    if isinstance(error, (aiohttp.ClientSSLError, ssl.SSLError)):
        return FailureReason.TLS
    return FailureReason.TRANSPORT


class UniFiAirCollector(BasePrometheusCollector):
    """Poll one Protect controller independently and expose only immutable cached state."""

    def __init__(self, options: UniFiAirOptions) -> None:
        """Capture validated settings without environment reads, threads, or network I/O."""
        self.options = replace(options)
        self._lock = threading.Lock()
        self._render_lock = threading.Lock()
        self._generation = 0
        self._rendered_key: tuple[int, bool, str] | None = None
        self._rendered_metrics: tuple[Metric, ...] = ()
        self._cleanup_lock = asyncio.Lock()
        self._sensors: tuple[UniFiAirSensorSnapshot, ...] = ()
        self._client: UniFiProtectClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._parse_task: asyncio.Task[tuple[UniFiAirSensorSnapshot, ...]] | None = None
        self._closed = False
        self._up = False
        self._last_success = 0.0
        self._last_success_monotonic: float | None = None
        self._duration = 0.0
        self._failures = 0
        self._timeouts = 0
        self._consecutive_failures = 0

    async def start(self) -> None:
        """Resolve selected credentials and schedule polling without awaiting controller I/O.

        Raises
        ------
        ValueError
            If selected credentials or the TLS trust configuration are unavailable.
        RuntimeError
            If this collector has already been closed.
        """
        if self._closed:
            msg = "A closed UniFi collector cannot be restarted."
            raise RuntimeError(msg)
        if not self.options.enabled or self._task is not None:
            return
        username = os.getenv(self.options.username_env_key, "")
        password = os.getenv(self.options.password_env_key, "")
        if not username or not password:
            msg = "UniFi credential environment variables must both be set."
            logger.warning("%s", msg)
            raise ValueError(msg)
        try:
            self._client = UniFiProtectClient(self.options, username, password)
        except (OSError, ValueError):
            msg = "Cannot configure the UniFi HTTPS trust store."
            logger.warning("%s", msg)
            raise ValueError(msg) from None
        self._task = asyncio.create_task(self._poll_loop(), name="unifi-air-poll")

    async def _acquire(self) -> tuple[UniFiAirSensorSnapshot, ...]:
        if self._client is None:
            raise UniFiAirError(FailureReason.TRANSPORT)
        if self._parse_task is not None and not self._parse_task.done():
            raise UniFiAirError(FailureReason.PARSER_BUSY)
        async with asyncio.timeout(self.options.request_timeout):
            body, encoding = await self._client.fetch_bootstrap()
            self._parse_task = asyncio.create_task(asyncio.to_thread(parse_bootstrap, body, encoding))
            # A timed-out caller cannot cancel CPU work already running in a thread.
            # Keep its task until done, rejecting additional parses in the meantime.
            self._parse_task.add_done_callback(self._parse_finished)
            return await asyncio.shield(self._parse_task)

    def _parse_finished(self, task: asyncio.Task[tuple[UniFiAirSensorSnapshot, ...]]) -> None:
        """Consume failures and release completed inputs without clearing a newer parse."""
        if not task.cancelled():
            task.exception()
        if self._parse_task is task:
            self._parse_task = None

    async def _refresh(self) -> None:
        started = time.monotonic()
        try:
            sensors = await self._acquire()
        except Exception as error:  # ruff: ignore[blind-except] - A backend failure must not terminate polling.
            timed_out = isinstance(error, TimeoutError)
            with self._lock:
                self._up = False
                self._failures += 1
                self._timeouts += timed_out
                self._duration = time.monotonic() - started
                self._invalidate_metrics()
            self._consecutive_failures += 1
            reason = _failure_reason(error)
            logger.warning("UniFi refresh failed: %s", reason.value)
        else:
            with self._lock:
                self._sensors = sensors
                self._up = True
                self._last_success = time.time()
                self._last_success_monotonic = time.monotonic()
                self._duration = self._last_success_monotonic - started
                self._invalidate_metrics()
            self._consecutive_failures = 0

    def _poll_delay(self) -> float:
        if not self._consecutive_failures:
            return float(self.options.refresh_interval)
        ceiling = min(
            self.options.refresh_interval * 2 ** min(self._consecutive_failures, 8),
            max(self.options.refresh_interval, MAX_BACKOFF_SECONDS),
        )
        floor = max(self.options.refresh_interval, ceiling / 2)
        # Scheduling jitter is not used for secrets or authentication.
        return floor + random.random() * (ceiling - floor)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - Scheduling only.  # nosec B311

    async def _poll_loop(self) -> None:
        while True:
            await self._refresh()
            await asyncio.sleep(self._poll_delay())

    @staticmethod
    def describe() -> Iterable[GaugeMetricFamily | CounterMetricFamily]:
        """Describe every family without resolving credentials or starting a refresh.

        Yields
        ------
        Metric
            Empty fixed metric families with stable label identities.
        """
        for _key, name, documentation in MEASUREMENTS:
            yield GaugeMetricFamily(name, documentation, labels=["host", "sensor_id"])
        yield GaugeMetricFamily(
            "unifi_air_sensor_info", "Last known sensor name", labels=["host", "sensor_id", "name"]
        )
        yield GaugeMetricFamily(
            "unifi_air_sensor_connected", "Explicit connectivity reported by Protect", labels=["host", "sensor_id"]
        )
        for name, documentation in CONTROLLER_GAUGES:
            yield GaugeMetricFamily(name, documentation, labels=["host"])
        for name, documentation in CONTROLLER_COUNTERS:
            yield CounterMetricFamily(name, documentation, labels=["host"])

    def _invalidate_metrics(self) -> None:
        """Discard the previous render while the publication lock is held."""
        self._generation += 1
        self._rendered_key = None
        # Retain at most one old render until a scrape replaces it. Releasing thousands
        # of samples here would move O(N) deallocation onto the shared SDK loop.

    def _fresh(self) -> bool:
        """Check cache age while the publication lock is held.

        Returns
        -------
        bool
            Whether measurements from the last successful poll are still usable.
        """
        return (
            self._up
            and self._last_success_monotonic is not None
            and time.monotonic() - self._last_success_monotonic
            <= 2 * self.options.refresh_interval + self.options.request_timeout
        )

    def _render_metrics(self, snapshot: _MetricSnapshot) -> tuple[Metric, ...]:
        """Build immutable-by-ownership families from one captured generation.

        Returns
        -------
        tuple[Metric, ...]
            Completed families that this collector will never modify again.
        """
        families = {family.name: family for family in self.describe()}
        for sensor in snapshot.sensors:
            families["unifi_air_sensor_info"].add_metric([snapshot.host, sensor.sensor_id, sensor.name], 1)
            if not snapshot.fresh:
                continue
            labels = [snapshot.host, sensor.sensor_id]
            if sensor.connected is not None:
                families["unifi_air_sensor_connected"].add_metric(labels, float(sensor.connected))
            for name, value in sensor.readings:
                families[name].add_metric(labels, value)
        gauges = (float(snapshot.fresh), float(len(snapshot.sensors)), snapshot.last_success, snapshot.duration)
        for (name, _documentation), value in zip(CONTROLLER_GAUGES, gauges, strict=True):
            families[name].add_metric([snapshot.host], value)
        counters = (snapshot.failures, snapshot.timeouts)
        for (name, _documentation), value in zip(CONTROLLER_COUNTERS, counters, strict=True):
            families[name.removesuffix("_total")].add_metric([snapshot.host], value)
        return tuple(families.values())

    def _render_current(self) -> tuple[Metric, ...]:
        """Share a cold render without holding the worker's state lock during aggregation.

        Returns
        -------
        tuple[Metric, ...]
            A complete snapshot with freshness evaluated at capture time. An in-flight
            scrape may finish its older snapshot, but never stores it over newer state.
        """
        with self._render_lock:
            with self._lock:
                if self._closed:
                    return ()
                fresh = self._fresh()
                key = (self._generation, fresh, self.options.host)
                if self._rendered_key == key:
                    return self._rendered_metrics
                snapshot = _MetricSnapshot(
                    self._generation,
                    self.options.host,
                    self._sensors,
                    fresh,
                    self._last_success,
                    self._duration,
                    self._failures,
                    self._timeouts,
                )
            metrics = self._render_metrics(snapshot)
            previous: tuple[Metric, ...] = ()
            with self._lock:
                if self._closed:
                    return ()
                if snapshot.key == (self._generation, self._fresh(), self.options.host):
                    self._rendered_key = snapshot.key
                    previous = self._rendered_metrics
                    self._rendered_metrics = metrics
            # Keep the last reference until after unlocking, on this scrape thread.
            del previous
            return metrics

    def collect(self) -> Iterable[Metric]:
        """Reuse cached families without I/O, invalidating them on updates or cache expiry.

        Yields
        ------
        Metric
            Gauges and counters detached from controller I/O and mutable SDK state.
        """
        with self._lock:
            if self._closed:
                return
            key = (self._generation, self._fresh(), self.options.host)
            metrics = self._rendered_metrics if self._rendered_key == key else None
        if metrics is None:
            metrics = self._render_current()
        yield from metrics

    async def _finish_parse(self) -> None:
        task = self._parse_task
        if task is None:
            return
        _done, pending = await asyncio.wait({task}, timeout=min(self.options.request_timeout, 1.0))
        if pending:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self._parse_task = None

    async def cleanup(self) -> None:
        """Cancel polling, join its cleanup, and close the owned session exactly once.

        Raises
        ------
        CancelledError
            If the caller is cancelled while joining polling cleanup.
        """
        caller = asyncio.current_task()
        if caller is not None and caller.cancelling():
            # Deliver a pending cancellation before interpreting historical cancellation counts.
            await asyncio.sleep(0)
        async with self._cleanup_lock:
            self._closed = True
            initial_cancellations = caller.cancelling() if caller is not None else 0
            try:
                if self._task is not None:
                    self._task.cancel()
                    try:
                        await self._task
                    except asyncio.CancelledError:
                        if caller is not None and caller.cancelling() > initial_cancellations:
                            raise
            finally:
                if self._client is not None:
                    await self._client.close()
                    self._client = None
                await self._finish_parse()
                self._task = None
                with self._lock:
                    self._sensors = ()
                    self._up = False
                    self._invalidate_metrics()
                    previous = self._rendered_metrics
                    self._rendered_metrics = ()
                del previous
