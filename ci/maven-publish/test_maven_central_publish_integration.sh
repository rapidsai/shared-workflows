#!/bin/bash
# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "${TEST_ROOT}"' EXIT

ARTIFACT_DIR="${TEST_ROOT}/signed/ai/rapids/example/26.08.0"
MOCK_BIN="${TEST_ROOT}/bin"
MOCK_STATE_DIR="${TEST_ROOT}/state"
GITHUB_OUTPUT="${TEST_ROOT}/github-output"
mkdir -p "${ARTIFACT_DIR}" "${MOCK_BIN}" "${MOCK_STATE_DIR}"

for suffix in \
  .pom .pom.asc .jar .jar.asc \
  -sources.jar -sources.jar.asc \
  -javadoc.jar -javadoc.jar.asc; do
  printf 'content for %s\n' "${suffix}" > "${ARTIFACT_DIR}/example-26.08.0${suffix}"
done
printf 'stale checksum\n' > "${ARTIFACT_DIR}/example-26.08.0.jar.md5"

cp "${SCRIPT_DIR}/mock_central_curl.sh" "${MOCK_BIN}/curl"
chmod +x "${MOCK_BIN}/curl"
printf '#!/bin/bash\nexit 0\n' > "${MOCK_BIN}/sleep"
chmod +x "${MOCK_BIN}/sleep"

export PATH="${MOCK_BIN}:${PATH}"
export GITHUB_OUTPUT MOCK_STATE_DIR
export MAVEN_DEPLOY_USERNAME=test-user
export MAVEN_DEPLOY_TOKEN=test-token
export GITHUB_REF=refs/tags/v26.08.00
export GITHUB_SHA=0123456789012345678901234567890123456789

OUTPUT_BUNDLE="${TEST_ROOT}/central-bundle.zip"
"${SCRIPT_DIR}/maven_central_publish.sh" \
  --input "${TEST_ROOT}/signed" \
  --group-id ai.rapids \
  --artifact-id example \
  --version 26.08.0 \
  --output-bundle "${OUTPUT_BUNDLE}"

unzip -tq "${OUTPUT_BUNDLE}" >/dev/null
unzip -l "${OUTPUT_BUNDLE}" | grep -F 'example-26.08.0.jar.asc.sha1'
expected_md5=$(md5sum "${ARTIFACT_DIR}/example-26.08.0.jar" | awk '{ print $1 }')
[[ $(unzip -p "${OUTPUT_BUNDLE}" ai/rapids/example/26.08.0/example-26.08.0.jar.md5) == "${expected_md5}" ]]
grep -Fx 'DEPLOYMENT_ID=00000000-0000-0000-0000-000000000001' "${GITHUB_OUTPUT}"
[[ $(wc -l < "${MOCK_STATE_DIR}/uploads.log") -eq 1 ]]
cmp "${OUTPUT_BUNDLE}" "${MOCK_STATE_DIR}/uploaded.zip"
grep -F 'publisher/upload?publishingType=USER_MANAGED' "${MOCK_STATE_DIR}/curl.log"
[[ -f ${MOCK_STATE_DIR}/publish-requested ]]

