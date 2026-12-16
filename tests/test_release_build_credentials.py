# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Release builds hold AWS credentials that outlast the compile.

sccache reads the build-time credentials from the environment once, when its server starts. With one-hour sessions a
compile past the hour failed every cache read and write from then on: release run 46293193320's cuvs cpp-build ran
107 minutes and logged 12,359 sccache cache read errors, while every job under an hour logged none.
"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
RELEASE_BUILD_ROLE = "arn:aws:iam::279114543810:role/gha-oidc-rc-release-build"
# GitHub's default job timeout when a job sets none.
DEFAULT_TIMEOUT_MINUTES = 360
# The step that runs the producer's build in each entrypoint.
BUILD_STEPS = {
    "conda-cpp-build-release": "C++ build",
    "conda-python-build-release": "Python build",
    "wheels-build-release": "Build the wheel",
    "maven-build-release": "Maven build",
}


def credential_steps(steps):
    return [(index, step) for index, step in enumerate(steps) if "/configure-aws-credentials@" in step.get("uses", "")]


def build_job(entrypoint):
    return yaml.safe_load((WORKFLOWS / f"{entrypoint}.yaml").read_text())["jobs"]["build"]


@pytest.mark.parametrize("entrypoint", sorted(BUILD_STEPS))
def test_build_time_credentials_cover_the_job_timeout(entrypoint):
    build = build_job(entrypoint)
    steps = build["steps"]
    names = [step.get("name") for step in steps]
    build_index = names.index(BUILD_STEPS[entrypoint])
    before_build = [step for index, step in credential_steps(steps) if index < build_index]
    assert before_build, "the build assumes its credentials before it starts"
    # The last credentials assumed before the build are the ones its compiler cache holds for the whole compile.
    step = before_build[-1]
    assert step["with"]["role-to-assume"] == RELEASE_BUILD_ROLE
    timeout_minutes = build.get("timeout-minutes", DEFAULT_TIMEOUT_MINUTES)
    assert int(step["with"]["role-duration-seconds"]) >= timeout_minutes * 60


@pytest.mark.parametrize("entrypoint", sorted(BUILD_STEPS))
def test_build_time_credentials_name_the_role_maximum_they_depend_on(entrypoint):
    # AssumeRoleWithWebIdentity refuses a duration above the role's max_session_duration, so the role change must be
    # applied first; the workflow says so where the duration is set.
    text = (WORKFLOWS / f"{entrypoint}.yaml").read_text()
    step_text = text.split("- name: Configure candidate dependency store credentials", 1)[1].split("- name:", 1)[0]
    assert "role-duration-seconds: 28800" in step_text
    assert "max_session_duration" in step_text


@pytest.mark.parametrize("entrypoint", sorted(BUILD_STEPS))
def test_no_release_credentials_ask_for_more_than_the_role_maximum(entrypoint):
    for _, step in credential_steps(build_job(entrypoint)["steps"]):
        assert int(step["with"]["role-duration-seconds"]) <= 28800
