#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# Push one OCI index of a ci-imgs variant's amd64 and arm64 candidate images and record it for the catalog.
#
# The two images come from the early ci-imgs check's image map (IMAGE_MAP: <repo>:<variant>-<arch> ->
# ghcr.io/rapidsai/release-candidates/<repo>@sha256:...), which names the images this run built and those the reuse
# plan reused. Each is read back by digest before anything is pushed; the index is pushed once, read back by the
# digest its bytes hash to, and must list exactly those two manifests. The record goes to
# .release-candidate-artifacts/container under the identity the train freezes for the index: the variant's tag with
# no architecture, platform linux/amd64+linux/arm64 (release-scripts container_expectations).
set -euo pipefail

[[ "${IMAGE_REPO:-}" == ci-conda || "${IMAGE_REPO:-}" == ci-wheel ]] || { echo "unexpected image repository ${IMAGE_REPO:-}" >&2; exit 1; }
[[ "${TRAIN_SHA256:-}" =~ ^[0-9a-f]{64}$ ]] || { echo 'candidate-train-sha256 must be a SHA-256' >&2; exit 1; }
[[ "${RAPIDS_VERSION_MAJOR_MINOR:-}" =~ ^[0-9]{2}\.[0-9]{2}$ ]] || { echo 'rapids-version must be YY.MM' >&2; exit 1; }
if [[ ! "${VARIANT:-}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ || "${VARIANT}" != "${RAPIDS_VERSION_MAJOR_MINOR}-"* \
  || "${VARIANT}" == *-amd64 || "${VARIANT}" == *-arm64 ]]; then
  echo "unexpected variant ${VARIANT:-} for ${RAPIDS_VERSION_MAJOR_MINOR}" >&2
  exit 1
fi
repository="rapidsai/release-candidates/${IMAGE_REPO}"
tag="${TRAIN_SHA256}-${VARIANT}"
(( ${#tag} <= 128 )) || { echo "index tag for ${IMAGE_REPO}:${VARIANT} is longer than 128 characters" >&2; exit 1; }
work=$(mktemp -d "${RUNNER_TEMP:-/tmp}/ci-images-index.XXXXXX")
trap 'rm -rf "${work}"' EXIT

# This variant's two images, by digest, in the candidate repository of its own family.
member_digest() {
  local arch=$1 reference
  reference=$(jq -er --arg key "${IMAGE_REPO}:${VARIANT}-${arch}" '.[$key] // empty' <<<"${IMAGE_MAP:?IMAGE_MAP is required}") \
    || { echo "the image map has no ${arch} image for ${IMAGE_REPO}:${VARIANT}" >&2; return 1; }
  if [[ ! "${reference}" =~ ^ghcr\.io/${repository}@(sha256:[0-9a-f]{64})$ ]]; then
    echo "the image map names ${reference} for ${IMAGE_REPO}:${VARIANT}-${arch}, not an image of ghcr.io/${repository}" >&2
    return 1
  fi
  echo "${BASH_REMATCH[1]}"
}
amd_digest=$(member_digest amd64)
arm_digest=$(member_digest arm64)
[[ "${amd_digest}" != "${arm_digest}" ]] || { echo 'the amd64 and arm64 images are the same manifest' >&2; exit 1; }

# Read bytes by digest; the exact bytes must hash to it (inspect may add one trailing newline).
read_by_digest() {
  local digest=$1 out=$2
  docker buildx imagetools inspect "ghcr.io/${repository}@${digest}" --raw > "${out}.out" || return 1
  cp "${out}.out" "${out}"
  if [[ "sha256:$(sha256sum "${out}" | awk '{print $1}')" != "${digest}" ]]; then
    [[ "$(tail -c 1 "${out}.out" | od -An -c | tr -d ' ')" == '\n' ]] || return 1
    head -c "$(( $(wc -c < "${out}.out") - 1 ))" "${out}.out" > "${out}"
    [[ "sha256:$(sha256sum "${out}" | awk '{print $1}')" == "${digest}" ]] || return 1
  fi
}
for arch in amd64 arm64; do
  digest_var="${arch:0:3}_digest"
  read_by_digest "${!digest_var}" "${work}/${arch}.json" \
    || { echo "GHCR does not serve the ${arch} manifest ${!digest_var}" >&2; exit 1; }
  jq -e '.mediaType == "application/vnd.oci.image.manifest.v1+json"' "${work}/${arch}.json" > /dev/null 2>&1 \
    || { echo "the ${arch} member ${!digest_var} is not an OCI image manifest" >&2; exit 1; }
done
amd_size=$(wc -c < "${work}/amd64.json" | tr -d ' ')
arm_size=$(wc -c < "${work}/arm64.json" | tr -d ' ')

# One index of exactly those two manifests. Nothing is pushed before both members have been read back.
index_ref="ghcr.io/${repository}:${tag}"
docker buildx imagetools create --tag "${index_ref}" \
  "ghcr.io/${repository}@${amd_digest}" "ghcr.io/${repository}@${arm_digest}"

# GHCR can answer "not found" for a tag or digest for a few seconds after it was pushed (26.12 run 50646869862), so
# each read is tried again over about a minute; the index is never pushed again, and a read that never succeeds fails.
read_delays=(2 4 8 16 30)
tag_read=""
for delay in "${read_delays[@]}" ""; do
  if docker buildx imagetools inspect "${index_ref}" --raw > "${work}/tag.json.out"; then
    tag_read=yes
    break
  fi
  [[ -z "${delay}" ]] || sleep "${delay}"
done
[[ -n "${tag_read}" ]] || { echo "GHCR does not serve the created index ${index_ref}" >&2; exit 1; }
candidates=("sha256:$(sha256sum "${work}/tag.json.out" | awk '{print $1}')")
if [[ "$(tail -c 1 "${work}/tag.json.out" | od -An -c | tr -d ' ')" == '\n' ]]; then
  head -c "$(( $(wc -c < "${work}/tag.json.out") - 1 ))" "${work}/tag.json.out" > "${work}/tag.json"
  candidates+=("sha256:$(sha256sum "${work}/tag.json" | awk '{print $1}')")
fi
index_digest=""
for delay in "${read_delays[@]}" ""; do
  for candidate in "${candidates[@]}"; do
    if read_by_digest "${candidate}" "${work}/index.json"; then
      index_digest="${candidate}"
      break
    fi
  done
  [[ -z "${index_digest}" && -n "${delay}" ]] || break
  sleep "${delay}"
done
[[ -n "${index_digest}" ]] || { echo "GHCR does not serve the created index by any digest of its bytes" >&2; exit 1; }

# Its members are exactly the two manifests read above, one per platform, and nothing else.
if ! jq -e --arg amd "${amd_digest}" --arg arm "${arm_digest}" \
  --argjson amd_size "${amd_size}" --argjson arm_size "${arm_size}" '
  .schemaVersion == 2 and .mediaType == "application/vnd.oci.image.index.v1+json"
  and (.manifests | length == 2)
  and ((.manifests | map({digest, size, mediaType, os: .platform.os, architecture: .platform.architecture})
        | sort_by(.architecture))
    == [{digest: $amd, size: $amd_size, mediaType: "application/vnd.oci.image.manifest.v1+json", os: "linux", architecture: "amd64"},
        {digest: $arm, size: $arm_size, mediaType: "application/vnd.oci.image.manifest.v1+json", os: "linux", architecture: "arm64"}])' \
  "${work}/index.json" > /dev/null; then
  echo "the index ${index_digest} is not exactly the amd64 and arm64 images of ${IMAGE_REPO}:${VARIANT}" >&2
  exit 1
fi

directory=.release-candidate-artifacts/container
mkdir -p "${directory}"
jq -n --arg repository "${repository}" --arg digest "${index_digest}" --argjson size "$(wc -c < "${work}/index.json" | tr -d ' ')" \
  --arg amd "${amd_digest}" --argjson amd_size "${amd_size}" \
  --arg arm "${arm_digest}" --argjson arm_size "${arm_size}" \
  '{schema_version: 1, registry: "ghcr.io", repository: $repository, digest: $digest,
    media_type: "application/vnd.oci.image.index.v1+json", size: $size,
    members: [{digest: $amd, platform: "linux/amd64", size: $amd_size},
              {digest: $arm, platform: "linux/arm64", size: $arm_size}]}' \
  > "${directory}/index-${IMAGE_REPO}-${VARIANT}.oci-index.json"
jq -n --arg name "docker.io/rapidsai/${IMAGE_REPO}" --arg version "${RAPIDS_VERSION_MAJOR_MINOR}" --arg build "${VARIANT}" \
  '{ecosystem: "container", name: $name, version: $version, build: $build, platform: "linux/amd64+linux/arm64"}' \
  > "${directory}/package-identity.json"
echo "Candidate index ghcr.io/${repository}@${index_digest}"
