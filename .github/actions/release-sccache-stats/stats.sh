#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Fail a release build whose compiles hit sccache cache errors, after its outputs are uploaded.
#
# The early release-sccache-check proves sccache is configured, not that it kept working: a build that outlived its
# AWS session (release run 46293193320, cuvs cpp-build: 107 minutes, 12,359 cache read errors) still succeeded, and
# the errors showed only in the build log's own stats.
#
# sccache keeps its counters in the server, for the server's lifetime, and RAPIDS build scripts stop the server when
# they finish (`sccache --stop-server`). After that, `sccache --show-stats` reports a new, empty server's zeros, so
# reading stats after the build would always pass. Instead:
#
#   stats.sh install  (before the build) puts this script first on PATH as `sccache`. Called as `sccache`, it passes
#                     every call to the real sccache, except that `sccache --stop-server` first reads the running
#                     server's counters (`--show-stats --stats-format json`) and records them once the stop succeeds,
#                     which shows a server was running.
#   stats.sh check    (after the row's outputs are uploaded and cataloged) stops a server the build left running the
#                     same way, sums every recorded server lifetime, prints one summary line, and fails on cache read
#                     errors, write errors or timeouts, or when a server ran whose counters were not recorded.
set -euo pipefail

state_name=release-sccache-stats

# ---- Called as `sccache`: the wrapper. ----------------------------------------------------------------------------
if [[ "${0##*/}" == sccache ]]; then
  self="$(readlink -f "$0")"
  state="$(dirname "$(dirname "${self}")")"
  real=""
  while IFS= read -r candidate; do
    if [[ "$(readlink -f "${candidate}")" != "${self}" ]]; then
      real="${candidate}"
      break
    fi
  done < <(type -ap sccache)
  if [[ -z "${real}" ]]; then
    echo "${state_name}: no sccache on PATH besides ${self}" >&2
    exit 127
  fi
  if [[ $# -ne 1 || "$1" != --stop-server ]]; then
    exec "${real}" "$@"
  fi

  # Cache writes finish after a compile returns; wait for them so their errors are counted.
  attempts="${RELEASE_SCCACHE_SETTLE_ATTEMPTS:-60}"
  seconds="${RELEASE_SCCACHE_SETTLE_SECONDS:-2}"
  stats=""
  settled=false
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    if ! stats="$("${real}" --show-stats --stats-format json 2>/dev/null)"; then
      stats=""
      break
    fi
    if jq -e '.stats | (.active_compilations // 0) == 0 and (.pending_compilations // 0) == 0
        and (.uploading_compilations // 0) == 0' <<<"${stats}" >/dev/null 2>&1; then
      settled=true
      break
    fi
    sleep "${seconds}"
  done
  status=0
  "${real}" --stop-server || status=$?
  # The stop fails when no server is running; the stats read before it were then a new server's zeros.
  if ((status == 0)); then
    record="$(mktemp "${state}/lifetimes/lifetime.XXXXXXXX")"
    if jq -e '.stats | type == "object"' <<<"${stats}" >/dev/null 2>&1; then
      jq -c --argjson settled "${settled}" '{settled: $settled, stats: .stats}' <<<"${stats}" >"${record}"
    else
      echo '{"unread": true}' >"${record}"
    fi
  fi
  exit "${status}"
fi

# ---- Called as the action's script. --------------------------------------------------------------------------------
fail() {
  echo "${state_name}: $*" >&2
  exit 1
}

require_policy_on() {
  case "${RAPIDS_RELEASE_CANDIDATE_SCCACHE:-}" in
    true) ;;
    false) return 1 ;;
    *) fail "RAPIDS_RELEASE_CANDIDATE_SCCACHE must be true or false, not '${RAPIDS_RELEASE_CANDIDATE_SCCACHE:-}'" ;;
  esac
}

