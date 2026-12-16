# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""The release sccache check passes only when a compile writes the shared cache and the same compile then hits it.

Release run 46293193320 compiled every project through sccache while every cache write failed, and nothing said so:
the build logs only showed "Cache write errors" equal to "Cache misses". These tests drive the check script against
a fake sccache whose scenarios model that failure and the others the check must catch.
"""

import json
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/actions/check-release-sccache/check.sh"
WORKFLOW = ROOT / ".github/workflows/release-sccache-check.yaml"
ACTION = ROOT / ".github/actions/check-release-sccache/action.yaml"

FAKE_SCCACHE = r'''#!/usr/bin/env python3
"""A stand-in for sccache's client: one compile at a time, stats as `--show-stats --stats-format json` prints them."""
import hashlib, json, os, sys
from pathlib import Path

state_path = Path(os.environ["FAKE_SCCACHE_STATE"])
scenario = os.environ["FAKE_SCCACHE"]
with open(os.environ["FAKE_SCCACHE_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")

def zero():
    return {
        "active_compilations": 0, "pending_compilations": 0,
        "uploading_compilations": 1 if scenario == "stuck-upload" else 0,
        "compile_requests": 0, "requests_executed": 0,
        "cache_hits": {"counts": {}, "adv_counts": {}}, "cache_misses": {"counts": {}, "adv_counts": {}},
        "cache_timeouts": 0, "cache_read_errors": 0, "cache_write_errors": 0, "cache_writes": 0,
        "compile_fails": 0, "dist_compiles": {}, "dist_errors": 0,
    }

state = json.loads(state_path.read_text()) if state_path.exists() else {"server": False, "objects": [], "stats": zero()}
args = sys.argv[1:]
stats = state["stats"]

def bump(field, language="C/C++"):
    stats[field]["counts"][language] = stats[field]["counts"].get(language, 0) + 1

if args == ["--stop-server"]:
    state["server"] = False
elif args == ["--start-server"]:
    state["server"] = True
elif args == ["--zero-stats"]:
    state["stats"] = zero()
elif args == ["--show-stats", "--stats-format", "json"]:
    location = "Local disk: /tmp/sccache" if scenario == "local-cache" else (
        f"s3, name: {os.environ['SCCACHE_BUCKET']}, prefix: /{os.environ['SCCACHE_S3_KEY_PREFIX']}/")
    print(json.dumps({"stats": stats, "cache_location": location, "version": "0.18.0-rapids.16"}))
elif args[:1] == ["gcc"]:
    assert state["server"], "compiled without a running server"
    source = Path(args[args.index("-c") + 1]).read_bytes()
    output = Path(args[args.index("-o") + 1])
    key = hashlib.sha256(source).hexdigest()
    stats["compile_requests"] += 1
    stats["requests_executed"] += 1
    if key in state["objects"] and scenario != "read-error":
        bump("cache_hits")
    else:
        if key in state["objects"]:
            stats["cache_read_errors"] += 1
        bump("cache_misses")
        if scenario == "dist-error":
            stats["dist_errors"] += 1
        elif scenario != "no-dist":
            stats["dist_compiles"]["i-fixture"] = stats["dist_compiles"].get("i-fixture", 0) + 1
        if scenario == "write-denied":
            stats["cache_write_errors"] += 1
        else:
            stats["cache_writes"] += 1
            state["objects"].append(key)
    output.write_bytes(b"object")
else:
    sys.exit(f"fake sccache: unexpected arguments {args}")
state_path.write_text(json.dumps(state))
'''

CONFIGURE = textwrap.dedent(
    """\
    # A stand-in for gha-tools' rapids-configure-sccache, which release build scripts source.
    if [[ "${FAKE_CONFIGURE:-}" != no-launcher ]]; then
        export CMAKE_C_COMPILER_LAUNCHER=sccache
    fi
    export SCCACHE_BUCKET="${SCCACHE_BUCKET:-rapids-sccache-east}"
    if [[ "${FAKE_CONFIGURE:-}" != no-scheduler ]]; then
        export SCCACHE_DIST_SCHEDULER_URL=https://amd64.linux.sccache.rapids.nvidia.com
    fi
    """
)


@pytest.fixture
def check(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sccache").write_text(FAKE_SCCACHE)
    (bin_dir / "sccache").chmod(0o755)
    (bin_dir / "rapids-configure-sccache").write_text(CONFIGURE)
    log = tmp_path / "sccache-calls.log"
    log.touch()

    def run(scenario="ok", **changes):
        environment = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "FAKE_SCCACHE": scenario,
            "FAKE_SCCACHE_STATE": str(tmp_path / "sccache-state.json"),
            "FAKE_SCCACHE_LOG": str(log),
            "RAPIDS_RELEASE_CANDIDATE_SCCACHE": "true",
            "AWS_ACCESS_KEY_ID": "fixture-key-id",
            "AWS_SECRET_ACCESS_KEY": "fixture-secret",
            "AWS_SESSION_TOKEN": "fixture-session",
            "SCCACHE_DIST_AUTH_TOKEN": "fixture-dist-token",
            "GITHUB_RUN_ID": "46293193320",
            "GITHUB_RUN_ATTEMPT": "1",
            "CHECK_SETTLE_ATTEMPTS": "3",
            "CHECK_SETTLE_SECONDS": "0",
        }
        for name, value in changes.items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        result = subprocess.run(["bash", str(SCRIPT)], env=environment, capture_output=True, text=True)
        compiles = [line for line in log.read_text().splitlines() if line.startswith("gcc ")]
        return result, compiles

    return run


def test_a_written_and_then_hit_compile_passes(check):
    result, compiles = check()
    assert result.returncode == 0, result.stderr
    assert len(compiles) == 2
    # Both compiles are of one file, and the check names what it proved.
    assert compiles[0] == compiles[1]
    assert "wrote rapids-sccache-east" in result.stdout
    assert "read it back" in result.stdout


def test_each_run_compiles_a_source_no_earlier_run_cached(check, tmp_path):
    check()
    first_key = json.loads((tmp_path / "sccache-state.json").read_text())["objects"]
    result, _ = check(GITHUB_RUN_ATTEMPT="2")
    assert result.returncode == 0, result.stderr
    second_key = json.loads((tmp_path / "sccache-state.json").read_text())["objects"]
    # A new attempt adds its own object: it could not have passed on an entry an earlier run wrote.
    assert len(second_key) == len(first_key) + 1


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        # Release run 46293193320: every miss was a failed write.
        ("write-denied", "1 cache write error"),
        ("read-error", "1 cache read error"),
        ("no-dist", "was not compiled by sccache-dist"),
        ("dist-error", "1 failed distributed compile"),
        ("local-cache", "not the rapids-sccache-east bucket"),
        ("stuck-upload", "still uploading"),
    ],
)
def test_a_cache_that_does_not_work_fails_the_check(check, scenario, message):
    result, _ = check(scenario)
    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"AWS_SESSION_TOKEN": None}, "release-build role was not assumed"),
        ({"AWS_ACCESS_KEY_ID": ""}, "release-build role was not assumed"),
        # setup-sccache-dist writes the literal "null" when the token exchange fails.
        ({"SCCACHE_DIST_AUTH_TOKEN": "null"}, "token exchange failed"),
        ({"SCCACHE_DIST_AUTH_TOKEN": None}, "token exchange failed"),
        ({"FAKE_CONFIGURE": "no-launcher"}, "did not make sccache the compiler launcher"),
        ({"FAKE_CONFIGURE": "no-scheduler"}, "did not configure an sccache-dist scheduler"),
        ({"GITHUB_RUN_ID": None}, "GITHUB_RUN_ID"),
        ({"RAPIDS_RELEASE_CANDIDATE_SCCACHE": None}, "must be true or false"),
        ({"RAPIDS_RELEASE_CANDIDATE_SCCACHE": "yes"}, "must be true or false"),
    ],
)
def test_missing_setup_fails_before_any_compile(check, changes, message):
    result, compiles = check(**changes)
    assert result.returncode != 0
    assert message in result.stderr
    assert compiles == []


def test_a_train_without_sccache_has_nothing_to_check(check, tmp_path):
    # The final tag build runs with the train's sccache policy off; the check must not need the cache then.
    result, compiles = check(
        "write-denied", RAPIDS_RELEASE_CANDIDATE_SCCACHE="false", AWS_SESSION_TOKEN=None, SCCACHE_DIST_AUTH_TOKEN=None
    )
    assert result.returncode == 0, result.stderr
    assert "sccache policy is off" in result.stdout
    assert compiles == []
    assert (tmp_path / "sccache-calls.log").read_text() == ""


def load(path):
    return yaml_load(path.read_text())


def yaml_load(text):
    import yaml

    return yaml.safe_load(text)


def test_the_workflow_checks_each_architecture_in_the_trains_wheel_image():
    workflow = load(WORKFLOW)
    job = workflow["jobs"]["check"]
    assert job["runs-on"] == "linux-${{ matrix.ARCH }}-${{ inputs.node_type }}"
    assert job["strategy"] == {"fail-fast": False, "matrix": "${{ fromJSON(inputs.candidate-matrix) }}"}
    assert job["container"]["image"] == "${{ fromJSON(inputs.candidate-image-map)[matrix.candidate_image_key] }}"
    assert job["container"]["env"]["RAPIDS_RELEASE_CANDIDATE_SCCACHE"] == "${{ inputs.sccache }}"
    assert job["permissions"] == {"contents": "read", "id-token": "write", "packages": "read"}
    steps = job["steps"]
    names = [step.get("name") for step in steps]
    image = steps[names.index("Require the train's verified wheel image")]
    assert image["env"]["FAMILY"] == "ci-wheel"
    credentials = steps[names.index("Configure release-build credentials")]
    assert credentials["with"]["role-to-assume"] == "arn:aws:iam::279114543810:role/gha-oidc-rc-release-build"
    assert credentials["if"] == "${{ inputs.sccache == 'true' }}"
    check = steps[names.index("Write and read back the shared compiler cache")]
    assert check["uses"] == "$/.github/actions/check-release-sccache"
    # The same sccache setup as a release build, bounded so a broken scheduler fails in minutes, not two hours.
    setup = steps[names.index("Setup sccache-dist")]
    assert setup["uses"].startswith("rapidsai/shared-actions/setup-sccache-dist@")
    assert setup["with"]["max-retries"] == 2
    assert setup["with"]["request-timeout"] == 300
    assert job["timeout-minutes"] <= 30


def test_the_workflow_uses_the_same_setup_action_commit_as_the_wheel_release_build():
    def setup(path, job):
        steps = load(path)["jobs"][job]["steps"]
        return next(step["uses"] for step in steps if step.get("name") == "Setup sccache-dist")

    assert setup(WORKFLOW, "check") == setup(ROOT / ".github/workflows/wheels-build-release.yaml", "build")


def test_the_action_runs_the_checked_in_script_in_a_login_shell():
    action = load(ACTION)
    (step,) = action["runs"]["steps"]
    assert step["run"] == 'bash -l "${ACTION_PATH}/check.sh"'
    assert step["env"]["ACTION_PATH"] == "${{ github.action_path }}"
