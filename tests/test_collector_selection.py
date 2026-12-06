# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Check backend selection, secret-free native settings and per-process ownership."""

from __future__ import annotations

import asyncio
import os
import secrets
from typing import TYPE_CHECKING

import pytest
from omegaconf import OmegaConf

from pyprom_exporters import prom_exporter as runtime
from pyprom_exporters.exporters.unifi_air import UniFiAirCollector

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("minimal", [False, True])
def test_unifi_only_config_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, minimal: bool) -> None:
    """UniFi-only startup takes configured env references without creating a Tapo collector."""
    password = secrets.token_urlsafe()
    username = secrets.token_urlsafe()
    monkeypatch.setenv("LAB_USER", username)
    monkeypatch.setenv("LAB_PASS", password)
    config_path = tmp_path / "air.yaml"
    config_path.write_text(
        "exporters:\n  tapo:\n    enabled: false\n  unifi_air:\n    enabled: true\n    host: protect.test\n"
        "    username_env_key: LAB_USER\n    password_env_key: LAB_PASS\n",
        encoding="utf-8",
    )
    config, _, _ = runtime.load_app_config(str(config_path))

    async def exercise() -> None:
        workers = runtime._make_workers(asyncio.get_running_loop(), config.exporters)
        assert [worker.path for worker in workers] == ["/metrics/unifi-air-quality"]
        assert isinstance(workers[0].collector, UniFiAirCollector)
        await workers[0].cleanup()

    asyncio.run(exercise())
    runtime.write_config(OmegaConf.structured(config), config_path, minimal=minimal)
    saved = config_path.read_text()
    assert username not in saved
    assert password not in saved
    assert "LAB_PASS" in saved
    loaded, _, _ = runtime.load_app_config(str(config_path))
    assert loaded == config


def test_no_enabled_worker_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject an empty deployment before overwriting the user's settings."""
    path = tmp_path / "none.yaml"
    original = "exporters:\n  tapo:\n    enabled: false\n"
    path.write_text(original)
    monkeypatch.setattr("sys.argv", ["prom-exporter", "--config", str(path)])
    with pytest.raises(SystemExit):
        runtime._configure_app(runtime.parse_args())
    assert path.read_text() == original


def test_valid_cli_wins_over_malformed_shadowed_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Validate the winning port and device list after applying CLI precedence."""
    monkeypatch.setenv("PROMETHEUS_PORT", "invalid")
    monkeypatch.setenv("TAPO_PLUG_DEVICES", ", ")
    monkeypatch.setattr(
        "sys.argv",
        [
            "prom-exporter",
            "--config",
            str(tmp_path / "missing.yaml"),
            "--prometheus-port",
            "8095",
            "--tapo-plug-devices",
            "192.0.2.7",
        ],
    )
    app = runtime._load_effective_config(runtime.parse_args())
    assert app.prometheus_port == 8095
    assert app.exporters.tapo.devices == ["192.0.2.7"]


def test_disabled_tapo_with_null_discovery_skips_secret_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inactive Tapo options with an explicit null must never request plug credentials."""
    getenv = os.getenv

    def checked_getenv(name: str, default: str | None = None) -> str | None:
        assert name not in {"TP_LINK_USERNAME", "TP_LINK_PASSWORD"}
        return getenv(name, default)

    path = tmp_path / "air.yaml"
    path.write_text(
        "exporters:\n  tapo:\n    enabled: false\n    discovery_options: null\n"
        "  unifi_air:\n    enabled: true\n    host: protect.example\n"
    )
    monkeypatch.setattr(os, "getenv", checked_getenv)
    config, _, _ = runtime.load_app_config(str(path))
    assert config.exporters.unifi_air.enabled
