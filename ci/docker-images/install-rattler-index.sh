#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# Install rattler-index (and the Python the helper runs on) into an isolated prefix, and put a `conda index` shim
# for it on PATH. micromamba is pinned by version and SHA-256 per architecture; the conda-forge packages are pinned
# by version and installed from conda-forge only.
set -euo pipefail

: "${RUNNER_TEMP:?RUNNER_TEMP is required}"
: "${GITHUB_PATH:?GITHUB_PATH is required}"
version=2.10.0-0
case "$(uname -m)" in
  x86_64)
    asset=micromamba-linux-64
    sha256=701f39c06f8e6a670a0e186c8479b9e5c0502a2f0cda6cef65d83bdd2875e8bd
    ;;
  aarch64)
    asset=micromamba-linux-aarch64
    sha256=3bb56786e21b9b24024f599fe9185b4a59dc3f9f59937a42311ee583adbbb23c
    ;;
  *)
    echo "No pinned micromamba for architecture $(uname -m)" >&2
    exit 1
    ;;
esac

tools="${RUNNER_TEMP}/rattler-index-tools"
rm -rf "${tools}"
mkdir -p "${tools}/shim"
curl --fail --silent --show-error --location --output "${tools}/micromamba" \
  "https://github.com/mamba-org/micromamba-releases/releases/download/${version}/${asset}"
if ! printf '%s  %s\n' "${sha256}" "${tools}/micromamba" | sha256sum --check --status; then
  echo "micromamba ${version} (${asset}) does not match its pinned sha256 ${sha256}" >&2
  exit 1
fi
chmod +x "${tools}/micromamba"
MAMBA_ROOT_PREFIX="${tools}/root" "${tools}/micromamba" create --yes --quiet --prefix "${tools}/env" \
  --override-channels --channel conda-forge rattler-index=0.34.12 python=3.12 pyyaml=6.0.3

cp "$(dirname "${BASH_SOURCE[0]}")/conda-index-shim.sh" "${tools}/shim/conda"
chmod +x "${tools}/shim/conda"
{
  echo "${tools}/shim"
  echo "${tools}/env/bin"
} >> "${GITHUB_PATH}"