rm -f "${MOCK_STATE_DIR}"/*
export FAIL_UPLOAD=true
if "${SCRIPT_DIR}/maven_central_publish.sh" \
  --input "${TEST_ROOT}/signed" \
  --group-id ai.rapids \
  --artifact-id example \
  --version 26.08.0 \
  --output-bundle "${TEST_ROOT}/failed-upload-bundle.zip"; then
  echo "an upload failure must fail publication" >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/publish-requested ]]

export FAIL_UPLOAD=false
export GITHUB_REF=refs/tags/v26.08.00
RECEIPT="${TEST_ROOT}/deployment.json"
run_publish() {
  "${SCRIPT_DIR}/maven_central_publish.sh" \
    --input "${TEST_ROOT}/signed" --group-id ai.rapids --artifact-id example \
    --version 26.08.0 --output-bundle "${TEST_ROOT}/automatic-bundle.zip" \
    --deployment-receipt "${RECEIPT}"
}

rm -f "${MOCK_STATE_DIR}"/*
# An unsigned artifact must fail at the publisher entry point, before any HTTP call.
signature="${ARTIFACT_DIR}/example-26.08.0-javadoc.jar.asc"
mv "${signature}" "${TEST_ROOT}/signature"
if run_publish; then
  echo 'an unsigned artifact must block publication' >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]
mv "${TEST_ROOT}/signature" "${signature}"

export GITHUB_REF=refs/tags/v26.12.00
if run_publish; then
  echo 'a tag/POM mismatch must block publication' >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]
export GITHUB_REF=refs/heads/main
if run_publish; then
  echo 'a branch must not authorize automatic release publication' >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]
export GITHUB_REF=refs/tags/v26.08.00

# Source overrides must fail before upload or recovery can contact the Portal.
if SOURCE_GIT_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa run_publish; then
  echo 'a source override must not publish a different tagged commit' >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]
if GITHUB_SHA=invalid run_publish; then
  echo 'an invalid tagged source SHA must fail publication' >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]

rm -f "${MOCK_STATE_DIR}"/*
# A lost/failed HTTP response after acceptance must still complete successfully.
export UNCERTAIN_PUBLISH=true
run_publish
grep -Fx 'DEPLOYMENT_STATE=PUBLISHED' "${GITHUB_OUTPUT}"
[[ -f ${RECEIPT} ]]
[[ $(wc -l < "${MOCK_STATE_DIR}/publish.log") -eq 1 ]]

# A retained deployment must not bypass the tagged-source check on a rerun.
rm -f "${MOCK_STATE_DIR}/curl.log"
if SOURCE_GIT_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa run_publish; then
  echo 'a source override must not resume another tagged commit' >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]

# Rerunning the same release uses its receipt, even when the output ZIP exists.
rm -f "${MOCK_STATE_DIR}/uploads.log"
run_publish
[[ ! -f ${MOCK_STATE_DIR}/uploads.log ]]
[[ $(wc -l < "${MOCK_STATE_DIR}/publish.log") -eq 1 ]]

# Resume a VALIDATED deployment after a prior failed attempt.
rm -f "${MOCK_STATE_DIR}"/*
export UNCERTAIN_PUBLISH=false
run_publish
[[ ! -f ${MOCK_STATE_DIR}/uploads.log ]]
[[ $(wc -l < "${MOCK_STATE_DIR}/publish.log") -eq 1 ]]

# A failed validation/publication must not emit the success output.
for state in FAILED VALIDATION_FAILED; do
  rm -f "${MOCK_STATE_DIR}"/*
  : > "${GITHUB_OUTPUT}"
  export PORTAL_STATE=${state}
  if run_publish; then
    echo "terminal state ${state} must fail publication" >&2
    exit 1
  fi
  if grep -Fq 'DEPLOYMENT_STATE=PUBLISHED' "${GITHUB_OUTPUT}"; then exit 1; fi
  [[ ! -f ${MOCK_STATE_DIR}/publish.log ]]
done
unset PORTAL_STATE

rm -f "${MOCK_STATE_DIR}"/*
export AFTER_PUBLISH_STATE=FAILED
if run_publish; then
  echo 'publication failure must fail the job' >&2
  exit 1
fi
if grep -Fq 'DEPLOYMENT_STATE=PUBLISHED' "${GITHUB_OUTPUT}"; then exit 1; fi
unset AFTER_PUBLISH_STATE

# A stalled deployment is recoverable without another upload or promotion.
rm -f "${MOCK_STATE_DIR}"/*
export PORTAL_STATE=PUBLISHING
export POLL_TIMEOUT_SEC=1
if run_publish; then
  echo 'publication timeout must fail the job' >&2
  exit 1
fi
[[ ! -f ${MOCK_STATE_DIR}/uploads.log && ! -f ${MOCK_STATE_DIR}/publish.log ]]
if grep -Fq 'DEPLOYMENT_STATE=PUBLISHED' "${GITHUB_OUTPUT}"; then exit 1; fi
unset PORTAL_STATE POLL_TIMEOUT_SEC

# After publication is requested the Portal may omit purls or report one
# qualified purl per file. Both must still reach PUBLISHED, on the first
# attempt (via PUBLISHING) and on a receipt-based rerun (already PUBLISHED).
for after_purls in null '[]' \
  '["pkg:maven/ai.rapids/example@26.08.0?type=jar","pkg:maven/ai.rapids/example@26.08.0?type=pom","pkg:maven/ai.rapids/example@26.08.0?classifier=sources&type=jar"]'; do
  rm -f "${MOCK_STATE_DIR}"/* "${RECEIPT}" "${TEST_ROOT}/automatic-bundle.zip"
  : > "${GITHUB_OUTPUT}"
  export AFTER_PUBLISH_PURLS=${after_purls}
  for after_state in PUBLISHING PUBLISHED; do
    export AFTER_PUBLISH_STATE=${after_state} POLL_TIMEOUT_SEC=30
    if [[ ${after_state} == PUBLISHING ]]; then
      # Stalls in PUBLISHING: must time out, not fail the coordinate check.
      if run_publish 2> "${TEST_ROOT}/stderr"; then
        echo "PUBLISHING must not report success (${after_purls})" >&2; exit 1
      fi
      if grep -Fq 'does not match the complete release coordinate set' "${TEST_ROOT}/stderr"; then
        cat "${TEST_ROOT}/stderr" >&2
        echo "post-publish purls ${after_purls} must not fail the coordinate check" >&2; exit 1
      fi
      grep -Fq 'timed out waiting for PUBLISHED' "${TEST_ROOT}/stderr"
    else
      run_publish
      grep -Fx 'DEPLOYMENT_STATE=PUBLISHED' "${GITHUB_OUTPUT}"
    fi
  done
  [[ $(wc -l < "${MOCK_STATE_DIR}/uploads.log") -eq 1 ]]
  [[ $(wc -l < "${MOCK_STATE_DIR}/publish.log") -eq 1 ]]
done

# A present but different post-publication set still fails, and the Portal
# response is logged so the mismatch can be diagnosed.
rm -f "${MOCK_STATE_DIR}"/* "${RECEIPT}" "${TEST_ROOT}/automatic-bundle.zip"
: > "${GITHUB_OUTPUT}"
export AFTER_PUBLISH_PURLS='["pkg:maven/ai.rapids/other@26.08.0"]'
if run_publish 2> "${TEST_ROOT}/stderr"; then
  echo 'a different post-publication package set must fail' >&2; exit 1
fi
grep -Fq 'pkg:maven/ai.rapids/other@26.08.0' "${TEST_ROOT}/stderr"
if grep -Fq 'DEPLOYMENT_STATE=PUBLISHED' "${GITHUB_OUTPUT}"; then exit 1; fi
unset AFTER_PUBLISH_PURLS AFTER_PUBLISH_STATE POLL_TIMEOUT_SEC
rm -f "${RECEIPT}" "${TEST_ROOT}/automatic-bundle.zip"

# Mixed JAR/POM-only bundles publish atomically and resume the same package set.
POM_DIR="${TEST_ROOT}/signed/ai/rapids/relocated/26.08.0"
mkdir -p "${POM_DIR}"
printf 'POM-only\n' > "${POM_DIR}/relocated-26.08.0.pom"
printf 'signature\n' > "${POM_DIR}/relocated-26.08.0.pom.asc"
MANIFEST="${TEST_ROOT}/coordinates.json"
jq -n '[{groupId: "ai.rapids", artifactId: "example", version: "26.08.0", packaging: "jar"},
        {groupId: "ai.rapids", artifactId: "relocated", version: "26.08.0", packaging: "pom"}]' > "${MANIFEST}"
export PORTAL_PURLS='["pkg:maven/ai.rapids/relocated@26.08.0","pkg:maven/ai.rapids/example@26.08.0"]'
run_multi() {
  "${SCRIPT_DIR}/maven_central_publish.sh" \
    --input "${TEST_ROOT}/signed" --group-id ai.rapids --artifact-id example \
    --version 26.08.0 --output-bundle "${TEST_ROOT}/multi.zip" \
    --manifest "${MANIFEST}" --deployment-receipt "${TEST_ROOT}/multi-deployment.json"
}
rm -f "${MOCK_STATE_DIR}"/*
run_multi
unzip -l "${TEST_ROOT}/multi.zip" | grep -F 'relocated-26.08.0.pom.asc.sha1'
jq -e '.coordinates | length == 2' "${TEST_ROOT}/multi-deployment.json"
rm -f "${MOCK_STATE_DIR}/uploads.log"
run_multi
[[ ! -f ${MOCK_STATE_DIR}/uploads.log ]]
for purls in \
  '["pkg:maven/ai.rapids/example@26.08.0"]' \
  '["pkg:maven/ai.rapids/relocated@26.08.0","pkg:maven/ai.rapids/example@26.08.0","pkg:maven/ai.rapids/extra@26.08.0"]' \
  '["pkg:maven/ai.rapids/relocated@26.08.0","pkg:maven/ai.rapids/example@26.08.0","pkg:maven/ai.rapids/example@26.08.0"]'; do
  rm -f "${MOCK_STATE_DIR}"/*
  export PORTAL_PURLS=${purls}
  if run_multi; then echo 'a different Portal package set must fail' >&2; exit 1; fi
  [[ ! -f ${MOCK_STATE_DIR}/publish.log && ! -f ${MOCK_STATE_DIR}/uploads.log ]]
done

# Removing a coordinate from the manifest cannot silently omit it from checks.
jq '.[0:1]' "${MANIFEST}" > "${MANIFEST}.partial"
mv "${MANIFEST}.partial" "${MANIFEST}"
rm -f "${MOCK_STATE_DIR}"/*
if run_multi; then echo 'incomplete manifest must fail' >&2; exit 1; fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]
rm -rf "${POM_DIR}"
if run_multi; then echo 'changed receipt package set must fail' >&2; exit 1; fi
[[ ! -f ${MOCK_STATE_DIR}/curl.log ]]

echo "Maven Central publish integration test passed"
