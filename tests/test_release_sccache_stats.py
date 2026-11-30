# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
"""A release build fails on sccache cache errors, but only after its outputs are uploaded and cataloged.

Release run 46293193320's cuvs cpp-build outlived its one-hour AWS session and logged 12,359 sccache cache read errors,
yet the build passed. sccache keeps its counters in the server for the server's lifetime, and RAPIDS build scripts
stop the server when they finish, so reading `--show-stats` after the build sees a new server's zeros. These tests
drive the action's script against a fake sccache whose server keeps counters only while it runs, as the real one does.
"""

import json
import os
import shutil
import subprocess  # nosec B404 - runs the checked-in script with bash and fixed test inputs
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/actions/release-sccache-stats/stats.sh"
ACTION = ROOT / ".github/actions/release-sccache-stats/action.yaml"
WORKFLOWS = ROOT / ".github/workflows"
BASH = shutil.which("bash")

FAKE_SCCACHE = r'''#!/usr/bin/env python3
"""A stand-in for sccache: a server that keeps counters only while it runs, and the client calls build scripts make."""
import json, os, sys
from pathlib import Path

state_path = Path(os.environ["FAKE_SCCACHE_STATE"])
scenario = os.environ.get("FAKE_SCCACHE", "ok")
with open(os.environ["FAKE_SCCACHE_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")

def zero():
    return {
        "active_compilations": 0, "pending_compilations": 0, "uploading_compilations": 0,
        "compile_requests": 0, "requests_executed": 0,
        "cache_hits": {"counts": {}, "adv_counts": {}}, "cache_misses": {"counts": {}, "adv_counts": {}},
        "cache_timeouts": 0, "cache_read_errors": 0, "cache_write_errors": 0, "cache_writes": 0,
        "compile_fails": 0, "dist_compiles": {}, "dist_errors": 0,
    }

state = json.loads(state_path.read_text()) if state_path.exists() else {"server": None}
args = sys.argv[1:]

def start():
    if state["server"] is None:
        state["server"] = zero()
        log = os.environ.get("SCCACHE_ERROR_LOG")
        if log:
            with open(log, "a") as server_log:
                server_log.write("sccache server started\n")

def bump(field):
    counts = state["server"][field]["counts"]
    counts["C/C++"] = counts.get("C/C++", 0) + 1

if args == ["--stop-server"]:
    if state["server"] is None:
        sys.exit("sccache: error: couldn't connect to server")
    print("Stopping sccache server...")
    state["server"] = None
elif args == ["--start-server"]:
    start()
elif args == ["--zero-stats"]:
    start()
    state["server"] = zero()
elif args == ["--show-stats", "--stats-format", "json"]:
    # With no server, sccache prints a new server's zeros rather than an error.
    stats = state["server"] if state["server"] is not None else zero()
    if scenario == "stuck-upload" and state["server"] is not None:
        stats = {**stats, "uploading_compilations": 1}
    if scenario == "renamed-fields" and state["server"] is not None:
        stats = {key: value for key, value in stats.items() if key != "cache_read_errors"}
    print(json.dumps({"stats": stats, "cache_location": "s3, name: rapids-sccache-east, prefix: /", "version": "0.18.0-rapids.16"}))
elif args[:1] == ["gcc"]:
    start()
    server = state["server"]
    server["compile_requests"] += 1
    if scenario == "fail-compile":
        state_path.write_text(json.dumps(state))
        sys.exit(1)
    if scenario == "hit":
        bump("cache_hits")
    else:
        bump("cache_misses")
        server["dist_compiles"]["i-fixture"] = server["dist_compiles"].get("i-fixture", 0) + 1
        if scenario == "expired":
            server["cache_read_errors"] += 1
            server["cache_write_errors"] += 1
        elif scenario == "timeout":
            server["cache_timeouts"] += 1
        else:
            server["cache_writes"] += 1
else:
    sys.exit(f"fake sccache: unexpected arguments {args}")
state_path.write_text(json.dumps(state))
'''

