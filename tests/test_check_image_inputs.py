# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""A release image job refuses inputs that do not pin what it builds, and any caller but release-tracking."""

import os
import shutil
import subprocess  # nosec B404 - runs a checked-in action step with bash and fixed test inputs
from pathlib import Path

import pytest
import yaml

ACTION = Path(__file__).resolve().parents[1] / ".github/actions/check-image-inputs/action.yaml"
GOOD = {
    "CALLER": "rapidsai/release-tracking",
    "SOURCE_SHA": "b" * 40,
    "TRAIN_SHA256": "c" * 64,
    "RAPIDS_VERSION": "26.12",
    "BUILD_DATETIME": "261208000000",
}


def check(**env):
    [step] = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
    return subprocess.run(  # nosec B603 - checked-in step, test-controlled environment
        [shutil.which("bash"), "-eo", "pipefail", "-c", step["run"]],
        env={"PATH": os.environ["PATH"], **GOOD, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_release_callers_inputs_are_accepted():
    assert check().returncode == 0
    # A workflow that takes no build time leaves the input out.
    default = yaml.safe_load(ACTION.read_text())["inputs"]["build-datetime"]["default"]
    assert check(BUILD_DATETIME=default).returncode == 0


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"CALLER": "someone/else"}, "only release-tracking"),
        ({"CALLER": "rapidsai/release-tracking-fork"}, "only release-tracking"),
        ({"SOURCE_SHA": "main"}, "full commit SHA"),
        ({"SOURCE_SHA": "B" * 40}, "full commit SHA"),
        ({"SOURCE_SHA": "b" * 39}, "full commit SHA"),
        ({"TRAIN_SHA256": "abc"}, "must be a SHA-256"),
        ({"RAPIDS_VERSION": "26.12.01"}, "YY.MM"),
        ({"RAPIDS_VERSION": ""}, "YY.MM"),
        ({"BUILD_DATETIME": "20261208"}, "YYMMDDHHMMSS"),
        ({"BUILD_DATETIME": ""}, "YYMMDDHHMMSS"),
    ],
)
def test_an_input_that_pins_nothing_or_another_caller_is_refused(overrides, message):
    result = check(**overrides)
    assert result.returncode != 0
    assert message in result.stderr
