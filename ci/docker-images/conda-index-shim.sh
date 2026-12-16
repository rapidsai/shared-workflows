#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# Installed as `conda` on PATH for the docker image rows only. shared-actions' release-candidate-dependencies indexes
# the private candidate channel it prepares with exactly `conda index --threads 1 <channel>`; this answers that one
# call with rattler-index and refuses anything else, so no other conda behavior is ever assumed.
set -euo pipefail

if [[ $# -ne 4 || "$1" != index || "$2" != --threads || "$3" != 1 || -z "$4" || "$4" == -* ]]; then
  echo "conda shim: only 'conda index --threads 1 <channel>' is supported, got: $*" >&2
  exit 2
fi
exec rattler-index fs --max-parallel 1 "$4"
