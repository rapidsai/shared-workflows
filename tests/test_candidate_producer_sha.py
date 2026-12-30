# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""A train-generated build names the producer commit it checked out, not the calling repository's commit."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yaml"))
DEPENDENCIES = "rapidsai/shared-actions/release-candidate-dependencies@"


def dependency_steps():
    for path in WORKFLOWS:
        document = yaml.safe_load(path.read_text())
        for job_name, job in (document.get("jobs") or {}).items():
            steps = job.get("steps") or []
            for index, step in enumerate(steps):
                if str(step.get("uses", "")).startswith(DEPENDENCIES):
                    yield pytest.param(path.name, steps, index, id=f"{path.name}:{job_name}:{index}")


STEPS = list(dependency_steps())


def test_dependency_steps_exist():
    # Guard against the parametrized test silently covering nothing.
    assert len(STEPS) >= 2


@pytest.mark.parametrize(("workflow", "steps", "index"), STEPS)
def test_named_producer_also_names_its_commit(workflow, steps, index):
    inputs = steps[index]["with"]
    if workflow in ("ci-images-build-release.yaml", "ci-images-index-release.yaml"):
        # These entrypoints only ever build or index ci-imgs, at the commit the train names.
        assert inputs["producer-repository"] == "rapidsai/ci-imgs"
        assert inputs["producer-sha"] == "${{ inputs.sha }}"
        return
    if workflow == "docker-images-build-release.yaml":
        # Likewise: only rapidsai/docker, at the commit the train names.
        assert inputs["producer-repository"] == "rapidsai/docker"
        assert inputs["producer-sha"] == "${{ inputs.sha }}"
        return
    raise AssertionError(f"{workflow} is not a known release entrypoint")
