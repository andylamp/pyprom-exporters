# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Own one collector's startup task and publish its readiness across threads."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from threading import Event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pyprom_exporters.exporters.base import BasePrometheusCollector

logger = logging.getLogger(__name__)


@dataclass
class CollectorWorker:
    """Keep initialization and cleanup on the SDK's owning asyncio loop."""

    path: str
    collector: BasePrometheusCollector
    initialize: Callable[[], Awaitable[object]]
    retry_on: tuple[type[Exception], ...] = ()
    ready: Event = field(default_factory=Event, init=False)
    task: asyncio.Task[None] | None = field(default=None, init=False)

    async def start(self) -> None:
        """Mark this route ready on success and release partially initialized resources on failure."""
        delay = 1
        while True:
            try:
                await self.initialize()
            except self.retry_on as error:
                logger.warning("%s startup failed (%s), retrying in %ss", self.path, type(error).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(60, 2 * delay)
            except Exception as error:  # ruff: ignore[blind-except] - One backend must not abort healthy peers.
                logger.error("Worker %s failed to start (%s)", self.path, type(error).__name__)  # ruff: ignore[error-instead-of-exception] - SDK errors can include credentials.
                break
            else:
                self.ready.set()
                return
        await self._close_collector()

    async def _close_collector(self) -> None:
        """Isolate a backend cleanup error and keep SDK exception data out of the logs."""
        try:
            await self.collector.cleanup()
        except Exception as error:  # ruff: ignore[blind-except] - Continue shutting down other workers.
            logger.error("Failed to clean up %s (%s)", self.path, type(error).__name__)  # ruff: ignore[error-instead-of-exception] - Redact SDK details.

    async def cleanup(self) -> None:
        """Join in-flight initialization before closing partially acquired sessions."""
        self.ready.clear()
        try:
            if self.task is not None:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        finally:
            # Cancellation while joining initialization must still close its resources.
            self.ready.clear()
            await self._close_collector()


async def start_workers(workers: list[CollectorWorker]) -> bool:
    """Schedule each worker on the active loop and wait for the first ready route.

    Returns
    -------
    bool
        True once the first worker is ready. The other workers continue initializing.

    Raises
    ------
    RuntimeError
        If every worker failed to initialize. Individual failures are logged by path.
    """
    pending: set[asyncio.Task[None]] = set()
    for worker in workers:
        if worker.task is None:
            worker.task = asyncio.create_task(worker.start(), name=worker.path)
        pending.add(worker.task)
    while pending:
        _, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if any(worker.ready.is_set() for worker in workers):
            return True
    message = "No configured collector could start"
    raise RuntimeError(message)
