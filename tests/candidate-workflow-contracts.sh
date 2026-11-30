#!/usr/bin/env bash
# Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
workflows=(
  conda-cpp-build-candidate.yaml
  conda-python-build-candidate.yaml
  wheels-build-candidate.yaml
  custom-job-candidate.yaml
)
# The GitHub expression is intentionally a literal assertion value.
# shellcheck disable=SC2016
expected_role='role-to-assume: ${{ inputs.candidate-role == '\''release-build'\'' && '\''arn:aws:iam::279114543810:role/gha-oidc-rc-release-build'\'' || format('\''arn:aws:iam::279114543810:role/gha-oidc-rc-producer-{0}'\'', inputs.candidate-producer-repository-id || github.repository_id) }}'

for workflow in "${workflows[@]}"; do
  path="${root}/.github/workflows/${workflow}"
  if ! rg -Fq "${expected_role}" "${path}"; then
    echo "${workflow} has no caller-specific candidate producer role" >&2
    exit 1
  fi
  # Every role assumption must go through the producer-ID input, whose empty default keeps the
  # caller's own repository ID, so no step can bypass an explicit producer.
  if rg -q 'gha-oidc-rc-producer-\$\{\{ github\.repository_id \}\}' "${path}"; then
    echo "${workflow} assumes a producer role without honouring candidate-producer-repository-id" >&2
    exit 1
  fi
  if ! rg -Uq 'candidate-producer-repository-id:\n(?:        .*\n)*?        type: string\n        default: '"''" "${path}"; then
    echo "${workflow} must declare candidate-producer-repository-id as a string defaulting to empty" >&2
    exit 1
  fi
  # The shared writer role stays forbidden; only the exact release-build role name may share its prefix.
  if rg -qP 'gha-oidc-rapids-release-candidates(?!-release-build\b)|gha-oidc-rc-producer-[0-9]+' "${path}"; then
    echo "${workflow} contains a shared or hard-coded candidate producer role" >&2
    exit 1
  fi
  while IFS=: read -r line_number _; do
    start_line=$((line_number - 3))
    role_config="$(sed -n "${start_line},${line_number}p" "${path}")"
    if ! rg -Fq 'role-duration-seconds: 3600' <<<"${role_config}" ||
      rg -Fq 'role-duration-seconds: 43200' <<<"${role_config}"; then
      echo "${workflow} candidate producer role must request a 3,600-second session" >&2
      exit 1
    fi
  done < <(rg -n -F --no-heading "${expected_role}" "${path}" | cut -d: -f1)
done

# Every catalog dispatch records the numeric ID of the job that produced the
# package, so a developer can fetch that exact log. Only the job context has it.
# Cover every workflow that dispatches, not only the candidate producers above.
while IFS= read -r path; do
  workflow="$(basename "${path}")"
  dispatch_count="$(rg -c 'uses: rapidsai/shared-actions/release-catalog-dispatch@' "${path}" || true)"
  job_id_count="$(rg -c '^\s+candidate-job-id: \$\{\{ job\.check_run_id \}\}$' "${path}" || true)"
  if [[ "${dispatch_count:-0}" != "${job_id_count:-0}" ]]; then
    echo "${workflow} must pass job.check_run_id to every release-catalog-dispatch (${job_id_count:-0}/${dispatch_count:-0})" >&2
    exit 1
  fi
done < <(rg -l 'uses: rapidsai/shared-actions/release-catalog-dispatch@' "${root}/.github/workflows" | sort)

