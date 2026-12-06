# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Configuration and lifecycle management for the Prometheus exporter."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import threading
from dataclasses import fields
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import TYPE_CHECKING, cast

from kasa import Credentials
from kasa.exceptions import KasaException
from omegaconf import DictConfig, ListConfig, OmegaConf

from pyprom_exporters.config import DEFAULT_CONFIG_FILE, DEFAULT_LOG_LEVEL, ExportersConfig, PromExporterConfig
from pyprom_exporters.exporters.tapo import (
    DEFAULT_REFRESH_INTERVAL,
    TapoDiscoveryOptions,
    TapoExporterOptions,
    TapoPowerPlugPrometheusExporter,
)
from pyprom_exporters.exporters.unifi_air import UniFiAirCollector
from pyprom_exporters.metrics_http import TAPO_PATH, UNIFI_AIR_PATH, register_exporters
from pyprom_exporters.worker import CollectorWorker, start_workers

if TYPE_CHECKING:
    from concurrent.futures import Future
    from types import FrameType
    from wsgiref.simple_server import WSGIServer


logger = logging.getLogger(__name__)
_UNCHANGED = object()
CLEANUP_TIMEOUT = 10.0
MAX_TCP_PORT = 65535


def _resolve_log_level(value: str | None) -> tuple[int, bool]:
    """Resolve a logging level name/number into a numeric level.

    Parameters
    ----------
    value : str | None
        Level name (e.g., INFO) or integer as a string (e.g., 20).

    Returns
    -------
    tuple[int, bool]
        Numeric level, and whether the input was valid.

    """
    if value is None:
        return logging.INFO, True
    raw = value.strip()
    if not raw:
        return logging.INFO, True
    if raw.isdigit():
        return int(raw), True
    normalized = raw.upper()
    resolved = getattr(logging, normalized, None)
    if isinstance(resolved, int):
        return resolved, True
    return logging.INFO, False


def configure_logging(level: str | None, *, force: bool = False) -> None:
    """Configure root logging for the exporter runtime."""
    resolved_level, valid = _resolve_log_level(level)
    logging.basicConfig(level=resolved_level, force=force)
    if not valid:
        logger.warning("Invalid log level %r; falling back to INFO.", level)


def load_config(config_path: str) -> DictConfig | ListConfig:
    """Load configuration from a YAML file.

    Parameters
    ----------
    config_path : str
        The path to the YAML configuration file.

    Returns
    -------
    DictConfig | ListConfig
        The loaded configuration as a DictConfig or ListConfig.

    """
    try:
        config = OmegaConf.load(config_path)
    except Exception as e:  # ruff: ignore[blind-except]
        # Parser errors can contain source lines with passwords; omit the traceback.
        logger.error(  # ruff: ignore[error-instead-of-exception]
            "Failed to load configuration from %s (%s).",
            config_path,
            type(e).__name__,
        )
        sys.exit(1)
    else:
        return config


def _config_schema() -> DictConfig:
    """Build the YAML schema with unresolved credential references.

    Returns
    -------
    DictConfig
        Defaults used for merging and minimal serialization.
    """
    discovery = TapoDiscoveryOptions(credentials=Credentials())
    tapo = TapoExporterOptions(discovery_options=discovery)
    schema = OmegaConf.structured(PromExporterConfig(exporters=ExportersConfig(tapo=tapo)))
    schema.exporters.tapo.discovery_options.credentials = None
    return schema


