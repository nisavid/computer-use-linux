#!/usr/bin/env bash
# Fetch a release unit and its receipts for fork-release-publish.yml, then run the publisher.
#
# Usage: run-in-actions.sh check|run
#
# Every input arrives through the environment and is checked against a public-safe shape before use: STEP,
# UNIT_RUN_ID, UNIT_ARTIFACT, MANIFEST_SHA256, RECEIPT_SHA256, RECEIPT_RUNS, STABLE_PREIMAGE, plus GH_TOKEN,
# RUNNER_TEMP, and GITHUB_REPOSITORY from Actions. Receipts reach the publisher only as files of the unit
# artifact or of earlier fork-release-publish runs' receipt artifacts, each selected by its digest.
set -euo pipefail

refuse() {
  echo "fork-release: refused: $*" >&2
  exit 2
}

mode=${1:-}
case "$mode" in
  check | run) ;;
  *) refuse "usage: run-in-actions.sh check|run" ;;
esac
case "${STEP:-}" in
  stage | publish | promote) ;;
  *) refuse "step must be stage, publish, or promote" ;;
esac
[[ ${UNIT_RUN_ID:-} =~ ^[0-9]{1,20}$ ]] || refuse "unit_run_id must be a workflow run ID"
[[ ${UNIT_ARTIFACT:-} =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ ]] || refuse "unit_artifact must be an artifact name"
[[ ${MANIFEST_SHA256:-} =~ ^[0-9a-f]{64}$ ]] || refuse "manifest_sha256 must be a SHA-256 digest"
# `read` takes one line: a list with a line break (or a tab) is refused, never cut short. The lists match in the C
# locale, where a bracket range never takes a digit or letter of another script.
c_locale_match() {
  local LC_ALL=C
  [[ $1 =~ $2 ]]
}
c_locale_match "${RECEIPT_SHA256:-}" '^[0-9a-f, ]*$' ||
  refuse "receipt_sha256 must hold only digests, commas, and spaces"
c_locale_match "${RECEIPT_RUNS:-}" '^[0-9 ]*$' || refuse "receipt_runs must hold only run IDs and spaces"
read -r -a digests <<<"${RECEIPT_SHA256//,/ }"
read -r -a runs <<<"${RECEIPT_RUNS:-}"
((${#digests[@]} >= 1 && ${#digests[@]} <= 8)) || refuse "receipt_sha256 must name one to eight digests"
for digest in "${digests[@]}"; do
  [[ $digest =~ ^[0-9a-f]{64}$ ]] || refuse "each receipt_sha256 entry must be a SHA-256 digest"
done
((${#runs[@]} <= 4)) || refuse "receipt_runs names at most four runs"
# A run named twice would extract its receipt artifacts twice into one folder, which gh refuses mid-download.
declare -A named=()
for run in "${runs[@]}"; do
  [[ $run =~ ^[0-9]{1,20}$ ]] || refuse "each receipt_runs entry must be a workflow run ID"
  [[ -z ${named[$run]:-} ]] || refuse "receipt_runs names run $run twice"
  named[$run]=1
done
# promote requires the destination preimage; stage and publish ignore it, but a value given must have the same shape.
if [[ $STEP == promote || -n ${STABLE_PREIMAGE:-} ]]; then
  [[ ${STABLE_PREIMAGE:-} =~ ^([0-9a-f]{40}|absent)$ ]] || refuse "stable_preimage must be a commit ID or absent"
fi

publisher="$(dirname "$0")/publish.py"
work="$RUNNER_TEMP/fork-release"
rm -rf "$work"
mkdir -p "$work/unit-artifact" "$work/receipts" "$work/out"

gh run download "$UNIT_RUN_ID" --repo "$GITHUB_REPOSITORY" --name "$UNIT_ARTIFACT" --dir "$work/unit-artifact"
for run in "${runs[@]}"; do
  # Only an earlier, completed publisher run on main supplies receipts. GitHub may name the workflow file with a ref
  # suffix: only none or `@main` is accepted, and no suffix is stripped.
  origin=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run" --jq '[.path, .head_branch, .status] | join(" ")')
  [[ $origin =~ ^\.github/workflows/fork-release-publish\.yml(@main)?\ main\ completed$ ]] ||
    refuse "run $run is not a completed fork-release-publish run on main"
  gh run download "$run" --repo "$GITHUB_REPOSITORY" --pattern 'fork-release-receipt-*' --dir "$work/receipts/$run"
done

args=(--unit-archive "$work/unit-artifact/release-unit.tar" --manifest-sha256 "$MANIFEST_SHA256"
  --receipt-dir "$work/unit-artifact" --receipt-dir "$work/receipts")
for digest in "${digests[@]}"; do
  args+=(--receipt-sha256 "$digest")
done

if [[ $mode == check ]]; then
  exec python3 "$publisher" check --operation "$STEP" "${args[@]}"
fi
if [[ $STEP == promote ]]; then
  args+=(--stable-preimage "$STABLE_PREIMAGE")
fi
exec python3 "$publisher" "$STEP" "${args[@]}" --receipt-out "$work/out/$STEP-receipt.json"
