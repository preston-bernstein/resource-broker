#!/usr/bin/env bash
# Validation gate for repo governance files. Pack: repo-governance, rules rg-security-policy, rg-codeowners,
# rg-dependency-update-tool, rg-license-file, rg-binary-artifacts, rg-waivers-need-reason, rg-threat-model,
# rg-threat-model-llm and rg-threat-model-fresh.
#
#   repo-governance-validate.sh [ROOT]
#
# Runs repo-governance-check.py and threat-model-check.py (next to this script) on ROOT. The first reads
# ROOT/.repo-governance-config (`visibility: private|public`) and ROOT/.repo-governance-allow (binary waivers). The
# second reads ROOT/docs/threat-model.md and takes no waiver. Both findings print; neither step stops the other.
# Needs no network.
# Exit codes: 0 pass, 1 findings, 2 not set up (a checker is missing, or ROOT is not a git repo), 127 python3 missing.
# Nothing is skipped, except the CODEOWNERS high-risk coverage when .github/risk-zones.yaml is absent (a note on stderr).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${1:-.}"

fail() {
  echo "repo-governance-validate: $*" >&2
  exit "${2:-1}"
}

command -v python3 >/dev/null 2>&1 || fail "missing tool: python3 (the gate never skips a step)" 127
for checker in repo-governance-check.py threat-model-check.py; do
  [ -f "$HERE/$checker" ] || fail "$checker not found next to this script" 2
done

status=0
python3 -I "$HERE/repo-governance-check.py" "$ROOT" || status=$?
[ "$status" -ne 2 ] || exit 2
python3 -I "$HERE/threat-model-check.py" "$ROOT" || status=1
[ "$status" -eq 0 ] || exit "$status"
echo "repo-governance-validate: all checks passed"
