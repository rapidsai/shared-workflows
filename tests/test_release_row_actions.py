# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The two actions around every release package build: release-row-start and release-row-finish."""

import json
import os
import shutil
import subprocess  # nosec B404 - runs checked-in action steps with bash and fixed test inputs
from pathlib import Path

import pytest
import yaml

ACTIONS = Path(__file__).resolve().parents[1] / ".github/actions"
START = yaml.safe_load((ACTIONS / "release-row-start/action.yaml").read_text())
FINISH = yaml.safe_load((ACTIONS / "release-row-finish/action.yaml").read_text())
ROLE = "arn:aws:iam::279114543810:role/gha-oidc-rc-release-build"
TRAIN = "0123456789abcdef" * 4
DIGEST = "sha256:" + "a" * 64


def names(action):
    return [step["name"] for step in action["runs"]["steps"]]


def step(action, name):
    [match] = [step for step in action["runs"]["steps"] if step["name"] == name]
    return match


def run(action, name, tmp_path, **env):
    files = {key: tmp_path / key for key in ("GITHUB_ENV", "GITHUB_OUTPUT")}
    for path in files.values():
        path.write_text("")
    result = subprocess.run(  # nosec B603 - checked-in step, test-controlled environment
        [shutil.which("bash"), "-eo", "pipefail", "-c", step(action, name)["run"]],
        env={"PATH": os.environ["PATH"], **{key: str(path) for key, path in files.items()}, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    return result, "".join(path.read_text() for path in files.values())


def test_a_row_is_checked_before_anything_is_checked_out_or_any_credential_is_assumed():
    assert names(START)[:3] == [
        "Require the train's verified candidate image",
        "Require the release's train and producer",
        "Check out the producer",
    ]


IMAGE_CHECK = "Require the train's verified candidate image"


@pytest.mark.parametrize("family", ["ci-conda", "ci-wheel"])
def test_a_row_runs_only_in_its_trains_image(tmp_path, family):
    image = f"ghcr.io/rapidsai/release-candidates/{family}@{DIGEST}"
    result, written = run(START, IMAGE_CHECK, tmp_path, CI_IMAGE=family, IMAGE=image)
    assert result.returncode == 0, result.stderr
    # The row's reuse key covers its exact image; dependency setup reads it from here.
    assert written == f"RELEASE_CANDIDATE_RUNTIME_IMAGE={image}\n"
    other = "ci-wheel" if family == "ci-conda" else "ci-conda"
    for refused in (
        "",  # a missing map key: GitHub would run the job on the host
        f"rapidsai/{family}:26.12-cuda12.9.2-rockylinux8-py3.12",
        f"ghcr.io/rapidsai/release-candidates/{family}:latest",
        f"ghcr.io/rapidsai/release-candidates/{other}@{DIGEST}",
        f"ghcr.io/rapidsai/release-candidates/{family}@sha256:abc",
        f"ghcr.io/other/release-candidates/{family}@{DIGEST}",
    ):
        result, written = run(START, IMAGE_CHECK, tmp_path, CI_IMAGE=family, IMAGE=refused)
        assert result.returncode != 0, refused
        assert "verified candidate image" in result.stderr
        assert written == ""


def test_a_row_runs_only_in_a_ci_conda_or_ci_wheel_image(tmp_path):
    image = f"ghcr.io/rapidsai/release-candidates/ci-imgs@{DIGEST}"
    result, written = run(START, IMAGE_CHECK, tmp_path, CI_IMAGE="ci-imgs", IMAGE=image)
    assert result.returncode != 0
    assert "ci-conda or ci-wheel image" in result.stderr
    assert written == ""


GATE = "Require the release's train and producer"
CALLER = {"TRAIN_SHA256": TRAIN, "PRODUCER_REPOSITORY_ID": "90506918", "REPOSITORY": "rapidsai/cudf"}


def test_the_gate_accepts_a_named_train_and_producer(tmp_path):
    result, _ = run(START, GATE, tmp_path, **CALLER)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("name", "message", "refused"),
    [
        (
            "TRAIN_SHA256",
            "64 lowercase hex characters",
            ("", TRAIN.upper(), TRAIN[:63], TRAIN + "0", "g" * 64, f" {TRAIN}", f"{TRAIN}\n"),
        ),
        ("PRODUCER_REPOSITORY_ID", "numeric repository ID", ("", "0", "012", "-1", "1e3", "90506918 ", "abc")),
        ("REPOSITORY", "owner/name", ("", "cudf", "rapidsai/cudf/x", "rapidsai/cu df", "rapidsai/cudf\n")),
    ],
)
def test_the_gate_refuses_a_blank_or_malformed_input(tmp_path, name, message, refused):
    # Later steps name the producer by these inputs alone; a blank one must not mean the calling repository.
    for value in refused:
        result, _ = run(START, GATE, tmp_path, **{**CALLER, name: value})
        assert result.returncode != 0, repr(value)
        assert message in result.stderr


def test_build_credentials_outlast_the_longest_job():
    # sccache reads them once, when its server starts. With one-hour sessions a longer compile lost its cache: release
    # run 46293193320's cuvs cpp-build ran 107 minutes and logged 12,359 cache read errors.
    settings = step(START, "Configure candidate dependency store credentials")["with"]
    assert settings["role-to-assume"] == ROLE
    # 480 minutes is the longest timeout, and 28800 s the role's own maximum.
    assert settings["role-duration-seconds"] == 480 * 60


def test_dependency_setup_builds_for_the_checked_out_producer():
    order = names(START)
    setup = "Prepare candidate dependencies and build policy"
    assert order.index("Standardize repository information") < order.index(setup)
    assert "RAPIDS_SHA=$(git rev-parse HEAD)" in step(START, "Standardize repository information")["run"]
    settings = step(START, setup)["with"]
    assert settings["producer-repository"] == "${{ inputs.producer-repository }}"
    assert settings["producer-sha"] == "${{ env.RAPIDS_SHA }}"


@pytest.mark.parametrize("name", ["RAPIDS_REF_NAME", "RAPIDS_NIGHTLY_DATE"])
def test_a_value_cannot_set_another_variable(tmp_path, name):
    env = {"RAPIDS_REPOSITORY": "rapidsai/rmm", "RAPIDS_REF_NAME": "main", "RAPIDS_NIGHTLY_DATE": "2026-12-08"}
    result, written = run(START, "Standardize repository information", tmp_path, **{**env, name: "x\nPATH=/tmp"})
    assert result.returncode != 0
    assert "must each be one line" in result.stderr
    assert written == ""


def test_dependency_setup_gets_the_callers_escrow_choice():
    settings = step(START, "Prepare candidate dependencies and build policy")["with"]
    for name in ("bucket", "region", "snapshot", "channels"):
        assert settings[f"package-escrow-{name}"] == f"${{{{ inputs.package-escrow-{name} }}}}"


def test_a_row_tries_reuse_right_after_dependency_setup_and_then_skips_the_rest():
    order = names(START)
    reuse = order.index("Reuse this row from an earlier complete run")
    assert order[reuse - 1] == "Prepare candidate dependencies and build policy"
    assert START["outputs"]["reused"]["value"] == "${{ steps.row-reuse.outputs.reused }}"
    for later in START["runs"]["steps"][reuse + 1 :]:
        assert "steps.row-reuse.outputs.reused != 'true'" in later["if"], later["name"]


def test_sccache_counters_are_recorded_once_sccache_is_set_up_and_checked_after_the_upload():
    order = names(START)
    assert order.index("Setup sccache-dist") < order.index("Record this build's sccache counters")
    # The check is last, so a broken cache fails the row without losing its packages.
    assert names(FINISH)[-2:] == ["Create the release catalog companion", "Fail on sccache cache errors in this build"]


def test_finishing_runs_nothing_after_a_failure():
    # An action called after a failed step starts with a clean status, so no condition here may reach past a failure.
    text = (ACTIONS / "release-row-finish/action.yaml").read_text()
    assert not any(function in text for function in ("always()", "failure()", "cancelled()"))


NAME_UNIT = "Name the release catalog unit"
UNIT = {"FAMILY": "conda", "DIRECTORY": "staged", "CONFIG": "", "REPOSITORY": "NVIDIA/cuvs"}


def config(written):
    return json.loads(written.removeprefix("config="))


@pytest.mark.parametrize("family", ["conda", "wheel"])
def test_the_catalog_unit_is_named_after_the_producer(tmp_path, family):
    result, written = run(FINISH, NAME_UNIT, tmp_path, **{**UNIT, "FAMILY": family})
    assert result.returncode == 0, result.stderr
    assert config(written) == {"release_catalog_key": f"{family}:cuvs", "artifact_directory": "staged"}
    assert step(FINISH, NAME_UNIT)["env"]["REPOSITORY"] == "${{ inputs.producer-repository }}"


def test_a_complete_catalog_configuration_is_used_as_given(tmp_path):
    given = {"release_catalog_key": "maven:cuvs-java", "artifacts": [{"path": "a b.jar"}]}
    env = {**UNIT, "FAMILY": "", "DIRECTORY": "", "CONFIG": json.dumps(given, indent=2)}
    result, written = run(FINISH, NAME_UNIT, tmp_path, **env)
    assert result.returncode == 0, result.stderr
    assert config(written) == given


@pytest.mark.parametrize(
    "overrides",
    [
        {"REPOSITORY": ""},
        {"REPOSITORY": "cuvs"},
        {"REPOSITORY": "rapidsai/rapids logger"},
        {"REPOSITORY": "rapidsai/x/y"},
        {"FAMILY": ""},
        {"FAMILY": "maven"},
        {"DIRECTORY": ""},
        {"CONFIG": "{}"},
        {"FAMILY": "", "DIRECTORY": "", "CONFIG": "[]"},
        {"FAMILY": "", "DIRECTORY": "", "CONFIG": "not json"},
    ],
)
def test_a_row_without_one_clear_catalog_unit_is_refused(tmp_path, overrides):
    result, written = run(FINISH, NAME_UNIT, tmp_path, **{**UNIT, **overrides})
    assert result.returncode != 0
    assert written == ""