# The shape of rmm's and kvikio's ci/build_*.sh: stop any server, build through sccache, print stats, stop it.
BUILD_SCRIPT = """
sccache --stop-server 2>/dev/null || true
sccache gcc -c a.c -o a.o
sccache gcc -c b.c -o b.o
sccache --stop-server >/dev/null 2>&1 || true
"""


@pytest.fixture
def job(tmp_path):
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "sccache").write_text(FAKE_SCCACHE)
    (fake_bin / "sccache").chmod(0o755)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    github_path = tmp_path / "github-path"
    github_env = tmp_path / "github-env"
    github_path.touch()
    github_env.touch()
    calls = tmp_path / "sccache-calls.log"
    calls.touch()
    server_log = tmp_path / "artifacts/sccache.log"
    server_log.parent.mkdir()

    class Job:
        def __init__(self):
            self.base = {
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "HOME": str(tmp_path),
                "TMPDIR": str(tmp_path),
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_PATH": str(github_path),
                "GITHUB_ENV": str(github_env),
                "FAKE_SCCACHE_STATE": str(tmp_path / "sccache-state.json"),
                "FAKE_SCCACHE_LOG": str(calls),
                "SCCACHE_ERROR_LOG": str(server_log),
                "RAPIDS_RELEASE_CANDIDATE_SCCACHE": "true",
                "RELEASE_SCCACHE_SETTLE_ATTEMPTS": "3",
                "RELEASE_SCCACHE_SETTLE_SECONDS": "0",
            }
            self.fake_bin = fake_bin
            self.github_path = github_path
            self.github_env = github_env
            self.state = runner_temp / "release-sccache-stats"
            self.server_log = server_log

        def environment(self, changes):
            # Later steps see what earlier steps added to GITHUB_PATH and GITHUB_ENV, as on a runner.
            environment = dict(self.base)
            added = [line for line in github_path.read_text().splitlines() if line]
            if added:
                environment["PATH"] = ":".join([*reversed(added), environment["PATH"]])
            for line in github_env.read_text().splitlines():
                name, _, value = line.partition("=")
                environment[name] = value
            for name, value in changes.items():
                if value is None:
                    environment.pop(name, None)
                else:
                    environment[name] = value
            return environment

        def run(self, mode, **changes):
            return subprocess.run(  # nosec B603 - checked-in script, test-controlled environment
                [BASH, str(SCRIPT), mode], env=self.environment(changes), capture_output=True, text=True, check=False
            )

        def build(self, script=BUILD_SCRIPT, **changes):
            return subprocess.run(  # nosec B603 - test build script, test-controlled environment
                [BASH, "-c", script], env=self.environment(changes), capture_output=True, text=True, check=False,
                cwd=tmp_path,
            )

        def server_running(self):
            state = tmp_path / "sccache-state.json"
            return state.exists() and json.loads(state.read_text())["server"] is not None

        def calls(self):
            return calls.read_text().splitlines()

    return Job()


def test_a_build_without_cache_errors_passes_and_says_what_it_read(job):
    assert job.run("install").returncode == 0
    assert job.build().returncode == 0
    result = job.run("check")
    assert result.returncode == 0, result.stderr
    assert "sccache (1 server run(s)): 0 hits, 2 misses, 0 read errors, 0 write errors, 0 timeouts" in result.stdout
    assert "2 distributed compiles, 0 distributed errors" in result.stdout


def test_the_counters_are_read_before_the_build_script_stops_the_server(job):
    # After the script's stop, --show-stats alone would read a new server's zeros and pass.
    job.run("install")
    job.build(FAKE_SCCACHE="expired")
    assert not job.server_running()
    result = job.run("check")
    assert result.returncode != 0
    assert "2 cache read error(s), 2 write error(s) and 0 timeout(s)" in result.stderr
    assert "0 hits, 2 misses, 2 read errors, 2 write errors" in result.stdout
    # Its outputs were uploaded before this step; the message says so instead of implying the work is lost.
    assert "outputs are uploaded and cataloged" in result.stderr


