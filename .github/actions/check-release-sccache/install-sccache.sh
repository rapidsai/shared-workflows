#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# Install the sccache release builds use, for the sccache check on the runner host: the version the train's ci-imgs
# installs (versions.yaml SCCACHE_VER), from rapidsai/sccache's GitHub release, refused unless the archive matches the
# SHA-256 pinned in sccache.sha256 and the binary reports that version. Nothing is installed or put on PATH otherwise.
set -euo pipefail

version=0.18.0-rapids.14

fail() {
  echo "sccache install: $*" >&2
  exit 1
}

: "${SCCACHE_INSTALL_DIR:?sccache install: SCCACHE_INSTALL_DIR must name the directory to install into}"
: "${GITHUB_PATH:?sccache install: GITHUB_PATH must be set}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
arch="$(uname -m)"
asset="sccache-${arch}-unknown-linux-musl.tar.gz"
pin="$(awk -v asset="${asset}" '$2 == asset {print $1}' "${here}/sccache.sha256")"
if [[ ! "${pin}" =~ ^[0-9a-f]{64}$ ]]; then
  fail "no pinned sccache for ${arch} in sccache.sha256"
fi

work="$(mktemp -d "${RUNNER_TEMP:-/tmp}/sccache-install.XXXXXX")"
trap 'rm -rf "${work}"' EXIT
curl -fsSL --retry 3 -o "${work}/${asset}" "https://github.com/rapidsai/sccache/releases/download/v${version}/${asset}"
if ! (cd "${work}" && echo "${pin}  ${asset}" | sha256sum --check --status); then
  fail "${asset} does not match its pinned SHA-256 ${pin}"
fi
tar -xzf "${work}/${asset}" -C "${work}" --strip-components=1 "sccache-v${version}-${arch}-unknown-linux-musl/sccache"
reported="$("${work}/sccache" --version)"
if [[ "${reported}" != "sccache ${version}" ]]; then
  fail "the archive's sccache reports '${reported}', not 'sccache ${version}'"
fi
mkdir -p "${SCCACHE_INSTALL_DIR}"
install -m 0755 "${work}/sccache" "${SCCACHE_INSTALL_DIR}/sccache"
echo "${SCCACHE_INSTALL_DIR}" >> "${GITHUB_PATH}"
echo "Installed ${reported} (${asset}, sha256 ${pin}) to ${SCCACHE_INSTALL_DIR}."
