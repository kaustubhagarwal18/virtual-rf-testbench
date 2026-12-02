# ADR 0032: Request metrics and SLIs for the triage API

- **Status:** Proposed
- **Date:** 2026-12-02

## Context

The triage API is about to run in a cluster (ADR 0030), and we want SLOs for it. It has no
metrics yet, and no Prometheus runs in the cluster. A `/triage` answer is bound by a local
model: qwen2.5:3b on an 8 GB Apple silicon Mac takes seconds to minutes, and the client
gives up at 300 s (`triage.llm.DEFAULT_TIMEOUT_S`). Nobody has measured the API's latency on
this machine, so there is nothing yet to set an SLO target from. The service runs as one
uvicorn process (the image's `CMD` starts no extra workers).

## Decision

**Two metrics, served at `GET /metrics` with `prometheus_client`.** `prometheus_client` is
added to the `api` extra (and the dev group, which mirrors it for the tests), so the core
doesn't depend on it.

- `triage_http_requests_total`: a counter.
- `triage_http_request_duration_seconds`: a histogram.

Both carry `route` (the route template, never the raw path), `method` and `status_code`.

**Only the routes the SLIs are about are counted:** `/triage` and `/history`
(`triage.metrics.SLI_ROUTES`). Probes, `/health` and the scrape itself are left out. A probe
every few seconds would otherwise far outnumber real requests and make the service look as
available as its liveness check. A path no route matches is left out too, so requests for
made-up paths can't add a series each.

**Middleware, not handler code.** `triage/metrics.py` holds a small ASGI middleware and the
`/metrics` route. The handlers don't change. The middleware sits outside FastAPI's exception
handling, so it sees the 503 or 502 a handler raises as an `HTTPException`. An exception
nothing handles reaches it before any response has started, and it counts that as a 500.

**One registry per app.** `create_app` takes a `RequestMetrics`, and by default makes a new
one with its own `CollectorRegistry`. Two apps, or two tests, never share counts, and a test
can pass a fake clock. One uvicorn process needs no multiprocess mode.

**Bucket bounds fit a local model:** 0.25 to 360 s (`LATENCY_BUCKETS_S`), dense from 10 s
to 2 min. A latency SLI can only be read exactly at a bucket bound, and the threshold is
likely to fall in that range. The last bound is past the 300 s timeout, so a request that
timed out still lands in a finite bucket.

**The SLIs:**

| SLI | Good events | Valid events |
|---|---|---|
| Availability | `/triage` and `/history` requests answered with anything but a 5xx | all `/triage` and `/history` requests |
| Latency | successful (2xx) `/triage` requests answered within the threshold | all successful `/triage` requests |

A 4xx counts as available: the caller sent something the service rightly refused. Latency
counts successful requests only, because a fast 503 is not a fast answer; failures are
availability's to count.

**Recording rules ship in the chart, switched off.** `templates/triage-slis.yaml` renders a
`PrometheusRule` when `triage.slis.prometheusRule.enabled` is true. It records each SLI as
a ratio over 5m, 30m, 1h and 6h, the windows that multiwindow burn-rate alerts pair up,
limited to the release's namespace. The latency rules render only once
`triage.slis.latencyThresholdS` is set. Rendering fails unless that value is one of the
histogram's bucket bounds, and the chart tests check that the template's list matches
`LATENCY_BUCKETS_S`.

**Open decisions: the SLO targets and the latency threshold.** Neither is chosen; they
wait until `/triage` latency has been measured on this machine (`docs/INFRASTRUCTURE.md`,
"Measuring the triage API"). There are no alert rules yet, because they need the targets.

## Alternatives considered

- **prometheus-fastapi-instrumentator or starlette-exporter:** less code, but another
  dependency, with its own defaults for labels, excluded routes and buckets that would need
  overriding anyway. The middleware and the `/metrics` route are about 70 lines with their
  docstrings, and fully tested.
- **OpenTelemetry metrics:** vendor-neutral, but needs an SDK and a collector, which is too
  much for one service on an 8 GB machine with no backend yet.
- **The process-wide default registry:** what most examples use, but tests would share
  counts, and every app built in one process would register the same metric twice.
- **Count every route and filter in PromQL:** keeps more data, but probes create most of the
  series, and every rule has to remember the filter.
- **A Summary instead of a Histogram:** it computes quantiles in the process, but they can't
  be aggregated, and the share under a threshold, which the latency SLI needs, can't be read
  from them.
- **A plain rules file outside the chart:** nothing would load it. It would have to be
  copied into whichever Prometheus gets installed, while a `PrometheusRule` is picked up by
  the Operator and deployed through Argo CD like the rest.
- **Defer the rules:** the SLIs would exist only as prose until Prometheus arrives. Writing
  them now lets the chart tests pin them to the metric names.

## Consequences

- Not verified against a live Prometheus: no Prometheus Operator is installed, and
  `promtool` isn't installed here, so the PromQL has only been rendered and checked by the
  chart tests.
- Scraping needs more work once Prometheus is installed: a ServiceMonitor for the triage
  Service, and, with `networkPolicy.enabled`, a rule that lets Prometheus reach port 8000.
- `/metrics` holds counts and durations only, never request content. In the cluster, anyone
  who can reach the triage Service can read it, as they can read `/health`.
- An exception raised after a response has started is counted with the status already
  sent.
