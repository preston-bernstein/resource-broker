#!/usr/bin/env bash
# Validation gate for supply-chain hygiene. Pack: supply-chain, rules sc-secrets, sc-cooldown-uv,
# sc-cooldown-updater, sc-vulns, sc-licenses and sc-waivers-need-reason.
#
#   supply-chain-validate.sh [ROOT]
#
# Runs supply-chain-check.py (next to this script) on ROOT with no network. It needs gitleaks, trivy and python3, and a
# trivy vulnerability DB in $SC_TRIVY_CACHE_DIR (then /var/lib/trivy-db if it holds a DB, then ~/.cache/trivy) that a CronJob refreshes.
# Exit codes: 0 pass, 1 findings, 2 not set up (not a git repo, DB missing or over 14 days old), 127 a tool is missing.
# Nothing is skipped.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${1:-.}"

fail() {
  echo "supply-chain-validate: $*" >&2
  exit "${2:-1}"
}

for tool in python3 gitleaks trivy; do
  command -v "$tool" >/dev/null 2>&1 || fail "missing tool: $tool (the gate never skips a step)" 127
done
[ -f "$HERE/supply-chain-check.py" ] || fail "supply-chain-check.py not found next to this script" 2

status=0
python3 -I "$HERE/supply-chain-check.py" "$ROOT" || status=$?
[ "$status" -eq 0 ] || exit "$status"
echo "supply-chain-validate: all checks passed"