install() {
  if ! require_policy_on; then
    echo "The train's sccache policy is off: this build compiles without sccache, so there is nothing to record."
    return 0
  fi
  : "${RUNNER_TEMP:?${state_name}: RUNNER_TEMP must name the temporary directory of the job}"
  : "${GITHUB_PATH:?${state_name}: GITHUB_PATH must be set}"
  : "${GITHUB_ENV:?${state_name}: GITHUB_ENV must be set}"
  command -v sccache >/dev/null || fail "no sccache on PATH to record"
  command -v jq >/dev/null || fail "jq is required to read sccache's stats"
  local state="${RUNNER_TEMP}/${state_name}"
  [[ ! -e "${state}" ]] || fail "${state} already exists: install runs once per job, before the build"
  mkdir -p "${state}/bin" "${state}/lifetimes"
  cp "${BASH_SOURCE[0]}" "${state}/bin/sccache"
  chmod 0755 "${state}/bin/sccache"
  echo "${state}/bin" >>"${GITHUB_PATH}"
  echo "RELEASE_SCCACHE_STATS_DIR=${state}" >>"${GITHUB_ENV}"
  echo "Recording the counters of every sccache server this build stops."
}

check() {
  if ! require_policy_on; then
    echo "The train's sccache policy is off: this build compiled without sccache, so there is nothing to check."
    return 0
  fi
  local state="${RELEASE_SCCACHE_STATS_DIR:-}"
  if [[ -z "${state}" || ! -x "${state}/bin/sccache" ]]; then
    fail "the counters were not being recorded: run this action with mode install before the build"
  fi
  # A server the build left running: stop it the same way, so its counters are recorded too.
  local status=0
  "${state}/bin/sccache" --stop-server >/dev/null 2>&1 || status=$?
  ((status != 127)) || fail "no sccache on PATH to stop the build's server with"

  local records=()
  shopt -s nullglob
  records=("${state}"/lifetimes/lifetime.*)
  shopt -u nullglob
  if ((${#records[@]} == 0)); then
    # setup-sccache-dist points SCCACHE_ERROR_LOG at the server's log; only a running server writes it.
    if [[ -n "${SCCACHE_ERROR_LOG:-}" && -s "${SCCACHE_ERROR_LOG}" ]]; then
      fail "an sccache server ran (it wrote ${SCCACHE_ERROR_LOG}), but no server's counters were recorded:" \
        "it was stopped by an sccache this job did not put on PATH, so its cache errors cannot be checked"
    fi
    echo "sccache: no sccache server ran during this build, so nothing was compiled through the cache."
    return 0
  fi

  # Fields as rapidsai/sccache v0.18.0-rapids.16 prints them; a release that renames one must not read as zero.
  local malformed
  malformed="$(jq -s '[.[] | select(has("stats"))
      | select([.stats.cache_read_errors, .stats.cache_write_errors, .stats.cache_timeouts]
        | any(type != "number"))] | length' "${records[@]}")"
  ((malformed == 0)) || fail "${malformed} recorded sccache stats lack the cache error counters"

  local summary
  summary="$(jq -s '
    [.[] | select(has("stats")) | .stats] as $read
    | def total(f): [$read[] | f] | add // 0;
    {
      lifetimes: length,
      unread: ([.[] | select(has("stats") | not)] | length),
      unsettled: ([.[] | select(has("stats") and .settled != true)] | length),
      hits: total([.cache_hits.counts[]?] | add // 0),
      misses: total([.cache_misses.counts[]?] | add // 0),
      read_errors: total(.cache_read_errors),
      write_errors: total(.cache_write_errors),
      timeouts: total(.cache_timeouts),
      dist_compiles: total([.dist_compiles[]?] | add // 0),
      dist_errors: total(.dist_errors // 0)
    }' "${records[@]}")"
  value() { jq -r ".$1" <<<"${summary}"; }

  echo "sccache ($(value lifetimes) server run(s)): $(value hits) hits, $(value misses) misses," \
    "$(value read_errors) read errors, $(value write_errors) write errors, $(value timeouts) timeouts," \
    "$(value dist_compiles) distributed compiles, $(value dist_errors) distributed errors"

  (($(value unread) == 0)) || fail "$(value unread) sccache server(s) stopped before their counters could be read"
  (($(value unsettled) == 0)) ||
    fail "$(value unsettled) sccache server(s) were still uploading when stopped: their cache writes may be lost"
  if (($(value read_errors) + $(value write_errors) + $(value timeouts) > 0)); then
    fail "this build's compiles hit $(value read_errors) cache read error(s), $(value write_errors) write error(s)" \
      "and $(value timeouts) timeout(s). Its outputs are uploaded and cataloged; the cache did not hold up, for" \
      "example because the build outlived its AWS credentials."
  fi
}

case "${1:-}" in
  install) install ;;
  check) check ;;
  *) fail "usage: stats.sh install|check (got '${1:-}')" ;;
esac
