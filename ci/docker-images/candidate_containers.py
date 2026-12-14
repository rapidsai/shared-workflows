# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""Prepare rapidsai/docker's base and notebooks images for a release-candidate build from immutable train inputs.

Ported from rapidsai/docker's release-test-build-system-enrollment branch (ci/candidate_containers.py). It differs in
what the release train now freezes (see release-scripts' container_expectations.py):

* only `base` and `notebooks` are built; cuvs-bench and cuvs-bench-cpu stay outside the train;
* one build row per (CUDA major, architecture) that builds base and then notebooks on that base, one image per
  (kind, CUDA major, architecture), named `<YY.MM>-cuda<major>-<arch>`, and one multi-arch index per (kind, CUDA
  major), named `<YY.MM>-cuda<major>`; Python is not part of the name, so a second Python version for one CUDA major
  is refused rather than silently colliding;
* the docker checkout is a parameter (the workflow checks it out at the train's frozen commit), not the repository
  this file lives in.

Every input comes from the train or the docker checkout at the train's commit. A missing or unpinned input raises.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess  # nosec B404 - invokes a validated tool allowlist without a shell.
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = {"git", "docker", "bash", "python3", "rattler-index"}
KINDS = ("base", "notebooks")
ARCHES = ("amd64", "arm64")
INTEGRATION = "integration"
REVISION = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
VERSION = re.compile(r"[0-9]{2}\.[0-9]{2}")
DROPPED_NATIVE_KEYS = {"ARCHES", "BUILD_CUVS_BENCH_CPU_IMAGE"}


def run(arguments, *, cwd, env=None, stream=False):
    """Invoke only installed build tools, without interpreting shell input."""
    if arguments[0] not in TOOLS:
        raise ValueError("unsupported candidate build tool")
    executable = shutil.which(arguments[0])
    if executable is None:
        raise ValueError(f"required candidate tool is unavailable: {arguments[0]}")
    # The executable is resolved from the reviewed job PATH; arguments are never shell code.
    result = subprocess.run(  # noqa: S603 # nosec B603
        [executable, *arguments[1:]],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=not stream,
        text=True,
    )
    return (result.stdout or "").strip()


def _key(row):
    return json.dumps(row, sort_keys=True)


def container_matrix(native, version):
    """Expand docker's own native matrix into one row per (CUDA major, architecture).

    Each row builds both kinds: base, then notebooks FROM that base in the same builder. So the row pulls the train's
    channel once and builds the base stage once, and the published notebooks image is the published base plus its
    own layers.
    """
    if not VERSION.fullmatch(version):
        raise ValueError("invalid frozen container version")
    result = []
    for row in native["include"]:
        cuda = row["CUDA_TAG"]
        if not isinstance(cuda, str) or not cuda.isdigit() or not str(row["CUDA_VER"]).startswith(cuda + "."):
            raise ValueError("native matrix row has an invalid CUDA major")
        if sorted(row["ARCHES"]) != list(ARCHES):
            raise ValueError("native matrix row must build exactly the amd64 and arm64 architectures")
        base = {key: value for key, value in row.items() if key not in DROPPED_NATIVE_KEYS}
        if "KIND" in base:
            raise ValueError("native matrix row names a KIND; every row builds both base and notebooks")
        for arch in ARCHES:
            result.append({**base, "ARCH": arch})
    names = [(row["CUDA_TAG"], row["ARCH"]) for row in result]
    if not result or len(set(names)) != len(names):
        raise ValueError("native matrix has more than one row for a CUDA major (names would collide) or is empty")
    return {"include": result}


def index_matrix(matrix):
    """One row per variant (kind, CUDA major); each build row makes both kinds, for both architectures."""
    majors = {}
    for row in matrix["include"]:
        if "KIND" in row:
            # A release file written when each kind had its own row; it has to be regenerated.
            raise ValueError("build rows must not name a KIND: each row builds base and notebooks")
        majors.setdefault(row["CUDA_TAG"], []).append(row)
    result = []
    for cuda, rows in sorted(majors.items()):
        if sorted(row["ARCH"] for row in rows) != list(ARCHES):
            raise ValueError(f"CUDA {cuda} is not built for both architectures")
        result.extend({"KIND": kind, "CUDA_VER": rows[0]["CUDA_VER"], "CUDA_TAG": cuda} for kind in KINDS)
    if not result:
        raise ValueError("the matrix holds no image variants")
    return {"include": result}


def check_matrix(given, expected, row=None, variant=None):
    """The caller's matrix must be exactly what docker produces at the train's commit, and hold this row or variant."""
    if sorted(map(_key, given["include"])) != sorted(map(_key, expected["include"])):
        raise ValueError("the caller's matrix is not the matrix docker produces at the train's commit")
    if (row is None) == (variant is None):
        raise ValueError("name exactly one of a build row or an index variant")
    if row is not None and _key(row) not in set(map(_key, given["include"])):
        raise ValueError("this build row is not in the matrix")
    if variant is not None and _key(variant) not in set(map(_key, index_matrix(expected)["include"])):
        raise ValueError("this index variant is not in the matrix")


def frozen_sources(train):
    """The sources the image build consumes, each a full commit SHA the train froze."""
    revision = train.get("source_revisions", {}).get(INTEGRATION, "")
    repository = train.get("github_repositories", {}).get(INTEGRATION, "")
    if not REVISION.fullmatch(revision) or not REPOSITORY.fullmatch(repository):
        raise ValueError(f"missing frozen container source: {INTEGRATION}")
    sources = {INTEGRATION: {"repository": repository, "revision": revision}}
    dfg = train.get("build_tool_revisions", {}).get("dependency-file-generator", "")
    if not REVISION.fullmatch(dfg):
        raise ValueError("missing frozen dependency-file-generator source")
    sources["dependency-file-generator"] = {"repository": "rapidsai/dependency-file-generator", "revision": dfg}
    metadata = train.get("rapids_metadata_revision", "")
    if not REVISION.fullmatch(metadata):
        raise ValueError("missing frozen rapids-metadata source")
    sources["rapids-metadata"] = {"repository": "rapidsai/rapids-metadata", "revision": metadata}
    return sources


def checkout_source(source, destination, root):
    run(["git", "init", "--quiet", str(destination)], cwd=root)
    run(
        ["git", "-C", str(destination), "remote", "add", "origin", f"https://github.com/{source['repository']}.git"],
        cwd=root,
    )
    run(["git", "-C", str(destination), "fetch", "--quiet", "--depth", "1", "origin", source["revision"]], cwd=root)
    run(["git", "-C", str(destination), "checkout", "--quiet", "--detach", "FETCH_HEAD"], cwd=root)
    if run(["git", "-C", str(destination), "rev-parse", "HEAD"], cwd=root) != source["revision"]:
        raise ValueError("container source checkout is not the frozen commit")


def replace_once(source, before, after):
    if source.count(before) != 1:
        raise ValueError(f"candidate Dockerfile requires one reviewed statement: {before}")
    return source.replace(before, after, 1)


def candidate_dockerfile(source, dfg_source, metadata_source, version):
    """Inject a private channel and verification without changing docker's public Dockerfile.

    Every statement the hooks anchor on must occur exactly once; a Dockerfile that moved on is refused rather than
    built without the verification. docker names its own branch: main, or release/<version> once the train's branch
    is cut; a release branch for any other version is refused.
    """
    if not VERSION.fullmatch(version):
        raise ValueError("invalid frozen container version")
    injection = (
        "COPY candidate-package-receipts.json /candidate-package-receipts.json\n"
        "COPY scripts/verify-candidate-environment.py /verify-candidate-environment.py\n"
    )
    if "COPY condarc /" not in source:
        raise ValueError("candidate Dockerfile requires one reviewed statement: COPY condarc /")
    source = source.replace("COPY condarc /", injection + "COPY condarc /")
    branch = re.compile(rf'^ARG RAPIDS_BRANCH="(?:main|release/{re.escape(version)})"$', re.MULTILINE)
    statements = branch.findall(source)
    if len(re.findall(r"^ARG RAPIDS_BRANCH=", source, flags=re.MULTILINE)) != 1 or len(statements) != 1:
        raise ValueError(
            f'candidate Dockerfile requires one reviewed statement: ARG RAPIDS_BRANCH="main|release/{version}"'
        )
    source = replace_once(source, statements[0], statements[0] + "\nENV RAPIDS_RELEASE_CANDIDATE=1")
    source = replace_once(
        source,
        "COPY notebooks.sh /notebooks.sh",
        "COPY notebooks.sh /notebooks.sh\nCOPY candidate-source-manifest.json /candidate-source-manifest.json",
    )
    source = replace_once(
        source,
        "'rapids-dependency-file-generator==1.*,>=1.22'",
        f"'rapids-metadata @ git+https://github.com/{metadata_source['repository']}.git@{metadata_source['revision']}'\n"
        f"  'rapids-dependency-file-generator @ git+https://github.com/{dfg_source['repository']}.git@{dfg_source['revision']}'",
    )
    # Every runtime target retains the real installs, then verifies their candidate origins.
    source = replace_once(
        source, "# Notebooks image\n", "RUN python /verify-candidate-environment.py\n\n# Notebooks image\n"
    )
    source += "\nRUN python /verify-candidate-environment.py\n"
    # Mount the channel only while building so the OCI image does not retain all train archives.
    return re.sub(
        r"^RUN\s",
        "RUN --mount=type=bind,source=candidate-channel,target=/candidate-channel,readonly ",
        source,
        flags=re.MULTILINE,
    )


# Channels an external component may be published to. Never a nightly channel.
EXTERNAL_CONDA_CHANNELS = frozenset({"rapidsai"})


def external_conda_packages(train):
    """The train's external components' Conda packages: {name: {version, channel}}, validated.

    External components release on their own schedule; the train records each one's reviewed exact version and the
    channel it is published to, and never builds it.
    """
    components = train.get("external_components", {})
    if not isinstance(components, dict):
        raise ValueError("release train external component record must be a mapping")
    packages = {}
    for repository, component in sorted(components.items()):
        version, channel = component.get("version"), component.get("conda_channel")
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ValueError(f"external component {repository!r} has no exact version")
        if channel not in EXTERNAL_CONDA_CHANNELS:
            raise ValueError(f"external component {repository!r} names an unreviewed Conda channel {channel!r}")
        for name in component.get("conda_packages", []):
            packages[name] = {"version": version, "channel": channel}
    return packages


def external_conda_channels(train):
    """The Conda channels the train's external components come from, to read after conda-forge."""
    return tuple(sorted({package["channel"] for package in external_conda_packages(train).values()}))


def candidate_condarc(external_channels):
    """The image's condarc: the private candidate channel, conda-forge, then any external component channel."""
    for channel in external_channels:
        if channel not in EXTERNAL_CONDA_CHANNELS:
            raise ValueError(f"unreviewed external component Conda channel {channel!r}")
    listed = "".join(f"  - {channel}\n" for channel in ("file:///candidate-channel", "conda-forge", *external_channels))
    return f"auto_update_conda: false\nchannel_priority: strict\nchannels:\n{listed}"


def package_receipts(channel, owned_names, required, external=None):
    packages = {}
    for platform in ("linux-64", "linux-aarch64", "noarch"):
        index = channel / platform / "repodata.json"
        if not index.exists():
            continue
        document = json.loads(index.read_text())
        for filename, record in {**document.get("packages", {}), **document.get("packages.conda", {})}.items():
            if Path(filename).name != filename or not re.fullmatch(r"[0-9a-f]{64}", record.get("sha256", "")):
                raise ValueError("private channel has an invalid package receipt")
            packages[f"{platform}/{filename}"] = {"name": record["name"], "sha256": record["sha256"]}
    return {
        "schema_version": 1,
        "owned_names": sorted(owned_names | {"rapids"}),
        "required": required,
        "packages": packages,
        **({"external": dict(sorted(external.items()))} if external else {}),
    }


def validated_sources(train, source_inputs):
    """Require the producer's consumed sources in the common build-input receipt."""
    sources = frozen_sources(train)
    for name, source in sources.items():
        family = "sources" if name == INTEGRATION else "build_tools"
        if source_inputs.get(family, {}).get(name) != source:
            raise ValueError(f"container source is absent from the validated build input receipt: {name}")
    return sources


def aggregate_dockerfile(miniforge, version, cuda, datetime_string, arch, external_channels=()):
    """Build integration's rapids metapackage from the train's channel, as integration's ci/build_python.sh does.

    integration has had no conda/recipes/versions.yaml since #884, so no variant file is named.
    """
    if not re.fullmatch(r"[0-9A-Za-z.-]+", miniforge) or not re.fullmatch(r"[0-9A-Za-z.]+", version):
        raise ValueError("invalid frozen aggregate build version")
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", cuda):
        raise ValueError("invalid aggregate CUDA version")
    if not re.fullmatch(r"[0-9]{12}", datetime_string):
        raise ValueError("aggregate build datetime must match the declared build input")
    host_platforms = {"amd64": "linux-64", "arm64": "linux-aarch64"}
    if arch not in host_platforms:
        raise ValueError(f"unsupported aggregate architecture {arch!r}")
    for channel in external_channels:
        if channel not in EXTERNAL_CONDA_CHANNELS:
            raise ValueError(f"unreviewed external component Conda channel {channel!r}")
    external = "".join(f"--channel {channel} " for channel in external_channels)
    return (
        f"FROM condaforge/miniforge3:{miniforge} AS aggregate\n"
        "COPY integration /source\nCOPY channel /channel\nWORKDIR /source\n"
        f"ENV RAPIDS_PACKAGE_VERSION={version} RAPIDS_CUDA_VERSION={cuda} RAPIDS_DATETIME_STRING={datetime_string}\n"
        "RUN conda install -y --override-channels -c conda-forge rattler-build=0.76.1 && "
        "rattler-build build --experimental --recipe conda/recipes/rapids "
        f"--channel /channel --channel conda-forge {external}--host-platform {host_platforms[arch]} "
        "--test skip --output-dir /out\n"
        "FROM scratch\nCOPY --from=aggregate /out/noarch /noarch\n"
    )


def stage_aggregate_channel(channel, destination):
    """Copy only the channel's repodata into the aggregate build's context.

    The metapackage's host dependencies come from conda-forge and its run dependencies are never installed, so the
    build reads the channel's index but no archive. Sending every train archive took 216 s for 14 GB per image row
    (run 49369699589). A host dependency that did need a private archive would fail on the missing file.
    """
    channel, destination = Path(channel), Path(destination)
    indexes = sorted(channel.glob("*/repodata.json"))
    if not indexes:
        raise ValueError("private candidate Conda channel has no repodata.json to stage")
    for index in indexes:
        (destination / index.parent.name).mkdir(parents=True)
        shutil.copy2(index, destination / index.parent.name / index.name)


def row_package_filter(arch, cuda, python):
    """The (platform, CUDA tag, Python tag) that decide which channel archives one image row can install."""
    platforms = {"amd64": "linux-64", "arm64": "linux-aarch64"}
    if arch not in platforms:
        raise ValueError(f"unsupported container architecture {arch!r}")
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", cuda):
        raise ValueError("invalid CUDA version")
    if not re.fullmatch(r"[0-9]+\.[0-9]+", python):
        raise ValueError("invalid Python version")
    return platforms[arch], cuda.split(".")[0], "py" + python.replace(".", "")


def prune_candidate_channel(channel, destination, platform, cuda_major, python_tag):
    """Copy the archives one image row can install from the indexed channel, and return (kept, dropped) counts.

    Only the row's platform and noarch are kept. Within them an archive is dropped only when its build string names
    a different CUDA major (`cuda12`) or Python minor (`py312`) as a whole `_`-separated token; a build that names
    neither is kept. Dropping every build of a train-owned name is not silent: conda cannot then take that name from
    the channel, and verify-candidate-environment rejects a public substitute. The caller re-indexes `destination`.
    """
    channel, destination = Path(channel), Path(destination)
    kept = dropped = 0
    for subdir in (platform, "noarch"):
        index = channel / subdir / "repodata.json"
        if not index.exists():
            continue
        document = json.loads(index.read_text())
        (destination / subdir).mkdir(parents=True)
        for filename, record in {**document.get("packages", {}), **document.get("packages.conda", {})}.items():
            if Path(filename).name != filename:
                raise ValueError("private channel has an invalid package filename")
            tokens = str(record.get("build", "")).split("_")
            cuda_tags = {token for token in tokens if re.fullmatch(r"cuda[0-9]+", token)}
            python_tags = {token for token in tokens if re.fullmatch(r"py[0-9]+", token)}
            if (cuda_tags and f"cuda{cuda_major}" not in cuda_tags) or (python_tags and python_tag not in python_tags):
                dropped += 1
                continue
            shutil.copy2(channel / subdir / filename, destination / subdir / filename)
            kept += 1
    return kept, dropped


def prepare_context(root, train, source_inputs, channel, gha_tools, arch, cuda, datetime_string, python):
    """Build the `rapids` metapackage from the frozen integration source and stage the context both images build from."""
    import yaml  # only the build row needs it; the plan and index jobs run on a bare Python

    if arch not in ARCHES:
        raise ValueError("unsupported container architecture")
    sources = validated_sources(train, source_inputs)
    channel = Path(channel).resolve()
    if not channel.is_dir():
        raise ValueError("private candidate Conda channel is missing")
    context = root / "context"
    work = root / ".candidate-state"
    work.mkdir(exist_ok=True)
    aggregate = work / "aggregate"
    aggregate.mkdir()
    checkout_source(sources[INTEGRATION], aggregate / "integration", root)
    stage_aggregate_channel(channel, aggregate / "channel")
    version = train["version_contract"]["package_versions"]["conda"]
    miniforge = str(yaml.safe_load((root / "versions.yaml").read_text())["MINIFORGE_VER"])
    external_packages = external_conda_packages(train)
    external_channels = external_conda_channels(train)
    (aggregate / "Dockerfile").write_text(
        aggregate_dockerfile(miniforge, version, cuda, datetime_string, arch, external_channels)
    )
    run(
        [
            "docker",
            "buildx",
            "build",
            "--platform",
            f"linux/{arch}",
            "--output",
            f"type=local,dest={aggregate / 'output'}",
            str(aggregate),
        ],
        cwd=root,
        stream=True,
    )
    outputs = list((aggregate / "output/noarch").glob("rapids-*.conda"))
    if len(outputs) != 1:
        raise ValueError("frozen integration recipe did not produce exactly one RAPIDS aggregate")
    shutil.copy2(outputs[0], channel / "noarch" / outputs[0].name)
    # rattler-index is installed by the caller; public RAPIDS channels serve only the train's external components.
    run(["rattler-index", "fs", "--max-parallel", "1", str(channel)], cwd=root)
    platform, cuda_major, python_tag = row_package_filter(arch, cuda, python)
    kept, dropped = prune_candidate_channel(channel, context / "candidate-channel", platform, cuda_major, python_tag)
    if not list((context / "candidate-channel" / "noarch").glob("rapids-*.conda")):
        raise ValueError("the pruned candidate channel lost the RAPIDS aggregate")
    print(f"candidate channel for {platform} cuda{cuda_major} {python_tag}: kept {kept} archives, dropped {dropped}")
    run(["rattler-index", "fs", "--max-parallel", "1", str(context / "candidate-channel")], cwd=root)
    for member in (context / "candidate-channel").rglob("*"):
        member.chmod(0o755 if member.is_dir() else 0o644)
    (context / "condarc").write_text(candidate_condarc(external_channels))
    manifest = {
        "schema_version": 1,
        "source_revisions": {name: source["revision"] for name, source in sources.items()},
        "github_repositories": {name: source["repository"] for name, source in sources.items()},
    }
    (context / "candidate-source-manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\n")
    if (
        run(["git", "-C", str(gha_tools), "rev-parse", "HEAD"], cwd=root)
        != train["build_implementation_revisions"]["gha-tools"]
    ):
        raise ValueError("image gha-tools are not the frozen tool revision")
    shutil.copytree(Path(gha_tools) / "tools", context / "candidate-gha-tools")
    installer = "#!/bin/bash\nset -euo pipefail\ncp -a /candidate-gha-tools/. /usr/local/bin/\n"
    (context / "scripts/install-gha-tools").write_text(installer)
    shutil.copy2(HERE / "verify-candidate-environment.py", context / "scripts/verify-candidate-environment.py")
    ignore = context / ".dockerignore"
    ignore.write_text(
        ignore.read_text()
        + "\n!candidate-channel/\n!candidate-channel/**\n!candidate-gha-tools/\n!candidate-gha-tools/**\n"
        "!candidate-source-manifest.json\n!candidate-package-receipts.json\n!scripts/verify-candidate-environment.py\n"
    )
    owned = {
        package for unit in train["release_units"] if unit["artifact_family"] == "conda" for package in unit["packages"]
    }
    receipts = package_receipts(channel, owned, ["rapids", "rapids-cli"], external_packages)
    (context / "candidate-package-receipts.json").write_text(json.dumps(receipts, sort_keys=True) + "\n")
    text = candidate_dockerfile(
        (root / "Dockerfile").read_text(),
        sources["dependency-file-generator"],
        sources["rapids-metadata"],
        train["version_contract"]["package_versions"]["container"],
    )
    text = re.sub(r"^(FROM .+)$", r"\1\nCOPY candidate-gha-tools /candidate-gha-tools", text, flags=re.MULTILINE)
    (work / "candidate.Dockerfile").write_text(text)


def expected_matrix(root, train):
    native = json.loads(run(["bash", "ci/compute-matrix.sh"], cwd=root))
    return container_matrix(native, train["version_contract"]["package_versions"]["container"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["matrix", "check-matrix", "index-matrix", "prepare"])
    parser.add_argument("--docker-root", default=".", type=Path)
    parser.add_argument("--train-file", type=Path)
    parser.add_argument("--matrix", help="the caller's per-architecture matrix, as JSON")
    parser.add_argument("--row", help="this build row, as JSON")
    parser.add_argument("--variant", help="this index variant, as JSON")
    parser.add_argument("--arch")
    parser.add_argument("--cuda-version")
    parser.add_argument("--python-version")
    args = parser.parse_args(argv)
    root = args.docker_root.resolve()
    if args.command == "index-matrix":
        print(json.dumps(index_matrix(json.loads(args.matrix)), separators=(",", ":")))
        return
    train = json.loads(args.train_file.read_text())
    if args.command == "matrix":
        print(json.dumps(expected_matrix(root, train), separators=(",", ":")))
    elif args.command == "check-matrix":
        given = json.loads(args.matrix)
        check_matrix(
            given,
            expected_matrix(root, train),
            json.loads(args.row) if args.row else None,
            json.loads(args.variant) if args.variant else None,
        )
        index_matrix(given)
    else:
        if not args.python_version:
            raise ValueError("prepare needs --python-version")
        prepare_context(
            root,
            train,
            json.loads(Path(os.environ["RELEASE_CANDIDATE_SOURCE_INPUTS"]).read_text()),
            os.environ["RAPIDS_CANDIDATE_CONDA_CHANNEL"],
            args.train_file.parent / "gha-tools",
            args.arch,
            args.cuda_version,
            os.environ["RAPIDS_DATETIME_STRING"],
            args.python_version,
        )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"candidate container error: {error}", file=sys.stderr)
        sys.exit(1)
