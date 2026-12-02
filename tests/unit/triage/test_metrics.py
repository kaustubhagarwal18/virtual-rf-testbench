"""Tests for the triage API's request metrics, with a fake model, a fake clock and no network."""

import json
import math
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from tests.unit.triage.test_api import CABLE_REPLY, LABEL, RESULTS, Unreachable, empty_history
from triage.api import create_app
from triage.llm import DEFAULT_TIMEOUT_S, FakeProvider
from triage.metrics import (
    DURATION_METRIC,
    LATENCY_BUCKETS_S,
    REQUESTS_METRIC,
    SLI_ROUTES,
    RequestMetrics,
    instrument,
)

NOT_COUNTED = ("/livez", "/readyz", "/health", "/health/dependencies", "/metrics")
"""Endpoints that must never count toward the SLIs: probes, health and the scrape itself."""

ANSWER_DURATION_S = 42.0
"""How long the timed request takes on the fake clock: between the 30 s and 45 s bounds."""


class Broken:
    """A model that fails with an error the service doesn't expect."""

    def complete(self, system: str, user: str, schema: object = None) -> str:
        """Fail as a bug in the service would."""
        raise RuntimeError("an unexpected failure")


def fake_clock(*readings_s: float) -> Callable[[], float]:
    """Return a clock that reads the given times, in order, one per call."""
    remaining: Iterator[float] = iter(readings_s)
    return lambda: next(remaining)


def requests_counted(metrics: RequestMetrics, route: str, method: str, status_code: int) -> float:
    """Return how many requests the counter holds for one route, method and status code."""
    labels = {"route": route, "method": method, "status_code": str(status_code)}
    return metrics.registry.get_sample_value(f"{REQUESTS_METRIC}_total", labels) or 0.0


def all_request_samples(metrics: RequestMetrics) -> list[dict[str, str]]:
    """Return the labels of every request-counter sample the registry holds."""
    return [
        sample.labels
        for family in metrics.registry.collect()
        for sample in family.samples
        if sample.name == f"{REQUESTS_METRIC}_total"
    ]


def test_a_triaged_run_is_counted_under_its_route_method_and_status() -> None:
    """A successful /triage is counted once, and timed once, under POST and 200."""
    metrics = RequestMetrics()
    client = TestClient(create_app(FakeProvider([CABLE_REPLY]), metrics=metrics))
    assert client.post("/triage", json={"results": RESULTS}).status_code == status.HTTP_200_OK
    assert requests_counted(metrics, "/triage", "POST", 200) == 1
    timed = metrics.registry.get_sample_value(
        f"{DURATION_METRIC}_count", {"route": "/triage", "method": "POST", "status_code": "200"}
    )
    assert timed == 1


def test_an_added_run_is_counted_under_history() -> None:
    """A successful /history is counted under POST and 201."""
    metrics = RequestMetrics()
    client = TestClient(create_app(FakeProvider([]), empty_history(), metrics=metrics))
    added = client.post("/history", json={"results": RESULTS, "label": LABEL})
    assert added.status_code == status.HTTP_201_CREATED
    assert requests_counted(metrics, "/history", "POST", 201) == 1


def test_an_unreachable_model_is_counted_as_a_503() -> None:
    """A 503 the service answers on purpose is counted as that 5xx."""
    metrics = RequestMetrics()
    client = TestClient(create_app(Unreachable(), metrics=metrics))
    response = client.post("/triage", json={"results": RESULTS})
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert requests_counted(metrics, "/triage", "POST", 503) == 1


def test_an_unhandled_error_is_counted_as_a_500() -> None:
    """An exception no handler catches is counted as a 500, though no response was started."""
    metrics = RequestMetrics()
    app = create_app(Broken(), metrics=metrics)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/triage", json={"results": RESULTS})
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert requests_counted(metrics, "/triage", "POST", 500) == 1


def test_a_refused_request_is_counted_as_a_4xx() -> None:
    """A malformed request is counted as the 422 it got, which no availability SLI counts as bad."""
    metrics = RequestMetrics()
    client = TestClient(create_app(FakeProvider([]), metrics=metrics))
    response = client.post("/triage", json={"results": {"tests": "not a list"}})
    assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert requests_counted(metrics, "/triage", "POST", 422) == 1


@pytest.mark.parametrize("path", NOT_COUNTED)
def test_probes_health_and_the_scrape_are_never_counted(path: str) -> None:
    """Probe, health and /metrics requests leave the request metrics empty."""
    metrics = RequestMetrics()
    client = TestClient(create_app(FakeProvider([]), metrics=metrics))
    assert client.get(path).status_code == status.HTTP_200_OK
    assert not all_request_samples(metrics)


