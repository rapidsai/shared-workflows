#!/bin/bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# Print the index matrix for ci-images-index-release.yaml: one row per ci-imgs variant of the full candidate image
# matrix (FULL_MATRIX, {"include": [...]}), each built for exactly amd64 and arm64. Anything else fails, printing
# nothing.
set -euo pipefail

[[ "${RAPIDS_VERSION_MAJOR_MINOR:-}" =~ ^[0-9]{2}\.[0-9]{2}$ ]] || { echo 'RAPIDS_VERSION_MAJOR_MINOR must be YY.MM' >&2; exit 1; }

jq -ce --arg version "${RAPIDS_VERSION_MAJOR_MINOR}" '
  def fail($message): error($message);
  (.include // fail("no image rows")) as $rows
  | if ($rows | type) != "array" or ($rows | length) == 0 then fail("no image rows") else . end
  | [$rows[]
     | if (.IMAGE_REPO == "ci-conda" or .IMAGE_REPO == "ci-wheel") | not then fail("unexpected image \(.IMAGE_NAME) (\(.IMAGE_REPO))") else . end
     | if (.ARCH == "amd64" or .ARCH == "arm64") | not then fail("unexpected architecture \(.ARCH) for \(.IMAGE_NAME)") else . end
     | (.IMAGE_NAME | tostring) as $name
     | .IMAGE_REPO as $repo
     | ($name | ltrimstr("rapidsai/\($repo):")) as $variant
     | if $variant == $name or ($variant | startswith("\($version)-") | not)
          or ($variant | test("^[A-Za-z0-9][A-Za-z0-9_.-]*$") | not)
       then fail("unexpected image \($name) for \($repo) \($version)") else . end
     | {IMAGE_REPO, VARIANT: $variant, CUDA_VER, PYTHON_VER, ARCH}]
  | group_by([.IMAGE_REPO, .VARIANT])
  | map(
      if (map(.ARCH) | sort) != ["amd64", "arm64"] then
        fail("\(.[0].IMAGE_REPO):\(.[0].VARIANT) must build both amd64 and arm64 for its index")
      elif (map({CUDA_VER, PYTHON_VER}) | unique | length) != 1 then
        fail("\(.[0].IMAGE_REPO):\(.[0].VARIANT) rows disagree on CUDA or Python")
      # The catalog upload names artifacts with letters, digits, _ and - only (as the image rows do).
      else .[0] | del(.ARCH) | .ARTIFACT = "ci-images-index-\(.IMAGE_REPO)-\(.VARIANT | gsub("\\."; "_"))" end)
  | {include: .}
' <<<"${FULL_MATRIX:?FULL_MATRIX is required}" 2> >(sed 's/^jq: error (at <stdin>:[0-9]*): //' >&2)
