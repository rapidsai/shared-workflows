#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.

# Run this repository's own tests: every tests/*.sh, then every tests/test_*.py.
set -euo pipefail

repository_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
environment="$(mktemp -d)"
trap 'rm -rf "${environment}"' EXIT

shopt -s nullglob
shell_tests=("${repository_root}"/tests/*.sh)
python_tests=("${repository_root}"/tests/test_*.py)
if [[ ${#shell_tests[@]} -eq 0 && ${#python_tests[@]} -eq 0 ]]; then
  echo "::error::There are no tests in tests/ to run." >&2
  exit 1
fi

for test in "${shell_tests[@]}"; do
  echo "Running ${test##*/}"
  bash "${test}"
done
if [[ ${#python_tests[@]} -gt 0 ]]; then
  python3 -m venv "${environment}"
  "${environment}/bin/python" -m pip install --quiet --no-deps --require-hashes \
    -r "${repository_root}/ci/python-tests.txt"
  "${environment}/bin/python" -m pytest -p no:cacheprovider --numprocesses auto "${python_tests[@]}"
fi
