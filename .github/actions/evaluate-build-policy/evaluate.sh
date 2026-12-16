#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
set -euo pipefail

inputs="${BUILD_INPUTS_JSON}"
build_type="$(jq -er '.build_type // "" | strings' <<<"${inputs}")"

# GitHub expression equality and startsWith are case-insensitive. Keep that
# behavior for the security guards below.
shopt -s nocasematch

candidate=false
[[ "${build_type}" != release-candidate ]] || candidate=true

# Keep the dispatch-event and ref checks independent of the caller's build type.
allow_general_ci=true
if [[ "${candidate}" == true || "${DISPATCH_BUILD_TYPE}" == release-candidate ]]; then
  allow_general_ci=false
fi
if [[ "${REF_TYPE}" == branch && "${REF_NAME}" == release-test-* ]]; then
  allow_general_ci=false
fi
if [[ "${HEAD_REF}" == release-test-* ]]; then
  allow_general_ci=false
fi

allow_publication="${allow_general_ci}"
branch="$(jq -er '.branch // "" | strings' <<<"${inputs}")"
if [[ "${branch}" == release-test-* || "${branch}" == refs/heads/release-test-* ]]; then
  allow_publication=false
fi
for ref in "${REF}" "${HEAD_REF}" "${branch}"; do
  case "${ref}" in
    agent/release-catalog-canary|refs/heads/agent/release-catalog-canary)
      allow_publication=false
      ;;
  esac
done

echo "allow-publication=${allow_publication}" >>"${GITHUB_OUTPUT}"
