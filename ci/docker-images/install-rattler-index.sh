#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# Install rattler-index (and the Python the helper runs on) into an isolated prefix, and put a `conda index` shim
# for it on PATH. micromamba is taken from conda-forge's package file, which is never replaced once published, pinned
# by the package's sha256 and by the sha256 of the bin/micromamba inside it. (The mamba-org/micromamba-releases assets
# are rebuilt in place under the same tag, as 2.10.0-0 was on 2026-12-18, so they are not a fixed input.) The
# conda-forge packages are pinned by version and installed from conda-forge only.
set -euo pipefail

: "${RUNNER_TEMP:?RUNNER_TEMP is required}"
: "${GITHUB_PATH:?GITHUB_PATH is required}"
package=micromamba-2.10.0-0.tar.bz2
case "$(uname -m)" in
  x86_64)
    subdir=linux-64
    package_sha256=9a97976244929bbae28fb1fae504e74a3e7e6d1932870e3a03321f01b7fbd07b
    binary_sha256=701f39c06f8e6a670a0e186c8479b9e5c0502a2f0cda6cef65d83bdd2875e8bd
    ;;
  aarch64)
    subdir=linux-aarch64
    package_sha256=890bc4906e6ab17f1b393f0da21547f75e000078e573a156316ec925b92a4a4c
    binary_sha256=3bb56786e21b9b24024f599fe9185b4a59dc3f9f59937a42311ee583adbbb23c
    ;;
  *)
    echo "No pinned micromamba for architecture $(uname -m)" >&2
    exit 1
    ;;
esac

tools="${RUNNER_TEMP}/rattler-index-tools"
rm -rf "${tools}"
mkdir -p "${tools}/shim" "${tools}/package"
curl --fail --silent --show-error --location --retry 3 --output "${tools}/${package}" \
  "https://conda.anaconda.org/conda-forge/${subdir}/${package}"
if ! printf '%s  %s\n' "${package_sha256}" "${tools}/${package}" | sha256sum --check --status; then
  echo "${subdir}/${package} does not match its pinned sha256 ${package_sha256}" >&2
  exit 1
fi
tar --extract --bzip2 --file "${tools}/${package}" --directory "${tools}/package" bin/micromamba
if ! printf '%s  %s\n' "${binary_sha256}" "${tools}/package/bin/micromamba" | sha256sum --check --status; then
  echo "bin/micromamba in ${subdir}/${package} does not match its pinned sha256 ${binary_sha256}" >&2
  exit 1
fi
mv "${tools}/package/bin/micromamba" "${tools}/micromamba"
chmod +x "${tools}/micromamba"
MAMBA_ROOT_PREFIX="${tools}/root" "${tools}/micromamba" create --yes --quiet --prefix "${tools}/env" \
  --override-channels --channel conda-forge rattler-index=0.34.12 python=3.12 pyyaml=6.0.3

cp "$(dirname "${BASH_SOURCE[0]}")/conda-index-shim.sh" "${tools}/shim/conda"
chmod +x "${tools}/shim/conda"
{
  echo "${tools}/shim"
  echo "${tools}/env/bin"
} >> "${GITHUB_PATH}"
