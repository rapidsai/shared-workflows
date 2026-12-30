# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Conda Python release rows can run on GitHub-hosted runners, and refuse a runner they did not ask for."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/conda-python-build-release.yaml"
BASH = shutil.which("bash")


def job():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["build"]


def step(name):
    [match] = [s for s in job()["steps"] if s.get("name") == name]
    return match


def test_hosted_node_type_maps_each_arch_to_a_github_hosted_label():
    runs_on = job()["runs-on"]
    assert runs_on == (
        "${{ inputs.node_type == 'github-hosted' && (matrix.ARCH == 'amd64' && 'ubuntu-24.04' || "
        "matrix.ARCH == 'arm64' && 'ubuntu-24.04-arm' || format('no-github-hosted-runner-for-{0}', matrix.ARCH)) || "
        "format('linux-{0}-{1}', matrix.ARCH, inputs.node_type) }}"
    )


def test_the_runner_check_runs_before_anything_else():
    assert job()["steps"][0]["name"] == "Require the runner this row asked for"


def test_the_proxy_cache_runs_only_on_self_hosted_runners():
    action = WORKFLOW.parents[1] / "actions/release-row-start/action.yaml"
    [proxy] = [s for s in yaml.safe_load(action.read_text())["runs"]["steps"] if s["name"] == "Setup proxy cache"]
    assert proxy["if"] == "runner.environment == 'self-hosted'"


def run_check(node_type, row_arch, environment, arch):
    script = step("Require the runner this row asked for")["run"]
    env = {
        "PATH": "/usr/bin:/bin",
        "NODE_TYPE": node_type,
        "ROW_ARCH": row_arch,
        "ACTUAL_ENVIRONMENT": environment,
        "ACTUAL_ARCH": arch,
    }
    return subprocess.run(  # noqa: S603 - the workflow's own step script, fixed arguments
        [BASH, "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(
    ("node_type", "row_arch", "environment", "arch"),
    [
        ("github-hosted", "amd64", "github-hosted", "X64"),
        ("github-hosted", "arm64", "github-hosted", "ARM64"),
        ("cpu8", "amd64", "self-hosted", "X64"),
        ("cpu8", "arm64", "self-hosted", "ARM64"),
    ],
)
def test_the_runner_check_accepts_the_runner_the_row_asked_for(node_type, row_arch, environment, arch):
    result = run_check(node_type, row_arch, environment, arch)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("node_type", "row_arch", "environment", "arch", "message"),
    [
        ("github-hosted", "amd64", "self-hosted", "X64", "need a github-hosted X64 runner"),
        ("cpu8", "amd64", "github-hosted", "X64", "need a self-hosted X64 runner"),
        ("github-hosted", "arm64", "github-hosted", "X64", "need a github-hosted ARM64 runner"),
        ("github-hosted", "s390x", "github-hosted", "X64", "is not amd64 or arm64"),
        ("github-hosted", "", "github-hosted", "X64", "is not amd64 or arm64"),
    ],
)
def test_the_runner_check_refuses_any_other_runner(node_type, row_arch, environment, arch, message):
    result = run_check(node_type, row_arch, environment, arch)
    assert result.returncode == 1
    assert message in result.stderr
