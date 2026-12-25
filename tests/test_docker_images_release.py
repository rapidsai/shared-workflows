# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""rapidsai/docker's base and notebooks images build from the frozen train and publish as one OCI index per variant.

Each row builds one architecture of one CUDA major on a native runner, FROM the private candidate conda channel: base,
then notebooks on that same base in the same builder, pushing both images to private GHCR by digest. The `index` job runs only when both architectures of a variant succeeded, assembles one OCI
index from exactly those two manifests, reads it back by digest and records it. Build names are the ones the train
freeze emits: `<YY.MM>-cuda<major>[-<arch>]`, with the index identity `linux/amd64+linux/arm64`.
"""

import hashlib
import importlib.util
import json
import os
import re
import stat
import subprocess  # nosec B404
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/docker-images-build-release.yaml"
HELPERS = ROOT / "ci/docker-images"
TRAIN = "a" * 64
SOURCE = "b" * 40
VERSION = "26.12"
SHA40 = re.compile(r"^[0-9a-f]{40}$")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


candidate = load("candidate_containers", HELPERS / "candidate_containers.py")
verifier = load("verify_candidate_environment", HELPERS / "verify-candidate-environment.py")


def document():
    return yaml.safe_load(WORKFLOW.read_text())


def job(name):
    return document()["jobs"][name]


def step(job_name, name):
    steps = job(job_name)["steps"]
    matches = [s for s in steps if s.get("name") == name or s.get("id") == name]
    assert len(matches) == 1, name
    return steps.index(matches[0]), matches[0]


def all_steps():
    for job_name, body in document()["jobs"].items():
        for item in body["steps"]:
            yield job_name, item


def run_step(job_name, name, tmp_path, env, cwd=None):
    """Run one checked-in workflow step with bash, as the runner does, with a test-controlled environment."""
    _, definition = step(job_name, name)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    if not (workspace / "shared-workflows").exists():
        (workspace / "shared-workflows").symlink_to(ROOT)
    output = tmp_path / "github-output"
    base = {
        **os.environ,
        **{key: str(value) for key, value in definition.get("env", {}).items() if "${{" not in str(value)},
        "GITHUB_OUTPUT": str(output),
        "GITHUB_WORKSPACE": str(workspace),
        "RUNNER_TEMP": str(tmp_path),
    }
    base.update(env)
    result = subprocess.run(  # noqa: S603 # nosec B603
        ["/bin/bash", "-e", "-c", definition["run"]],
        env=base,
        cwd=cwd or workspace,
        capture_output=True,
        text=True,
        check=False,
    )
    lines = output.read_text().splitlines() if output.exists() else []
    return result, dict(line.split("=", 1) for line in lines)


# ---------------------------------------------------------------------------------------------- structure


def test_every_action_is_pinned_by_full_commit_sha_never_a_tag():
    uses = [s["uses"] for _, s in all_steps() if "uses" in s]
    assert uses
    for reference in uses:
        assert not reference.startswith("./"), reference
        assert SHA40.match(reference.rsplit("@", 1)[1]), reference


def test_the_shared_actions_revision_env_names_the_sha_the_action_is_pinned_to():
    for _, s in all_steps():
        if str(s.get("uses", "")).startswith("rapidsai/shared-actions/release-candidate-dependencies@"):
            assert s["env"]["RELEASE_CANDIDATE_SHARED_ACTIONS_REVISION"] == s["uses"].rsplit("@", 1)[1]
            assert s["env"]["RELEASE_CANDIDATE_SHARED_ACTIONS_REPOSITORY"] == "rapidsai/shared-actions"


REUSE_ACTIONS_SHA = "e71d3d08ad8cfb0f08bd6ea16016eab399dca1b0"


def test_every_shared_actions_step_uses_the_revision_that_keys_docker_rows():
    shas = {
        s["uses"].rsplit("@", 1)[1]
        for _, s in all_steps()
        if str(s.get("uses", "")).startswith("rapidsai/shared-actions/")
    }
    assert shas == {REUSE_ACTIONS_SHA}


def test_every_shared_actions_pin_names_its_readable_ref_in_a_comment():
    text = WORKFLOW.read_text()
    pins = re.findall(r"uses: rapidsai/shared-actions/\S+@[0-9a-f]{40}.*", text)
    assert len(pins) == 5
    assert all(pin.endswith(" # claude/ucxx-wheel-full-version") for pin in pins), pins


def test_every_checkout_that_names_a_ref_names_a_commit_the_caller_pinned():
    refs = {}
    for job_name, s in all_steps():
        if str(s.get("uses", "")).startswith("actions/checkout@"):
            assert s["with"]["persist-credentials"] is False
            refs.setdefault(job_name, []).append((s["with"].get("repository"), s["with"].get("ref")))
    for job_name in ("build", "multiarch-manifest"):
        assert ("rapidsai/docker", "${{ inputs.sha }}") in refs[job_name]
        assert ("${{ job.workflow_repository }}", "${{ job.workflow_sha }}") in refs[job_name]


def test_jobs_are_plan_then_per_arch_build_then_multiarch_manifest():
    assert list(document()["jobs"]) == ["plan", "build", "multiarch-manifest"]
    assert document()["permissions"] == {}


def test_the_index_runs_only_after_both_architectures_of_every_variant_succeeded():
    index = job("multiarch-manifest")
    assert sorted(index["needs"]) == ["build", "plan"]
    # No condition may let the index run after a failed, skipped or cancelled build row.
    assert "if" not in index
    text = WORKFLOW.read_text()
    for forbidden in ("always()", "failure()", "cancelled()", "continue-on-error", "!cancelled"):
        assert forbidden not in text, forbidden
    # One index row per variant; each row's records come only from that variant's two build artifacts.
    assert index["strategy"]["matrix"] == "${{ fromJSON(needs.plan.outputs.index-matrix) }}"
    assert index["strategy"]["fail-fast"] is False


def test_only_build_and_index_may_write_packages_and_the_plan_job_gets_no_token_scope():
    assert job("plan")["permissions"] == {"contents": "read"}
    for name in ("build", "multiarch-manifest"):
        assert job(name)["permissions"] == {"contents": "read", "id-token": "write", "packages": "write"}


def test_build_rows_run_natively_per_architecture_over_the_callers_matrix():
    build = job("build")
    assert build["strategy"]["matrix"] == "${{ fromJSON(inputs.candidate-matrix) }}"
    assert build["runs-on"] == "linux-${{ matrix.ARCH }}-cpu4"


def test_only_the_image_builds_wait_for_self_hosted_runners():
    # plan and multiarch-manifest run for seconds, so most of their time on a self-hosted runner was its queue and
    # start-up. The builds stay self-hosted: a private repository's GitHub-hosted runner has 2 CPUs and 14 GB of disk.
    assert job("plan")["runs-on"] == "ubuntu-latest"
    assert job("multiarch-manifest")["runs-on"] == "ubuntu-latest"
    assert job("build")["runs-on"].startswith("linux-")


# Files only NVIDIA's self-hosted runner images carry. Release run 50226413380's manifest jobs failed on ubuntu-latest
# at setup-buildx-action: "config file /etc/buildkit/buildkitd.toml not found".
SELF_HOSTED_ONLY_PATHS = ("/etc/buildkit/",)


def test_no_hosted_release_job_reads_a_self_hosted_runner_file():
    hosted = []
    for path in sorted((ROOT / ".github/workflows").glob("*.yaml")):
        for name, body in (yaml.safe_load(path.read_text()).get("jobs") or {}).items():
            if "ubuntu-" in str(body.get("runs-on", "")):
                hosted.append(f"{path.name}:{name}")
                text = yaml.safe_dump(body)
                for marker in SELF_HOSTED_ONLY_PATHS:
                    assert marker not in text, f"{path.name}:{name} reads {marker}"
    assert "docker-images-build-release.yaml:multiarch-manifest" in hosted


def test_the_manifest_job_uses_imagetools_without_a_buildkit_builder():
    # imagetools inspect and create talk to the registry directly; the hosted image ships buildx, and no BuildKit
    # builder (or its NVIDIA mirror config) is needed to assemble an index.
    steps = job("multiarch-manifest")["steps"]
    assert not any("setup-buildx-action" in str(step.get("uses", "")) for step in steps)
    assert not any("docker context create" in str(step.get("run", "")) for step in steps)
    assert "docker buildx imagetools create" in yaml.safe_dump(steps)


def test_the_caller_must_supply_the_frozen_identity_and_no_input_has_a_default():
    inputs = document()[True]["workflow_call"]["inputs"]
    assert set(inputs) == {
        "candidate-matrix",
        "candidate-row-identity",
        "sha",
        "candidate-train-sha256",
        "package-escrow-bucket",
        "package-escrow-region",
        "package-escrow-snapshot",
        "package-escrow-channels",
        "rapids-version",
        "build-datetime",
    }
    for name, spec in inputs.items():
        assert spec["required"] is True, name
        assert "default" not in spec, name


@pytest.mark.parametrize("job_name", ["plan", "build", "multiarch-manifest"])
@pytest.mark.parametrize(
    "overrides",
    [
        {"CALLER": "someone/else"},
        {"CALLER": "rapidsai/release-tracking-fork"},
        {"SOURCE_SHA": "main"},
        {"SOURCE_SHA": "B" * 40},
        {"SOURCE_SHA": SOURCE[:39]},
        {"TRAIN_SHA256": "abc"},
        {"RAPIDS_VERSION_MAJOR_MINOR": "26.12.01"},
        {"RAPIDS_VERSION_MAJOR_MINOR": ""},
        {"BUILD_DATETIME": "20261208"},
        {"BUILD_DATETIME": ""},
    ],
)
def test_unfrozen_or_unpinned_caller_inputs_are_refused(tmp_path, job_name, overrides):
    env = {
        "CALLER": "rapidsai/release-tracking",
        "SOURCE_SHA": SOURCE,
        "TRAIN_SHA256": TRAIN,
        "RAPIDS_VERSION_MAJOR_MINOR": VERSION,
        "BUILD_DATETIME": "261208000000",
    }
    ok, _ = run_step(job_name, "Check the caller's inputs", tmp_path, env)
    assert ok.returncode == 0, ok.stderr
    result, _ = run_step(job_name, "Check the caller's inputs", tmp_path, {**env, **overrides})
    assert result.returncode != 0


# ------------------------------------------------------------------------------------------- the train check


def make_train(**changes):
    train = {
        "source_revisions": {"docker": SOURCE, "integration": "c" * 40},
        "release_units": [
            {"id": "container:rapids-docker", "source_revision": SOURCE, "dependencies": ["conda:integration"]},
            {"id": "conda:integration", "packages": ["rapids"]},
        ],
        "version_contract": {"package_versions": {"container": VERSION, "conda": "26.12.00"}},
        "build_implementation_revisions": {"gha-tools": "d" * 40},
        "rapids_metadata_revision": "e" * 40,
    }
    train.update(changes)
    return train


def stored(train):
    body = json.dumps(train, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(body.encode()).hexdigest()
    return {**train, "train_sha256": digest}, digest


def check_train(tmp_path, train, digest=None, source=SOURCE, version=VERSION):
    document_, actual = stored(train)
    fake = tmp_path / "bin" / "aws"
    fake.parent.mkdir(exist_ok=True)
    (tmp_path / "train-fixture.json").write_text(json.dumps(document_))
    fake.write_text('#!/bin/bash\nprintf "%s\\n" "$*" > "$AWS_ARGS"\ncp "$TRAIN_FIXTURE" "$4"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "train.json"
    env = {
        **os.environ,
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "AWS_ARGS": str(tmp_path / "aws-args"),
        "TRAIN_FIXTURE": str(tmp_path / "train-fixture.json"),
        "TRAIN_SHA256": digest or actual,
        "SOURCE_SHA": source,
        "RAPIDS_VERSION_MAJOR_MINOR": version,
        "TRAIN_FILE": str(out),
    }
    result = subprocess.run(  # noqa: S603 # nosec B603
        ["/bin/bash", str(HELPERS / "check-train.sh")], env=env, capture_output=True, text=True, check=False
    )
    return result, out


def test_a_train_that_names_this_docker_commit_and_version_is_accepted_and_read_from_its_digest_key(tmp_path):
    result, out = check_train(tmp_path, make_train())
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text())["source_revisions"]["docker"] == SOURCE
    assert (tmp_path / "aws-args").read_text().split()[:3] == [
        "s3",
        "cp",
        f"s3://rapids-release-candidates/train-state/{stored(make_train())[1]}/release-train.json",
    ]


@pytest.mark.parametrize(
    ("label", "changes", "kwargs"),
    [
        ("another docker commit", {"source_revisions": {"docker": "f" * 40, "integration": "c" * 40}}, {}),
        ("no docker source", {"source_revisions": {"integration": "c" * 40}}, {}),
        (
            "no rapids metapackage unit",
            {"release_units": [{"id": "container:rapids-docker", "source_revision": SOURCE, "dependencies": []}]},
            {},
        ),
        (
            "images do not depend on the metapackage",
            {
                "release_units": [
                    {"id": "container:rapids-docker", "source_revision": SOURCE, "dependencies": []},
                    {"id": "conda:integration", "packages": ["rapids"]},
                ]
            },
            {},
        ),
        (
            "no rapids-docker unit",
            {
                "release_units": [
                    {"id": "container:ci-images", "source_revision": SOURCE},
                    {"id": "conda:integration", "packages": ["rapids"]},
                ]
            },
            {},
        ),
        (
            "unit from another commit",
            {
                "release_units": [
                    {
                        "id": "container:rapids-docker",
                        "source_revision": "f" * 40,
                        "dependencies": ["conda:integration"],
                    },
                    {"id": "conda:integration", "packages": ["rapids"]},
                ]
            },
            {},
        ),
        (
            "container version differs",
            {"version_contract": {"package_versions": {"container": "27.02", "conda": "27.02.00"}}},
            {},
        ),
        ("callers commit is not the trains", {}, {"source": "f" * 40}),
        ("callers version is not the trains", {}, {"version": "27.02"}),
        ("digest does not match", {}, {"digest": "0" * 64}),
    ],
)
def test_a_train_that_does_not_freeze_these_inputs_is_refused_and_writes_nothing_usable(
    tmp_path, label, changes, kwargs
):
    result, _ = check_train(tmp_path, make_train(**changes), **kwargs)
    assert result.returncode != 0, label


# ---------------------------------------------------------------------------- the image's GHCR name and record


def name_image(tmp_path, **overrides):
    env = {
        "CUDA_TAG": "12",
        "ARCH": "amd64",
        "TRAIN_SHA256": TRAIN,
        "RAPIDS_VERSION_MAJOR_MINOR": VERSION,
    }
    env.update(overrides)
    return run_step("build", "ghcr", tmp_path, env)


def test_image_and_cache_names_are_private_and_bound_to_the_train_and_row(tmp_path):
    result, out = name_image(tmp_path)
    assert result.returncode == 0, result.stderr
    # One row names both of its images; they share the row's build name and its one layer cache.
    assert out == {
        "base-image": f"ghcr.io/rapidsai/release-candidates/base:{TRAIN}-26.12-cuda12-amd64",
        "notebooks-image": f"ghcr.io/rapidsai/release-candidates/notebooks:{TRAIN}-26.12-cuda12-amd64",
        "cache": "ghcr.io/rapidsai/release-candidates/buildcache:cuda12-amd64",
        "build": "26.12-cuda12-amd64",
    }
    (tmp_path / "n").mkdir()
    result, out = name_image(tmp_path / "n", CUDA_TAG="13", ARCH="arm64")
    assert out["notebooks-image"] == f"ghcr.io/rapidsai/release-candidates/notebooks:{TRAIN}-26.12-cuda13-arm64"


@pytest.mark.parametrize(
    "overrides",
    [
        {"CUDA_TAG": "12.9"},
        {"CUDA_TAG": ""},
        {"ARCH": "riscv"},
        {"TRAIN_SHA256": "abc"},
        {"RAPIDS_VERSION_MAJOR_MINOR": "26"},
    ],
)
def test_unexpected_names_fail_without_output(tmp_path, overrides):
    result, out = name_image(tmp_path, **overrides)
    assert result.returncode != 0
    assert out == {}


KINDS = ("base", "notebooks")


@pytest.mark.parametrize("kind", KINDS)
def test_each_build_writes_only_its_private_ghcr_image_and_never_a_docker_hub_tag(kind):
    _, build = step("build", f"build-{kind}")
    assert "tags" not in build["with"]
    assert build["with"]["push"] is False
    outputs = [line.strip() for line in build["with"]["outputs"].strip().splitlines()]
    assert outputs == [f"type=registry,name=${{{{ steps.ghcr.outputs.{kind}-image }}}},oci-mediatypes=true"]
    assert build["with"]["platforms"] == "linux/${{ matrix.ARCH }}"
    assert build["with"]["provenance"] is False
    assert "docker.io" not in json.dumps(build["with"])


@pytest.mark.parametrize("kind", KINDS)
def test_each_build_uses_the_candidate_dockerfile_and_context_not_the_public_dockerfile(kind):
    _, build = step("build", f"build-{kind}")
    assert build["with"]["file"] == ".candidate-state/candidate.Dockerfile"
    assert build["with"]["context"] == "context"
    assert build["with"]["target"] == kind


def test_notebooks_builds_after_base_in_the_same_job_and_builder_with_the_same_inputs():
    base_index, base = step("build", "build-base")
    notebooks_index, notebooks = step("build", "build-notebooks")
    assert base_index < notebooks_index
    # Nothing between them may set up another builder: notebooks reuses the base stage the first build left in it.
    between = job("build")["steps"][base_index + 1 : notebooks_index]
    assert not [
        s
        for s in between
        if "setup-buildx-action" in str(s.get("uses", "")) or "docker context" in str(s.get("run", ""))
    ]
    for key in ("context", "file", "platforms", "build-args", "cache-from", "pull"):
        assert base["with"][key] == notebooks["with"][key], key
    assert base["uses"] == notebooks["uses"]


def test_the_row_has_no_kind_column_and_the_context_is_staged_once_for_both_images():
    build = job("build")
    assert build["name"] == "base and notebooks, CUDA ${{ matrix.CUDA_VER }}, ${{ matrix.ARCH }}"
    assert "matrix.KIND" not in json.dumps(build)
    _, context = step("build", "context")
    assert "--kind" not in context["run"]


def test_prepare_no_longer_takes_a_kind():
    with pytest.raises(SystemExit):
        candidate.main(["prepare", "--kind", "base"])


def test_ghcr_login_uses_the_runs_own_token_after_docker_config_is_isolated():
    isolate, _ = step("build", "Isolate Docker registry configuration")
    login_index, login = step("build", "Log in to GHCR for candidate images")
    build_index, _ = step("build", "build-base")
    assert isolate < login_index < build_index
    assert login["with"] == {
        "registry": "ghcr.io",
        "username": "${{ github.actor }}",
        "password": "${{ github.token }}",
    }


def test_the_candidate_channel_comes_from_the_dependency_action_for_the_rapids_docker_unit():
    _, prepare = step("build", "Prepare frozen candidate build inputs")
    assert prepare["with"]["artifact-family"] == "container"
    assert prepare["with"]["candidate-unit-id"] == "container:rapids-docker"
    assert prepare["with"]["prepare-conda-channel"] == "true"
    assert prepare["with"]["producer-repository"] == "rapidsai/docker"
    assert prepare["with"]["producer-sha"] == "${{ inputs.sha }}"
    assert prepare["with"]["candidate-train-sha256"] == "${{ inputs.candidate-train-sha256 }}"


def test_build_steps_run_in_order_row_check_then_inputs_then_context_then_build_then_record_then_catalog():
    order = [
        step("build", name)[0]
        for name in (
            "row",
            "Prepare frozen candidate build inputs",
            "row-reuse",
            "ghcr",
            "context",
            "args",
            "build-base",
            "build-notebooks",
            "record",
            "Upload the base image record for the multiarch manifest job",
            "Upload the notebooks image record for the multiarch manifest job",
            "Publish run-bound private image catalog",
        )
    ]
    assert order == sorted(order)


def manifest(config, layers):
    """A single-arch OCI image manifest with the given config digest character and layer digest characters."""
    return json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": "sha256:" + config * 64,
                "size": 7,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": "sha256:" + layer * 64,
                    "size": 9,
                }
                for layer in layers
            ],
        },
        separators=(",", ":"),
    ).encode()


BASE_MANIFEST = manifest("c", "01")
NOTEBOOKS_MANIFEST = manifest("d", "0123")


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def image_ref(kind, cuda="12", arch="amd64"):
    return f"ghcr.io/rapidsai/release-candidates/{kind}:{TRAIN}-26.12-cuda{cuda}-{arch}"


def write_records(tmp_path, *, manifests=None, digests=None, trailing_newline=False, **overrides):
    """Run the record step against a fake docker that serves each manifest by the digest it is asked for."""
    manifests = {"base": BASE_MANIFEST, "notebooks": NOTEBOOKS_MANIFEST, **(manifests or {})}
    digests = {kind: digest_of(data) for kind, data in manifests.items()} | (digests or {})
    store = tmp_path / "manifests"
    store.mkdir()
    for data in manifests.values():
        (store / digest_of(data).removeprefix("sha256:")).write_bytes(data + (b"\n" if trailing_newline else b""))
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$*" >> "$DOCKER_ARGS"\n'
        "ref=$4; digest=${ref##*@sha256:}\n"
        '[[ -f "$MANIFEST_STORE/$digest" ]] || exit 1\n'
        'cat "$MANIFEST_STORE/$digest"\n'
    )
    fake.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    env = {
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "DOCKER_ARGS": str(tmp_path / "docker-args"),
        "MANIFEST_STORE": str(store),
        "BASE_IMAGE": image_ref("base"),
        "NOTEBOOKS_IMAGE": image_ref("notebooks"),
        "BASE_DIGEST": digests["base"],
        "NOTEBOOKS_DIGEST": digests["notebooks"],
        "CUDA_TAG": "12",
        "ARCH": "amd64",
        "RAPIDS_VERSION_MAJOR_MINOR": VERSION,
        "BUILD": "26.12-cuda12-amd64",
    }
    env.update(overrides)
    result, _ = run_step("build", "record", tmp_path, env, cwd=work)
    return result, work / ".release-candidate-artifacts" / "container"


def test_the_records_name_both_pushed_manifests_by_their_exact_bytes_and_the_frozen_identities(tmp_path):
    result, directory = write_records(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "docker-args").read_text().splitlines() == [
        f"buildx imagetools inspect ghcr.io/rapidsai/release-candidates/{kind}@{digest_of(data)} --raw"
        for kind, data in (("base", BASE_MANIFEST), ("notebooks", NOTEBOOKS_MANIFEST))
    ]
    for kind, data, config in (("base", BASE_MANIFEST, "c"), ("notebooks", NOTEBOOKS_MANIFEST, "d")):
        name = f"image-{kind}-26.12-cuda12-amd64.oci-image.json"
        assert json.loads((directory / name).read_text()) == {
            "schema_version": 1,
            "registry": "ghcr.io",
            "repository": f"rapidsai/release-candidates/{kind}",
            "digest": digest_of(data),
            "media_type": "application/vnd.oci.image.manifest.v1+json",
            "config_digest": "sha256:" + config * 64,
            "platform": "linux/amd64",
            "size": len(data),
        }
        # Exactly the identity the train freeze emits for each per-arch image.
        assert json.loads((directory / f"identity-{kind}.json").read_text()) == {
            "ecosystem": "container",
            "name": f"docker.io/rapidsai/{kind}",
            "version": "26.12",
            "build": "26.12-cuda12-amd64",
            "platform": "linux/amd64",
        }
    assert sorted(path.name for path in directory.iterdir()) == [
        "identity-base.json",
        "identity-notebooks.json",
        "image-base-26.12-cuda12-amd64.oci-image.json",
        "image-notebooks-26.12-cuda12-amd64.oci-image.json",
    ]


def test_one_trailing_newline_from_the_inspect_output_is_not_part_of_a_manifest(tmp_path):
    result, directory = write_records(tmp_path, trailing_newline=True)
    assert result.returncode == 0, result.stderr
    sizes = {path.name: json.loads(path.read_text())["size"] for path in directory.glob("*.oci-image.json")}
    assert sizes == {
        "image-base-26.12-cuda12-amd64.oci-image.json": len(BASE_MANIFEST),
        "image-notebooks-26.12-cuda12-amd64.oci-image.json": len(NOTEBOOKS_MANIFEST),
    }


@pytest.mark.parametrize(
    "case",
    [
        {"digests": {"base": "sha256:" + "0" * 64}},
        {"digests": {"notebooks": "latest"}},
        {"manifests": {"base": BASE_MANIFEST.replace(b"image.manifest", b"image.index")}},
        {"manifests": {"notebooks": b"not json"}},
        {"ARCH": "riscv"},
        {"CUDA_TAG": "x"},
        {"BUILD": "26.12-cuda13-amd64"},
        {"BUILD": "26.12-cuda12-py3.14-amd64"},
        {"BASE_IMAGE": "docker.io/rapidsai/base:26.12"},
        {"NOTEBOOKS_IMAGE": image_ref("base")},
        {"BASE_IMAGE": image_ref("notebooks")},
    ],
    ids=lambda case: next(iter(case)),
)
def test_a_manifest_that_is_not_the_pushed_image_writes_no_record(tmp_path, case):
    result, directory = write_records(tmp_path, **case)
    assert result.returncode != 0
    assert not directory.exists() or not list(directory.iterdir())


@pytest.mark.parametrize(
    "notebooks_layers",
    [
        "1",  # lacks the base's first layer
        "10",  # the base's layers in another order
        "21",  # another base entirely
        "01",  # the base itself: notebooks added nothing
        "",  # no layers
    ],
)
def test_notebooks_not_built_on_the_published_base_writes_no_record(tmp_path, notebooks_layers):
    # The point of building both in one row: the published notebooks image is the published base plus its own layers.
    result, directory = write_records(tmp_path, manifests={"notebooks": manifest("d", notebooks_layers)})
    assert result.returncode != 0
    assert "is not built on the base" in result.stderr
    assert not directory.exists() or not list(directory.iterdir())


@pytest.mark.parametrize("kind", KINDS)
def test_each_image_record_reaches_the_index_job_under_its_kind(kind):
    record, _ = step("build", "record")
    upload, definition = step("build", f"Upload the {kind} image record for the multiarch manifest job")
    assert record < upload
    # The multiarch manifest job downloads docker-image-record-<kind>-cuda<major>-*: one artifact per kind and architecture.
    assert (
        definition["with"]["name"]
        == f"docker-image-record-{kind}-cuda${{{{ matrix.CUDA_TAG }}}}-${{{{ matrix.ARCH }}}}"
    )
    assert definition["with"]["path"] == f".release-candidate-artifacts/container/image-{kind}-*.oci-image.json"
    assert definition["with"]["if-no-files-found"] == "error"


def test_both_images_are_one_catalog_artifact_so_a_row_is_reused_whole_or_not_at_all():
    last_upload, _ = step("build", "Upload the notebooks image record for the multiarch manifest job")
    publish, dispatch = step("build", "Publish run-bound private image catalog")
    assert last_upload < publish
    config = json.loads(dispatch["with"]["config"])
    assert config["release_catalog_key"] == "container:rapids-docker"
    assert config["artifact_directory"] == ".release-candidate-artifacts/container"
    assert config["artifacts"] == [
        {"path": f"image-{kind}-*.oci-image.json", "package_identity_file": f"identity-{kind}.json"} for kind in KINDS
    ]
    assert dispatch["with"]["source-artifact-name"] == "docker-images-cuda${{ matrix.CUDA_TAG }}-${{ matrix.ARCH }}"
    assert dispatch["with"]["candidate-matrix-arch"] == "${{ matrix.ARCH }}"
    assert dispatch["with"]["upload-to-s3"] == "true"
    # A reused row brings back both records, from the one artifact both were catalogued in.
    _, reuse = step("build", "row-reuse")
    assert "--fetch-payloads '*.oci-image.json' --into .release-candidate-artifacts/container" in reuse["run"]


# ----------------------------------------------------------------------------------------------- the index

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


def index_bytes(members, media="application/vnd.oci.image.index.v1+json", extra=None):
    manifests = [
        {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": digest,
            "size": size,
            "platform": {"architecture": arch, "os": "linux"},
        }
        for digest, size, arch in members
    ]
    manifests.extend(extra or [])
    return json.dumps({"schemaVersion": 2, "mediaType": media, "manifests": manifests}).encode()


GOOD_INDEX = index_bytes([(sha(AMD), len(AMD), "amd64"), (sha(ARM), len(ARM), "arm64")])
INDEX_TAG = f"{TRAIN}-26.12-cuda12"
REPOSITORY = "ghcr.io/rapidsai/release-candidates/base"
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


def image_record(manifest, arch, **changes):
    record = {
        "schema_version": 1,
        "registry": "ghcr.io",
        "repository": "rapidsai/release-candidates/base",
        "digest": sha(manifest),
        "media_type": "application/vnd.oci.image.manifest.v1+json",
        "config_digest": "sha256:" + ("1" if arch == "amd64" else "2") * 64,
        "platform": f"linux/{arch}",
        "size": len(manifest),
    }
    record.update(changes)
    return record


FAKE_SLEEP = """#!/bin/sh
echo "sleep $*" >> "$DOCKER_LOG"
"""


def run_index(tmp_path, *, records=None, registry=None, create_status="0", misses=None, **overrides):
    records = [image_record(AMD, "amd64"), image_record(ARM, "arm64")] if records is None else records
    registry = (
        {sha(AMD): AMD, sha(ARM): ARM, sha(GOOD_INDEX): GOOD_INDEX, "tag": GOOD_INDEX} if registry is None else registry
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER.format(python=sys.executable))
    fake.chmod(0o755)
    (bin_dir / "sleep").write_text(FAKE_SLEEP)
    (bin_dir / "sleep").chmod(0o755)
    directory = tmp_path / "registry"
    directory.mkdir()
    # How many reads of a key GHCR answers "not found" before it serves the key (a tag or digest just pushed).
    for key, count in (misses or {}).items():
        name = "tag-" + INDEX_TAG if key == "tag" else key.replace(":", "-")
        (tmp_path / f"misses-{name}").write_text(str(count))
    for key, data in registry.items():
        name = "tag-" + INDEX_TAG if key == "tag" else key.replace(":", "-")
        (directory / name).write_bytes(data)
    record_dir = tmp_path / "records"
    record_dir.mkdir()
    for number, record in enumerate(records):
        (record_dir / f"image-{number}.oci-image.json").write_text(json.dumps(record))
    work = tmp_path / "work"
    work.mkdir()
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "DOCKER_LOG": str(tmp_path / "docker-log"),
        "REGISTRY": str(directory),
        "CREATE_STATUS": create_status,
        "RECORDS_DIR": str(record_dir),
        "KIND": "base",
        "CUDA_TAG": "12",
        "TRAIN_SHA256": TRAIN,
        "RAPIDS_VERSION_MAJOR_MINOR": VERSION,
    }
    env.update(overrides)
    result, _ = run_step("multiarch-manifest", "index", tmp_path, env, cwd=work)
    log = (tmp_path / "docker-log").read_text().splitlines() if (tmp_path / "docker-log").exists() else []
    return result, work / ".release-candidate-artifacts" / "container", log


def test_the_index_is_assembled_from_exactly_the_two_arch_manifests_and_read_back_by_digest(tmp_path):
    result, directory, log = run_index(tmp_path)
    assert result.returncode == 0, result.stderr
    [create] = [line for line in log if " create " in f" {line} "]
    assert create.split() == [
        "buildx",
        "imagetools",
        "create",
        "--tag",
        f"{REPOSITORY}:{INDEX_TAG}",
        f"{REPOSITORY}@{sha(AMD)}",
        f"{REPOSITORY}@{sha(ARM)}",
    ]
    # The index digest is read back by digest, after it was named from the tag it was created under.
    assert f"buildx imagetools inspect {REPOSITORY}@{sha(GOOD_INDEX)} --raw" in log
    name = "index-base-26.12-cuda12.oci-index.json"
    assert json.loads((directory / name).read_text()) == {
        "schema_version": 1,
        "registry": "ghcr.io",
        "repository": "rapidsai/release-candidates/base",
        "digest": sha(GOOD_INDEX),
        "media_type": "application/vnd.oci.image.index.v1+json",
        "size": len(GOOD_INDEX),
        "members": [
            {"digest": sha(AMD), "platform": "linux/amd64", "size": len(AMD)},
            {"digest": sha(ARM), "platform": "linux/arm64", "size": len(ARM)},
        ],
    }
    # The identity the train freeze emits for the index: no architecture in the build, both in the platform.
    assert json.loads((directory / "package-identity.json").read_text()) == {
        "ecosystem": "container",
        "name": "docker.io/rapidsai/base",
        "version": "26.12",
        "build": "26.12-cuda12",
        "platform": "linux/amd64+linux/arm64",
    }
    assert sorted(path.name for path in directory.iterdir()) == [name, "package-identity.json"]


@pytest.mark.parametrize("key", ["tag", sha(GOOD_INDEX)])
def test_an_index_ghcr_does_not_serve_yet_is_read_again_until_it_does(tmp_path, key):
    # 26.12 run 50646869862: GHCR answered "not found" for the tag imagetools create had pushed three seconds earlier.
    result, directory, log = run_index(tmp_path, misses={key: 3})
    assert result.returncode == 0, result.stderr
    assert [line for line in log if line.startswith("sleep ")] == ["sleep 2", "sleep 4", "sleep 8"]
    assert len([line for line in log if " create " in f" {line} "]) == 1, "the index is pushed once"
    assert (directory / "index-base-26.12-cuda12.oci-index.json").exists()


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
    assert len([line for line in log if " create " in f" {line} "]) == 1, "the index is never pushed again"
    assert not directory.exists() or not list(directory.iterdir())


def assert_refused_before_any_side_effect(result, directory, log, *, created=False):
    assert result.returncode != 0
    assert not directory.exists() or not list(directory.iterdir())
    if not created:
        assert not [line for line in log if " create " in f" {line} "], "an index was pushed"


@pytest.mark.parametrize(
    "label",
    ["one arch only", "same arch twice", "extra platform", "member digest not in the registry", "member bytes differ"],
)
def test_the_index_is_refused_without_both_arches_and_pushes_nothing(tmp_path, label):
    amd, arm = image_record(AMD, "amd64"), image_record(ARM, "arm64")
    registry = None
    if label == "one arch only":
        records = [amd]
    elif label == "same arch twice":
        records = [amd, image_record(AMD, "amd64")]
    elif label == "extra platform":
        records = [amd, arm, image_record(AMD, "riscv")]
    elif label == "member digest not in the registry":
        records = [amd, arm]
        registry = {sha(AMD): AMD}
    else:
        records = [amd, arm]
        registry = {sha(AMD): AMD, sha(ARM): ARM + b" "}
    result, directory, log = run_index(tmp_path, records=records, registry=registry)
    assert_refused_before_any_side_effect(result, directory, log)


@pytest.mark.parametrize(
    "overrides",
    [
        {"repository": "rapidsai/release-candidates/notebooks"},
        {"registry": "docker.io"},
        {"media_type": "application/vnd.oci.image.index.v1+json"},
        {"digest": "latest"},
        {"size": 1},
    ],
)
def test_a_member_record_that_is_not_this_variants_image_stops_the_index(tmp_path, overrides):
    records = [image_record(AMD, "amd64", **overrides), image_record(ARM, "arm64")]
    result, directory, log = run_index(tmp_path, records=records)
    assert_refused_before_any_side_effect(result, directory, log)


@pytest.mark.parametrize("kind", ["cuvs-bench", "cuvs-bench-cpu", "../x"])
def test_only_base_and_notebooks_can_be_indexed(tmp_path, kind):
    result, directory, log = run_index(tmp_path, KIND=kind)
    assert_refused_before_any_side_effect(result, directory, log)


@pytest.mark.parametrize(
    "label",
    [
        "not an index",
        "lists a non-member",
        "misses an arch",
        "adds a platform",
        "wrong platform",
        "not json",
        "unreadable",
    ],
)
def test_an_index_that_is_not_exactly_the_two_verified_members_writes_no_record(tmp_path, label):
    members = [(sha(AMD), len(AMD), "amd64"), (sha(ARM), len(ARM), "arm64")]
    stranger = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "digest": "sha256:" + "9" * 64,
        "size": 5,
        "platform": {"architecture": "riscv64", "os": "linux"},
    }
    built = {
        "not an index": index_bytes(members, media="application/vnd.oci.image.manifest.v1+json"),
        "lists a non-member": index_bytes([(sha(AMD), len(AMD), "amd64"), ("sha256:" + "9" * 64, 5, "arm64")]),
        "misses an arch": index_bytes(members[:1]),
        "adds a platform": index_bytes(members, extra=[stranger]),
        "wrong platform": index_bytes([(sha(AMD), len(AMD), "arm64"), (sha(ARM), len(ARM), "amd64")]),
        "not json": b"not json",
        "unreadable": None,
    }[label]
    registry = {sha(AMD): AMD, sha(ARM): ARM}
    if built is not None:
        registry[sha(built)] = built
        registry["tag"] = built
    # created=True: the index has to be created before it can be read back; the record is what must not exist.
    result, directory, log = run_index(tmp_path, registry=registry)
    assert_refused_before_any_side_effect(result, directory, log, created=True)


def test_a_failed_create_writes_no_record(tmp_path):
    result, directory, log = run_index(tmp_path, create_status="1")
    assert_refused_before_any_side_effect(result, directory, log, created=True)


def test_the_index_job_reads_only_this_variants_records_and_publishes_its_own_catalog_entry():
    _, download = step("multiarch-manifest", "Download this variant's two image records")
    assert download["with"]["pattern"] == "docker-image-record-${{ matrix.KIND }}-cuda${{ matrix.CUDA_TAG }}-*"
    assert download["with"]["merge-multiple"] is True
    assert download["with"]["path"] == "records"
    read, _ = step("multiarch-manifest", "Download this variant's two image records")
    make, _ = step("multiarch-manifest", "index")
    publish, dispatch = step("multiarch-manifest", "Publish run-bound private index catalog")
    assert read < make < publish
    config = json.loads(dispatch["with"]["config"])
    assert config["release_catalog_key"] == "container:rapids-docker"
    assert config["artifacts"] == [{"path": "*.oci-index.json", "package_identity_file": "package-identity.json"}]
    assert dispatch["with"]["source-artifact-name"] == ("docker-index-${{ matrix.KIND }}-cuda${{ matrix.CUDA_TAG }}")


def test_the_multiarch_manifest_job_is_named_for_what_it_makes():
    assert job("multiarch-manifest")["name"] == "multiarch manifest ${{ matrix.KIND }}, CUDA ${{ matrix.CUDA_VER }}"


def test_the_multiarch_manifest_job_sets_up_the_trains_inputs_alone_before_it_publishes():
    # Its catalog upload needs the train's implementation revisions and source and build input records, which only
    # dependency setup exports; the job ran without it and every manifest upload failed (release run 50096370162).
    setup_index, setup = step("multiarch-manifest", "Read the frozen train's inputs")
    publish, _ = step("multiarch-manifest", "Publish run-bound private index catalog")
    assert setup_index + 1 == publish
    credentials = job("multiarch-manifest")["steps"][setup_index - 1]
    assert credentials["uses"].startswith("aws-actions/configure-aws-credentials@")
    assert credentials["with"]["role-to-assume"] == "arn:aws:iam::279114543810:role/gha-oidc-rc-release-build"
    assert setup["uses"] == f"rapidsai/shared-actions/release-candidate-dependencies@{REUSE_ACTIONS_SHA}"
    assert setup["with"] == {
        "producer-repository": "rapidsai/docker",
        "producer-sha": "${{ inputs.sha }}",
        "candidate-train-sha256": "${{ inputs.candidate-train-sha256 }}",
        "artifact-family": "container",
        "candidate-unit-id": "container:rapids-docker",
        "implementation-mode": "direct",
        "train-inputs-only": "true",
    }
    # It installs nothing: no matrix row, no escrow, no Conda channel.
    _, build_setup = step("build", "Prepare frozen candidate build inputs")
    assert build_setup["uses"] == setup["uses"]
    assert "train-inputs-only" not in build_setup["with"]


@pytest.mark.parametrize("kind", KINDS)
def test_the_layer_cache_lives_in_private_ghcr_and_is_shared_by_the_rows_two_builds(kind):
    _, build = step("build", f"build-{kind}")
    assert build["with"]["cache-to"] == (
        "type=registry,ref=${{ steps.ghcr.outputs.cache }},mode=max,oci-mediatypes=true,image-manifest=true"
    )
    # Only the private cache: docker has no public cache ref the candidate build may trust.
    assert build["with"]["cache-from"].strip() == "type=registry,ref=${{ steps.ghcr.outputs.cache }}"
    assert "docker.io" not in json.dumps(build["with"])


def test_the_cache_name_is_per_cuda_and_arch_in_the_candidate_namespace(tmp_path):
    # Layers are keyed by content (the mounted channel and the staged context are part of each layer's key), so one
    # cache per CUDA major and architecture, holding both targets' stages, can be shared across trains.
    result, out = name_image(tmp_path, CUDA_TAG="13", ARCH="arm64")
    assert result.returncode == 0, result.stderr
    assert out["cache"] == "ghcr.io/rapidsai/release-candidates/buildcache:cuda13-arm64"


# ------------------------------------------------------------------------------------- the isolated indexer


def run_script(script, tmp_path, env, args=()):
    return subprocess.run(  # noqa: S603 # nosec B603
        ["/bin/bash", str(script), *args],
        env={**os.environ, **env},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def fake(tmp_path, name, body):
    path = tmp_path / "bin" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)
    return path.parent


def test_the_indexer_is_rattler_index_not_conda_index():
    text = (HELPERS / "candidate_containers.py").read_text()
    assert '"rattler-index", "fs"' in text
    assert "conda_index" not in text
    workflow = WORKFLOW.read_text()
    assert "conda-index" not in workflow
    _, install = step("build", "Install isolated rattler-index")
    assert install["run"].strip().endswith("shared-workflows/ci/docker-images/install-rattler-index.sh")
    # Installed before the dependency action, which indexes the channel it prepares.
    assert (
        step("build", "Install isolated rattler-index")[0] < step("build", "Prepare frozen candidate build inputs")[0]
    )


@pytest.mark.parametrize("arguments", [["index", "--threads", "1", "CHANNEL"]])
def test_the_conda_shim_indexes_with_rattler_index_one_package_at_a_time(tmp_path, arguments):
    channel = tmp_path / "channel"
    channel.mkdir()
    bin_dir = fake(tmp_path, "rattler-index", 'printf "%s\\n" "$*" > "$RATTLER_ARGS"')
    arguments = [str(channel) if a == "CHANNEL" else a for a in arguments]
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "RATTLER_ARGS": str(tmp_path / "args")}
    result = run_script(HELPERS / "conda-index-shim.sh", tmp_path, env, arguments)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args").read_text().split() == ["fs", "--max-parallel", "1", str(channel)]


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["install", "numpy"],
        ["index"],
        ["index", "--threads", "8", "x"],
        ["index", "--threads", "1"],
        ["index", "--force", "x"],
    ],
)
def test_the_conda_shim_refuses_everything_but_the_one_call_the_dependency_action_makes(tmp_path, arguments):
    bin_dir = fake(tmp_path, "rattler-index", 'echo ran > "$RATTLER_ARGS"')
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "RATTLER_ARGS": str(tmp_path / "args")}
    result = run_script(HELPERS / "conda-index-shim.sh", tmp_path, env, arguments)
    assert result.returncode != 0
    assert not (tmp_path / "args").exists()


def test_a_download_that_is_not_the_pinned_micromamba_is_refused_before_anything_is_installed(tmp_path):
    bin_dir = fake(
        tmp_path,
        "curl",
        'out=""; while [[ $# -gt 0 ]]; do [[ $1 == --output ]] && out=$2; shift; done; echo tampered > "$out"',
    )
    fake(tmp_path, "uname", "echo x86_64")
    github_path = tmp_path / "github-path"
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path), "GITHUB_PATH": str(github_path)}
    result = run_script(HELPERS / "install-rattler-index.sh", tmp_path, env)
    assert result.returncode != 0
    assert "sha256" in result.stderr or "checksum" in result.stderr
    assert not github_path.exists()


def test_an_unsupported_architecture_is_refused(tmp_path):
    bin_dir = fake(tmp_path, "uname", "echo riscv64")
    github_path = tmp_path / "github-path"
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path), "GITHUB_PATH": str(github_path)}
    result = run_script(HELPERS / "install-rattler-index.sh", tmp_path, env)
    assert result.returncode != 0
    assert not github_path.exists()


def test_the_installer_pins_micromamba_by_checksum_and_rattler_index_by_version():
    text = (HELPERS / "install-rattler-index.sh").read_text()
    # conda-forge's micromamba-2.10.0-0.tar.bz2 for linux-64 and linux-aarch64 (repodata sha256) ...
    assert "9a97976244929bbae28fb1fae504e74a3e7e6d1932870e3a03321f01b7fbd07b" in text
    assert "890bc4906e6ab17f1b393f0da21547f75e000078e573a156316ec925b92a4a4c" in text
    # ... and the bin/micromamba each one holds.
    assert "701f39c06f8e6a670a0e186c8479b9e5c0502a2f0cda6cef65d83bdd2875e8bd" in text
    assert "3bb56786e21b9b24024f599fe9185b4a59dc3f9f59937a42311ee583adbbb23c" in text
    assert "rattler-index=0.34.12" in text and "--override-channels" in text


@pytest.mark.parametrize(("machine", "subdir"), [("x86_64", "linux-64"), ("aarch64", "linux-aarch64")])
def test_micromamba_comes_from_its_immutable_conda_forge_package_not_a_github_release_asset(tmp_path, machine, subdir):
    # mamba-org/micromamba-releases rewrote the 2.10.0-0 assets in place on 2026-12-18, so a release asset is not a
    # fixed input; a conda-forge package file is never replaced.
    urls = tmp_path / "urls"
    bin_dir = fake(
        tmp_path,
        "curl",
        f'out=""; for a in "$@"; do [[ $a == http* ]] && echo "$a" >> "{urls}"; done; '
        'while [[ $# -gt 0 ]]; do [[ $1 == --output ]] && out=$2; shift; done; echo tampered > "$out"',
    )
    fake(tmp_path, "uname", f"echo {machine}")
    github_path = tmp_path / "github-path"
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path), "GITHUB_PATH": str(github_path)}

    result = run_script(HELPERS / "install-rattler-index.sh", tmp_path, env)

    assert result.returncode != 0
    assert urls.read_text().split() == [f"https://conda.anaconda.org/conda-forge/{subdir}/micromamba-2.10.0-0.tar.bz2"]
    assert "github.com/mamba-org" not in (HELPERS / "install-rattler-index.sh").read_text()
    assert not github_path.exists()


# ------------------------------------------------------------------------------------------ the helper module

NATIVE = {
    "include": [
        {
            "CUDA_VER": "12.9.1",
            "PYTHON_VER": "3.14",
            "LINUX_VER": "ubuntu24.04",
            "LINUX_DISTRO": "ubuntu",
            "LINUX_DISTRO_VER": "24.04",
            "CUDA_TAG": "12",
            "BUILD_CUVS_BENCH_CPU_IMAGE": False,
            "ARCHES": ["amd64", "arm64"],
        },
        {
            "CUDA_VER": "13.4.3",
            "PYTHON_VER": "3.14",
            "LINUX_VER": "ubuntu24.04",
            "LINUX_DISTRO": "ubuntu",
            "LINUX_DISTRO_VER": "24.04",
            "CUDA_TAG": "13",
            "BUILD_CUVS_BENCH_CPU_IMAGE": True,
            "ARCHES": ["amd64", "arm64"],
        },
    ]
}


def frozen_identities(version, cudas=("12", "13")):
    """What the train freeze (release-scripts ee60020) emits for docker, written out from its rule."""
    identities = set()
    for kind in ("base", "notebooks"):
        for cuda in cudas:
            name, build = f"docker.io/rapidsai/{kind}", f"{version}-cuda{cuda}"
            identities.add((name, version, build, "linux/amd64+linux/arm64"))
            identities.update((name, version, f"{build}-{arch}", f"linux/{arch}") for arch in ("amd64", "arm64"))
    return identities


def test_the_matrix_is_one_row_per_cuda_major_and_arch_with_no_kind_and_no_cuvs_bench():
    rows = candidate.container_matrix(NATIVE, VERSION)["include"]
    # Each row builds base and then notebooks, so the kind is not a matrix column.
    assert len(rows) == 2 * 2
    assert not [row for row in rows if "KIND" in row]
    assert not [
        row for row in rows if "cuvs" in json.dumps(row) or "ARCHES" in row or "BUILD_CUVS_BENCH_CPU_IMAGE" in row
    ]
    assert sorted((row["CUDA_TAG"], row["ARCH"]) for row in rows) == [
        ("12", "amd64"),
        ("12", "arm64"),
        ("13", "amd64"),
        ("13", "arm64"),
    ]


def test_row_names_and_the_index_matrix_match_what_the_train_freezes():
    rows = candidate.container_matrix(NATIVE, VERSION)["include"]
    names = {
        (
            "docker.io/rapidsai/" + kind,
            VERSION,
            f"{VERSION}-cuda{row['CUDA_TAG']}-{row['ARCH']}",
            f"linux/{row['ARCH']}",
        )
        for row in rows
        for kind in KINDS
    }
    indexes = {
        ("docker.io/rapidsai/" + row["KIND"], VERSION, f"{VERSION}-cuda{row['CUDA_TAG']}", "linux/amd64+linux/arm64")
        for row in candidate.index_matrix({"include": rows})["include"]
    }
    assert names | indexes == frozen_identities(VERSION)
    assert len(indexes) == 4


@pytest.mark.parametrize(
    "arches",
    [["amd64"], ["arm64"], ["amd64", "arm64", "riscv"], ["amd64", "amd64"], []],
)
def test_a_native_matrix_that_is_not_exactly_two_architectures_is_refused(arches):
    native = {"include": [{**NATIVE["include"][0], "ARCHES": arches}]}
    with pytest.raises(ValueError, match="architecture"):
        candidate.container_matrix(native, VERSION)


def test_two_python_versions_for_one_cuda_major_would_collide_and_are_refused():
    native = {"include": [NATIVE["include"][0], {**NATIVE["include"][0], "PYTHON_VER": "3.13"}]}
    with pytest.raises(ValueError, match="more than one"):
        candidate.container_matrix(native, VERSION)


@pytest.mark.parametrize("version", ["26.12.01", "26", "x", ""])
def test_an_invalid_frozen_version_is_refused(version):
    with pytest.raises(ValueError, match="version"):
        candidate.container_matrix(NATIVE, version)


def test_an_index_row_needs_both_architectures_built_in_the_same_run():
    rows = candidate.container_matrix(NATIVE, VERSION)["include"]
    with pytest.raises(ValueError, match="both architectures"):
        candidate.index_matrix(
            {"include": [row for row in rows if not (row["CUDA_TAG"] == "12" and row["ARCH"] == "arm64")]}
        )


def test_the_index_matrix_is_both_kinds_of_every_cuda_major():
    rows = candidate.container_matrix(NATIVE, VERSION)["include"]
    assert candidate.index_matrix({"include": rows})["include"] == [
        {"KIND": kind, "CUDA_VER": cuda_ver, "CUDA_TAG": cuda}
        for cuda, cuda_ver in (("12", "12.9.1"), ("13", "13.4.3"))
        for kind in KINDS
    ]


def test_a_per_kind_matrix_from_an_older_release_file_is_refused_before_any_build():
    # The release file's rows were one per kind before base and notebooks shared a row; such a file must be
    # regenerated, not built with half its images missing or built twice.
    rows = candidate.container_matrix(NATIVE, VERSION)["include"]
    old = {"include": [{**row, "KIND": kind} for row in rows for kind in KINDS]}
    with pytest.raises(ValueError, match="KIND"):
        candidate.index_matrix(old)


def test_check_matrix_requires_the_callers_matrix_to_equal_docker_own_matrix_and_hold_the_row():
    expected = candidate.container_matrix(NATIVE, VERSION)
    rows = expected["include"]
    candidate.check_matrix(expected, expected, rows[0])
    with pytest.raises(ValueError, match="matrix"):
        candidate.check_matrix({"include": rows[:-1]}, expected, rows[0])
    with pytest.raises(ValueError, match="matrix"):
        candidate.check_matrix({"include": rows + [{**rows[0], "KIND": "base"}]}, expected, rows[0])
    with pytest.raises(ValueError, match="row"):
        candidate.check_matrix(expected, expected, {**rows[0], "CUDA_TAG": "11"})


def make_sources(**changes):
    train = {
        "source_revisions": {"integration": "1" * 40, "docker": SOURCE},
        "github_repositories": {"integration": "rapidsai/integration", "docker": "rapidsai/docker"},
        "build_tool_revisions": {"dependency-file-generator": "2" * 40},
        "rapids_metadata_revision": "3" * 40,
    }
    train.update(changes)
    return train


def test_frozen_sources_are_dependency_file_generator_and_rapids_metadata_by_full_sha():
    # The `rapids` metapackage comes from conda:integration, so the image build reads no integration source.
    assert candidate.frozen_sources(make_sources()) == {
        "dependency-file-generator": {"repository": "rapidsai/dependency-file-generator", "revision": "2" * 40},
        "rapids-metadata": {"repository": "rapidsai/rapids-metadata", "revision": "3" * 40},
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"build_tool_revisions": {}},
        {"build_tool_revisions": {"dependency-file-generator": "v1.22"}},
        {"rapids_metadata_revision": ""},
        {"rapids_metadata_revision": "HEAD"},
    ],
)
def test_a_source_the_train_does_not_pin_is_refused(changes):
    with pytest.raises(ValueError, match="frozen"):
        candidate.frozen_sources(make_sources(**changes))


UPSTREAM = """\
FROM python:${PYTHON_VER} AS dependencies
ARG RAPIDS_BRANCH="main"
COPY condarc /condarc
COPY notebooks.sh /notebooks.sh
RUN <<EOF
PACKAGES_TO_INSTALL=(
  'conda-merge==0.3.*'
  'rapids-dependency-file-generator==1.*,>=1.22'
)
EOF