def load_app_config(config_path: str) -> tuple[PromExporterConfig, DictConfig | ListConfig, bool]:
    """Load and merge the application configuration from a YAML file.

    Returns
    -------
    tuple[PromExporterConfig, DictConfig | ListConfig, bool]
        The validated application config, merged structured config, and file existence.

    Raises
    ------
    TypeError
        If the YAML document is not a mapping.

    """
    config_p = Path(config_path)
    config_exists = config_p.exists()
    schema = _config_schema()
    if config_exists:
        config_from_file = load_config(config_path)
    else:
        logger.warning("Config file %s not found, using defaults.", config_path)
        config_from_file = OmegaConf.create({})

    if not isinstance(config_from_file, DictConfig):
        message = "The configuration must be a YAML mapping."
        raise TypeError(message)
    if config_from_file and set(config_from_file).issubset({item.name for item in fields(TapoExporterOptions)}):
        # Backward-compat: wrap legacy exporter-only config under exporters.tapo.
        config_from_file = OmegaConf.create({"exporters": {"tapo": config_from_file}})

    # Both inputs are mappings, so merging cannot produce a list or tuple configuration.
    cfg = cast("DictConfig", OmegaConf.merge(schema, config_from_file))
    # Empty option maps explicitly disable families/metrics rather than restoring defaults.
    for key in ("supported_device_families", "per_device_family_metrics.plug"):
        path = f"exporters.tapo.{key}"
        configured = OmegaConf.select(config_from_file, path)
        if isinstance(configured, DictConfig) and not configured:
            OmegaConf.update(cfg, path, {}, merge=False)
    if not cfg.exporters.tapo.enabled:
        # Even explicit null expands to default discovery options during dataclass construction.
        if cfg.exporters.tapo.discovery_options is None:
            cfg.exporters.tapo.discovery_options = TapoDiscoveryOptions(credentials=Credentials())
        else:
            cfg.exporters.tapo.discovery_options.credentials = Credentials()
    app_config = cast("PromExporterConfig", OmegaConf.to_object(cfg))
    return app_config, cfg, config_exists


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments for overriding configuration.

    Returns
    -------
    argparse.Namespace
        Parsed configuration paths and optional runtime overrides.

    """
    parser = argparse.ArgumentParser(description="Run the pyprom-exporters Prometheus exporter.")
    parser.add_argument("--config", default=DEFAULT_CONFIG_FILE, help="Path to the YAML configuration.")
    parser.add_argument("--no-write-config", action="store_true", help="Do not persist configuration on startup.")
    parser.add_argument(
        "--tapo-plug-devices",
        nargs="*",
        default=None,
        help="Space or comma-separated list of Tapo plug device IPs.",
    )
    parser.add_argument(
        "--prometheus-port",
        type=int,
        default=None,
        help="Port to bind the Prometheus exporter HTTP server.",
    )
    parser.add_argument("--tapo-username", default=None, help="Tapo device username override.")
    parser.add_argument("--tapo-password", default=None, help="Tapo device password override.")
    parser.add_argument(
        "--log-level",
        default=None,
        help="Python logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).",
    )
    return parser.parse_args()


def _split_devices(values: list[str]) -> list[str]:
    devices = [device for value in values for device in value.replace(",", " ").split()]
    if values and not devices:
        message = "Device override must contain an IP address or hostname"
        raise ValueError(message)
    return devices


def _apply_credential_overrides(options: TapoExporterOptions, username: str | None, password: str | None) -> None:
    """Replace supplied credential fields while preserving every unspecified field."""
    if username is None and password is None:
        return
    if options.discovery_options is None:
        options.discovery_options = TapoDiscoveryOptions()
    credentials = options.discovery_options.credentials
    options.discovery_options.credentials = Credentials(
        username=username if username is not None else (credentials.username if credentials else ""),
        password=password if password is not None else (credentials.password if credentials else ""),
    )


def apply_env_overrides(app_config: PromExporterConfig, args: argparse.Namespace | None = None) -> None:
    """Apply environment variable overrides to the application configuration."""
    env_log_level = os.getenv("PYPROM_EXPORTERS_LOG_LEVEL") or os.getenv("LOG_LEVEL")
    if env_log_level:
        app_config.log_level = env_log_level

    env_port = os.getenv("PROMETHEUS_PORT")
    if env_port and (args is None or args.prometheus_port is None):
        app_config.prometheus_port = int(env_port)

    if not app_config.exporters.tapo.enabled:
        return

    env_devices = os.getenv("TAPO_PLUG_DEVICES")
    if env_devices and (args is None or args.tapo_plug_devices is None):
        app_config.exporters.tapo.devices = _split_devices([env_devices])

    _apply_credential_overrides(app_config.exporters.tapo, os.getenv("TAPO_USERNAME"), os.getenv("TAPO_PASSWORD"))


def apply_cli_overrides(app_config: PromExporterConfig, args: argparse.Namespace) -> None:
    """Apply CLI overrides to the application configuration."""
    if getattr(args, "log_level", None) is not None:
        app_config.log_level = args.log_level

    if args.prometheus_port is not None:
        app_config.prometheus_port = args.prometheus_port

    if not app_config.exporters.tapo.enabled:
        return

    if args.tapo_plug_devices is not None:
        app_config.exporters.tapo.devices = _split_devices(args.tapo_plug_devices)

    _apply_credential_overrides(app_config.exporters.tapo, args.tapo_username, args.tapo_password)


def _diff_config_values(current: object, defaults: object) -> object:
    if isinstance(current, dict) and isinstance(defaults, dict):
        current_dict = cast("dict[str, object]", current)
        defaults_dict = cast("dict[str, object]", defaults)
        if not current_dict and defaults_dict:
            return {}
        diff: dict[str, object] = {}
        for key, value in current_dict.items():
            if key in defaults_dict:
                nested = _diff_config_values(value, defaults_dict[key])
                if nested is not _UNCHANGED:
                    diff[key] = nested
            else:
                diff[key] = value
        return diff or _UNCHANGED

    return current if current != defaults else _UNCHANGED


def _scrub_sensitive_config(config: object) -> object:
    if isinstance(config, dict):
        scrubbed: dict[object, object] = {}
        for key, value in config.items():
            if key == "credentials":
                continue
            scrubbed[key] = _scrub_sensitive_config(value)
        return scrubbed
    if isinstance(config, list):
        return [_scrub_sensitive_config(item) for item in config]
    return config


def _serialize_config(config: DictConfig | ListConfig, *, minimal: bool) -> str:
    """Serialize configuration after removing credential values.

    Returns
    -------
    str
        The scrubbed configuration, optionally limited to non-default values, as YAML.

    """
    current_container = OmegaConf.to_container(config, resolve=True)
    if minimal:
        defaults = _config_schema()
        defaults_container = OmegaConf.to_container(defaults, resolve=True)
        diff = _diff_config_values(current_container, defaults_container)
        current_container = {} if diff is _UNCHANGED else diff
    return OmegaConf.to_yaml(_scrub_sensitive_config(current_container))


def _write_config_atomically(config_path: Path, content: str) -> None:
    """Replace a config file only after writing and flushing its complete contents."""
    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=config_path.parent, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(config_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def write_config(
    config: DictConfig | ListConfig,
    config_path: str | Path,
    *,
    minimal: bool = False,
) -> None:
    """Write the OmegaConf configuration to a YAML file.

    Parameters
    ----------
    config : DictConfig | ListConfig
        The configuration object to write.
    config_path : str | Path
        The path to the output YAML file.
    minimal : bool, optional
        If True, write only configuration values that differ from the defaults.

    """
    try:
        yaml_content = _serialize_config(config, minimal=minimal)
        _write_config_atomically(Path(config_path), yaml_content)
        logger.info("Successfully wrote merged configuration to %s", config_path)
    except Exception as e:  # ruff: ignore[blind-except]
        # Serialization errors can expose credentials; report the error class only.
        logger.error(  # ruff: ignore[error-instead-of-exception]
            "Failed to write configuration to %s (%s).",
            config_path,
            type(e).__name__,
        )
        sys.exit(1)


async def _cleanup_collectors(collectors: list[CollectorWorker]) -> None:
    results = await asyncio.gather(*(collector.cleanup() for collector in collectors), return_exceptions=True)
    for collector, result in zip(collectors, results, strict=True):
        if isinstance(result, BaseException):
            logger.error("Failed to clean up %s (%s)", collector.path, type(result).__name__)


def cleanup_func(
    collectors: list[CollectorWorker],
    asyncio_loop: asyncio.AbstractEventLoop,
    loop_thread: threading.Thread | None,
) -> None:
    """Close the owned workers and stop their event loop with bounded cleanup."""
    if asyncio_loop.is_closed():
        return
    if asyncio_loop.is_running():
        future = asyncio.run_coroutine_threadsafe(_cleanup_collectors(collectors), asyncio_loop)
        try:
            future.result(timeout=CLEANUP_TIMEOUT)
        except Exception:
            future.cancel()
            logger.exception("Failed during cleanup.")
        asyncio_loop.call_soon_threadsafe(asyncio_loop.stop)
    else:
        try:
            asyncio_loop.run_until_complete(asyncio.wait_for(_cleanup_collectors(collectors), CLEANUP_TIMEOUT))
        except Exception:
            logger.exception("Failed during cleanup.")
    if loop_thread is not None:
        loop_thread.join(timeout=CLEANUP_TIMEOUT + 1)
    # A loop may briefly report not running between its shutdown stages.
    if loop_thread is not None and loop_thread.is_alive():
        logger.error("The asyncio thread did not stop before the cleanup deadline.")
        return
    if not asyncio_loop.is_running() and not asyncio_loop.is_closed():
        asyncio_loop.close()


def graceful_exit_handler(sig_event: Event) -> None:
    """Request shutdown on SIGINT/SIGTERM without blocking inside a signal handler."""

    def _signal_handler(signum: int, _frame: FrameType | None) -> None:
        logger.info("Received signal %s, shutting down...", signal.Signals(signum).name)
        sig_event.set()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)


def _create_tapo_exporter(
    asyncio_loop: asyncio.AbstractEventLoop,
    options: TapoExporterOptions,
) -> TapoPowerPlugPrometheusExporter:
    """Construct the collector before asynchronous initialization transfers control.

    Returns
    -------
    TapoPowerPlugPrometheusExporter
        An owned collector whose device initialization has not started.

    """
    return TapoPowerPlugPrometheusExporter(options=options, asyncio_loop=asyncio_loop)


async def _initialize_tapo_exporter(
    tapo_exporter: TapoPowerPlugPrometheusExporter,
) -> TapoPowerPlugPrometheusExporter:
    """Initialize an owned collector and close it if initialization fails.

    Returns
    -------
    TapoPowerPlugPrometheusExporter
        The initialized exporter with discovery and optional background polling started.

    """
    options = tapo_exporter.options
    await tapo_exporter.discover()
    refresh_interval = (
        options.prometheus_options.refresh_interval if options.prometheus_options else DEFAULT_REFRESH_INTERVAL
    )
    if refresh_interval is not None and (
        options.discovery_options is None or not options.discovery_options.with_update
    ):
        await tapo_exporter.update_and_collect()
    await tapo_exporter.start_background_updates(refresh_interval)
    if refresh_interval is None:
        logger.info("Tapo ready for live probing on scrape")
    else:
        logger.info("Tapo polling every %d seconds", refresh_interval)
    return tapo_exporter


async def tapo_exporter_init(
    asyncio_loop: asyncio.AbstractEventLoop,
    options: TapoExporterOptions,
) -> TapoPowerPlugPrometheusExporter:
    """Create and initialize a Tapo Power Plug Prometheus Exporter.

    Returns
    -------
    TapoPowerPlugPrometheusExporter
        The initialized exporter with discovery and optional background polling started.

    """
    collector = _create_tapo_exporter(asyncio_loop, options)
    try:
        return await _initialize_tapo_exporter(collector)
    except BaseException:
        await collector.cleanup()
        raise


async def _cancel_pending_tasks() -> None:
    pending = asyncio.all_tasks() - {asyncio.current_task()}
    for task in pending:
        if not task.cancelling():
            task.cancel()
    if pending:
        _, unfinished = await asyncio.wait(pending, timeout=CLEANUP_TIMEOUT)
        if unfinished:
            logger.error("%s tasks did not stop before shutdown.", len(unfinished))


def _run_event_loop(asyncio_loop: asyncio.AbstractEventLoop) -> None:
    asyncio.set_event_loop(asyncio_loop)
    try:
        asyncio_loop.run_forever()
    finally:
        asyncio_loop.run_until_complete(_cancel_pending_tasks())
        asyncio_loop.run_until_complete(asyncio.wait_for(asyncio_loop.shutdown_asyncgens(), CLEANUP_TIMEOUT))
        asyncio_loop.close()


def _wait_for_startup(future: Future[bool], termination_sig: Event) -> bool | None:
    while not future.done():
        if termination_sig.wait(timeout=0.1) and future.cancel():
            return None
    return future.result()


def _validate_port(port: int) -> None:
    if type(port) is not int or not 1 <= port <= MAX_TCP_PORT:
        message = f"prometheus_port must be between 1 and {MAX_TCP_PORT}."
        raise ValueError(message)


def _load_effective_config(args: argparse.Namespace) -> PromExporterConfig:
    """Load defaults and apply runtime overrides in precedence order.

    Returns
    -------
    PromExporterConfig
        The merged configuration with a validated HTTP port.

    Raises
    ------
    ValueError
        If all collectors are disabled.

    """
    app_config, _, _ = load_app_config(args.config)
    apply_env_overrides(app_config, args)
    apply_cli_overrides(app_config, args)
    _validate_port(app_config.prometheus_port)
    if not (app_config.exporters.tapo.enabled or app_config.exporters.unifi_air.enabled):
        message = "Enable at least one exporter"
        raise ValueError(message)
    return app_config


def _configure_app(args: argparse.Namespace) -> PromExporterConfig:
    """Apply configuration precedence and persist only validated, scrubbed settings.

    Returns
    -------
    PromExporterConfig
        Validated configuration with environment and CLI overrides applied.

    Raises
    ------
    SystemExit
        With status 1 if loading, applying, or validating configuration fails.

    """
    try:
        app_config = _load_effective_config(args)
        configure_logging(app_config.log_level, force=True)
        if not args.no_write_config:
            write_config(OmegaConf.structured(app_config), args.config, minimal=app_config.write_non_default_config)
    except Exception:  # ruff: ignore[blind-except]
        # OmegaConf errors may embed credential values; do not log configuration contents.
        logger.error(  # ruff: ignore[error-instead-of-exception]
            "Invalid exporter configuration. Check the YAML structure and option values.",
        )
        raise SystemExit(1) from None

    return app_config


def _make_workers(loop: asyncio.AbstractEventLoop, options: ExportersConfig) -> list[CollectorWorker]:
    """Construct owned workers before scheduling asynchronous initialization.

    Returns
    -------
    list[CollectorWorker]
        Workers and their independently served scrape paths.
    """
    workers = []
    if options.tapo.enabled:
        tapo = _create_tapo_exporter(loop, options.tapo)
        # During mixed startup the ready Protect worker can serve while Tapo discovery retries.
        retry_on = (OSError, KasaException) if options.unifi_air.enabled else ()
        workers.append(CollectorWorker(TAPO_PATH, tapo, partial(_initialize_tapo_exporter, tapo), retry_on))
    if options.unifi_air.enabled:
        air = UniFiAirCollector(options.unifi_air)
        workers.append(CollectorWorker(UNIFI_AIR_PATH, air, air.start))
    return workers


def main() -> None:
    """Run the exporter and release resources on startup failure or termination.

    Raises
    ------
    SystemExit
        With status 1 if exporter startup or execution fails.

    """
    args = parse_args()
    early_log_level = (
        args.log_level or os.getenv("PYPROM_EXPORTERS_LOG_LEVEL") or os.getenv("LOG_LEVEL") or DEFAULT_LOG_LEVEL
    )
    configure_logging(early_log_level, force=True)
    app_config = _configure_app(args)

    exporter_loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=_run_event_loop, args=(exporter_loop,), daemon=True)
    exporter_list: list[CollectorWorker] = []
    termination_sig = Event()
    http_server: WSGIServer | None = None
    http_thread: threading.Thread | None = None
    previous_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    # Every startup step belongs to the same cleanup scope, including partial initialization.
    try:  # ruff: ignore[too-many-statements-in-try-clause]
        graceful_exit_handler(termination_sig)
        exporter_list = _make_workers(exporter_loop, app_config.exporters)
        loop_thread.start()
        startup = asyncio.run_coroutine_threadsafe(start_workers(exporter_list), exporter_loop)
        if _wait_for_startup(startup, termination_sig) is None or termination_sig.is_set():
            return
        http_server, http_thread = register_exporters(app_config.prometheus_port, exporter_list)
        logger.info(
            "Serving collector paths on port %d: %s", app_config.prometheus_port, [w.path for w in exporter_list]
        )
        termination_sig.wait()
    except Exception:
        # This CLI boundary reports arbitrary device failures while always releasing resources.
        logger.exception("Exporter execution failed.")
        raise SystemExit(1) from None
    finally:
        try:
            if http_server is not None:
                try:
                    http_server.shutdown()
                finally:
                    http_server.server_close()
            if http_thread is not None:
                http_thread.join(timeout=CLEANUP_TIMEOUT)
        finally:
            try:
                cleanup_func(exporter_list, exporter_loop, loop_thread if loop_thread.ident is not None else None)
            finally:
                for sig, handler in previous_handlers.items():
                    signal.signal(sig, handler)


if __name__ == "__main__":
    main()
