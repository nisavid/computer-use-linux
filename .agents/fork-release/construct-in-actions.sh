#!/usr/bin/env bash
# Check inputs, fetch release-records, and run construct.py for fork-release-construct.yml.
#
# Usage: construct-in-actions.sh preflight|build|verify
#
# Every input arrives through the environment and is checked in the C locale against a
# public-safe shape before any Git or Python command runs: CANDIDATE_COMMIT, FULL_VERSION,
# RECORDS_COMMIT, ALLOCATION_RECEIPT_SHA256, BASELINE_SHA256, PUBLICATION_STATE_SHA256,
# LATEST_OBSERVATION_SHA256, SOURCE_REVIEW_REF, and RUNNER_TEMP.
set -euo pipefail

refuse() {
  echo "fork-release construct: refused: $*" >&2
  exit 2
}

c_locale_match() {
  local LC_ALL=C
  [[ $1 =~ $2 ]]
}

mode=${1:-}
case "$mode" in
  preflight | build | verify) ;;
  *) refuse "usage: construct-in-actions.sh preflight|build|verify" ;;
esac

c_locale_match "${CANDIDATE_COMMIT:-}" '^[0-9a-f]{40}$' ||
  refuse "candidate_commit must be a 40-character lowercase commit ID"
c_locale_match "${FULL_VERSION:-}" \
  '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(\+from\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))?$' ||
  refuse "full_version must be a non-synthetic release version"
c_locale_match "${RECORDS_COMMIT:-}" '^[0-9a-f]{40}$' ||
  refuse "records_commit must be a 40-character lowercase commit ID"
c_locale_match "${ALLOCATION_RECEIPT_SHA256:-}" '^[0-9a-f]{64}$' ||
  refuse "allocation_receipt_sha256 must be a SHA-256 digest"
c_locale_match "${BASELINE_SHA256:-}" '^[0-9a-f]{64}$' ||
  refuse "baseline_sha256 must be a SHA-256 digest"
c_locale_match "${PUBLICATION_STATE_SHA256:-}" '^[0-9a-f]{64}$' ||
  refuse "publication_state_sha256 must be a SHA-256 digest"
if [[ -n ${LATEST_OBSERVATION_SHA256:-} ]]; then
  c_locale_match "${LATEST_OBSERVATION_SHA256}" '^[0-9a-f]{64}$' ||
    refuse "latest_observation_sha256 must be empty or a SHA-256 digest"
fi
c_locale_match "${SOURCE_REVIEW_REF:-}" \
  '^(#[1-9][0-9]{0,9}|(pr|pull|issue)[/#-][1-9][0-9]{0,9}|commit/[0-9a-f]{40}|sha256:[0-9a-f]{64}|https://github\.com/nisavid/computer-use-linux/(pull|issues)/[1-9][0-9]{0,9}|https://github\.com/nisavid/computer-use-linux/commit/[0-9a-f]{40})$' ||
  refuse "source_review_ref must be a public-safe review reference in this repository"
[[ -n ${RUNNER_TEMP:-} ]] || refuse "RUNNER_TEMP must be set"

GIT_NO_REPLACE_OBJECTS=1 git fetch --no-tags --quiet origin \
  refs/heads/release-records:refs/remotes/origin/release-records

producer="$(dirname "$0")/construct.py"
work="$RUNNER_TEMP/fork-release-construct"

args=(
  --candidate "$CANDIDATE_COMMIT"
  --full-version "$FULL_VERSION"
  --records-ref refs/remotes/origin/release-records
  --records-commit "$RECORDS_COMMIT"
  --allocation-receipt-sha256 "$ALLOCATION_RECEIPT_SHA256"
  --baseline-sha256 "$BASELINE_SHA256"
  --publication-state-sha256 "$PUBLICATION_STATE_SHA256"
  --source-review-ref "$SOURCE_REVIEW_REF"
)
if [[ -n ${LATEST_OBSERVATION_SHA256:-} ]]; then
  args+=(--latest-observation-sha256 "$LATEST_OBSERVATION_SHA256")
fi

case "$mode" in
  preflight)
    exec python3 "$producer" preflight "${args[@]}"
    ;;
  build)
    mkdir -p "$work/build"
    exec python3 "$producer" build "${args[@]}" --output-dir "$work/build"
    ;;
  verify)
    mkdir -p "$work/receipt"
    exec python3 "$producer" verify "${args[@]}" \
      --build-dir "$work/in" \
      --artifact-dir "$work/unit" \
      --receipt-out "$work/receipt/construction-receipt.json"
    ;;
esac
