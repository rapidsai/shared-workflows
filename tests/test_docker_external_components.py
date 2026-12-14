# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Candidate images install a train's external components from their reviewed release only.

rapids-logger and rapids-cli release on their own schedule; a train records them as external components (reviewed
exact version, published Conda channel) and never builds them. The image must therefore reach that channel after
the candidate channel and conda-forge. Image builds cannot reach the runner's package escrow, so the installed
environment is checked instead: an external package must come from its channel at its reviewed version.
"""

import importlib.util
from pathlib import Path

import pytest

HELPERS = Path(__file__).resolve().parents[1] / "ci/docker-images"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


candidate = load("candidate_containers_external", HELPERS / "candidate_containers.py")
verifier = load("verify_candidate_environment_external", HELPERS / "verify-candidate-environment.py")

CLI = {"version": "0.2.0", "conda_channel": "rapidsai", "conda_packages": ["rapids-cli"], "wheel_packages": []}
TRAIN = {"external_components": {"rapids-cli": CLI}}


def test_external_packages_and_channels_come_from_the_train():
    assert candidate.external_conda_packages(TRAIN) == {"rapids-cli": {"version": "0.2.0", "channel": "rapidsai"}}
    assert candidate.external_conda_channels(TRAIN) == ("rapidsai",)
    assert candidate.external_conda_packages({}) == {}
    assert candidate.external_conda_channels({}) == ()


@pytest.mark.parametrize(
    "train",
    [
        {"external_components": {"rapids-cli": {**CLI, "conda_channel": "rapidsai-nightly"}}},
        {"external_components": {"rapids-cli": {**CLI, "version": "0.2.*"}}},
        {"external_components": ["rapids-cli"]},
    ],
)
def test_an_unreviewed_external_component_is_refused(train):
    with pytest.raises(ValueError, match="external component"):
        candidate.external_conda_channels(train)


def test_condarc_adds_external_channels_after_conda_forge():
    assert candidate.candidate_condarc(()) == (
        "auto_update_conda: false\nchannel_priority: strict\nchannels:\n  - file:///candidate-channel\n  - conda-forge\n"
    )
    assert candidate.candidate_condarc(("rapidsai",)).endswith("  - conda-forge\n  - rapidsai\n")


def test_aggregate_build_reads_external_channels_after_conda_forge():
    text = candidate.aggregate_dockerfile("25.3.1-0", "26.12.00", "13.4.3", "202612110100", "amd64", ("rapidsai",))

    assert "--channel /channel --channel conda-forge --channel rapidsai " in text
    with pytest.raises(ValueError, match="external component"):
        candidate.aggregate_dockerfile("25.3.1-0", "26.12.00", "13.4.3", "202612110100", "amd64", ("rapidsai;rm",))


def test_receipts_record_external_packages_only_when_the_train_has_them(tmp_path):
    (tmp_path / "noarch").mkdir()
    (tmp_path / "noarch/repodata.json").write_text('{"packages": {}, "packages.conda": {}}')

    with_external = candidate.package_receipts(tmp_path, set(), ["rapids"], {"rapids-cli": CLI | {"channel": "x"}})
    without = candidate.package_receipts(tmp_path, set(), ["rapids"])

    assert with_external["external"] == {"rapids-cli": CLI | {"channel": "x"}}
    assert "external" not in without


RECEIPTS = {
    "required": ["rapids", "rapids-cli"],
    "owned_names": ["rapids"],
    "packages": {"noarch/rapids-1.conda": {"name": "rapids", "sha256": "6" * 64}},
    "external": {"rapids-cli": {"version": "0.2.0", "channel": "rapidsai"}},
}
RAPIDS = {"name": "rapids", "url": "file:///candidate-channel/noarch/rapids-1.conda", "sha256": "6" * 64}


def cli(version="0.2.0", channel="rapidsai"):
    return {
        "name": "rapids-cli",
        "version": version,
        "url": f"https://conda.anaconda.org/{channel}/noarch/rapids-cli-{version}-pyhd8ed1ab_0.conda",
        "sha256": "7" * 64,
    }


def test_an_external_package_from_its_reviewed_release_passes():
    verifier.verify_environment(RECEIPTS, [RAPIDS, cli()])


@pytest.mark.parametrize(
    "record",
    [
        cli(version="0.1.3"),
        cli(channel="rapidsai-nightly"),
        cli(channel="conda-forge"),
        {**cli(), "url": "file:///elsewhere/noarch/rapids-cli-0.2.0.conda"},
    ],
)
def test_an_external_package_from_elsewhere_or_another_version_is_refused(record):
    with pytest.raises(ValueError, match="external component"):
        verifier.verify_environment(RECEIPTS, [RAPIDS, record])
