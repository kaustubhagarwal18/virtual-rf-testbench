"""Tests for the CI workflow's job graph: what gates publishing, and what the comment reports."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
"""The CI workflow these tests read."""

SCANNERS_ACTION = (
    Path(__file__).resolve().parents[2] / ".github" / "actions" / "install-scanners" / "action.yml"
)
"""The composite action that installs Trivy and Syft."""

PLATFORM_RUNNERS = {"amd64": "ubuntu-24.04", "arm64": "ubuntu-24.04-arm"}
"""Each published architecture and the GitHub-hosted runner that builds it natively."""

PER_PLATFORM_JOBS = ("image", "triage-image", "bench", "triage-smoke")
"""Jobs that build, scan or test an image, so run once on each architecture's own runner."""

PINNED_RUNNER = re.compile(r"ubuntu-\d{2}\.\d{2}(-arm)?")
"""A runner label pinned to an Ubuntu release, never a moving -latest label."""

PUBLISH_GATES = {"lint", "test", "secrets", "image", "bench", "triage-image", "triage-smoke"}
"""Every job that must pass before an image is pushed."""

UNREPORTED = {"publish", "report"}
"""The jobs the results comment doesn't list: publishing runs on main only, and the report is
the comment itself."""


@pytest.fixture(scope="module")
def jobs() -> dict[str, Any]:
    """Return the workflow's jobs, by id."""
    parsed = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    found: dict[str, Any] = parsed["jobs"]
    return found


