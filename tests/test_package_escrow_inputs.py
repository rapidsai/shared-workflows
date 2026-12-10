# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Every workflow that prepares candidate dependencies can serve the package escrow, and passes the train's choice on."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
ESCROW_INPUTS = ("package-escrow-bucket", "package-escrow-region", "package-escrow-snapshot", "package-escrow-channels")


def _dependency_workflows():
    return sorted(
        path for path in WORKFLOWS.glob("*.yaml") if "/release-candidate-dependencies@" in path.read_text()
    )


def _dependency_steps(document):
    for job in document["jobs"].values():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith("rapidsai/shared-actions/release-candidate-dependencies@"):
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


@pytest.mark.parametrize("family", ["conda-cpp-build", "conda-python-build", "wheels-build", "custom-job"])
def test_dispatch_wrappers_forward_the_escrow_inputs_to_candidate_builds_only(family):
    document = yaml.safe_load((WORKFLOWS / f"{family}.yaml").read_text())
    for name in ESCROW_INPUTS:
        assert name in document[True]["workflow_call"]["inputs"]
        assert document["jobs"]["candidate"]["with"][name] == f"${{{{ inputs.{name} }}}}"
        assert name not in document["jobs"]["ci"]["with"]