# Every producer-aware shared action must receive the producer identity, so a train-generated run
# cannot fall back to the repository it happens to execute in.
for workflow in "${workflows[@]}"; do
  path="${root}/.github/workflows/${workflow}"
  uses_count="$(rg -c 'uses: rapidsai/shared-actions/(release-candidate-context|release-candidate-dependencies|release-catalog-dispatch)@' "${path}")"
  producer_count="$(rg -c '^\s+producer-repository: \$\{\{ inputs\.candidate-producer-repository-id != .. && inputs\.repo \|\| .. \}\}$' "${path}")"
  if [[ "${uses_count}" != "${producer_count}" ]]; then
    echo "${workflow} must pass producer-repository to every producer-aware shared action (${producer_count}/${uses_count})" >&2
    exit 1
  fi
  context_count="$(rg -c 'uses: rapidsai/shared-actions/release-candidate-context@' "${path}")"
  id_count="$(rg -c '^\s+producer-repository-id: \$\{\{ inputs\.candidate-producer-repository-id \}\}$' "${path}")"
  if [[ "${context_count}" != "${id_count}" ]]; then
    echo "${workflow} must pass producer-repository-id to the candidate context action" >&2
    exit 1
  fi
done

candidate_action_paths=(
  "${root}/.github/workflows/conda-cpp-build-candidate.yaml"
  "${root}/.github/workflows/conda-python-build-candidate.yaml"
  "${root}/.github/workflows/wheels-build-candidate.yaml"
  "${root}/.github/workflows/custom-job-candidate.yaml"
  "${root}/.github/workflows/compute-matrix.yaml"
  "${root}/.github/actions/prepare-matrix-dispatch/action.yaml"
)
if rg -nP 'uses:\s+[^\s@]+@(?![a-f0-9]{40}(?:\s|$))[^\s]+' "${candidate_action_paths[@]}"; then
  echo "candidate build paths must pin external actions and workflows to full commit SHAs" >&2
  exit 1
fi
matrix_workflow="${root}/.github/workflows/compute-matrix.yaml"
matrix_dispatch_action="${root}/.github/actions/prepare-matrix-dispatch/action.yaml"
if ! rg -Fq 'action-repo: ${{ job.workflow_repository }}' "${matrix_workflow}" ||
  ! rg -Fq 'action-ref: ${{ job.workflow_sha }}' "${matrix_workflow}" ||
  rg -Fq "|| 'main'" "${matrix_dispatch_action}" ||
  ! rg -Fq 'name: Validate shared-workflows implementation source' "${matrix_dispatch_action}" ||
  ! rg -Fq 'ACTION_PATH: ${{ github.action_path }}' "${matrix_dispatch_action}"; then
  echo "candidate matrix checkout must use the exact reusable-workflow repository and SHA" >&2
  exit 1
fi
bash "${root}/tests/prepare-matrix-dispatch-pins.sh"

pins="$(rg -o 'uses: rapidsai/shared-actions/(release-candidate-[^@[:space:]]+|release-catalog-dispatch)@[[:alnum:]]+' "${root}/.github/workflows" \
  | sed 's/.*@//' | sort -u)"
