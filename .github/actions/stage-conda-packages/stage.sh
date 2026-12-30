#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
#
# Collect a conda build's packages for the release catalog and name the artifact.
#
# A build script that fills several channels in one job (cudf's ci/build_conda.sh: libcudf and its C++ siblings in
# RAPIDS_CONDA_BLD_OUTPUT_DIR, pylibcudf and its bindings in a second channel beside it) reports each channel directory
# as the step output <package>_output_dir. With STAGED_CHANNELS, every reported channel is merged into the row's one
# catalog artifact, keeping each package's <subdir>/<file> path, since a row is one channel. Without it, a script that
# reports channels fails instead of cataloging only RAPIDS_CONDA_BLD_OUTPUT_DIR and leaving the others behind.
set -euo pipefail

cd "${GITHUB_WORKSPACE}"
artifact_directory=".release-candidate-artifacts/conda"
# channel key (empty for a single-channel build) <TAB> its directory
mapfile -t reported < <(jq -r 'to_entries[] | select(.key | endswith("_output_dir"))
  | "\(.key | sub("_output_dir$"; ""))\t\(.value)"' <<<"${BUILD_OUTPUTS}")
if [[ "${STAGED_CHANNELS}" == true ]]; then
  if (( ${#reported[@]} == 0 )); then
    echo "staged-channels is set, but the build script reported no <package>_output_dir channel" >&2
    exit 1
  fi
elif (( ${#reported[@]} > 0 )); then
  keys="$(printf '%s\n' "${reported[@]}" | cut -f1 | paste -sd, -)"
  echo "the build script reported staged channels (${keys}); pass staged-channels: true so each is cataloged" >&2
  exit 1
else
  reported=($'\t'"${RAPIDS_CONDA_BLD_OUTPUT_DIR}")
fi
workspace="$(realpath "${GITHUB_WORKSPACE}")"
build_output="$(realpath -m -- "${RAPIDS_CONDA_BLD_OUTPUT_DIR}")"
# Check every channel before copying anything, so a bad one stages no partial row.
sources=()
for entry in "${reported[@]}"; do
  key="${entry%%$'\t'*}"
  directory="${entry#*$'\t'}"
  if [[ -n "${key}" ]]; then
    if [[ ! "${key}" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]; then
      echo "invalid staged channel key '${key}' in the build step's outputs" >&2
      exit 1
    fi
    if ! resolved="$(realpath -e -- "${directory}")"; then
      echo "staged channel for ${key} is missing: ${directory}" >&2
      exit 1
    fi
    # The build output, a sibling named after it (cudf's <output>-python), or the checkout.
    case "${resolved}" in
      "${build_output}" | "${build_output}"/* | "${build_output}"-* | "${workspace}"/*) ;;
      *)
        echo "staged channel for ${key} is outside the workspace and the Conda build output: ${directory}" >&2
        exit 1
        ;;
    esac
  else
    resolved="$(realpath -- "${directory}")"
  fi
  if [[ -z "$(find "${resolved}" -type f \( -name '*.conda' -o -name '*.tar.bz2' \) -print -quit)" ]]; then
    echo "no Conda packages found under ${directory}" >&2
    exit 1
  fi
  sources+=("${resolved}")
done
declare -A seen=()
for source_directory in "${sources[@]}"; do
  while IFS= read -r -d '' package; do
    relative_path="${package#"${source_directory}/"}"
    if [[ -n "${seen[${relative_path}]:-}" ]]; then
      echo "two staged channels would both be ${artifact_directory}/${relative_path}" >&2
      exit 1
    fi
    seen["${relative_path}"]="${source_directory}"
  done < <(find "${source_directory}" -type f \( -name '*.conda' -o -name '*.tar.bz2' \) -print0)
done
mkdir -p "${artifact_directory}"
for relative_path in "${!seen[@]}"; do
  destination="${artifact_directory}/${relative_path}"
  mkdir -p "$(dirname "${destination}")"
  cp -- "${seen[${relative_path}]}/${relative_path}" "${destination}"
done
echo "Packages to be uploaded:"
ls -R "${artifact_directory}"

# The build script may name its artifact itself.
package_name="$(jq -r '."rapids-package-name" // ""' <<<"${BUILD_OUTPUTS}")"
if [[ -z "${package_name}" ]]; then
  package_name="$(rapids-package-name "${PACKAGE_TYPE}")"
fi
{
  echo "package-name=${package_name}"
  echo "artifact-directory=${artifact_directory}"
} >> "${GITHUB_OUTPUT}"
