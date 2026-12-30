# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The build policy decides, without credentials, what a build may do."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/actions/evaluate-build-policy/evaluate.sh"


def run_policy(tmp_path, values=None, **context):
    output = tmp_path / "github-output"
    output.write_text("")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "BUILD_INPUTS_JSON": json.dumps({"build_type": "branch", **(values or {})}),
        "BUILD_TYPE_OVERRIDE": "",
        "CUSTOM_JOB": "false",
        "VALIDATE_INPUTS": "false",
        "CANDIDATE_DEFAULTS_JSON": "{}",
        "DISPATCH_BUILD_TYPE": "",
        "REF_TYPE": "branch",
        "REF_NAME": "main",
        "REF": "refs/heads/main",
        "HEAD_REF": "",
        **context,
    }
    result = subprocess.run([shutil.which("bash"), str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    return result, dict(line.split("=", 1) for line in output.read_text().splitlines())


def evaluate_policy(tmp_path, values=None, **context):
    result, output = run_policy(tmp_path, values, **context)
    assert result.returncode == 0, result.stderr
    assert set(output.values()) <= {"true", "false"}
    return output


@pytest.mark.parametrize("role", ["", "producer", "release-build"])
def test_a_candidate_may_use_only_a_known_role(tmp_path, role):
    values = {"build_type": "release-candidate", "candidate-role": role, "candidate-producer-repository-id": "42"}
    assert evaluate_policy(tmp_path, values)["run-candidate"] == "true"


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"candidate-role": "admin"}, "must be 'producer' or 'release-build'"),
        ({"candidate-role": "Release-Build"}, "must be 'producer' or 'release-build'"),
        ({"candidate-role": "release-build"}, "requires candidate-producer-repository-id"),
        ({"candidate-role": "release-build", "candidate-producer-repository-id": "0"}, "requires candidate-producer"),
    ],
)
def test_an_unknown_role_or_unnamed_producer_decides_nothing(tmp_path, values, message):
    result, output = run_policy(tmp_path, {"build_type": "release-candidate", **values})
    assert result.returncode != 0
    assert message in result.stderr
    assert output == {}


def test_validation_refuses_an_unknown_build_type_and_candidate_options_on_a_ci_build(tmp_path):
    result, output = run_policy(tmp_path, {"build_type": "weekly"}, VALIDATE_INPUTS="true")
    assert result.returncode != 0 and output == {}
    defaults = json.dumps({"candidate-role": ""})
    result, output = run_policy(
        tmp_path, {"candidate-role": "producer"}, VALIDATE_INPUTS="true", CANDIDATE_DEFAULTS_JSON=defaults
    )
    assert result.returncode != 0 and output == {}
    result, output = run_policy(
        tmp_path, {"candidate-role": ""}, VALIDATE_INPUTS="true", CANDIDATE_DEFAULTS_JSON=defaults
    )
    assert result.returncode == 0 and output["run-ci"] == "true"


@pytest.mark.parametrize(
    "values,context,general,publish",
    [
        ({}, {}, True, True),
        ({"build_type": "release-candidate"}, {}, False, False),
        ({}, {"DISPATCH_BUILD_TYPE": "release-candidate"}, False, False),
        ({}, {"REF_NAME": "release-test-pilot"}, False, False),
        ({}, {"HEAD_REF": "release-test-pilot"}, False, False),
        ({"branch": "release-test-pilot"}, {}, True, False),
        ({"branch": "refs/heads/release-test-pilot"}, {}, True, False),
        # The existing guard treats release-test tags differently from branches.
        ({}, {"REF_NAME": "release-test-pilot", "REF_TYPE": "tag"}, True, True),
        ({"branch": "release-test"}, {}, True, True),
        ({}, {"HEAD_REF": "release-test"}, True, True),
        ({"branch": "feature/release-test-pilot"}, {}, True, True),
        ({"build_type": ""}, {}, True, True),
        ({"build_type": "Release-Candidate"}, {}, False, False),
        ({}, {"DISPATCH_BUILD_TYPE": "RELEASE-CANDIDATE"}, False, False),
        ({}, {"REF_NAME": "Release-Test-pilot"}, False, False),
        ({}, {"HEAD_REF": "Release-Test-pilot"}, False, False),
        ({"branch": "REFS/HEADS/Release-Test-pilot"}, {}, True, False),
    ],
)
def test_credential_and_publication_boundary_cases(tmp_path, values, context, general, publish):
    output = evaluate_policy(tmp_path, values, **context)
    assert output["allow-general-ci"] == str(general).lower()
    assert output["allow-publication"] == str(publish).lower()


@pytest.mark.parametrize("location", ["REF", "HEAD_REF", "branch"])
@pytest.mark.parametrize("prefix", ["", "refs/heads/", "REFS/HEADS/"])
@pytest.mark.parametrize("suffix", ["", "-other"])
def test_publication_canary_exact_matches(tmp_path, location, prefix, suffix):
    ref = prefix + "agent/release-catalog-canary" + suffix
    values = {"branch": ref} if location == "branch" else {}
    context = {} if location == "branch" else {location: ref}
    output = evaluate_policy(tmp_path, values, **context)
    assert output["allow-general-ci"] == "true"
    assert output["allow-publication"] == str(bool(suffix)).lower()


@pytest.mark.parametrize("build_type", ["branch", "release-candidate"])
@pytest.mark.parametrize("event", ["branch", "release-candidate"])
@pytest.mark.parametrize("docs", [True, False])
@pytest.mark.parametrize("script", ["ci/build_docs.sh", "CI/BUILD_DOCS.SH", "ci/build_other.sh"])
def test_custom_documentation_gate_and_exclusive_routing(tmp_path, build_type, event, docs, script):
    values = {"build_type": build_type, "candidate-docs": docs, "script": script}
    output = evaluate_policy(tmp_path, values, CUSTOM_JOB="true", DISPATCH_BUILD_TYPE=event)
    allowed = event != "release-candidate" or script.lower() != "ci/build_docs.sh" or docs
    assert output["run-ci"] == str(allowed and build_type == "branch").lower()
    assert output["run-candidate"] == str(allowed and build_type == "release-candidate").lower()


@pytest.mark.parametrize(
    "field,decision",
    [
        ("candidate-image-train-json", "image-preflight"),
        ("candidate-image-preflight-json", "image-preflight"),
        ("candidate-image-preflight-sha256", "image-preflight"),
        ("candidate-image-consumer-id", "image-preflight"),
        ("cache-paths", "caller-cache"),
        ("cache-key-prefix", "caller-cache"),
        ("cache-key-files", "caller-cache"),
        ("cache-environment", "caller-cache"),
    ],
)
def test_each_optional_field_independently_activates_decision(tmp_path, field, decision):
    assert evaluate_policy(tmp_path, {field: ""})[decision] == "false"
    assert evaluate_policy(tmp_path, {field: "nonempty"})[decision] == "true"