if [[ "$(printf '%s\n' "${pins}" | wc -l | tr -d ' ')" != 1 ]] ||
  [[ ! "${pins}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "candidate implementation actions must share one full commit SHA; found: ${pins}" >&2
  exit 1
fi
cpp_build="${root}/.github/workflows/conda-cpp-build-candidate.yaml"
legacy_image_condition="if: \${{ inputs.candidate-image-preflight-json == '' }}"
if ! rg -Fq "${legacy_image_condition}" "${cpp_build}" ||
  ! rg -Fq 'runtime-image-reference: ${{ matrix.candidate_image_reference }}' "${cpp_build}" ||
  ! rg -Fq 'ref: ${{ job.workflow_sha }}' "${cpp_build}" ||
  ! rg -Fq 'candidate image preflight bytes differ from the pre-start validated document' "${cpp_build}"; then
  echo "C++ candidate image opt-in must retain the legacy action and bind the reviewed digest path" >&2
  exit 1
fi

for workflow in conda-cpp-build conda-python-build wheels-build; do
  if rg -Fq 'uses: actions/upload-artifact@' "${root}/.github/workflows/${workflow}-candidate.yaml" ||
    ! rg -Fq 'if: ${{ inputs.upload-artifacts }}' "${root}/.github/workflows/${workflow}-ci.yaml"; then
    echo "${workflow} must upload public GitHub package artifacts only in CI mode" >&2
    exit 1
  fi
done

declare -A candidate_version_families=(
  [conda-cpp-build-candidate.yaml]=conda
  [conda-python-build-candidate.yaml]=conda
  [wheels-build-candidate.yaml]=wheel
)
for workflow in "${!candidate_version_families[@]}"; do
  path="${root}/.github/workflows/${workflow}"
  version_step="$(rg -n -F 'uses: $/.github/actions/select-candidate-version' "${path}" | cut -d: -f1)"
  dependencies_step="$(rg -n -F 'name: Prepare candidate dependencies and build policy' "${path}" | cut -d: -f1)"
  if [[ -z "${version_step}" || -z "${dependencies_step}" || "${version_step}" -ge "${dependencies_step}" ]] ||
    ! rg -Fq "artifact-family: ${candidate_version_families[${workflow}]}" "${path}" ||
    ! rg -Fq 'repository: ${{ inputs.repo || github.repository }}' "${path}" ||
    ! rg -Fq 'source-sha: ${{ env.RAPIDS_SHA }}' "${path}" ||
    rg -Fq 'release-candidate source checkout has no VERSION file' "${path}"; then
    echo "${workflow} must select its version from the frozen train before candidate dependencies are installed" >&2
    exit 1
  fi
done
for workflow in conda-python-build-candidate.yaml wheels-build-candidate.yaml; do
  path="${root}/.github/workflows/${workflow}"
  if ! rg -Fq 'export SETUPTOOLS_SCM_PRETEND_VERSION="${RAPIDS_RELEASE_CANDIDATE_UNIT_VERSION}"' "${path}"; then
    echo "${workflow} must pass the frozen version to its source build only" >&2
    exit 1
  fi
done
bash "${root}/tests/select-candidate-version.sh"

declare -A candidate_catalog_directories=(
  [conda-cpp-build-candidate.yaml]=.release-candidate-artifacts/conda
  [conda-python-build-candidate.yaml]=.release-candidate-artifacts/conda
  [wheels-build-candidate.yaml]=.release-candidate-artifacts/wheels
)
for workflow in "${!candidate_catalog_directories[@]}"; do
  path="${root}/.github/workflows/${workflow}"
  artifact_directory="${candidate_catalog_directories[${workflow}]}"
  if ! rg -Fq "\"artifact_directory\": \"${artifact_directory}\"" "${path}" ||
    ! rg -Fq 'cd "${GITHUB_WORKSPACE}"' "${path}" ||
    ! rg -Fq 'find "${source_directory}" -type f' "${path}" ||
    ! rg -Fq 'cp -- "${package}" "${destination}"' "${path}" &&
      ! rg -Fq 'cp -- "${wheel}" "${destination}"' "${path}"; then
    echo "${workflow} must stage only regular package files into its workspace-relative release catalog directory" >&2
    exit 1
  fi
  if rg -Fq '"artifact_directory": ${{ toJSON(steps.package-name.outputs.' "${path}"; then
    echo "${workflow} must not pass the absolute package-manager output directory to the catalog" >&2
    exit 1
  fi
done

custom="${root}/.github/workflows/custom-job-candidate.yaml"
rg -Fq "steps.candidate-context.outputs.custom-mode == 'artifact'" "${custom}"
rg -Fq "custom-job: true" "${root}/.github/workflows/custom-job.yaml"
if rg -Fq 'name: Restore build credentials' "${custom}"; then
  echo "custom-job-candidate.yaml must not restore the general CI role for candidate scripts" >&2
  exit 1
fi
rg -Fq "inputs.release-catalog-config != ''" "${custom}"
rg -Fq 'candidate-dependency-family:' "${custom}"
rg -Fq 'candidate-skip-github-artifact-upload:' "${custom}"
rg -Fq 'inputs.candidate-skip-github-artifact-upload &&' "${custom}"
rg -Fq 'candidate-artifact-name:' "${custom}"
rg -Fq 'source-artifact-name: ${{ inputs.candidate-artifact-name || inputs.artifact-name }}' "${custom}"
rg -Fq 'candidate-docs-directory:' "${custom}"
rg -Fq 'candidate-matrix-arch: ${{ inputs.arch }}' "${custom}"
rg -Fq 'candidate-matrix-cuda-version: ${{ inputs.candidate-cuda-version }}' "${custom}"
rg -Fq 'candidate-matrix-python-version: ${{ inputs.candidate-python-version }}' "${custom}"
rg -Fq 'astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2' "${custom}"
rg -Fq 'RAPIDS_DOCS_DIR="${DOCS_DIRECTORY}" rapids-upload-docs' "${custom}"
rg -Fq 'RAPIDS_DOCS_PUBLISH:' "${custom}"
rg -Fq "inputs.candidate-docs && 'false'" "${custom}"

for workflow in conda-cpp-build-candidate.yaml conda-python-build-candidate.yaml wheels-build-candidate.yaml custom-job-candidate.yaml; do
  path="${root}/.github/workflows/${workflow}"
  if rg -q 'uses: rapidsai/shared-actions/telemetry-' "${path}"; then
    echo "${workflow} must preserve main's telemetry retirement" >&2
    exit 1
  fi
  context_steps="$(rg -c 'uses: rapidsai/shared-actions/release-candidate-context@b0a734de8c40f909d546271fd218eb74c94172ff' "${path}")"
  boundary_audits="$(rg -c "audit-boundary: 'true'" "${path}")"
  if [[ "${context_steps}" != 1 || "${boundary_audits}" != 1 ]]; then
    echo "${workflow} candidate context must run the private boundary audit" >&2
    exit 1
  fi
  ci_path="${path%-candidate.yaml}-ci.yaml"
  if rg -Fq 'role-to-assume: ${{ vars.AWS_ROLE_ARN }}' "${path}" ||
    ! rg -Fq "if: \${{ needs.policy.outputs.allow-general-ci == 'true' }}" "${ci_path}"; then
    echo "${workflow} must keep general CI credentials behind evaluated policy" >&2
    exit 1
  fi
  # sccache-dist runs only when the frozen train enables sccache, and its
  # token comes from the job's own OIDC exchange rather than CI credentials.
  if [[ "$(rg -Fc 'name: Setup sccache-dist' "${path}")" != 1 ]] ||
    ! rg -n -A1 'name: Setup sccache-dist' "${path}" |
      rg -Fq "if: \${{ env.RAPIDS_RELEASE_CANDIDATE_SCCACHE == 'true' }}"; then
    echo "${workflow} must gate sccache-dist on the frozen train's sccache policy" >&2
    exit 1
  fi

done

for workflow in conda-cpp-tests.yaml conda-python-tests.yaml wheels-test.yaml conda-cpp-post-build-checks.yaml; do
  path="${root}/.github/workflows/${workflow}"
  if ! rg -Fq "if: \${{ inputs.build_type != 'release-candidate' && github.event.inputs.build_type != 'release-candidate' }}" "${path}"; then
    echo "${workflow} must skip unsupported candidate jobs before assuming the general CI role" >&2
    exit 1
  fi
  role_line="$(rg -n -F 'role-to-assume: ${{ vars.AWS_ROLE_ARN }}' "${path}" | cut -d: -f1)"
  role_guard="$(sed -n "$((role_line - 3)),$((role_line - 1))p" "${path}")"
  if ! rg -Fq "startsWith(github.ref_name, 'release-test-')" <<<"${role_guard}" ||
    ! rg -Fq "startsWith(github.head_ref, 'release-test-')" <<<"${role_guard}"; then
    echo "${workflow} general CI role must be unavailable on release-test refs" >&2
    exit 1
  fi
  if [[ "${workflow}" != conda-cpp-post-build-checks.yaml ]] &&
    ! rg -n -A2 'name: Setup sccache-dist' "${path}" |
      rg -Fq "if: \${{ !(github.ref_type == 'branch' && startsWith(github.ref_name, 'release-test-')) && !startsWith(github.head_ref, 'release-test-') }}"; then
    echo "${workflow} must not use the general sccache role on release-test refs" >&2
    exit 1
  fi
done

declare -A expected_public_guards=(
  [conda-upload-packages.yaml]=1
  [wheels-publish.yaml]=1
  [publish-api-docs.yaml]=2
  [maven-publish.yaml]=1
)
for workflow in "${!expected_public_guards[@]}"; do
  path="${root}/.github/workflows/${workflow}"
  guard="if: \${{ needs.policy.outputs.allow-publication == 'true' }}"
  if [[ "$(rg -Fc "${guard}" "${path}")" -ne "${expected_public_guards[${workflow}]}" ]] ||
    ! rg -Fq 'uses: $/.github/workflows/evaluate-build-policy.yaml' "${path}"; then
    echo "${workflow} publisher jobs must depend on evaluated publication policy" >&2
    exit 1
  fi
done

for workflow in conda-upload-packages.yaml wheels-publish.yaml publish-api-docs.yaml maven-publish.yaml; do
  path="${root}/.github/workflows/${workflow}"
  if rg -Fq '    secrets:' "${path}"; then
    echo "${workflow} must source publisher credentials from the protected environment, not workflow_call secrets" >&2
    exit 1
  fi
  if ! rg -Fq '    environment: public-publication' "${path}"; then
    echo "${workflow} publisher jobs must use the protected public-publication environment" >&2
    exit 1
  fi
done

wheels_workflow="${root}/.github/workflows/wheels-publish.yaml"
if ! rg -Fq 'Deprecated compatibility input; PyPI publishing is handled by Kitmaker. true is rejected.' "${wheels_workflow}" ||
  ! rg -Fq 'name: Reject retired direct PyPI publishing' "${wheels_workflow}" ||
  ! rg -Fq 'Direct PyPI publishing is retired; publish PyPI packages through Kitmaker.' "${wheels_workflow}" ||
  rg -Fq 'TWINE_PASSWORD' "${wheels_workflow}" ||
  rg -Fq 'RAPIDSAI_PYPI_TOKEN' "${wheels_workflow}" ||
  rg -Fq 'python3 -m twine upload' "${wheels_workflow}"; then
  echo "wheels-publish.yaml must reject the retired direct PyPI path and contain no PyPI publish credential or command" >&2
  exit 1
fi

maven_workflow="${root}/.github/workflows/maven-publish.yaml"
if [[ $(rg -Fc 'MAVEN_DEPLOY_USERNAME: ${{ vars.MAVEN_DEPLOY_USERNAME || secrets.MAVEN_DEPLOY_USERNAME }}' "${maven_workflow}") -ne 2 ]]; then
  echo "maven-publish.yaml must support the current username variable and protected-environment legacy fallback" >&2
  exit 1
fi

for job in publish-api-docs publish-versions-json; do
  if ! rg -n -A4 "^  ${job}:" "${root}/.github/workflows/publish-api-docs.yaml" | rg -Fq '    environment: public-publication'; then
    echo "publish-api-docs.yaml job ${job} must use the protected public-publication environment" >&2
    exit 1
  fi
done

if rg -Fq 'role-to-assume: ${{ vars.AWS_ROLE_ARN }}' "${root}/.github/workflows/publish-api-docs.yaml" ||
  ! rg -Fq 'role-to-assume: ${{ vars.PUBLICATION_AWS_ROLE_ARN }}' "${root}/.github/workflows/publish-api-docs.yaml"; then
  echo "API docs publishing must use the isolated publication AWS role" >&2
  exit 1
fi


echo "Candidate workflow contracts passed."
