"""Request metrics for the triage API, served in Prometheus' text format at `GET /metrics`.

Two metrics, each labelled by route template, method and status code:

- `triage_http_requests_total`, a counter: the availability SLI is the share of these that
  aren't a 5xx.
- `triage_http_request_duration_seconds`, a histogram: the latency SLI is the share of
  successful `/triage` requests at or under a threshold, read from one of its buckets.

Only the routes the SLIs are about are counted (`/triage` and `/history` by default). Probes,
`/health` and the scrape itself are left out, so a probe every few seconds can't make the
service look more available than its users find it. A path no route matches is left out
too, so requests for made-up paths can't add a series each.

The registry belongs to the app, not the process, so two apps (or two tests) never share
counts. The service runs as one uvicorn process, so no multiprocess mode is needed.
"""

import time
from collections.abc import Callable

from fastapi import FastAPI, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUESTS_METRIC = "triage_http_requests"
"""The request counter's name; Prometheus exposes it with a `_total` suffix."""

DURATION_METRIC = "triage_http_request_duration_seconds"
"""The request-duration histogram's name."""

LATENCY_BUCKETS_S = (
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    15.0,
    20.0,
    30.0,
    45.0,
    60.0,
    90.0,
    120.0,
    180.0,
    240.0,
    300.0,
    360.0,
)
"""The histogram's bucket bounds, in seconds.

A `/triage` answer is bound by a local model: qwen2.5:3b on an 8 GB M1 takes seconds to
minutes, and the client gives up at 300 s (triage.llm.DEFAULT_TIMEOUT_S). The bounds are
dense from 10 s to 2 min, where a latency threshold is likely to be chosen, since the SLI can
only be read exactly at a bound; the last one is past the timeout, so even a request that
timed out lands in a finite bucket. The fast end places `/history`, a 409 and a 422.
"""

SLI_ROUTES = frozenset({"/triage", "/history"})
"""The route templates that are counted: the two endpoints the SLIs are about."""

METRICS_PATH = "/metrics"
"""Where Prometheus scrapes the metrics."""

UNHANDLED_STATUS = 500
"""The status counted when the app raised before starting a response."""

LABELS = ("route", "method", "status_code")
"""The labels both metrics carry."""


class RequestMetrics:
    """The service's request counter and duration histogram, in a registry of their own.

    Attributes:
        routes: The route templates that are counted.
        clock: Reads the time, in seconds, to time requests with.
        registry: The registry both metrics are in, which /metrics serves.
    """

    def __init__(
        self,
        routes: frozenset[str] = SLI_ROUTES,
        *,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        """Create both metrics in a new registry.

        Args:
            routes: The route templates to count.
            clock: Reads the time, in seconds; a test passes a fake one.
        """
        self.routes = routes
        self.clock = clock
        self.registry = CollectorRegistry()
        self._requests = Counter(
            REQUESTS_METRIC,
            "Requests answered, by route template, method and status code.",
            LABELS,
            registry=self.registry,
        )
        self._durations_s = Histogram(
            DURATION_METRIC,
            "Time to answer a request, in seconds, by route template, method and status code.",
            LABELS,
            buckets=LATENCY_BUCKETS_S,
            registry=self.registry,
        )

    def observe(self, route: str, method: str, status_code: int, duration_s: float) -> None:
        """Count one answered request and record how long it took.

        Args:
            route: The route template it matched, such as /triage.
            method: Its HTTP method.
            status_code: The status it was answered with.
            duration_s: How long it took, in seconds.
        """
        labels = (route, method, str(status_code))
        self._requests.labels(*labels).inc()
        self._durations_s.labels(*labels).observe(duration_s)

    def exposition(self) -> bytes:
        """Render every metric in Prometheus' text format.

        Returns:
            The text a scrape gets.
        """
        return generate_latest(self.registry)


class MetricsMiddleware:
    """ASGI middleware that counts and times each request to a counted route.

    It sits outside FastAPI's exception handling, so an HTTPException's status (a 503, say)
    is seen as sent, and an unhandled exception, which reaches it before any response was
    started, is counted as a 500 and raised on.
    """

    def __init__(self, app: ASGIApp, metrics: RequestMetrics) -> None:
        """Wrap an app.

        Args:
            app: The app to wrap.
            metrics: Where requests are counted.
        """
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, then count it if it matched a counted route.

        Args:
            scope: The connection's scope; routing adds the matched route to it.
            receive: Receives the request's messages.
            send: Sends the response's messages.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started_s = self.metrics.clock()
        status_code = UNHANDLED_STATUS

        async def send_and_note_status(message: Message) -> None:
            """Note the status as the response starts, then send the message on.

            Args:
                message: One response message.
            """
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note_status)
        finally:
            route = getattr(scope.get("route"), "path", None)
            if route in self.metrics.routes:
                duration_s = self.metrics.clock() - started_s
                self.metrics.observe(route, scope["method"], status_code, duration_s)


def instrument(app: FastAPI, metrics: RequestMetrics) -> None:
    """Count the app's requests and serve the metrics at /metrics.

    Args:
        app: The app, before it starts serving.
        metrics: Where requests are counted.
    """
    app.add_middleware(MetricsMiddleware, metrics=metrics)

    @app.get(METRICS_PATH, include_in_schema=False)
    def scrape() -> Response:
        """Serve every metric in Prometheus' text format.

        Returns:
            The metrics.
        """
        return Response(metrics.exposition(), media_type=CONTENT_TYPE_LATEST)
