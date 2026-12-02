# Infrastructure

This document covers the container images, how history is stored, running locally with
Compose, the Helm chart, and the CI chain.

## Images

### Simulators image

Built by `make image` from the `runtime` stage (the Dockerfile's last stage and default
target). Contains the signal generator and spectrum analyzer, run by choosing a CMD.

### Triage image

Built by `make triage-image` from the `triage-runtime` stage. Contains:

- The triage API (`triage/`), its seed history (39 runs at `triage/data/runs/history/`) and
  its packs.
- Runtime dependencies: fastapi, uvicorn, pydantic, numpy and the stdlib.
- The same base image and hardening as the simulators image: apt upgrade applied at build
  time, pip removed, runs as uid 10001.

Absent from the triage image: pip, rsinstrument, the simulators, the drivers, the answer-key
questions (`triage/data/runs/questions/`) and the evaluation results (`triage/results/`).

Both images share one Dockerfile. The triage stages copy nothing the simulator stages copy,
so the simulator image is unaffected by triage changes (ADR 0028).

**Sizes:** triage 233 MB, simulators 216 MB.

## Where history lives

History has two parts that are stored separately:

| Part | What it contains | Where |
|---|---|---|
| Seed history | 39 past runs shipped with the code, ~1.6 MB | Baked into the triage image at `triage/data/runs/history/` |
| Added history | Runs posted to `POST /history`; embedding vectors for every run | SQLite at `/data/history.sqlite` on the named volume |

At start-up the loader reads both: it indexes the seed runs from the image files and the
added runs from the database. Vectors for every run are cached in the database, so a warm
start does not call Ollama.

Deleting the named volume loses the added runs and the embedding cache. The next start
re-embeds the seed runs from scratch, which needs Ollama.

The database path is controlled by `--history-db` / `TRIAGE_HISTORY_DB`. Unset, the API
runs without persistence.

## Running locally with Compose

```
make bench-up          # starts the simulators only (no profile flag)
make bench-down

make triage-up         # starts the triage API (needs Docker Desktop)
make triage-down
```

`make triage-up` runs `docker compose --profile triage up`. The triage service:

- calls `http://host.docker.internal:11434` for Ollama by default (`TRIAGE_OLLAMA_HOST`);
- keeps history in the named volume `triage-history` at `/data`;
- runs read-only with a tmpfs at `/tmp`, `cap_drop: ALL` and no-new-privileges.

**Docker Desktop (Mac and Windows):** `host.docker.internal` resolves to the host's loopback
address automatically, so a default Ollama install on `127.0.0.1:11434` is reachable.

**Linux Docker Engine:** `host-gateway` in `compose.yaml` resolves to the host's Docker
bridge address (typically `172.17.0.1`), not `127.0.0.1`. A default Ollama install listens
only on `127.0.0.1`, so the container cannot reach it. Before running `make triage-up` on
Linux, bind Ollama to the bridge interface:

```
OLLAMA_HOST=0.0.0.0:11434 ollama serve
```

Or restrict it to the bridge address only (narrower, recommended if the host is shared):

```
OLLAMA_HOST=172.17.0.1:11434 ollama serve
```

The bridge address can be confirmed with `docker network inspect bridge | grep Gateway`.
Whether it reaches Ollama on this machine has not been verified end-to-end; see USAGE.md for
the manual check.

`make bench-up` starts only the simulators. The triage profile is opt-in and does not
affect bench runs.

## Helm chart

`charts/virtual-rf-testbench/` deploys the same two images to Kubernetes (ADR 0029), through
Argo CD (see "Deploying with Argo CD" below). It hasn't been synced to a cluster yet;
`make chart-lint` and `tests/unit/charts/` check what it renders. A release renders:

| Object | Port | The chart's policies allow |
|---|---|---|
| `<release>-generator` Deployment and Service | 5025 (SCPI) | any pod in the namespace |
| `<release>-generator-admin` Service | 5125 (admin) | the analyzer only, when NetworkPolicy is on |
| `<release>-analyzer` Deployment and Service | 5025 (SCPI) | any pod in the namespace |
| `<release>-analyzer-admin` Service | 5126 (admin) | nothing in the cluster when NetworkPolicy is on; use port-forward |
| `<release>-triage` Deployment and Service | 8000 (HTTP) | any pod in the namespace |
| `<release>-triage-history` PersistentVolumeClaim | | the triage pod, at `/data` |