def test_timeouts_fail_the_build(job):
    job.run("install")
    job.build(FAKE_SCCACHE="timeout")
    result = job.run("check")
    assert result.returncode != 0
    assert "0 cache read error(s), 0 write error(s) and 2 timeout(s)" in result.stderr


def test_a_server_the_build_left_running_is_stopped_and_counted(job):
    job.run("install")
    job.build("sccache gcc -c a.c -o a.o", FAKE_SCCACHE="expired")
    assert job.server_running()
    result = job.run("check")
    assert not job.server_running()
    assert result.returncode != 0
    assert "1 cache read error(s)" in result.stderr


def test_every_server_lifetime_in_the_build_counts(job):
    # A script that builds several packages may stop and restart the server between them.
    job.run("install")
    job.build(FAKE_SCCACHE="expired")
    job.build(FAKE_SCCACHE="hit")
    result = job.run("check")
    assert "sccache (2 server run(s)): 2 hits, 2 misses, 2 read errors" in result.stdout
    assert result.returncode != 0


def test_the_wrapper_passes_compiles_and_their_failures_through(job):
    job.run("install")
    result = job.build("sccache gcc -c a.c -o a.o", FAKE_SCCACHE="fail-compile")
    assert result.returncode == 1
    assert "gcc -c a.c -o a.o" in job.calls()


def test_stopping_no_server_records_nothing_and_still_fails_like_sccache(job):
    job.run("install")
    result = job.build("sccache --stop-server")
    assert result.returncode != 0
    assert "couldn't connect to server" in result.stderr
    assert list((job.state / "lifetimes").iterdir()) == []


def test_a_build_that_compiled_nothing_through_sccache_has_nothing_to_check(job):
    job.run("install")
    job.build("sccache --stop-server 2>/dev/null || true")
    result = job.run("check")
    assert result.returncode == 0, result.stderr
    assert "no sccache server ran during this build" in result.stdout


def test_a_server_stopped_behind_the_wrappers_back_fails(job):
    # A script that called sccache by absolute path would stop the server without its counters being read.
    job.run("install")
    real = job.fake_bin / "sccache"
    job.build(f"{real} gcc -c a.c -o a.o; {real} --stop-server", FAKE_SCCACHE="expired")
    assert job.server_log.stat().st_size > 0
    result = job.run("check")
    assert result.returncode != 0
    assert "no server's counters were recorded" in result.stderr


def test_a_server_still_uploading_when_stopped_fails(job):
    job.run("install")
    job.build(FAKE_SCCACHE="stuck-upload")
    result = job.run("check")
    assert result.returncode != 0
    assert "still uploading when stopped" in result.stderr


def test_stats_without_the_error_counters_fail_rather_than_read_as_zero(job):
    job.run("install")
    job.build(FAKE_SCCACHE="renamed-fields")
    result = job.run("check")
    assert result.returncode != 0
    assert "lack the cache error counters" in result.stderr


def test_install_puts_the_wrapper_first_on_path_and_names_its_state(job):
    result = job.run("install")
    assert result.returncode == 0, result.stderr
    assert job.github_path.read_text() == f"{job.state}/bin\n"
    assert job.github_env.read_text() == f"RELEASE_SCCACHE_STATS_DIR={job.state}\n"
    assert (job.state / "bin/sccache").read_text() == SCRIPT.read_text()
    assert job.calls() == []


def test_install_runs_once_per_job(job):
    job.run("install")
    result = job.run("install")
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert job.github_path.read_text() == f"{job.state}/bin\n"


def test_install_without_sccache_fails_and_changes_nothing(job, tmp_path):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    # jq and the shell tools stay reachable; only sccache is missing.
    path = ":".join(p for p in os.environ["PATH"].split(":") if not (Path(p) / "sccache").exists())
    result = job.run("install", PATH=f"{empty}:{path}")
    assert result.returncode != 0
    assert "no sccache on PATH" in result.stderr
    assert not job.state.exists()
    assert job.github_path.read_text() == job.github_env.read_text() == ""


