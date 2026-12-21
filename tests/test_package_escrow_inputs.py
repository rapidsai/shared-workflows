# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Every workflow that prepares candidate dependencies can serve the package escrow, and passes the train's choice on."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
ESCROW_INPUTS = ("package-escrow-bucket", "package-escrow-region", "package-escrow-snapshot", "package-escrow-channels")


# Workflows whose only dependency setup reads the train alone: they install nothing, so they take no escrow inputs.
TRAIN_INPUTS_ONLY_WORKFLOWS = {"ci-images-index-release.yaml"}


def _dependency_workflows():
    return sorted(
        path
        for path in WORKFLOWS.glob("*.yaml")
        if "/release-candidate-dependencies@" in path.read_text() and path.name not in TRAIN_INPUTS_ONLY_WORKFLOWS
    )


def _is_train_inputs_only(step):
    """Setup for a job that installs nothing (docker's multiarch manifest job): it serves no escrow."""
    return step.get("with", {}).get("train-inputs-only") == "true"


def _dependency_steps(document, *, train_inputs_only=False):
    for job in document["jobs"].values():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith("rapidsai/shared-actions/release-candidate-dependencies@"):
                if _is_train_inputs_only(step) == train_inputs_only:
                    yield step


def test_every_dependency_workflow_is_found():
    assert len(_dependency_workflows()) == 11


@pytest.mark.parametrize("path", _dependency_workflows(), ids=lambda path: path.name)
def test_workflow_takes_the_escrow_inputs_as_optional_strings(path):
    inputs = yaml.safe_load(path.read_text())[True]["workflow_call"]["inputs"]
    for name in ESCROW_INPUTS:
        assert inputs[name]["type"] == "string", name
        if path.name == "docker-images-build-release.yaml":
            # That workflow's contract is that the caller states every input; empty values mean "no escrow".
            assert inputs[name]["required"] is True and "default" not in inputs[name], name
        else:
            assert inputs[name]["required"] is False, name
            assert inputs[name]["default"] == ("conda-forge" if name.endswith("channels") else ""), name


@pytest.mark.parametrize("path", _dependency_workflows(), ids=lambda path: path.name)
def test_every_dependency_step_passes_the_escrow_inputs_unchanged(path):
    steps = list(_dependency_steps(yaml.safe_load(path.read_text())))
    assert steps
    for step in steps:
        for name in ESCROW_INPUTS:
            assert step["with"][name] == f"${{{{ inputs.{name} }}}}", f"{path.name}: {step.get('name')} {name}"


def test_train_inputs_only_setup_serves_no_escrow_and_only_the_index_jobs_use_it():
    paths = [*_dependency_workflows(), *(WORKFLOWS / name for name in TRAIN_INPUTS_ONLY_WORKFLOWS)]
    found = {path.name: list(_dependency_steps(yaml.safe_load(path.read_text()), train_inputs_only=True)) for path in paths}
    assert {name for name, steps in found.items() if steps} == {
        "docker-images-build-release.yaml",
        "ci-images-index-release.yaml",
    }
    for steps in found.values():
        for step in steps:
            assert not set(step["with"]) & set(ESCROW_INPUTS), step.get("name")


@pytest.mark.parametrize("name", sorted(TRAIN_INPUTS_ONLY_WORKFLOWS))
def test_a_workflow_that_installs_nothing_takes_no_escrow_inputs_and_has_no_full_setup(name):
    document = yaml.safe_load((WORKFLOWS / name).read_text())
    assert not set(document[True]["workflow_call"]["inputs"]) & set(ESCROW_INPUTS)
    assert not list(_dependency_steps(document))
    assert list(_dependency_steps(document, train_inputs_only=True))


@pytest.mark.parametrize("family", ["conda-cpp-build", "conda-python-build", "wheels-build", "custom-job"])
def test_dispatch_wrappers_forward_the_escrow_inputs_to_candidate_builds_only(family):
    document = yaml.safe_load((WORKFLOWS / f"{family}.yaml").read_text())
    for name in ESCROW_INPUTS:
        assert name in document[True]["workflow_call"]["inputs"]
        assert document["jobs"]["candidate"]["with"][name] == f"${{{{ inputs.{name} }}}}"
        assert name not in document["jobs"]["ci"]["with"]


REPORT = "rapidsai/shared-actions/package-escrow-proxy/report@"


def _dependency_jobs(document):
    for name, job in document["jobs"].items():
        steps = job.get("steps", [])
        if any(
            str(step.get("uses", "")).startswith("rapidsai/shared-actions/release-candidate-dependencies@")
            and not _is_train_inputs_only(step)
            for step in steps
        ):
            yield name, steps