def test_an_unknown_path_is_never_counted() -> None:
    """A path no route matches is left out, so a scanner can't add a series per path."""
    metrics = RequestMetrics()
    client = TestClient(create_app(FakeProvider([]), metrics=metrics))
    assert client.get("/no-such-page").status_code == status.HTTP_404_NOT_FOUND
    assert not all_request_samples(metrics)


def test_the_route_template_is_recorded_not_the_raw_path() -> None:
    """A route with a path parameter is counted under its template, whatever the value."""
    app = FastAPI()

    @app.get("/runs/{run_id}")
    def run(run_id: str) -> dict[str, str]:
        """Echo the run's id."""
        return {"run_id": run_id}

    metrics = RequestMetrics(routes=frozenset({"/runs/{run_id}"}))
    instrument(app, metrics)
    client = TestClient(app)
    run_ids = ("42", "43")
    for run_id in run_ids:
        client.get(f"/runs/{run_id}")
    assert requests_counted(metrics, "/runs/{run_id}", "GET", 200) == len(run_ids)
    assert all(labels["route"] == "/runs/{run_id}" for labels in all_request_samples(metrics))


def test_the_histogram_has_the_documented_buckets() -> None:
    """The duration histogram's buckets are LATENCY_BUCKETS_S, then +Inf."""
    metrics = RequestMetrics()
    TestClient(create_app(FakeProvider([CABLE_REPLY]), metrics=metrics)).post(
        "/triage", json={"results": RESULTS}
    )
    bounds = [
        float(sample.labels["le"])
        for family in metrics.registry.collect()
        for sample in family.samples
        if sample.name == f"{DURATION_METRIC}_bucket"
    ]
    assert bounds == [*LATENCY_BUCKETS_S, math.inf]


def test_the_buckets_reach_past_the_model_timeout() -> None:
    """The last finite bucket is past the model's timeout, and the bounds rise strictly."""
    assert LATENCY_BUCKETS_S[-1] > DEFAULT_TIMEOUT_S
    assert list(LATENCY_BUCKETS_S) == sorted(set(LATENCY_BUCKETS_S))


def test_a_request_is_timed_with_the_injected_clock() -> None:
    """A 42-second answer lands in the 45 s bucket and not the 30 s one."""
    metrics = RequestMetrics(clock=fake_clock(100.0, 100.0 + ANSWER_DURATION_S))
    TestClient(create_app(FakeProvider([CABLE_REPLY]), metrics=metrics)).post(
        "/triage", json={"results": RESULTS}
    )
    labels = {"route": "/triage", "method": "POST", "status_code": "200"}

    def under(bound_s: float) -> float | None:
        """Return the bucket count at one bound."""
        return metrics.registry.get_sample_value(
            f"{DURATION_METRIC}_bucket", {**labels, "le": str(bound_s)}
        )

    assert (under(30.0), under(45.0)) == (0.0, 1.0)
    duration_s = metrics.registry.get_sample_value(f"{DURATION_METRIC}_sum", labels)
    assert duration_s == ANSWER_DURATION_S


def test_the_metrics_endpoint_serves_the_exposition_format() -> None:
    """GET /metrics answers in Prometheus' text format, with both metrics described."""
    client = TestClient(create_app(FakeProvider([CABLE_REPLY])))
    client.post("/triage", json={"results": RESULTS})
    response = client.get("/metrics")
    assert response.status_code == status.HTTP_200_OK
    assert response.headers["content-type"].startswith("text/plain")
    names = {family.name for family in text_string_to_metric_families(response.text)}
    assert {REQUESTS_METRIC, DURATION_METRIC} <= names


def test_the_metrics_endpoint_is_left_out_of_the_api_schema() -> None:
    """The OpenAPI schema lists only the service's own endpoints, not /metrics."""
    schema: dict[str, Any] = json.loads(
        TestClient(create_app(FakeProvider([]))).get("/openapi.json").text
    )
    assert "/metrics" not in schema["paths"]


def test_each_service_has_its_own_registry() -> None:
    """Two services built in one process don't share counts."""
    first, second = RequestMetrics(), RequestMetrics()
    TestClient(create_app(FakeProvider([CABLE_REPLY]), metrics=first)).post(
        "/triage", json={"results": RESULTS}
    )
    TestClient(create_app(FakeProvider([]), metrics=second))
    assert requests_counted(first, "/triage", "POST", 200) == 1
    assert not all_request_samples(second)


def test_the_counted_routes_are_triage_and_history() -> None:
    """By default only the two endpoints the SLIs are about are counted."""
    assert {"/triage", "/history"} == SLI_ROUTES


def test_start_up_and_shut_down_pass_through() -> None:
    """The lifespan events reach the app untouched, and nothing is counted for them."""
    metrics = RequestMetrics()
    with TestClient(create_app(FakeProvider([]), metrics=metrics)) as client:
        client.get("/livez")
    assert not all_request_samples(metrics)