def test_check_without_install_fails(job):
    result = job.run("check")
    assert result.returncode != 0
    assert "run this action with mode install before the build" in result.stderr
    assert job.calls() == []


@pytest.mark.parametrize("mode", ["install", "check"])
def test_a_train_without_sccache_has_nothing_to_record_or_check(job, mode):
    result = job.run(mode, RAPIDS_RELEASE_CANDIDATE_SCCACHE="false")
    assert result.returncode == 0, result.stderr
    assert "sccache policy is off" in result.stdout
    assert not job.state.exists()
    assert job.github_path.read_text() == job.github_env.read_text() == ""
    assert job.calls() == []


@pytest.mark.parametrize("mode", ["install", "check"])
@pytest.mark.parametrize("policy", [None, "", "yes"])
def test_an_unknown_sccache_policy_fails(job, mode, policy):
    result = job.run(mode, RAPIDS_RELEASE_CANDIDATE_SCCACHE=policy)
    assert result.returncode != 0
    assert "must be true or false" in result.stderr
    assert not job.state.exists()
    assert job.github_path.read_text() == ""


def test_an_unknown_mode_fails(job):
    result = job.run("record")
    assert result.returncode != 0
    assert "usage: stats.sh install|check" in result.stderr
    assert not job.state.exists()


# ---- How the release entrypoints use it. ----------------------------------------------------------------------------

BUILD_STEPS = {
    "conda-cpp-build-release": "C++ build",
    "conda-python-build-release": "Python build",
    "wheels-build-release": "Build the wheel",
    "maven-build-release": "Maven build",
}
USES = "$/.github/actions/release-sccache-stats"
CONDITION = "${{ (env.RAPIDS_RELEASE_CANDIDATE_SCCACHE == 'true') && steps.row-reuse.outputs.reused != 'true' }}"


def steps_of(entrypoint):
    return yaml.safe_load((WORKFLOWS / f"{entrypoint}.yaml").read_text())["jobs"]["build"]["steps"]


@pytest.mark.parametrize("entrypoint", sorted(BUILD_STEPS))
def test_each_entrypoint_records_from_sccache_setup_until_the_build(entrypoint):
    steps = steps_of(entrypoint)
    names = [step.get("name") for step in steps]
    installs = [index for index, step in enumerate(steps) if step.get("uses") == USES and step["with"] == {"mode": "install"}]
    assert len(installs) == 1
    (install,) = installs
    assert names.index("Setup sccache-dist") < install < names.index(BUILD_STEPS[entrypoint])
    assert steps[install]["if"] == CONDITION


@pytest.mark.parametrize("entrypoint", sorted(BUILD_STEPS))
def test_each_entrypoint_checks_last_after_its_catalog_companion(entrypoint):
    steps = steps_of(entrypoint)
    checks = [index for index, step in enumerate(steps) if step.get("uses") == USES and step["with"] == {"mode": "check"}]
    assert checks == [len(steps) - 1]
    companion = [index for index, step in enumerate(steps) if "/release-catalog-dispatch@" in step.get("uses", "")]
    assert companion and companion[-1] < checks[0]
    assert steps[-1]["if"] == CONDITION


def test_the_action_runs_the_checked_in_script():
    action = yaml.safe_load(ACTION.read_text())
    assert action["inputs"] == {"mode": {"description": action["inputs"]["mode"]["description"], "required": True}}
    (step,) = action["runs"]["steps"]
    assert step["run"] == 'bash "${ACTION_PATH}/stats.sh" "${MODE}"'
    assert step["env"] == {"ACTION_PATH": "${{ github.action_path }}", "MODE": "${{ inputs.mode }}"}


def test_actionlint_accepts_the_local_action_in_the_entrypoints():
    config = yaml.safe_load((ROOT / ".github/actionlint.yaml").read_text())
    ignores = config["paths"][".github/workflows/*-build-release.yaml"]["ignore"]
    assert any("release-sccache-stats" in pattern for pattern in ignores)