def _needs(job: dict[str, Any]) -> set[str]:
    """Read a job's needs as a set, whether written as one id or a list.

    Args:
        job: The job's definition.

    Returns:
        The ids it needs.
    """
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def test_publish_needs_exactly_the_gates(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """Publishing waits for every check and both images' tests, and for nothing else."""
    assert _needs(jobs["publish"]) == PUBLISH_GATES


def test_the_advisory_triage_job_never_gates_publishing(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """The bench triage is allowed to fail, so publish never needs it."""
    assert "triage" not in _needs(jobs["publish"])
    assert jobs["triage"]["continue-on-error"] is True


def test_the_report_runs_unless_cancelled(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """The results comment is posted even when a job it needs failed."""
    assert "!cancelled()" in jobs["report"]["if"]


def test_the_report_needs_every_job_it_reports(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """A new job can't be left out of the comment: report needs every job but itself and publish."""
    assert _needs(jobs["report"]) == set(jobs) - UNREPORTED


def test_the_container_tests_need_the_triage_image(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """The container tests run the image the triage-image job built; they build nothing."""
    assert "triage-image" in _needs(jobs["triage-smoke"])
    commands = " ".join(step.get("run", "") for step in jobs["triage-smoke"]["steps"])
    assert "docker build" not in commands
    assert "make triage-image" not in commands


@pytest.mark.parametrize(
    ("job_id", "runs_make"),
    [("lint", "uv run pre-commit run"), ("test", "make test")],
)
def test_jobs_that_render_the_chart_install_helm_first(
    jobs: dict[str, Any],  # pylint: disable=redefined-outer-name
    job_id: str,
    runs_make: str,
) -> None:
    """Lint (make chart-lint) and Test (the chart tests) install the pinned helm before use."""
    steps = jobs[job_id]["steps"]
    install = next(
        index
        for index, step in enumerate(steps)
        if step.get("uses") == "./.github/actions/install-helm"
    )
    runs = next(index for index, step in enumerate(steps) if runs_make in step.get("run", ""))
    assert install < runs
    assert steps[install]["with"] == {
        "version": "${{ env.HELM_VERSION }}",
        "sha256": "${{ env.HELM_SHA256 }}",
    }


def _platform_runners(job: dict[str, Any]) -> dict[str, str]:
    """Read the architecture-to-runner pairs from a job's matrix include list.

    Args:
        job: The job's definition.

    Returns:
        Each matrix entry's arch mapped to its runner; empty if the job has no such matrix.
    """
    include = job.get("strategy", {}).get("matrix", {}).get("include", [])
    return {entry["arch"]: entry["runner"] for entry in include if "arch" in entry}


def _runner_labels(job: dict[str, Any]) -> list[str]:
    """List every runner label a job can run on, including those from its matrix.

    Args:
        job: The job's definition.

    Returns:
        The literal runs-on label, or the matrix runners when runs-on reads one from the matrix.
    """
    runs_on = job["runs-on"]
    if runs_on == "${{ matrix.runner }}":
        return list(_platform_runners(job).values())
    return [runs_on]


def _uploaded_artifact_names(job: dict[str, Any]) -> list[str]:
    """List the names a job's upload-artifact steps upload under.

    Args:
        job: The job's definition.

    Returns:
        Each upload step's artifact name, as written in the workflow.
    """
    return [
        step["with"]["name"]
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]


def _run_text(job: dict[str, Any]) -> str:
    """Join a job's shell commands into one string to search.

    Args:
        job: The job's definition.

    Returns:
        Every step's run text, separated by newlines.
    """
    return "\n".join(step.get("run", "") for step in job["steps"])


@pytest.mark.parametrize("job_id", PER_PLATFORM_JOBS)
def test_image_jobs_run_natively_on_each_platform(jobs: dict[str, Any], job_id: str) -> None:  # pylint: disable=redefined-outer-name
    """Each image job runs once per architecture, on that architecture's runner, never emulated."""
    job = jobs[job_id]
    assert _platform_runners(job) == PLATFORM_RUNNERS
    assert job["runs-on"] == "${{ matrix.runner }}"
    assert job["strategy"]["fail-fast"] is False


@pytest.mark.parametrize("job_id", PER_PLATFORM_JOBS)
def test_per_platform_artifacts_never_collide(jobs: dict[str, Any], job_id: str) -> None:  # pylint: disable=redefined-outer-name
    """Two matrix legs can't upload one artifact name, so every upload is named by architecture."""
    for name in _uploaded_artifact_names(jobs[job_id]):
        assert name.endswith("-${{ matrix.arch }}"), name


@pytest.mark.parametrize("job_id", ["image", "triage-image"])
def test_build_jobs_check_the_built_architecture(jobs: dict[str, Any], job_id: str) -> None:  # pylint: disable=redefined-outer-name
    """A build that came out for the wrong architecture fails before it is scanned or saved."""
    commands = _run_text(jobs[job_id])
    assert "{{.Architecture}}" in commands
    assert "MATRIX_ARCH" in commands
    check = next(
        step for step in jobs[job_id]["steps"] if "{{.Architecture}}" in step.get("run", "")
    )
    assert check["env"]["MATRIX_ARCH"] == "${{ matrix.arch }}"


@pytest.mark.parametrize("job_id", ["image", "triage-image"])
def test_build_jobs_install_scanners_with_both_checksums(jobs: dict[str, Any], job_id: str) -> None:  # pylint: disable=redefined-outer-name
    """The scanner action gets each architecture's checksum and picks the runner's own."""
    install = next(
        step
        for step in jobs[job_id]["steps"]
        if step.get("uses") == "./.github/actions/install-scanners"
    )
    assert install["with"] == {
        "trivy-version": "${{ env.TRIVY_VERSION }}",
        "trivy-amd64-sha256": "${{ env.TRIVY_AMD64_SHA256 }}",
        "trivy-arm64-sha256": "${{ env.TRIVY_ARM64_SHA256 }}",
        "syft-version": "${{ env.SYFT_VERSION }}",
        "syft-amd64-sha256": "${{ env.SYFT_AMD64_SHA256 }}",
        "syft-arm64-sha256": "${{ env.SYFT_ARM64_SHA256 }}",
    }


def test_scanner_checksums_are_distinct_sha256_values() -> None:
    """Each scanner archive has its own full SHA-256; a copied value would fail on one runner."""
    workflow_env = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["env"]
    names = ["TRIVY_AMD64_SHA256", "TRIVY_ARM64_SHA256", "SYFT_AMD64_SHA256", "SYFT_ARM64_SHA256"]
    values = [workflow_env[name] for name in names]
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in values)
    assert len(set(values)) == len(values)


def test_the_scanner_action_picks_the_archive_by_runner_architecture() -> None:
    """The action downloads the archive for the runner it is on and fails on any other runner."""
    action = yaml.safe_load(SCANNERS_ACTION.read_text(encoding="utf-8"))
    assert set(action["inputs"]) == {
        "trivy-version",
        "trivy-amd64-sha256",
        "trivy-arm64-sha256",
        "syft-version",
        "syft-amd64-sha256",
        "syft-arm64-sha256",
    }
    script = "\n".join(step["run"] for step in action["runs"]["steps"])
    for archive in ("Linux-64bit", "Linux-ARM64", "linux_amd64", "linux_arm64"):
        assert archive in script
    assert "RUNNER_ARCH" in script


def test_publish_pushes_both_platforms_under_one_tag(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """Publish loads and checks each architecture's scanned image, then joins them in one index."""
    steps = jobs["publish"]["steps"]
    downloads = [
        step["with"]["name"]
        for step in steps
        if step.get("uses", "").startswith("actions/download-artifact@")
    ]
    assert downloads == ["${{ matrix.image.artifact }}-amd64", "${{ matrix.image.artifact }}-arm64"]
    loads = [step for step in steps if step.get("uses") == "./.github/actions/load-image"]
    pushes = [step for step in steps if step.get("uses") == "./.github/actions/push-platform-image"]
    assert len(loads) == len(pushes) == len(PLATFORM_RUNNERS)
    assert [push["with"]["arch"] for push in pushes] == ["amd64", "arm64"]
    commands = _run_text(jobs["publish"])
    assert "docker buildx imagetools create" in commands
    assert not re.search(r"docker (buildx )?build\b", commands)


def test_publish_pushes_each_platform_before_loading_the_next(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """Both archives load under one local name, so each is pushed before the next replaces it."""
    kinds = [
        step["uses"].rsplit("/", 1)[-1]
        for step in jobs["publish"]["steps"]
        if step.get("uses")
        in {"./.github/actions/load-image", "./.github/actions/push-platform-image"}
    ]
    assert kinds == ["load-image", "push-platform-image", "load-image", "push-platform-image"]


def test_every_runner_label_is_pinned(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """No job runs on a moving -latest label, including the arm64 runners."""
    labels = [label for job in jobs.values() for label in _runner_labels(job)]
    assert labels
    for label in labels:
        assert PINNED_RUNNER.fullmatch(label), label


def test_triage_falls_back_to_the_arm64_failed_run(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """A bench that failed only on arm64 is still triaged, from that architecture's saved run."""
    names = [
        step["with"]["name"]
        for step in jobs["triage"]["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    ]
    assert names == ["failed-run-amd64", "failed-run-arm64"]


def test_the_report_reads_both_platforms_bench_results(jobs: dict[str, Any]) -> None:  # pylint: disable=redefined-outer-name
    """The comment counts the bench on both architectures, so an arm64-only failure shows."""
    commands = _run_text(jobs["report"])
    for arch in PLATFORM_RUNNERS:
        assert f"reports/bench-reports-{arch}/bench-junit.xml" in commands
