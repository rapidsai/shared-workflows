#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# Read the frozen train from the private store, prove its digest, and require that it builds rapidsai/docker's images
# from exactly this docker commit and builds the `rapids` metapackage those images install. Writes the train to
# TRAIN_FILE. Any missing or unpinned input is an error; nothing falls back.
set -euo pipefail

: "${TRAIN_SHA256:?candidate-train-sha256 is required}"
: "${SOURCE_SHA:?the docker commit is required}"
: "${RAPIDS_VERSION_MAJOR_MINOR:?rapids-version is required}"
: "${TRAIN_FILE:?TRAIN_FILE is required}"
[[ "${TRAIN_SHA256}" =~ ^[0-9a-f]{64}$ ]] || { echo 'candidate-train-sha256 must be a SHA-256' >&2; exit 1; }
[[ "${SOURCE_SHA}" =~ ^[0-9a-f]{40}$ ]] || { echo 'sha must be a full commit SHA' >&2; exit 1; }
[[ "${RAPIDS_VERSION_MAJOR_MINOR}" =~ ^[0-9]{2}\.[0-9]{2}$ ]] || { echo 'rapids-version must be YY.MM' >&2; exit 1; }

partial="${TRAIN_FILE}.partial"
trap 'rm -f "${partial}"' EXIT
aws s3 cp "s3://rapids-release-candidates/train-state/${TRAIN_SHA256}/release-train.json" "${partial}"
actual_digest=$(jq -cSj 'del(.train_sha256)' "${partial}" | sha256sum | awk '{print $1}')
if [[ "${actual_digest}" != "${TRAIN_SHA256}" ]]; then
  echo 'Stored train digest does not match candidate-train-sha256' >&2
  exit 1
fi
if ! jq -e --arg sha "${SOURCE_SHA}" '
  .source_revisions.docker == $sha and
  any(.release_units[]; .id == "container:rapids-docker" and .source_revision == $sha)
' "${partial}" > /dev/null; then
  echo 'The train does not build container:rapids-docker from this docker commit' >&2
  exit 1
fi
if ! jq -e '
  any(.release_units[]; .id == "conda:integration" and (.packages | index("rapids")) != null)
  and any(.release_units[]; .id == "container:rapids-docker" and (.dependencies | index("conda:integration")) != null)
' "${partial}" > /dev/null; then
  echo 'The train does not build the rapids metapackage (conda:integration) the images install' >&2
  exit 1
fi
version=$(jq -r '.version_contract.package_versions.container' "${partial}")
if [[ "${version}" != "${RAPIDS_VERSION_MAJOR_MINOR}" ]]; then
  echo "The train's container version ${version} is not the caller's ${RAPIDS_VERSION_MAJOR_MINOR}" >&2
  exit 1
fi
mv "${partial}" "${TRAIN_FILE}"
