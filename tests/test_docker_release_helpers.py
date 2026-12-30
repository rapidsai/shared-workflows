# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""rapidsai/docker's base and notebooks images build from the frozen train and publish as one OCI index per variant.

Each row builds one architecture of one CUDA major on a native runner, FROM the private candidate conda channel: base,
then notebooks on that same base in the same builder, pushing both images to private GHCR by digest. The `index` job
runs only when both architectures of a variant succeeded, assembles one OCI
index from exactly those two manifests, reads it back by digest and records it. Build names are the ones the train
freeze emits: `<YY.MM>-cuda<major>[-<arch>]`, with the index identity `linux/amd64+linux/arm64`.
"""

import hashlib
import importlib.util
import json
import os
import stat
import subprocess  # nosec B404
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/docker-images-build-release.yaml"
HELPERS = ROOT / "ci/docker-images"
SOURCE = "b" * 40
VERSION = "26.12"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


candidate = load("candidate_containers", HELPERS / "candidate_containers.py")
verifier = load("verify_candidate_environment", HELPERS / "verify-candidate-environment.py")


def document():
    return yaml.safe_load(WORKFLOW.read_text())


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


KINDS = ("base", "notebooks")


def test_prepare_no_longer_takes_a_kind():
    with pytest.raises(SystemExit):
        candidate.main(["prepare", "--kind", "base"])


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
    assert 'ARG RAPIDS_BRANCH="release/26.12"\n' in text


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
