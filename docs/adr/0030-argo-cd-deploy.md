# ADR 0030: Argo CD deploys the chart to minikube from main

- **Status:** Proposed
- **Date:** 2026-12-02

## Context

The chart (ADR 0029) renders and passes its checks, but nothing deploys it. The project's
rule is that changes reach a cluster only through Git: no `helm install` or `kubectl apply`
of the workloads by hand. The local cluster is minikube on an 8 GB Apple silicon Mac, with
Ollama on the Mac. Both images are on GitHub Container Registry, tagged `<version>-<sha7>`
by the publish job, and the chart refuses to render until an environment pins the tags.

## Decision

**One Application per environment, no app-of-apps yet.**
`gitops/applications/virtual-rf-testbench-minikube.yaml` is the only Application. It is
applied once by hand after Argo CD is installed; after that, Argo CD follows `main`. An
app-of-apps (a root Application that deploys the others from `gitops/applications/`) pays
off once there is a second thing to deploy, such as Prometheus or OpenBao; with one
Application it only adds a layer to explain.

**Environment values outside the chart, through a second source.** The Application has two
sources from the same repository at `main`: the chart at `charts/virtual-rf-testbench`, and
a `ref: values` source whose files the chart reads as `$values/gitops/envs/minikube/values.yaml`.
The environment file holds only what differs from the chart's defaults: today, the two image
tags. The chart stays environment-free, and the planned tag-bump pull request edits one file
under `gitops/envs/`.

**Automated sync with prune and self-heal.** A merged pull request deploys without a click.
Prune removes what Git no longer renders, and self-heal reverts a `kubectl edit`, so the
cluster can't drift from Git for long. The history claim opts out of pruning and of
deletion (`argocd.argoproj.io/sync-options: Prune=false,Delete=false`), because Argo CD
renders with `helm template` and ignores Helm's `helm.sh/resource-policy: keep`.

**Cascade delete.** The `resources-finalizer.argocd.argoproj.io` finalizer makes deleting
the Application delete its workloads, instead of leaving them running unmanaged.

**Release name `vrf`, namespace `virtual-rf-testbench`.** Argo CD would otherwise use the
Application's name as the release name, giving longer object names than the chart tests
check. `CreateNamespace=true` lets the first sync create the namespace.

**Pinned tags are real.** Both images are pinned to `0.1.0-e4c115e`, the tags the publish
job pushed for `main` at `e4c115e` (CI run 45984060022). The registry serves both
manifests without credentials, so the cluster needs no `imagePullSecret`.

**Checks without a cluster.** `tests/unit/gitops/` parses every Application under
`gitops/applications/` and checks its repository, revision, chart path, values files,
pinned tags (`<semver>-<sha7>`), namespace, sync policy and finalizer, then renders the
chart with its release name and values files. `make chart-lint` also renders the minikube
values.

## Alternatives considered

- **Manual sync:** a click (or `argocd app sync`) per change shows each diff before it
  lands, but then `main` and the cluster can differ for as long as nobody clicks, and the
  click is a deploy that happens outside Git.
- **Values file inside the chart** (`charts/virtual-rf-testbench/values-minikube.yaml`,
  one source): simpler Application, but environment settings ship with the chart, and each
  new environment edits the chart directory.
- **Values inline in the Application** (`helm.valuesObject`): one file, but the tag-bump
  pull request would edit an Argo CD manifest rather than a values file.
- **App-of-apps or an ApplicationSet now:** see above; revisit with the second Application.
- **A dedicated AppProject** limiting the repository, destination and kinds: worth it
  with more than one team or Application; `default` for now.

## Consequences

Nothing has been synced to a live cluster yet. Unverified until it is:

- **Architecture.** Both published images are `linux/amd64` only, and minikube on an
  Apple silicon Mac runs an `arm64` node. The pods can only run under emulation, if the
  node's container runtime has it; otherwise they fail with an exec format error. Building
  `linux/arm64` as well in the publish job is the fix if they don't run.
- Whether Argo CD and the bench together fit in `minikube start --memory=3000`.
- Whether `host.minikube.internal` reaches the Mac's Ollama from the triage pod (ADR 0029).
- The Application only reads `main`, so it deploys nothing until this change is merged.
