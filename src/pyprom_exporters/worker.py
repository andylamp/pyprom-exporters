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
        """Become ready after initialization, backing off on recoverable startup failures."""
        delay = 1
        while True:
            try:
                await self.initialize()
            except self.retry_on as error:
                logger.warning("%s startup failed (%s), retrying in %ss", self.path, type(error).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(60, 2 * delay)
            else:
                self.ready.set()
                return

    async def cleanup(self) -> None:
        """Join in-flight initialization before closing partially acquired sessions."""
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.ready.clear()
        await self.collector.cleanup()


async def start_workers(workers: list[CollectorWorker]) -> bool:
    """Schedule each worker on the active loop and wait for the first ready route.

    Returns
    -------
    bool
        True once the first worker is ready. The other workers continue initializing.
    """
    for worker in workers:
        worker.task = asyncio.create_task(worker.start(), name=worker.path)
        worker.task.add_done_callback(_report_startup_failure)
    tasks = [worker.task for worker in workers if worker.task is not None]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        task.result()
    return True


def _report_startup_failure(task: asyncio.Task[None]) -> None:
    """Report failed initialization without logging controller responses or secrets."""
    if not task.cancelled() and (failure := task.exception()) is not None:
        logger.error("Worker %s failed to start (%s)", task.get_name(), type(failure).__name__)
