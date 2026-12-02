"""Tests for the Argo CD Applications: what they point at exists, and it renders.

Every property is parametrized over every Application under gitops/applications/, so a new
environment that points at a missing path, leaves a tag unpinned or doesn't render fails
here without a test of its own.
"""

import re
import shutil
import subprocess  # nosec B404 - runs the helm CLI with fixed arguments, no shell
from pathlib import Path
from typing import Any

import pytest
import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
"""The checkout the Applications' paths are relative to."""

APPLICATIONS = sorted((REPOSITORY_ROOT / "gitops" / "applications").glob("*.yaml"))
"""Every Argo CD Application in the repository."""

REPOSITORY_URL = "https://github.com/kaustubhagarwal18/virtual-rf-testbench.git"
"""The repository Argo CD clones; public, so it needs no credentials."""

TARGET_REVISION = "main"
"""The branch Argo CD follows: only merged changes reach the cluster."""

VALUES_REFERENCE = "values"
"""The name of the source that carries the environment values files ($values/...)."""

PINNED_TAG = re.compile(r"\d+\.\d+\.\d+-[0-9a-f]{7}")
"""The tag the publish job pushes: the package version, a dash, the commit's 7-character SHA."""

IMAGES = ("simulators", "triage")
"""The chart's images, each of which an environment must pin."""

Manifest = dict[str, Any]
"""One parsed Kubernetes object."""


def _load(path: Path) -> Manifest:
    """Parse one Application file.

    Args:
        path: The YAML file.

    Returns:
        The Application.
    """
    with path.open(encoding="utf-8") as handle:
        loaded: Manifest = yaml.safe_load(handle)
    return loaded


def _chart_source(application: Manifest) -> Manifest:
    """Return the source that renders a Helm chart.

    Args:
        application: The Application.

    Returns:
        The one source with a helm section.
    """
    charts: list[Manifest] = [
        source for source in application["spec"]["sources"] if "helm" in source
    ]
    assert len(charts) == 1, f"expected one chart source, found {len(charts)}"
    return charts[0]


def _value_files(application: Manifest) -> list[Path]:
    """Resolve the chart source's $values/ files to paths in this checkout.

    Args:
        application: The Application.

    Returns:
        The files, in the order Helm applies them.
    """
    prefix = f"${VALUES_REFERENCE}/"
    files = _chart_source(application)["helm"]["valueFiles"]
    assert all(entry.startswith(prefix) for entry in files), files
    return [REPOSITORY_ROOT / entry.removeprefix(prefix) for entry in files]


def _pinned_tag(application: Manifest, image: str) -> str:
    """Return the tag the last values file to set it gives an image.

    Args:
        application: The Application.
        image: The image key under images, such as triage.

    Returns:
        The tag, or an empty string when no values file sets it.
    """
    tag = ""
    for path in _value_files(application):
        with path.open(encoding="utf-8") as handle:
            values = yaml.safe_load(handle) or {}
        tag = values.get("images", {}).get(image, {}).get("tag", tag)
    return str(tag)


@pytest.fixture(name="application", params=APPLICATIONS, ids=lambda path: path.stem)
def _application_fixture(request: pytest.FixtureRequest) -> Manifest:
    """Return each Application under gitops/applications/, parsed."""
    path: Path = request.param
    return _load(path)


def test_there_is_an_application_for_minikube() -> None:
    """The minikube Application exists, so the parametrized tests aren't empty."""
    assert [path.stem for path in APPLICATIONS] == ["virtual-rf-testbench-minikube"]


def test_it_is_an_argo_cd_application_in_the_argocd_namespace(application: Manifest) -> None:
    """Argo CD only reads Applications from its own namespace by default."""
    assert application["apiVersion"] == "argoproj.io/v1alpha1"
    assert application["kind"] == "Application"
    assert application["metadata"]["namespace"] == "argocd"


def test_every_source_follows_main_of_this_repository(application: Manifest) -> None:
    """Both sources, the chart and its values files, read the same public repository at main."""
    sources = application["spec"]["sources"]
    assert {"helm" in source for source in sources} == {True, False}
    for source in sources:
        assert source["repoURL"] == REPOSITORY_URL
        assert source["targetRevision"] == TARGET_REVISION


def test_the_values_source_is_a_reference_only(application: Manifest) -> None:
    """The values source renders nothing itself; it only lends its files to the chart."""
    references = [source for source in application["spec"]["sources"] if "ref" in source]
    assert references == [
        {"repoURL": REPOSITORY_URL, "targetRevision": TARGET_REVISION, "ref": VALUES_REFERENCE}
    ]


def test_the_chart_path_is_a_chart_in_this_repository(application: Manifest) -> None:
    """The chart source's path holds a Chart.yaml."""
    assert (REPOSITORY_ROOT / _chart_source(application)["path"] / "Chart.yaml").is_file()


def test_every_values_file_exists(application: Manifest) -> None:
    """Each $values/ file is in this checkout; Argo CD fails the sync on a missing one."""
    files = _value_files(application)
    assert files
    for path in files:
        assert path.is_file(), path


def test_the_release_name_is_fixed(application: Manifest) -> None:
    """The release is vrf, as in the chart tests, not the Application's longer name."""
    assert _chart_source(application)["helm"]["releaseName"] == "vrf"


@pytest.mark.parametrize("image", IMAGES)
def test_every_image_tag_is_pinned_to_a_published_tag(application: Manifest, image: str) -> None:
    """Each image is pinned to a <version>-<sha7> tag, never empty or latest."""
    assert PINNED_TAG.fullmatch(_pinned_tag(application, image))


def test_it_deploys_to_its_own_namespace_and_creates_it(application: Manifest) -> None:
    """The bench gets a namespace of its own, which the first sync creates."""
    destination = application["spec"]["destination"]
    assert destination == {
        "server": "https://kubernetes.default.svc",
        "namespace": "virtual-rf-testbench",
    }
    assert "CreateNamespace=true" in application["spec"]["syncPolicy"]["syncOptions"]


def test_git_is_the_only_way_to_change_the_cluster(application: Manifest) -> None:
    """Sync is automated, prunes what Git removes and reverts changes made by hand."""
    automated = application["spec"]["syncPolicy"]["automated"]
    assert automated["prune"] is True
    assert automated["selfHeal"] is True


def test_deleting_the_application_deletes_what_it_deployed(application: Manifest) -> None:
    """The cascade finalizer is set, so no workloads are orphaned (the claim opts out)."""
    assert application["metadata"]["finalizers"] == ["resources-finalizer.argocd.argoproj.io"]


def test_the_chart_renders_with_the_environment_values(application: Manifest) -> None:
    """Helm template with the Application's release name and values files succeeds."""
    helm = shutil.which("helm")
    if helm is None:
        pytest.fail("helm isn't on PATH; install it with 'brew install helm'", pytrace=False)
    chart = _chart_source(application)
    arguments = [helm, "template", chart["helm"]["releaseName"], chart["path"]]
    for path in _value_files(application):
        arguments += ["--values", str(path)]
    finished = subprocess.run(  # nosec B603 - fixed arguments, no shell
        arguments, capture_output=True, text=True, check=False, timeout=60, cwd=REPOSITORY_ROOT
    )
    assert finished.returncode == 0, finished.stderr
    images = {
        container["image"]
        for found in yaml.safe_load_all(finished.stdout)
        if found and found["kind"] == "Deployment"
        for container in found["spec"]["template"]["spec"]["containers"]
    }
    expected_tags = {_pinned_tag(application, image) for image in IMAGES}
    assert {image.rpartition(":")[2] for image in images} == expected_tags
