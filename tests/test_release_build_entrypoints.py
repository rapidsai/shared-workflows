# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The release package builds: one job over a precomputed matrix, in the one release mode, around the shared actions."""

import os
import re
import shutil
import subprocess  # nosec B404 - runs a checked-in workflow step with bash and fixed test inputs
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
FAMILIES = ("conda-cpp-build", "conda-python-build", "wheels-build", "maven-build")
BUILD_STEPS = {
    "conda-cpp-build": "C++ build",
    "conda-python-build": "Python build",
    "wheels-build": "Build the wheel",
    "maven-build": "Maven build",
}
START = "$/.github/actions/release-row-start"
FINISH = "$/.github/actions/release-row-finish"
REUSED = "steps.row-reuse.outputs.reused != 'true'"
IMAGE = "${{ fromJSON(inputs.image-map)[matrix.image_key] }}"


def text(family):
    return (WORKFLOWS / f"{family}-release.yaml").read_text()


def job(family):
    return yaml.safe_load(text(family))["jobs"]["build"]


def call(family, uses):
    [match] = [step for step in job(family)["steps"] if step.get("uses") == uses]
    return match


@pytest.mark.parametrize("family", FAMILIES)
def test_a_workflow_is_one_build_job_over_an_input_matrix(family):
    release = yaml.safe_load(text(family))
    assert list(release["jobs"]) == ["build"]
    build = release["jobs"]["build"]
    assert "needs" not in build and "if" not in build
    assert build["strategy"]["matrix"] == "${{ fromJSON(inputs.matrix) }}"
    assert release["permissions"]["id-token"] == "write"
    assert release["permissions"]["contents"] == "read"


@pytest.mark.parametrize("family", FAMILIES)
def test_the_caller_must_name_what_it_builds(family):
    inputs = yaml.safe_load(text(family))[True]["workflow_call"]["inputs"]
    for name in (
        "repo",
        "producer-repository-id",
        "train-sha256",
        "matrix",
        "image-map",
        "row-identity",
        "job",
    ):
        assert inputs[name]["required"] is True, name
        assert "default" not in inputs[name], name
    # Nothing falls back to the calling repository, release-tracking.
    assert "github.repository" not in text(family)


@pytest.mark.parametrize("family", FAMILIES)
def test_a_row_runs_in_its_trains_image_from_private_ghcr(family):
    build = job(family)
    assert build["container"]["image"] == IMAGE
    assert build["container"]["credentials"] == {"username": "${{ github.actor }}", "password": "${{ github.token }}"}
    assert call(family, START)["with"]["image"] == IMAGE


@pytest.mark.parametrize("family", FAMILIES)
def test_build_scripts_see_one_release_mode(family):
    # gha-tools and the projects' scripts read RAPIDS_BUILD_TYPE, and nothing else says that this is a release build.
    assert job(family)["container"]["env"]["RAPIDS_BUILD_TYPE"] == "release-candidate"
    assert text(family).count("RAPIDS_BUILD_TYPE") == 1
    assert "RAPIDS_RELEASE_CANDIDATE:" not in text(family)


@pytest.mark.parametrize("family", FAMILIES)
def test_the_shared_actions_surround_the_build(family):
    steps = job(family)["steps"]
    order = [step.get("uses") if step.get("uses") in (START, FINISH) else step["name"] for step in steps]
    start, build, finish = (order.index(name) for name in (START, BUILD_STEPS[family], FINISH))
    assert start < build < finish
    # Before the row starts, a workflow may only check its own inputs or runner.
    for step in steps[:start]:
        assert step["name"].startswith("Require ") and "uses" not in step
    # Only the escrow report follows, since it also runs after a failed build.
    assert len(steps) == finish + 2
    assert steps[-1]["uses"].startswith("rapidsai/shared-actions/package-escrow-proxy/report@")
    # The credentials are the actions' business, and only theirs.
    assert "configure-aws-credentials" not in text(family)


@pytest.mark.parametrize("family", FAMILIES)
def test_a_reused_row_skips_every_later_step(family):
    steps = job(family)["steps"]
    start = steps.index(call(family, START))
    assert steps[start]["id"] == "row-reuse" and "if" not in steps[start]
    for step in steps[start + 1 :]:
        inner = step["if"].removeprefix("${{ ").removesuffix(" }}")
        # A step with a condition of its own keeps it, joined to the reuse condition.
        assert inner == REUSED or inner.endswith(f") && {REUSED}"), step["name"]


@pytest.mark.parametrize("family", FAMILIES)
def test_a_row_is_keyed_and_cataloged_as_its_own_build(family):
    # A repository's C++ and Python rows differ only in the build they run, so it goes into the reuse key (release run
    # 45540771695 gave kvikio's C++ and Python rows one key), with the release file's static inputs.
    start, finish = call(family, START)["with"], call(family, FINISH)["with"]
    assert start["row-entrypoint"] == f"{family}-release"
    assert start["row-identity"] == "${{ inputs.row-identity }}"
    # Release readiness checks that each planned row (job, arch, CUDA, Python) produced catalog entries.
    assert finish["job"] == "${{ inputs.job }}"
    for settings in (start, finish):
        assert settings["arch"] == "${{ matrix.ARCH }}"
        assert settings["cuda-version"] == "${{ matrix.CUDA_VER }}"
        assert settings["python-version"] == "${{ matrix.PY_VER }}"


@pytest.mark.parametrize("family", [family for family in FAMILIES if family in ("conda-python-build", "wheels-build")])
@pytest.mark.parametrize("version", ["26.12.0", ""])
def test_a_python_build_runs_only_with_its_selected_version(tmp_path, family, version):
    [build] = [step for step in job(family)["steps"] if step["name"] == BUILD_STEPS[family]]
    marker, script = tmp_path / "sourced", tmp_path / "build.sh"
    script.write_text(f'echo "${{SETUPTOOLS_SCM_PRETEND_VERSION}}" > "{marker}"\n')
    result = subprocess.run(  # nosec B603 - checked-in step, test-controlled environment
        [shutil.which("bash"), "-eo", "pipefail", "-c", build["run"]],
        env={
            "PATH": os.environ["PATH"],
            "INPUTS_SCRIPT": str(script),
            "RAPIDS_RELEASE_CANDIDATE_UNIT_VERSION": version,
            "GITHUB_OUTPUT": os.devnull,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    if version:
        assert result.returncode == 0, result.stderr
        assert marker.read_text() == "26.12.0\n"
    else:
        assert result.returncode != 0
        assert "candidate unit version was not selected" in result.stderr
        assert not marker.exists()


def test_no_release_build_restores_a_cache_from_outside_the_release():
    for family in FAMILIES:
        assert not re.search(r"setup-caller-cache|actions/cache", text(family))
