# ADR 0031: Build, scan, test and publish both images natively for amd64 and arm64

- **Status:** Proposed
- **Date:** 2026-12-02

## Context

CI publishes both images for `linux/amd64` only (ADR 0011, ADR 0028). The minikube node on an
Apple silicon Mac is `linux/arm64`, so the Argo CD deploy (ADR 0030) would fail with an exec
format error unless the node emulates amd64. ADR 0011's guarantee must hold for every
architecture published: what is scanned is what is tested, and what is tested is what is
pushed. The image jobs prove this by saving the image with `docker save`, recording its ID,
and checking that ID wherever it is loaded.

Both pinned base images (`python:3.13.18-slim-trixie` and `ghcr.io/astral-sh/uv:0.13.7`, by
digest) are multi-architecture indexes that include `linux/arm64`. The runtime dependencies
with compiled code (numpy, pydantic-core, PyYAML) have manylinux aarch64 wheels for
Python 3.13 in `uv.lock`, so nothing is compiled from source.

## Decision

**Native builds on each architecture's own runner.** The `image`, `triage-image`, `bench`
and `triage-smoke` jobs run as a matrix over `amd64` on `ubuntu-24.04` and `arm64` on
`ubuntu-24.04-arm`, GitHub's arm64 runner, which is free for public repositories. Each leg
builds, scans and saves its own image exactly as before, then checks the image's
architecture matches the runner's, and uploads it as `<artifact>-<arch>`. The bench and the
container tests run on both architectures, against the saved image.

**Scanners for the runner's architecture.** `install-scanners` picks the Trivy and Syft
archive by `RUNNER_ARCH` and checks it against that archive's own pinned SHA-256, taken from
each release's checksums file. Any other runner fails with one line.

**Publish joins two checked pushes under one tag.** For each image, the publish job loads
the amd64 archive, checks its ID, pushes it as `<version>-<sha7>-amd64`, and checks the
registry's manifest points at the same image config (the image ID). It does the same for
arm64, then `docker buildx imagetools create` writes `<version>-<sha7>` as an index of those
two manifests and checks it lists exactly `linux/amd64` and `linux/arm64`. The tag a
deployment pins keeps its form; a node pulls its own architecture from it.

**Triage and the results comment see both benches.** The triage job reads the amd64 bench's
saved run and falls back to arm64's when only that bench failed. The comment counts both
benches' results.

## Alternatives

- **One buildx build on amd64 under QEMU.** Fewer jobs, but the arm64 image is built, scanned
  and benched under emulation, which is commonly several times slower (not measured here)
  for the Python dependency install and the timing-sensitive bench, and `docker save` from
  the classic image store
  can't hold both architectures in one archive. The arm64 bench would be emulated, not
  native, so it would test less of what a node runs.
- **Build arm64 only in the publish job.** Cheapest, but the arm64 image would be pushed
  without being scanned or benched, which breaks ADR 0011's guarantee.
- **Push by digest with no per-architecture tags.** Leaves fewer tags in the registry, but
  `docker push` needs a tag, and pushing by digest needs another tool (crane, regctl). The
  `-amd64` and `-arm64` tags are immutable like the main tag and are never pinned by a
  deployment.

## Consequences

- Runner time for the four image jobs roughly doubles; the legs run in parallel, so the
  time to a result moves much less. On a public repository both runner types are free.
- A failure on one architecture fails its job and blocks publishing, as before.
- The results comment's bench totals count each bench test twice (once per architecture)
  and don't say which architecture a failure came from; the run page does.
- The SBOM artifacts are per architecture (`simulator-sbom-amd64`, `-arm64`); nothing is
  attached to the registry index.
- Not yet run on GitHub: the arm64 runner, the `imagetools` index and the config-digest
  check are verified only by the workflow tests and `act -l`.