The admin ports carry the fault switches, so they have their own Services and are never part
of an SCPI Service. Every workload runs one replica with the `Recreate` strategy: each
simulator keeps its instrument state in the process, so a rolling update would put two
different instruments behind one Service, and triage's SQLite history is on a
ReadWriteOnce volume. A rollout has a short outage. A simulator proves it is a VirtualRF
instrument (`*IDN?`) once, at start-up; after that readiness and liveness only open the SCPI
port, so an injected `SLOW_RESPONSE_S` never takes an instrument out of its Services.
Pods run as uid 10001 with a read-only root filesystem, no capabilities, no service account
token and seccomp `RuntimeDefault`, as in compose.

**The history claim outlives the release.** It is annotated `helm.sh/resource-policy:
keep`, so `helm uninstall`, and an upgrade that turns `triage.persistence.enabled` off,
leave it in place; Helm stops managing it. Argo CD renders the chart with `helm template`
and ignores that annotation, so the claim also carries `argocd.argoproj.io/sync-options:
Prune=false,Delete=false`: Argo CD neither prunes it when it leaves the rendered output nor
deletes it with the Application. Turning persistence off moves `/data` to an
emptyDir, so the kept claim goes unused and new runs are lost with the pod. To delete the
history on purpose, back it up first. The claim's name depends on the release name and the
overrides, so find it by its labels instead: with `NAMESPACE` and `RELEASE` set, list it,
check it is the one you mean, then delete it with the same selector:

```
kubectl --namespace "$NAMESPACE" get pvc --selector "app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=triage"
kubectl --namespace "$NAMESPACE" delete pvc --selector "app.kubernetes.io/instance=$RELEASE,app.kubernetes.io/component=triage"
```

Image tags are empty in `values.yaml` and rendering fails until they are set. Each
environment's values file in Git pins them to a `<version>-<sha7>` tag the publish job
pushed. To render locally:

```
helm template vrf charts/virtual-rf-testbench --values charts/virtual-rf-testbench/ci/test-values.yaml
```

