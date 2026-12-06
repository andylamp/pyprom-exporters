# Copyright (c) 2026 pyprom-exporters contributors
# SPDX-License-Identifier: Apache-2.0

"""Serve independent worker registries on one threaded HTTP listener."""

from __future__ import annotations

import threading
from socketserver import ThreadingMixIn
from typing import TYPE_CHECKING
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from prometheus_client import CollectorRegistry, GCCollector, PlatformCollector, ProcessCollector, make_wsgi_app

if TYPE_CHECKING:
    from collections.abc import Iterable

    from _typeshed.wsgi import StartResponse, WSGIEnvironment

    from pyprom_exporters.worker import CollectorWorker


TAPO_PATH = "/metrics/tapo"
UNIFI_AIR_PATH = "/metrics/unifi-air-quality"


class _ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _RequestHandler(WSGIRequestHandler):
    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Avoid logging scrape query strings."""


def register_exporters(
    port: int, workers: list[CollectorWorker], *, address: str = ""
) -> tuple[WSGIServer, threading.Thread]:
    """Register independent scrape paths and start the HTTP thread.

    Returns
    -------
    tuple[WSGIServer, threading.Thread]
        The server and thread owned by the runtime.

    Raises
    ------
    ValueError
        If two workers have the same path.
    """
    routes = {}
    for worker in workers:
        if worker.path in routes:
            message = f"Duplicate scrape path: {worker.path}"
            raise ValueError(message)
        # Worker describe() is I/O-free. Auto-describing the built-in collectors also
        # reserves their metric names, so custom measurements cannot shadow them.
        registry = CollectorRegistry(auto_describe=True)
        GCCollector(registry=registry)
        PlatformCollector(registry=registry)
        ProcessCollector(registry=registry)
        registry.register(worker.collector)
        routes[worker.path] = (worker.ready, make_wsgi_app(registry))

    def dispatch(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
        route = routes.get(environ["PATH_INFO"])
        if route is None:
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"Unknown metrics path\n"]
        ready, application = route
        if not ready.is_set():
            start_response("503 Service Unavailable", [("Content-Type", "text/plain")])
            return [b"Collector unavailable\n"]
        return application(environ, start_response)

    server = make_server(address, port, dispatch, server_class=_ThreadedServer, handler_class=_RequestHandler)
    thread = threading.Thread(target=server.serve_forever, name="prometheus-http", daemon=True)
    try:
        thread.start()
    except BaseException:
        server.server_close()
        raise
    return server, thread
