# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""rapidsai/ci-imgs' candidate images publish one OCI index per variant, as docker's images do.

The 26.12 candidate build 50839391353 failed image provenance: "docker.io/rapidsai/ci-conda
26.12-cuda12.9.2-rockylinux8-py3.12 has per-arch images but no index". ci-images-index-release.yaml runs after the
early ci-imgs check, takes both architectures' images from its image map (built in this run or reused from an earlier
one), pushes one index of exactly those two manifests and records it under the identity the train freezes for it:
the variant's tag with no architecture, platform ``linux/amd64+linux/arm64``.
"""

import hashlib
import json
import os
import re
import subprocess  # nosec B404
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ci-images-index-release.yaml"
MATRIX_SCRIPT = ROOT / "ci/ci-images/index-matrix.sh"
ASSEMBLE_SCRIPT = ROOT / "ci/ci-images/assemble-index.sh"
TRAIN = "a" * 64
VERSION = "26.12"
VARIANT = "26.12-cuda12.9.2-rockylinux8-py3.12"
SHA40 = re.compile(r"^[0-9a-f]{40}$")


def row(repo, arch, cuda="12.9.2", python="3.12", linux="rockylinux8", **changes):
    value = {
        "CUDA_VER": cuda,
        "PYTHON_VER": python,
        "LINUX_VER": linux,
        "IMAGE_REPO": repo,
        "DOCKERFILE": f"{repo}.Dockerfile",
        "DOCKER_TARGET": "",
        "IMAGE_NAME": f"rapidsai/{repo}:{VERSION}-cuda{cuda}-{linux}-py{python}",
        "ARCH": arch,
    }
    value.update(changes)
    return value


FULL = [
    row(repo, arch, cuda)
    for repo in ("ci-conda", "ci-wheel")
    for cuda in ("12.9.2", "13.4.3")
    for arch in ("amd64", "arm64")
]


def run_matrix(rows, version=VERSION):
    env = {
        "PATH": os.environ["PATH"],
        "FULL_MATRIX": json.dumps({"include": rows}),
        "RAPIDS_VERSION_MAJOR_MINOR": version,
    }
    return subprocess.run(["/bin/bash", str(MATRIX_SCRIPT)], env=env, capture_output=True, text=True, check=False)  # noqa: S603 # nosec B603


# ------------------------------------------------------------------------------------------------ the matrix


def test_one_index_row_per_variant_of_the_full_image_matrix():
    result = run_matrix(FULL)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "include": [
            {
                "IMAGE_REPO": repo,
                "VARIANT": f"{VERSION}-cuda{cuda}-rockylinux8-py3.12",
                "CUDA_VER": cuda,
                "PYTHON_VER": "3.12",
                "ARTIFACT": f"ci-images-index-{repo}-26_12-cuda{cuda.replace('.', '_')}-rockylinux8-py3_12",
            }
            for repo in ("ci-conda", "ci-wheel")
            for cuda in ("12.9.2", "13.4.3")
        ]
    }


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([row("ci-conda", "amd64")], "both amd64 and arm64"),
        ([row("ci-conda", "amd64"), row("ci-conda", "amd64")], "both amd64 and arm64"),
        ([row("ci-conda", "amd64"), row("ci-conda", "arm64"), row("ci-conda", "s390x")], "unexpected architecture"),
        ([row("citestwheel", "amd64"), row("citestwheel", "arm64")], "unexpected image"),
        (
            [
                row("ci-conda", a, IMAGE_NAME="rapidsai/ci-wheel:26.12-cuda12.9.2-rockylinux8-py3.12")
                for a in ("amd64", "arm64")
            ],
            "unexpected image",
        ),
        (
            [
                row("ci-conda", a, IMAGE_NAME="rapidsai/ci-conda:26.10-cuda12.9.2-rockylinux8-py3.12")
                for a in ("amd64", "arm64")
            ],
            "unexpected image",
        ),
        (
            [row("ci-conda", a, IMAGE_NAME="rapidsai/ci-conda:26.12-x/../y") for a in ("amd64", "arm64")],
            "unexpected image",
        ),
        ([row("ci-conda", "amd64"), row("ci-conda", "arm64", CUDA_VER="13.4.3")], "disagree"),
        ([], "no image rows"),
    ],
)
def test_a_matrix_that_cannot_name_whole_variants_is_refused(rows, message):
    result = run_matrix(rows)
    assert result.returncode != 0
    assert message in result.stderr
    assert result.stdout == ""


# ------------------------------------------------------------------------------------------------ the index

AMD = (
    b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"sha256:'
    + b"1" * 64
    + b'"},"layers":[]}'
)
ARM = (
    b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"digest":"sha256:'
    + b"2" * 64
    + b'"},"layers":[]}'
)


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def index_bytes(members, media="application/vnd.oci.image.index.v1+json"):
    manifests = [
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": digest,
            "size": size,
            "platform": {"architecture": arch, "os": "linux"},
        }
        for digest, size, arch in members
    ]
    return json.dumps({"schemaVersion": 2, "mediaType": media, "manifests": manifests}).encode()


GOOD_INDEX = index_bytes([(sha(AMD), len(AMD), "amd64"), (sha(ARM), len(ARM), "arm64")])
REPOSITORY = "ghcr.io/rapidsai/release-candidates/ci-conda"
INDEX_TAG = f"{TRAIN}-{VARIANT}"
FAKE_DOCKER = """#!{python}
import os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
registry = pathlib.Path(os.environ["REGISTRY"])
if args[:3] == ["buildx", "imagetools", "create"]:
    sys.exit(int(os.environ.get("CREATE_STATUS", "0")))
