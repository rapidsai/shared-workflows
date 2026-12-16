# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""A Conda build whose script stages several channels in one job is cataloged whole.

cudf's combined ``ci/build_conda.sh`` (NVIDIA/cudf#25794) builds libcudf and its C++ siblings into
``RAPIDS_CONDA_BLD_OUTPUT_DIR`` and pylibcudf and its bindings into a second channel beside it,
``${RAPIDS_CONDA_BLD_OUTPUT_DIR}-python/channel``, and reports each as the step output ``<package>_output_dir``.
The release build catalogs only ``RAPIDS_CONDA_BLD_OUTPUT_DIR`` unless the caller passes ``staged-channels``; then
it merges every reported channel into the row's one catalog artifact. A script that reports channels without that
input fails, so a row can never be cataloged with its Python packages silently left behind.
"""

import json
import os
import shutil
import subprocess  # nosec B404
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
RELEASE = WORKFLOWS / "conda-python-build-release.yaml"
# The build containers' bash; macOS's /bin/bash 3.2 has no mapfile.
BASH = shutil.which("bash") or "bash"
STAGE = "Stage candidate Conda packages for the release catalog"
SHOW = "Show files to be uploaded"
REFUSE = "Refuse staged channels outside a release build"

LIBCUDF = "linux-64/libcudf-27.02.00a-cuda13_260101_abc.conda"
STREAMING = "linux-64/libcudf-streaming-27.02.00a-cuda13_260101_abc.conda"
PYLIBCUDF = "linux-64/pylibcudf-27.02.00a-cuda13_py312_260101_abc.conda"


def load(path):
    return yaml.safe_load(path.read_text())


def step(name, workflow=RELEASE):
    return next(entry for entry in load(workflow)["jobs"]["build"]["steps"] if entry.get("name") == name)


def package(channel, relative):
    path = channel / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(relative.encode())


def run(tmp_path, name, outputs, *, staged, build_output):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    selected = step(name)
    assert selected["env"]["BUILD_OUTPUTS"] == "${{ toJSON(steps.python-build.outputs) }}"
    assert selected["env"]["STAGED_CHANNELS"] == "${{ inputs.staged-channels }}"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_WORKSPACE": str(workspace),
        "BUILD_OUTPUTS": json.dumps(outputs),
        "STAGED_CHANNELS": "true" if staged else "false",
        "CONDA_OUTPUT_DIR": str(build_output),
    }
    result = subprocess.run(  # noqa: S603 # nosec B603
        [BASH, "-e", "-c", selected["run"]], env=env, cwd=workspace, capture_output=True, text=True, check=False
    )
    staged_dir = workspace / ".release-candidate-artifacts/conda"
    files = sorted(p.relative_to(staged_dir).as_posix() for p in staged_dir.rglob("*") if p.is_file())
    return result, (files if staged_dir.exists() else [])


@pytest.fixture
def cudf_layout(tmp_path):
    """cudf's combined build: the C++ channel in the build output, the Python channel in a sibling directory."""
    cpp = tmp_path / "conda-bld-output"
    python = tmp_path / "conda-bld-output-python/channel"
    package(cpp, LIBCUDF)
    package(cpp, STREAMING)
    package(python, PYLIBCUDF)
    outputs = {
        "libcudf_artifact_name": "cudf_conda_cpp_cuda13_x86_64",
        "libcudf_output_dir": str(cpp),
        "cudf_artifact_name": "cudf_conda_python_cuda13_py312_x86_64",
        "cudf_output_dir": str(python),
    }
    return cpp, python, outputs