REUSED = "steps.row-reuse.outputs.reused != 'true'"


def _is_sccache_check(step):
    return str(step.get("uses", "")).endswith("/release-sccache-stats") and step.get("with") == {"mode": "check"}


@pytest.mark.parametrize("path", _dependency_workflows(), ids=lambda path: path.name)
def test_every_dependency_job_ends_by_reporting_what_it_took_from_the_escrow(path):
    # A row that served the escrow shows its snapshot, the packages it took and any the snapshot lacked; in a row
    # without the escrow the report action does nothing. Only the sccache check (which must stay last) follows it.
    for job, steps in _dependency_jobs(yaml.safe_load(path.read_text())):
        reports = [step for step in steps if str(step.get("uses", "")).startswith(REPORT)]
        assert len(reports) == 1, f"{path.name}:{job}"
        after = steps[steps.index(reports[0]) + 1 :]
        assert all(_is_sccache_check(step) for step in after), f"{path.name}:{job} must report last"
        pins = {
            step["uses"].split("@")[1]
            for step in steps
            if str(step.get("uses", "")).startswith("rapidsai/shared-actions/release-candidate-dependencies@")
        }
        assert pins == {reports[0]["uses"].split("@")[1]}, f"{path.name}:{job}"
        reused = any(step.get("id") == "row-reuse" for step in steps)
        if path.name == "docker-images-build-release.yaml":
            # That file allows no failure-path condition, so its rows report only after a successful build.
            expected = f"${{{{ {REUSED} }}}}"
        elif reused:
            # A failed build still reports (its refused packages are the clue); a reused row installed nothing.
            expected = f"${{{{ (!cancelled()) && {REUSED} }}}}"
        else:
            expected = "${{ !cancelled() }}"
        assert reports[0]["if"] == expected, f"{path.name}:{job}"


# A job's row in the release file, and what tells its matrix rows apart. Release run 50582001203 reported every row as
# the reusable workflow's own job "build", and its escrow summary counted one row instead of 208.
RELEASE_ROW = "${{ inputs.candidate-job }}"
MATRIX_ROW = {
    "cuda": "${{ matrix.CUDA_VER }}",
    "python": "${{ matrix.PY_VER }}",
    "arch": "${{ matrix.ARCH }}",
    "image": "${{ matrix.LINUX_VER }}",
}
REPORT_ROWS = {
    "conda-cpp-build-release.yaml": {"job": RELEASE_ROW, "family": "conda", **MATRIX_ROW},
    "conda-python-build-release.yaml": {"job": RELEASE_ROW, "family": "conda", **MATRIX_ROW},
    "wheels-build-release.yaml": {"job": RELEASE_ROW, "family": "wheel", **MATRIX_ROW},
    "maven-build-release.yaml": {"job": RELEASE_ROW, "family": "maven", **MATRIX_ROW},
    "ci-images-build-release.yaml": {
        "job": "ci-imgs--build",
        "family": "image",
        "cuda": "${{ matrix.CUDA_VER }}",
        "python": "${{ matrix.PYTHON_VER }}",
        "arch": "${{ matrix.ARCH }}",
        "image": "${{ matrix.IMAGE_REPO }} ${{ matrix.LINUX_VER }}",
    },
    "docker-images-build-release.yaml": {
        "job": "docker--build",
        "family": "image",
        "cuda": "${{ matrix.CUDA_VER }}",
        "python": "${{ matrix.PYTHON_VER }}",
        "arch": "${{ matrix.ARCH }}",
        "image": "${{ matrix.LINUX_VER }}",
    },
}


@pytest.mark.parametrize("path", _dependency_workflows(), ids=lambda path: path.name)
def test_every_escrow_report_names_its_row(path):
    for job, steps in _dependency_jobs(yaml.safe_load(path.read_text())):
        (report,) = [step for step in steps if str(step.get("uses", "")).startswith(REPORT)]
        row = report.get("with") or {}
        assert row.get("job") and row.get("family"), f"{path.name}:{job} reports no row"
        assert row["job"] not in {"build", "${{ github.job }}"}, f"{path.name}:{job} names the reusable job"
        if path.name in REPORT_ROWS:
            assert row == REPORT_ROWS[path.name], f"{path.name}:{job}"


def test_every_release_build_workflow_has_its_report_row_checked():
    release = {path.name for path in _dependency_workflows() if path.name.endswith("-release.yaml")}
    assert release == set(REPORT_ROWS)
