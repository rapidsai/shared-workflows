# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Calls of this repository's own actions, which actionlint cannot resolve, and the pins they share."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RELEASE = sorted(
    {*ROOT.glob(".github/workflows/*-release.yaml"), ROOT / ".github/workflows/release-sccache-check.yaml"}
)
LOCAL = "$/.github/actions/"


def action_file(uses):
    return ROOT / uses.removeprefix("$/") / "action.yaml"


def steps(path):
    document = yaml.safe_load(path.read_text())
    jobs = document["jobs"].values() if "jobs" in document else [document["runs"]]
    return [step for job in jobs for step in job.get("steps", [])]


def release_files():
    """The release workflows and every local action they reach."""
    found, pending = [], list(RELEASE)
    while pending:
        path = pending.pop()
        if path not in found:
            found.append(path)
            pending += [action_file(step["uses"]) for step in steps(path) if step.get("uses", "").startswith(LOCAL)]
    return found


CALLS = [
    pytest.param(step, id=f"{path.relative_to(ROOT / '.github')}:{step.get('name')}")
    for path in release_files()
    for step in steps(path)
    if step.get("uses", "").startswith(LOCAL)
]


@pytest.mark.parametrize("step", CALLS)
def test_a_local_action_gets_every_input_it_requires_and_no_other(step):
    declared = yaml.safe_load(action_file(step["uses"]).read_text()).get("inputs") or {}
    given = set(step.get("with") or {})
    assert given <= set(declared)
    assert {name for name, spec in declared.items() if spec.get("required")} <= given


def test_every_other_action_is_pinned_by_full_commit_sha():
    for path in release_files():
        for step in steps(path):
            uses = step.get("uses", LOCAL)
            assert uses.startswith(LOCAL) or re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), f"{path.name}: {uses}"


def test_a_release_uses_one_shared_actions_commit():
    pins = {
        pin
        for path in release_files()
        for pin in re.findall(r"uses: rapidsai/shared-actions/\S+@(\S+)", path.read_text())
    }
    assert len(pins) == 1
    assert re.fullmatch(r"[0-9a-f]{40}", pins.pop())