FROM miniforge-cuda AS base
RUN echo base
COPY condarc /opt/conda/.condarc

# Notebooks image
FROM base AS notebooks
RUN echo notebooks
"""
DFG = {"repository": "rapidsai/dependency-file-generator", "revision": "2" * 40}
METADATA = {"repository": "rapidsai/rapids-metadata", "revision": "3" * 40}


def test_the_candidate_dockerfile_installs_pinned_tooling_and_verifies_every_target_without_keeping_the_channel():
    text = candidate.candidate_dockerfile(UPSTREAM, DFG, METADATA, "26.12")
    assert f"rapids-metadata @ git+https://github.com/rapidsai/rapids-metadata.git@{'3' * 40}" in text
    assert (
        f"rapids-dependency-file-generator @ git+https://github.com/rapidsai/dependency-file-generator.git@{'2' * 40}"
        in text
    )
    assert "rapids-dependency-file-generator==1.*" not in text
    assert "ENV RAPIDS_RELEASE_CANDIDATE=1" in text
    # Verified at the end of the base target and again at the end of the notebooks target.
    assert len([line for line in text.splitlines() if line.endswith(" python /verify-candidate-environment.py")]) == 2
    # The private channel is bind-mounted for every RUN, never copied into a layer.
    runs = [line for line in text.splitlines() if line.startswith("RUN ")]
    assert runs
    assert all("--mount=type=bind,source=candidate-channel,target=/candidate-channel,readonly" in line for line in runs)
    assert "COPY candidate-channel" not in text


@pytest.mark.parametrize(
    "statement",
    ['ARG RAPIDS_BRANCH="main"', "COPY notebooks.sh /notebooks.sh", "'rapids-dependency-file-generator==1.*,>=1.22'"],
)
def test_a_dockerfile_that_lost_a_reviewed_statement_is_refused_not_built_unverified(statement):
    with pytest.raises(ValueError, match="reviewed statement"):
        candidate.candidate_dockerfile(UPSTREAM.replace(statement, "# gone"), DFG, METADATA, "26.12")


def test_a_release_branch_dockerfile_for_the_trains_version_is_built_with_its_branch_unchanged():
    # docker's release/26.12 says so in its Dockerfile; candidate builds freeze that branch, not main.
    upstream = UPSTREAM.replace('ARG RAPIDS_BRANCH="main"', 'ARG RAPIDS_BRANCH="release/26.12"')
    text = candidate.candidate_dockerfile(upstream, DFG, METADATA, "26.12")
    assert 'ARG RAPIDS_BRANCH="release/26.12"\nENV RAPIDS_RELEASE_CANDIDATE=1\n' in text


@pytest.mark.parametrize(
    "branch",
    [
        'ARG RAPIDS_BRANCH="release/27.02"',
        'ARG RAPIDS_BRANCH="release/26.12-hotfix"',
        'ARG RAPIDS_BRANCH="feature"',
        'ARG RAPIDS_BRANCH="main"\nARG RAPIDS_BRANCH="release/26.12"',
    ],
)
def test_a_branch_statement_for_another_version_or_repeated_is_refused(branch):
    with pytest.raises(ValueError, match="reviewed statement"):
        candidate.candidate_dockerfile(UPSTREAM.replace('ARG RAPIDS_BRANCH="main"', branch), DFG, METADATA, "26.12")


def test_an_invalid_container_version_is_refused_before_matching_a_branch():
    with pytest.raises(ValueError, match="invalid frozen container version"):
        candidate.candidate_dockerfile(UPSTREAM, DFG, METADATA, "26.12|.*")


def write_channel(tmp_path, packages):
    for platform, files in packages.items():
        directory = tmp_path / platform
        directory.mkdir(parents=True)
        (directory / "repodata.json").write_text(json.dumps({"packages": {}, "packages.conda": files}))
    return tmp_path


def test_package_receipts_record_every_channel_package_by_sha256_and_always_own_the_rapids_metapackage(tmp_path):
    channel = write_channel(tmp_path, {"noarch": {"rapids-26.12.conda": {"name": "rapids", "sha256": "4" * 64}}})
    receipts = candidate.package_receipts(channel, {"cudf"}, ["rapids", "rapids-cli"])
    assert receipts == {
        "schema_version": 1,
        "owned_names": ["cudf", "rapids"],
        "required": ["rapids", "rapids-cli"],
        "packages": {"noarch/rapids-26.12.conda": {"name": "rapids", "sha256": "4" * 64}},
    }


def test_a_channel_package_without_a_sha256_is_refused(tmp_path):
    channel = write_channel(tmp_path, {"noarch": {"x.conda": {"name": "x", "sha256": "nope"}}})
    with pytest.raises(ValueError, match="receipt"):
        candidate.package_receipts(channel, set(), [])


RECEIPTS = {
    "required": ["rapids"],
    "owned_names": ["cudf", "rapids"],
    "packages": {
        "linux-64/cudf-1.conda": {"name": "cudf", "sha256": "5" * 64},
        "noarch/rapids-1.conda": {"name": "rapids", "sha256": "6" * 64},
    },
}


def installed(name, url, digest):
    return {"name": name, "url": url, "sha256": digest}


GOOD = [
    installed("cudf", "file:///candidate-channel/linux-64/cudf-1.conda", "5" * 64),
    installed("rapids", "file:///candidate-channel/noarch/rapids-1.conda", "6" * 64),
    installed("numpy", "https://conda.anaconda.org/conda-forge/linux-64/numpy-2.conda", "7" * 64),
]


def test_an_environment_whose_train_owned_packages_all_came_from_the_private_channel_passes():
    verifier.verify_environment(RECEIPTS, GOOD)


@pytest.mark.parametrize(
    ("label", "records"),
    [
        (
            "public substitute",
            [GOOD[0], installed("rapids", "https://conda.anaconda.org/rapidsai/noarch/rapids-1.conda", "6" * 64)],
        ),
        ("other channel path", [GOOD[0], installed("rapids", "file:///elsewhere/noarch/rapids-1.conda", "6" * 64)]),
        ("different bytes", [GOOD[0], installed("rapids", GOOD[1]["url"], "0" * 64)]),
        ("different name at the path", [GOOD[0], installed("rapids", GOOD[0]["url"], "5" * 64)]),
        ("required package missing", [GOOD[0]]),
    ],
)
def test_an_environment_with_a_public_or_altered_train_package_is_refused(label, records):
    with pytest.raises(ValueError):
        verifier.verify_environment(RECEIPTS, records)


# ------------------------------------------------------------------------------------------------- reuse

SKIP = "steps.row-reuse.outputs.reused != 'true'"
# Docker's rows are not in the release run's reuse plan, so a hit here is not a planned build that reused (--unplanned).
FETCH = (
    "candidate-row-reuse --unplanned --fetch-payloads '*.oci-image.json' --into .release-candidate-artifacts/container"
)


def test_a_row_is_keyed_on_the_callers_identity_and_its_own_matrix_row():
    _, prepare = step("build", "Prepare frozen candidate build inputs")
    assert prepare["with"]["row-entrypoint"] == "docker-images-build-release"
    assert prepare["with"]["row-identity"] == "${{ inputs.candidate-row-identity }}"
    assert prepare["with"]["row-matrix"] == "${{ toJSON(matrix) }}"


UPLOADS = tuple(f"Upload the {kind} image record for the multiarch manifest job" for kind in KINDS)


def test_a_hit_recovers_both_image_records_into_the_directory_the_uploads_read():
    index, reuse = step("build", "row-reuse")
    assert index > step("build", "Prepare frozen candidate build inputs")[0]
    assert reuse["if"] == "${{ env.RELEASE_CANDIDATE_ROW_REUSE_KEY != '' }}"
    assert reuse["run"].strip() == FETCH
    for kind, name in zip(KINDS, UPLOADS, strict=True):
        _, upload = step("build", name)
        assert upload["with"]["path"] == f".release-candidate-artifacts/container/image-{kind}-*.oci-image.json"
        # A hit that brought back only one of the pair fails here rather than indexing half a variant.
        assert upload["with"]["if-no-files-found"] == "error"


def test_a_hit_skips_every_step_that_builds_pushes_or_publishes_but_still_uploads_the_records():
    steps = job("build")["steps"]
    first = step("build", "row-reuse")[0]
    for later in steps[first + 1 :]:
        if later.get("name") in UPLOADS:
            assert "if" not in later
            continue
        assert SKIP in later.get("if", ""), later.get("name") or later["uses"]


def test_the_checks_before_the_hit_still_run_for_a_reused_row():
    steps = job("build")["steps"]
    for earlier in steps[: step("build", "row-reuse")[0]]:
        assert "row-reuse" not in earlier.get("if", ""), earlier.get("name")
    assert step("build", "row")[0] < step("build", "row-reuse")[0]


def _row_channel(tmp_path):
    builds = {
        "linux-64": {
            "libcudf-1-cuda13_0.conda": "cuda13_0",
            "libcudf-1-cuda12_0.conda": "cuda12_0",
            "cudf-1-cuda13_py313_0.conda": "cuda13_py313_0",
            "cudf-1-cuda13_py312_0.conda": "cuda13_py312_0",
            "plain-1-0.conda": "0",
        },
        "linux-aarch64": {"libcudf-1-cuda13_0.conda": "cuda13_0"},
        "noarch": {
            "rapids-1-cuda13_202612110100_abc.conda": "cuda13_202612110100_abc",
            "tool-1-py_0.conda": "py_0",
            # dask-cuda's noarch: python recipe names the Python it was built with; any Python installs it.
            "daskcuda-1-py312_202612110100_abc.conda": "py312_202612110100_abc",
        },
    }
    channel = tmp_path / "channel"
    for subdir, files in builds.items():
        (channel / subdir).mkdir(parents=True)
        records = {name: {"name": name.split("-")[0], "build": build} for name, build in files.items()}
        (channel / subdir / "repodata.json").write_text(json.dumps({"packages.conda": records}))
        for name in files:
            (channel / subdir / name).write_bytes(b"archive")
    return channel


def test_a_row_keeps_only_its_platform_cuda_major_and_python_archives(tmp_path):
    channel = _row_channel(tmp_path)
    staged = tmp_path / "staged"
    platform, cuda_major, python_tag = candidate.row_package_filter("amd64", "13.4.3", "3.13")
    kept, dropped = candidate.prune_candidate_channel(channel, staged, platform, cuda_major, python_tag)
    found = sorted(str(p.relative_to(staged)) for p in staged.rglob("*") if p.is_file())
    assert found == [
        "linux-64/cudf-1-cuda13_py313_0.conda",
        "linux-64/libcudf-1-cuda13_0.conda",
        "linux-64/plain-1-0.conda",
        "noarch/daskcuda-1-py312_202612110100_abc.conda",
        "noarch/rapids-1-cuda13_202612110100_abc.conda",
        "noarch/tool-1-py_0.conda",
    ]
    assert (kept, dropped) == (6, 2)


def test_an_arm_row_never_receives_x86_archives(tmp_path):
    channel = _row_channel(tmp_path)
    staged = tmp_path / "staged"
    platform, cuda_major, python_tag = candidate.row_package_filter("arm64", "13.4.3", "3.13")
    candidate.prune_candidate_channel(channel, staged, platform, cuda_major, python_tag)
    assert not (staged / "linux-64").exists()
    assert (staged / "linux-aarch64/libcudf-1-cuda13_0.conda").is_file()


@pytest.mark.parametrize(
    "arguments", [("riscv64", "13.4.3", "3.13"), ("amd64", "13;x", "3.13"), ("amd64", "13.4.3", "3.13;x")]
)
def test_an_invalid_row_filter_is_refused(arguments):
    with pytest.raises(ValueError):
        candidate.row_package_filter(*arguments)


def test_a_row_channel_without_the_rapids_metapackage_is_refused(tmp_path):
    # conda:integration builds it; an image without it would install no train `rapids` at all.
    channel = _row_channel(tmp_path)
    for name in (channel / "noarch").glob("rapids-*.conda"):
        name.unlink()
    document = json.loads((channel / "noarch" / "repodata.json").read_text())
    document["packages.conda"] = {k: v for k, v in document["packages.conda"].items() if v["name"] != "rapids"}
    (channel / "noarch" / "repodata.json").write_text(json.dumps(document))
    platform, cuda_major, python_tag = candidate.row_package_filter("amd64", "13.4.3", "3.13")
    with pytest.raises(ValueError, match="no rapids metapackage"):
        candidate.prune_candidate_channel(channel, tmp_path / "staged", platform, cuda_major, python_tag)


def test_a_package_merely_named_like_rapids_does_not_count_as_the_metapackage(tmp_path):
    channel = _row_channel(tmp_path)
    document = json.loads((channel / "noarch" / "repodata.json").read_text())
    document["packages.conda"] = {
        "rapids-dask-dependency-1-py_0.conda" if v["name"] == "rapids" else k: (
            {**v, "name": "rapids-dask-dependency"} if v["name"] == "rapids" else v
        )
        for k, v in document["packages.conda"].items()
    }
    (channel / "noarch" / "repodata.json").write_text(json.dumps(document))
    (channel / "noarch" / "rapids-dask-dependency-1-py_0.conda").write_bytes(b"archive")
    platform, cuda_major, python_tag = candidate.row_package_filter("amd64", "13.4.3", "3.13")
    with pytest.raises(ValueError, match="no rapids metapackage"):
        candidate.prune_candidate_channel(channel, tmp_path / "staged", platform, cuda_major, python_tag)