def test_staged_channels_merge_into_the_rows_one_channel(tmp_path, cudf_layout):
    cpp, _, outputs = cudf_layout
    result, files = run(tmp_path, STAGE, outputs, staged=True, build_output=cpp)
    assert result.returncode == 0, result.stderr
    assert files == sorted([LIBCUDF, STREAMING, PYLIBCUDF])
    shown = subprocess.run(  # noqa: S603 # nosec B603
        [BASH, "-e", "-c", step(SHOW)["run"]],
        env={
            "PATH": os.environ["PATH"],
            "BUILD_OUTPUTS": json.dumps(outputs),
            "STAGED_CHANNELS": "true",
            "CONDA_OUTPUT_DIR": str(cpp),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert shown.returncode == 0, shown.stderr
    assert "pylibcudf" in shown.stdout and "libcudf-streaming" in shown.stdout


def test_reported_channels_without_the_input_fail_and_stage_nothing(tmp_path, cudf_layout):
    cpp, _, outputs = cudf_layout
    result, files = run(tmp_path, STAGE, outputs, staged=False, build_output=cpp)
    assert result.returncode != 0
    assert "pass staged-channels: true" in result.stderr
    assert files == []


def test_staged_channels_without_reports_fail(tmp_path):
    cpp = tmp_path / "conda-bld-output"
    package(cpp, LIBCUDF)
    result, files = run(tmp_path, STAGE, {"rapids-package-name": ""}, staged=True, build_output=cpp)
    assert result.returncode != 0
    assert "reported no" in result.stderr
    assert files == []


def test_a_single_channel_build_still_uses_its_output_directory(tmp_path):
    cpp = tmp_path / "conda-bld-output"
    package(cpp, LIBCUDF)
    (cpp / "linux-64/repodata.json").write_text("{}")
    result, files = run(tmp_path, STAGE, {"rapids-package-name": "x"}, staged=False, build_output=cpp)
    assert result.returncode == 0, result.stderr
    assert files == [LIBCUDF]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        # A reported channel with no packages: part of the row is missing.
        ("empty", "no Conda packages found under"),
        # A channel outside the checkout and the Conda build output.
        ("outside", "outside the workspace and the Conda build output"),
        # A package key that could name another path.
        ("bad-key", "invalid staged channel key"),
        # Two channels holding the same file (or one channel reported twice).
        ("duplicate", "two staged channels would both be"),
        # A reported directory that does not exist.
        ("missing", "is missing"),
    ],
)
def test_a_bad_staged_channel_stages_nothing(tmp_path, cudf_layout, case, message):
    cpp, python, outputs = cudf_layout
    elsewhere = tmp_path / "elsewhere"
    package(elsewhere, PYLIBCUDF)
    (tmp_path / "conda-bld-output-empty").mkdir()
    second = {
        "empty": ("cudf", tmp_path / "conda-bld-output-empty"),
        "outside": ("cudf", elsewhere),
        "bad-key": ("../cudf", python),
        "duplicate": ("cudf", cpp),
        "missing": ("cudf", tmp_path / "conda-bld-output-absent"),
    }[case]
    outputs = {"libcudf_output_dir": str(cpp), f"{second[0]}_output_dir": str(second[1])}
    result, files = run(tmp_path, STAGE, outputs, staged=True, build_output=cpp)
    assert result.returncode != 0
    assert message in result.stderr
    assert files == []


def test_every_conda_python_entrypoint_declares_staged_channels():
    for name in ("", "-ci", "-candidate", "-release"):
        inputs = load(WORKFLOWS / f"conda-python-build{name}.yaml")[True]["workflow_call"]["inputs"]
        assert inputs["staged-channels"] == {
            "required": False,
            "type": "boolean",
            "default": False,
            "description": inputs["staged-channels"]["description"],
        }


def test_the_router_forwards_staged_channels_to_both_routes():
    jobs = load(WORKFLOWS / "conda-python-build.yaml")["jobs"]
    for route in ("ci", "candidate"):
        assert jobs[route]["with"]["staged-channels"] == "${{ inputs.staged-channels }}"


@pytest.mark.parametrize("route", ["-ci", "-candidate"])
@pytest.mark.parametrize("staged", [True, False])
def test_ci_and_candidate_builds_refuse_staged_channels_first(route, staged):
    """Only the release entrypoint collects staged channels; elsewhere one would be dropped, so the job fails."""
    workflow = WORKFLOWS / f"conda-python-build{route}.yaml"
    steps = load(workflow)["jobs"]["build"]["steps"]
    assert steps[0]["name"] == REFUSE
    refuse = steps[0]
    assert refuse["env"] == {"STAGED_CHANNELS": "${{ inputs.staged-channels }}"}
    result = subprocess.run(  # noqa: S603 # nosec B603
        [BASH, "-e", "-c", refuse["run"]],
        env={"PATH": os.environ["PATH"], "STAGED_CHANNELS": "true" if staged else "false"},
        capture_output=True,
        text=True,
        check=False,
    )
    if staged:
        assert result.returncode != 0
        assert "only release builds" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
