# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""wheels-build-ci.yaml and wheels-build-release.yaml share their build steps through two local composite actions.

Each workflow keeps only what differs between CI and a release build: credentials, policy, sccache gating, and where
the wheels go. Everything else lives once, in .github/actions/wheels-build-prepare and .github/actions/wheels-build-run.
"""

import os
import shutil
import subprocess  # nosec B404 - runs a checked-in action step with bash and fixed test inputs
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {
    "ci": ROOT / ".github/workflows/wheels-build-ci.yaml",
    "release": ROOT / ".github/workflows/wheels-build-release.yaml",
}
ACTIONS = {
    "prepare": ROOT / ".github/actions/wheels-build-prepare/action.yaml",
    "run": ROOT / ".github/actions/wheels-build-run/action.yaml",
}
# The step names the composites own; neither workflow may carry its own copy again.
SHARED_STEPS = {
    "checkout code repo",
    "Setup caller cache",
    "Standardize repository information",
    "Preprocess extra repos",
    "checkout extra repos",
    "Setup proxy cache",
    "Check GitHub API rate limits",
    "Build and repair the wheel",
    "Get package name",
}
REUSED = "steps.row-reuse.outputs.reused != 'true'"


def build_steps(mode):
    return yaml.safe_load(WORKFLOWS[mode].read_text())["jobs"]["build"]["steps"]


def action(name):
    return yaml.safe_load(ACTIONS[name].read_text())


def call(mode, name):
    calls = [step for step in build_steps(mode) if step.get("uses") == f"$/.github/actions/wheels-build-{name}"]
    assert len(calls) == 1, f"{mode} calls wheels-build-{name} {len(calls)} times"
    return calls[0]


@pytest.mark.parametrize("mode", WORKFLOWS)
@pytest.mark.parametrize("name", ACTIONS)
def test_each_workflow_passes_exactly_the_declared_inputs(mode, name):
    # actionlint cannot resolve $/ actions, so a misspelled or missing input would only show up at run time.
    declared = action(name)["inputs"]
    assert all(spec.get("required") is True for spec in declared.values())
    assert set(call(mode, name)["with"]) == set(declared)


@pytest.mark.parametrize("mode", WORKFLOWS)
def test_no_workflow_inlines_a_shared_step(mode):
    names = {step.get("name") for step in build_steps(mode)}
    assert not names & SHARED_STEPS
    owned = {step["name"] for name in ACTIONS for step in action(name)["runs"]["steps"]}
    assert owned == SHARED_STEPS


@pytest.mark.parametrize("name", ACTIONS)
def test_the_composites_hold_no_authority(name):
    # Credentials, sccache and uploads differ between CI and release builds, so they stay in each workflow.
    text = ACTIONS[name].read_text()
    for forbidden in ("configure-aws-credentials", "setup-sccache-dist", "upload-artifact", "release-catalog", "secrets."):
        assert forbidden not in text


@pytest.mark.parametrize("mode", WORKFLOWS)
def test_prepare_comes_before_build_and_sccache_sits_between(mode):
    names = [step.get("name") for step in build_steps(mode)]
    prepare, run = names.index("Prepare the wheel build"), names.index("Build the wheel")
    sccache = names.index("Setup sccache-dist")
    assert prepare < sccache < run


def test_the_release_build_skips_a_reused_row_and_pins_its_version():
    prepare, run = call("release", "prepare"), call("release", "run")
    assert REUSED not in str(prepare.get("if", ""))
    assert run["if"] == f"${{{{ {REUSED} }}}}"
    assert run["with"]["build-type"] == "release-candidate"
    assert run["with"]["pretend-version"] == "${{ env.RAPIDS_RELEASE_CANDIDATE_UNIT_VERSION }}"
    assert run["with"]["require-pretend-version"] == "true"
    assert run["with"]["name-package"] == "true"
    assert prepare["with"]["caller-cache"] == "${{ steps.release-policy.outputs.caller-cache == 'true' }}"


def test_the_ci_build_keeps_its_build_type_and_upload_choice():
    prepare, run = call("ci", "prepare"), call("ci", "run")
    assert "if" not in run
    assert run["with"]["build-type"] == "${{ inputs.build_type }}"
    assert run["with"]["pretend-version"] == ""
    assert run["with"]["require-pretend-version"] == "false"
    assert run["with"]["name-package"] == "${{ inputs.upload-artifacts }}"
    assert prepare["with"]["caller-cache"] == "${{ needs.policy.outputs.caller-cache == 'true' }}"


def test_the_build_hands_on_every_script_output():
    # The release staging step finds <package>_output_dir keys the script chose, so the composite must pass them all.
    outputs = action("run")["outputs"]
    assert outputs["build-outputs"]["value"] == "${{ toJSON(steps.build-wheel.outputs) }}"
    stage = next(step for step in build_steps("release") if step.get("name") == "Stage candidate wheels for the release catalog")
    assert stage["env"]["BUILD_OUTPUTS"] == "${{ steps.build.outputs.build-outputs }}"


def run_build(tmp_path, version, require):
    step = next(step for step in action("run")["runs"]["steps"] if step.get("id") == "build-wheel")
    marker = tmp_path / "sourced"
    script = tmp_path / "build.sh"
    script.write_text(f'echo "version=${{SETUPTOOLS_SCM_PRETEND_VERSION-unset}}" > "{marker}"\n')
    output = tmp_path / "github-output"
    output.write_text("")
    env = {
        "PATH": os.environ["PATH"],
        "INPUTS_SCRIPT": str(script),
        "BUILD_TYPE": "nightly",
        "GH_TOKEN": "",
        "PRETEND_VERSION": version,
        "REQUIRE_PRETEND_VERSION": require,
        "GITHUB_OUTPUT": str(output),
    }
    # The step's own shell is 'bash -leo pipefail'; -l would load this machine's rc files, so it is left out.
    result = subprocess.run(  # nosec B603 - checked-in step, test-controlled environment
        [shutil.which("bash"), "-eo", "pipefail", "-c", step["run"]],
        env=env, cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    return result, marker.read_text() if marker.exists() else None


def test_a_pinned_version_reaches_the_build_script(tmp_path):
    result, sourced = run_build(tmp_path, "26.12.0", "true")
    assert result.returncode == 0, result.stderr
    assert sourced == "version=26.12.0\n"


def test_an_unpinned_build_leaves_versioning_to_the_script(tmp_path):
    result, sourced = run_build(tmp_path, "", "false")
    assert result.returncode == 0, result.stderr
    assert sourced == "version=unset\n"


@pytest.mark.parametrize(
    ("version", "require", "message"),
    [
        ("", "true", "no version was selected"),
        ("26.12.0", "yes", "must be 'true' or 'false'"),
        ("", "", "must be 'true' or 'false'"),
    ],
)
def test_a_build_that_must_pin_its_version_refuses_to_run_without_one(tmp_path, version, require, message):
    result, sourced = run_build(tmp_path, version, require)
    assert result.returncode != 0
    assert message in result.stderr
    # The build script never ran.
    assert sourced is None