**What leaves the cluster:** the triage pod calls Ollama at `triage.ollamaHost`
(`http://host.minikube.internal:11434` by default, the Mac's Ollama seen from minikube).
Nothing else calls out. Egress isn't restricted by the chart.

**NetworkPolicy** is off by default (`networkPolicy.enabled`), since minikube's default
network doesn't enforce it. When on, the chart's policies deny ingress to every pod of the
release except the ports in the table above. That is what these policies allow, not a
guarantee: NetworkPolicies are additive, so another policy in the namespace that selects
these pods can open more, and traffic from a pod's own node, such as the kubelet's probes,
is always allowed.

## Deploying with Argo CD

Argo CD deploys the chart from `main` (ADR 0030). Nothing here has been synced to a live
cluster yet.

| File | What it is |
|---|---|
| `gitops/applications/virtual-rf-testbench-minikube.yaml` | The Application: the chart at `main`, release `vrf`, namespace `virtual-rf-testbench` |
| `gitops/envs/minikube/values.yaml` | What minikube changes from the chart's defaults: the two pinned image tags |

Sync is automated, with prune and self-heal: merging a pull request deploys it, and a
change made with `kubectl` is reverted. To deploy a new image, change its tag in the
environment's values file in a pull request. `tests/unit/gitops/` checks every Application
under `gitops/applications/` and renders the chart with its values files.

**One-time bootstrap.** These are the only commands run against the cluster by hand. Start
minikube (Docker Desktop must be running):

```
minikube start --memory=3000
```

Install Argo CD v3.6.1, the version of the `argocd` CLI installed here. Server-side apply is
needed because some of its CRDs are too large for a client-side apply:

```
kubectl create namespace argocd
kubectl apply -n argocd --server-side --force-conflicts -f https://raw.githubusercontent.com/argoproj/argo-cd/v3.6.1/manifests/install.yaml
kubectl -n argocd rollout status deployment/argocd-server
```

Hand Argo CD the Application. It reads `main`, so it deploys only what is merged:

```
kubectl apply -f gitops/applications/virtual-rf-testbench-minikube.yaml
```

**Watching it sync.** Forward the UI in one terminal, then open https://localhost:8080 and
log in as `admin` with the initial password:

```
kubectl -n argocd port-forward svc/argocd-server 8080:443
```

```
argocd admin initial-password -n argocd
```

From the command line, without logging in to the UI:

```
kubectl -n argocd get application virtual-rf-testbench-minikube
kubectl -n virtual-rf-testbench get pods
```

**Known issue: image architecture.** Both published images are `linux/amd64` only, and on
an Apple silicon Mac the minikube node is `arm64`. Unless the node's container runtime
emulates amd64, the pods fail with an exec format error. Not yet tried; publishing
`linux/arm64` images as well is the fix.

**What leaves the machine:** Argo CD clones this public repository from GitHub and the node
pulls the two public images from `ghcr.io`, both without credentials.

## Triage metrics and SLIs

The triage API serves `GET /metrics` in Prometheus' text format (ADR 0032):
`triage_http_requests_total` and the histogram `triage_http_request_duration_seconds`,
both by route template, method and status code. Only `/triage` and `/history` are counted;
probes, `/health` and `/metrics` aren't.

| SLI | Good | Out of |
|---|---|---|
| Availability | `/triage` and `/history` requests not answered with a 5xx | all of them |
| Latency | 2xx `/triage` requests answered within the threshold | all 2xx `/triage` requests |

**Not decided yet: the SLO targets and the latency threshold.** They wait until `/triage`
has been measured on this machine, as below. The threshold must be one of the histogram's
bucket bounds (`triage.metrics.LATENCY_BUCKETS_S`, 0.25 s to 360 s), because the SLI is
read from that bucket. Alert rules wait for the targets.

**Recording rules.** With `triage.slis.prometheusRule.enabled=true`, the chart renders a
`PrometheusRule` that records `triage:sli_availability:ratio_rate<window>` for 5m, 30m, 1h
and 6h. Once `triage.slis.latencyThresholdS` is set, it also records
`triage:sli_latency:ratio_rate<window>`. It is off by default, because it needs the
Prometheus Operator and none is installed. Scraping will also need a ServiceMonitor, and,
with NetworkPolicies on, a rule that lets Prometheus reach port 8000; neither exists yet.

### Measuring the triage API

This needs Ollama running with both models pulled, and `jq`. Start the API in one terminal:

```
make triage-api
```

In another, post each question run once. There are 39, and each takes as long as the model
does:

```
for run in triage/data/runs/questions/*/; do jq -n --slurpfile results "${run}results.json" '{results: $results[0]}' | curl -s -o /dev/null -X POST http://127.0.0.1:8000/triage -H 'Content-Type: application/json' -d @-; done
```

Then read the histogram. Each `_bucket` line is the number of successful answers at or under
its `le` bound in seconds, and `_count` is the total, so the share under a bound is the one
divided by the other:

```
curl -s http://127.0.0.1:8000/metrics | grep 'method="POST",route="/triage",status_code="200"'
```

With Prometheus scraping the cluster, the same numbers come from PromQL. The 95th
percentile over the last day:

```
histogram_quantile(0.95, sum by (le) (rate(triage_http_request_duration_seconds_bucket{route="/triage", status_code=~"2.."}[1d])))
```

The share of answers within 30 s, as an example bound:

```
sum(rate(triage_http_request_duration_seconds_bucket{route="/triage", status_code=~"2..", le="30.0"}[1d])) / sum(rate(triage_http_request_duration_seconds_count{route="/triage", status_code=~"2.."}[1d]))
```

The question runs are the evaluation's, not real traffic, so treat the result as a first
estimate. Nothing leaves the machine: the metrics are counts and durations only, served on
the API's own port.

## CI chain

Each image is built once per architecture, scanned, SBOM'd and saved; every later job uses
that exact image (ADR 0011). The image, bench and container-test jobs run twice, natively:
`amd64` on `ubuntu-24.04` and `arm64` on `ubuntu-24.04-arm` (ADR 0031).

```
image (amd64, arm64: build, arch check, Trivy, Syft, save, ID) ──► bench (amd64, arm64)
triage-image (same) ─────────────────────────────────────────────► triage-smoke (amd64, arm64)
lint, test, secrets ─────────────────┐
image, bench ────────────────────────┤──► publish (main only, packages:write)
triage-image, triage-smoke ──────────┘
bench (if failed) ───────────────────► triage (allowed to fail, never gates publish)
all jobs ────────────────────────────► report (!cancelled(), PRs only)
```

**Publishing both architectures.** For each image, publish loads the amd64 archive, checks
its ID, pushes it as `<version>-<sha7>-amd64` and checks the registry's manifest points at
that same image config; then the same for arm64. `docker buildx imagetools create` then writes
`<version>-<sha7>` as an index of the two, which is the tag a deployment pins.

**What leaves the machine:** images are pushed to `ghcr.io` only from pushes to main,
tagged `<version>-<sha7>` (the multi-architecture index) and `<version>-<sha7>-<arch>`. No
telemetry. Ollama is called in CI only by the `triage` job,
which runs only when the bench fails.

## Container tests

`make triage-smoke` runs `tests/container/` against the image ID in `TRIAGE_IMAGE`. The
fake Ollama runs from the same triage image with `fake_ollama.py` mounted read-only. Each
test gets its own Docker network and named volume, cleaned up afterwards.

The tests skip with one line when `TRIAGE_IMAGE` is unset. When `TRIAGE_IMAGE` is set but
Docker is not running, they fail immediately so CI cannot silently skip them. They run in the
CI `triage-smoke` job and are not part of `make test`.
