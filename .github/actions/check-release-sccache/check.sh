#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Prove, before any release build starts, that release builds on this architecture can use sccache: one compile
# that sccache-dist builds and that is written to the shared cache, then the same compile served from that cache.
#
# Release run 46293193320 compiled every project through sccache while every cache write failed (the release-build
# role could not write the bucket). Builds still succeeded, so nothing failed: the only sign was "Cache write
# errors" equal to "Cache misses" deep in each log. This check fails the run instead.
set -euo pipefail

fail() {
  echo "sccache check: $*" >&2
  exit 1
}

case "${RAPIDS_RELEASE_CANDIDATE_SCCACHE:-}" in
  false)
    echo "The train's sccache policy is off: release builds compile without sccache, so there is nothing to check."
    exit 0
    ;;
  true) ;;
  *) fail "RAPIDS_RELEASE_CANDIDATE_SCCACHE must be true or false, not '${RAPIDS_RELEASE_CANDIDATE_SCCACHE:-}'" ;;
esac

if [[ -z "${AWS_ACCESS_KEY_ID:-}" || -z "${AWS_SECRET_ACCESS_KEY:-}" || -z "${AWS_SESSION_TOKEN:-}" ]]; then
  fail "no AWS session credentials: the release-build role was not assumed"
fi
# setup-sccache-dist writes the literal "null" when the token exchange fails.
if [[ -z "${SCCACHE_DIST_AUTH_TOKEN:-}" || "${SCCACHE_DIST_AUTH_TOKEN}" == null ]]; then
  fail "no sccache-dist token: the token exchange failed"
fi
: "${GITHUB_RUN_ID:?sccache check: GITHUB_RUN_ID must name this run}"
: "${GITHUB_RUN_ATTEMPT:?sccache check: GITHUB_RUN_ATTEMPT must name this attempt}"
settle_attempts="${CHECK_SETTLE_ATTEMPTS:-60}"
settle_seconds="${CHECK_SETTLE_SECONDS:-2}"

# Configure sccache exactly as release build scripts do.
# shellcheck disable=SC1091
source rapids-configure-sccache
if [[ "${CMAKE_C_COMPILER_LAUNCHER:-}" != sccache ]]; then
  fail "rapids-configure-sccache did not make sccache the compiler launcher"
fi
if [[ -z "${SCCACHE_DIST_SCHEDULER_URL:-}" ]]; then
  fail "rapids-configure-sccache did not configure an sccache-dist scheduler"
fi
bucket="${SCCACHE_BUCKET:?sccache check: rapids-configure-sccache set no SCCACHE_BUCKET}"
# Keep the check's objects apart from every project's cache entries.
export SCCACHE_S3_KEY_PREFIX=release-sccache-check

work="$(mktemp -d)"
cleanup() {
  sccache --stop-server >/dev/null 2>&1 || true
  rm -rf "${work}"
}
trap cleanup EXIT
# A source no earlier run compiled, so the first compile can only be a miss.
printf 'const char *release_sccache_check = "%s-%s-%s-%s";\n' \
  "${GITHUB_RUN_ID}" "${GITHUB_RUN_ATTEMPT}" "$(uname -m)" "$(od -An -N8 -tx8 /dev/urandom | tr -d ' ')" \
  >"${work}/check.c"

compile() {
  sccache gcc -c "${work}/check.c" -o "${work}/check.o"
  rm -f "${work}/check.o"
}

# Cache writes finish after the compile returns; wait for them before reading the counters.
settled_stats() {
  local stats attempt
  for ((attempt = 1; attempt <= settle_attempts; attempt++)); do
    stats="$(sccache --show-stats --stats-format json)"
    if jq -e '.stats | .active_compilations == 0 and .pending_compilations == 0 and .uploading_compilations == 0' \
      <<<"${stats}" >/dev/null; then
      printf '%s' "${stats}"
      return 0
    fi
    sleep "${settle_seconds}"
  done
  fail "sccache was still uploading after ${settle_attempts} checks ${settle_seconds} s apart"
}

count() {
  jq -r "$1" <<<"$2"
}

require() {
  local stats="$1" expression="$2" expected="$3" message="$4" actual
  actual="$(count "${expression}" "${stats}")"
  if [[ "${actual}" != "${expected}" ]]; then
    fail "${message//\{\}/${actual}}"
  fi
}

sccache --stop-server >/dev/null 2>&1 || true
sccache --start-server
sccache --zero-stats >/dev/null
compile
first="$(settled_stats)"
location="$(count '.cache_location' "${first}")"
if [[ "${location}" != "s3, name: ${bucket},"* ]]; then
  fail "sccache is caching to '${location}', not the ${bucket} bucket"
fi
require "${first}" '.stats.cache_write_errors' 0 \
  "{} cache write error(s): release builds cannot write ${bucket}, so every miss is recompiled in every run"
require "${first}" '.stats.cache_read_errors' 0 "{} cache read error(s) on the first compile"
require "${first}" '.stats.cache_timeouts' 0 "{} cache timeout(s) on the first compile"
require "${first}" '.stats.compile_fails' 0 "{} failed compile(s)"
require "${first}" '.stats.dist_errors' 0 "{} failed distributed compile(s)"
require "${first}" '[.stats.cache_misses.counts[]] | add // 0' 1 "the first compile of a new source had {} cache misses, not 1"
require "${first}" '[.stats.dist_compiles[]] | add // 0' 1 "the new source was not compiled by sccache-dist ({} distributed compiles)"
require "${first}" '.stats.cache_writes' 1 "the first compile made {} cache writes, not 1"
echo "A new source was compiled by sccache-dist and wrote ${bucket}."

sccache --zero-stats >/dev/null
compile
second="$(settled_stats)"
require "${second}" '.stats.cache_read_errors' 0 "{} cache read error(s): ${bucket} did not return what this check wrote"
require "${second}" '.stats.cache_timeouts' 0 "{} cache timeout(s) reading back the first compile"
require "${second}" '[.stats.cache_hits.counts[]] | add // 0' 1 \
  "the same source compiled again had {} cache hits, not 1: ${bucket} did not return what this check wrote"
echo "The same compile read it back from ${bucket}: release builds on $(uname -m) can use sccache."