if args[:3] == ["buildx", "imagetools", "inspect"] and args[-1] == "--raw":
    ref = args[3]
    key = ref.split("@", 1)[1].replace(":", "-") if "@" in ref else "tag-" + ref.rsplit(":", 1)[1]
    path = registry / key
    misses = registry.parent / ("misses-" + key)
    if misses.exists() and int(misses.read_text()) > 0:
        misses.write_text(str(int(misses.read_text()) - 1))
        sys.stderr.write("ERROR: " + ref + ": not found\\n")
        sys.exit(1)
    if not path.exists():
        sys.stderr.write("not found: " + ref + "\\n")
        sys.exit(1)
    sys.stdout.buffer.write(path.read_bytes())
    sys.exit(0)
sys.exit(2)
"""
FAKE_SLEEP = """#!/bin/sh
echo "sleep $*" >> "$DOCKER_LOG"
"""


def image_map(amd=None, arm=None, **extra):
    value = {
        f"ci-conda:{VARIANT}-amd64": f"{REPOSITORY}@{sha(AMD) if amd is None else amd}",
        f"ci-conda:{VARIANT}-arm64": f"{REPOSITORY}@{sha(ARM) if arm is None else arm}",
        # Other variants' images are in the map too and are not this index's business.
        "ci-wheel:26.12-cuda13.4.3-rockylinux8-py3.12-amd64": "ghcr.io/rapidsai/release-candidates/ci-wheel@sha256:"
        + "9" * 64,
    }
    value.update(extra)
    return {key: item for key, item in value.items() if item is not None}


def run_index(tmp_path, *, mapping=None, registry=None, create_status="0", misses=None, **overrides):
    registry = (
        {sha(AMD): AMD, sha(ARM): ARM, sha(GOOD_INDEX): GOOD_INDEX, "tag": GOOD_INDEX} if registry is None else registry
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER.format(python=sys.executable))
    (bin_dir / "docker").chmod(0o755)
    (bin_dir / "sleep").write_text(FAKE_SLEEP)
    (bin_dir / "sleep").chmod(0o755)
    directory = tmp_path / "registry"
    directory.mkdir()
    for key, count in (misses or {}).items():
        name = "tag-" + INDEX_TAG if key == "tag" else key.replace(":", "-")
        (tmp_path / f"misses-{name}").write_text(str(count))
    for key, data in registry.items():
        name = "tag-" + INDEX_TAG if key == "tag" else key.replace(":", "-")
        (directory / name).write_bytes(data)
    work = tmp_path / "work"
    work.mkdir()
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DOCKER_LOG": str(tmp_path / "docker-log"),
        "REGISTRY": str(directory),
        "CREATE_STATUS": create_status,
        "RUNNER_TEMP": str(tmp_path),
        "IMAGE_REPO": "ci-conda",
        "VARIANT": VARIANT,
        "IMAGE_MAP": json.dumps(image_map() if mapping is None else mapping),
        "TRAIN_SHA256": TRAIN,
        "RAPIDS_VERSION_MAJOR_MINOR": VERSION,
    }
    env.update(overrides)
    result = subprocess.run(  # noqa: S603 # nosec B603
        ["/bin/bash", str(ASSEMBLE_SCRIPT)], env=env, cwd=work, capture_output=True, text=True, check=False
    )
    log = (tmp_path / "docker-log").read_text().splitlines() if (tmp_path / "docker-log").exists() else []
    return result, work / ".release-candidate-artifacts" / "container", log


def creates(log):
    return [line for line in log if " create " in f" {line} "]


def test_the_index_is_pushed_from_exactly_the_mapped_images_and_recorded_under_the_frozen_identity(tmp_path):
    result, directory, log = run_index(tmp_path)
    assert result.returncode == 0, result.stderr
    [create] = creates(log)
    assert create.split() == [
        "buildx",
        "imagetools",
        "create",
        "--tag",
        f"{REPOSITORY}:{INDEX_TAG}",
        f"{REPOSITORY}@{sha(AMD)}",
        f"{REPOSITORY}@{sha(ARM)}",
    ]
    # Both members are read by digest before anything is pushed, and the index is read back by its own digest.
    assert log.index(f"buildx imagetools inspect {REPOSITORY}@{sha(ARM)} --raw") < log.index(create)
    assert f"buildx imagetools inspect {REPOSITORY}@{sha(GOOD_INDEX)} --raw" in log
    name = f"index-ci-conda-{VARIANT}.oci-index.json"
    assert json.loads((directory / name).read_text()) == {
        "schema_version": 1,
        "registry": "ghcr.io",
        "repository": "rapidsai/release-candidates/ci-conda",
        "digest": sha(GOOD_INDEX),
        "media_type": "application/vnd.oci.image.index.v1+json",
        "size": len(GOOD_INDEX),
        "members": [
            {"digest": sha(AMD), "platform": "linux/amd64", "size": len(AMD)},
            {"digest": sha(ARM), "platform": "linux/arm64", "size": len(ARM)},
        ],
    }
    assert json.loads((directory / "package-identity.json").read_text()) == {
        "ecosystem": "container",
        "name": "docker.io/rapidsai/ci-conda",
        "version": VERSION,
        "build": VARIANT,
        "platform": "linux/amd64+linux/arm64",
    }
    assert sorted(path.name for path in directory.iterdir()) == [name, "package-identity.json"]


@pytest.mark.parametrize("key", ["tag", sha(GOOD_INDEX)])
def test_an_index_ghcr_does_not_serve_yet_is_read_again_until_it_does(tmp_path, key):
    result, directory, log = run_index(tmp_path, misses={key: 3})
    assert result.returncode == 0, result.stderr
    assert [line for line in log if line.startswith("sleep ")] == ["sleep 2", "sleep 4", "sleep 8"]
    assert len(creates(log)) == 1, "the index is pushed once"
    assert (directory / f"index-ci-conda-{VARIANT}.oci-index.json").exists()


@pytest.mark.parametrize("key", ["tag", sha(GOOD_INDEX)])
def test_an_index_ghcr_never_serves_fails_after_bounded_reads_and_records_nothing(tmp_path, key):
    result, directory, log = run_index(tmp_path, misses={key: 100})
    assert result.returncode != 0
    assert "GHCR does not serve" in result.stderr
    assert [line for line in log if line.startswith("sleep ")] == [
        "sleep 2",
        "sleep 4",
        "sleep 8",
        "sleep 16",
        "sleep 30",
    ]
    assert len(creates(log)) == 1, "the index is never pushed again"
    assert not directory.exists() or not list(directory.iterdir())


def assert_refused_before_any_side_effect(result, directory, log):
    assert result.returncode != 0
    assert not directory.exists() or not list(directory.iterdir())
    assert not creates(log), "an index was pushed"


@pytest.mark.parametrize(
    "mapping",
    [
        image_map(amd=None, arm=None, **{f"ci-conda:{VARIANT}-arm64": None}),
        image_map(**{f"ci-conda:{VARIANT}-amd64": f"ghcr.io/rapidsai/release-candidates/ci-wheel@{sha(AMD)}"}),
        image_map(**{f"ci-conda:{VARIANT}-amd64": f"docker.io/rapidsai/ci-conda@{sha(AMD)}"}),
        image_map(**{f"ci-conda:{VARIANT}-amd64": f"{REPOSITORY}:latest"}),
        image_map(**{f"ci-conda:{VARIANT}-amd64": f"{REPOSITORY}@sha256:abc"}),
        image_map(arm=sha(AMD)),
    ],
    ids=["missing arch", "other family", "other registry", "a tag", "short digest", "same image twice"],
)
def test_a_map_that_does_not_name_this_variants_two_images_pushes_nothing(tmp_path, mapping):
    result, directory, log = run_index(tmp_path, mapping=mapping)
    assert_refused_before_any_side_effect(result, directory, log)


@pytest.mark.parametrize(
    "registry",
    [{sha(AMD): AMD}, {sha(AMD): AMD, sha(ARM): ARM + b" "}, {sha(AMD): AMD, sha(ARM): GOOD_INDEX}],
    ids=["member not served", "member bytes differ", "member is not an image manifest"],
)
def test_a_member_ghcr_does_not_serve_as_that_image_pushes_nothing(tmp_path, registry):
    if registry.get(sha(ARM)) == GOOD_INDEX:
        mapping = image_map(arm=sha(GOOD_INDEX))
        registry = {sha(AMD): AMD, sha(GOOD_INDEX): GOOD_INDEX}
    else:
        mapping = None
    result, directory, log = run_index(tmp_path, mapping=mapping, registry=registry)
    assert_refused_before_any_side_effect(result, directory, log)


@pytest.mark.parametrize(
    "overrides",
    [
        {"IMAGE_REPO": "citestwheel"},
        {"IMAGE_REPO": "../ci-conda"},
        {"VARIANT": "26.10-cuda12.9.2-rockylinux8-py3.12"},
        {"VARIANT": "26.12-x/../y"},
        {"VARIANT": f"{VARIANT}-amd64"},
        {"TRAIN_SHA256": "abc"},
        {"RAPIDS_VERSION_MAJOR_MINOR": "26"},
        {"IMAGE_MAP": "not json"},
    ],
)
def test_unexpected_inputs_push_nothing(tmp_path, overrides):
    result, directory, log = run_index(tmp_path, **overrides)
    assert_refused_before_any_side_effect(result, directory, log)


@pytest.mark.parametrize(
    "index",
    [
        index_bytes([(sha(AMD), len(AMD), "amd64")]),
        index_bytes([(sha(AMD), len(AMD), "amd64"), (sha(AMD), len(AMD), "arm64")]),
        index_bytes(
            [(sha(AMD), len(AMD), "amd64"), (sha(ARM), len(ARM), "arm64")],
            media="application/vnd.docker.distribution.manifest.list.v2+json",
        ),
        index_bytes([(sha(AMD), len(AMD), "amd64"), (sha(ARM), len(ARM), "arm64"), (sha(ARM), len(ARM), "riscv64")]),
    ],
    ids=["one member", "wrong member", "docker list", "extra platform"],
)
def test_an_index_that_is_not_exactly_the_two_members_writes_no_record(tmp_path, index):
    result, directory, log = run_index(
        tmp_path, registry={sha(AMD): AMD, sha(ARM): ARM, sha(index): index, "tag": index}
    )
    assert result.returncode != 0
    assert len(creates(log)) == 1
    assert not directory.exists() or not list(directory.iterdir())


def test_a_failed_create_records_nothing(tmp_path):
    result, directory, _ = run_index(tmp_path, create_status="1")
    assert result.returncode != 0
    assert not directory.exists() or not list(directory.iterdir())


# --------------------------------------------------------------------------------------------- the workflow


def document():
    return yaml.safe_load(WORKFLOW.read_text())


def test_the_workflow_is_a_reusable_entrypoint_with_required_frozen_inputs_and_no_defaults():
    inputs = document()[True]["workflow_call"]["inputs"]
    assert set(inputs) == {
        "full-matrix",
        "image-map",
        "sha",
        "train-sha256",
        "rapids-version",
    }
    assert all(spec["required"] and "default" not in spec for spec in inputs.values())
    assert document()["permissions"] == {}


def test_plan_then_one_hosted_index_job_per_variant_that_alone_may_write_packages():
    jobs = document()["jobs"]
    assert list(jobs) == ["plan", "index"]
    assert jobs["plan"]["runs-on"] == jobs["index"]["runs-on"] == "ubuntu-latest"
    assert jobs["plan"]["permissions"] == {"contents": "read"}
    assert jobs["index"]["permissions"] == {"contents": "read", "id-token": "write", "packages": "write"}
    assert jobs["index"]["needs"] == ["plan"]
    assert jobs["index"]["strategy"]["matrix"] == "${{ fromJSON(needs.plan.outputs.index-matrix) }}"
    assert jobs["index"]["strategy"]["fail-fast"] is False


def test_the_index_job_checks_the_train_then_assembles_then_publishes_under_the_ci_images_unit():
    steps = document()["jobs"]["index"]["steps"]
    names = [item.get("name", item.get("uses", "")) for item in steps]
    order = [
        "Check the caller's inputs",
        "Check this variant against the frozen train",
        "Log in to GHCR for candidate images",
        "Assemble the OCI index from the two mapped images",
        "Read the frozen train's inputs",
        "Publish run-bound private index catalog",
    ]
    assert [name for name in names if name in order] == order
    assemble = next(item for item in steps if item.get("name") == order[3])
    assert assemble["run"].strip() == "shared-workflows/ci/ci-images/assemble-index.sh"
    setup = next(item for item in steps if item.get("name") == order[4])
    assert setup["with"]["train-inputs-only"] == "true"
    assert setup["with"]["producer-repository"] == "rapidsai/ci-imgs"
    assert setup["with"]["unit-id"] == "container:ci-images"
    publish = next(item for item in steps if item.get("name") == order[5])
    config = json.loads(publish["with"]["config"])
    assert config["release_catalog_key"] == "container:ci-images"
    assert config["artifacts"] == [{"path": "*.oci-index.json", "package_identity_file": "package-identity.json"}]
    assert publish["with"]["producer-repository"] == "rapidsai/ci-imgs"
    assert publish["with"]["source-artifact-name"] == "${{ matrix.ARTIFACT }}"


def test_every_action_is_pinned_by_full_commit_sha():
    for body in document()["jobs"].values():
        for item in body["steps"]:
            if "uses" in item and not item["uses"].startswith("$/"):  # a local action of this same commit
                assert SHA40.match(item["uses"].rsplit("@", 1)[1]), item["uses"]
