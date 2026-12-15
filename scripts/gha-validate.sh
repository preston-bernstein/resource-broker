#!/usr/bin/env bash
# Validation gate for agent-written GitHub Actions workflows. Pack: github-actions, rule gha-one-gate-command.
#
#   gha-validate.sh [ROOT]
#
# Order: workflow-check.py (pins, permissions, injection, pull_request_target, checkout, timeouts, dependabot)
#        -> actionlint (syntax and expressions) -> zizmor (security audit).
# actionlint (1.7.12) cannot parse GitHub's self-repository syntax `uses: $/path`, which zizmor asks for. It reads
# those files from stdin with `$/` spelled `./` (same meaning, same length), so every other check still runs.
# Every tool is checked before any step runs. A missing tool fails the gate with exit 127. Nothing is skipped.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${1:-.}"
cd "$ROOT"

fail() {
  echo "gha-validate: $*" >&2
  exit "${2:-1}"
}
need() { command -v "$1" >/dev/null 2>&1 || fail "missing tool: $1 (the gate never skips a step)" 127; }
# A finding line for an agent: <rule-id> <path>[:line] <what>; fix: <hint>.
finding() { printf '%s %s %s; fix: %s\n' "$1" "$2" "$3" "$4" >&2; }
# step TIER RULE HINT CMD...: run CMD unless GATE_TIER (hook, ci or nightly; default ci) is below TIER. When CMD fails, add a
# finding line after the tool's own output and keep its exit code.
step() {
  local tier="$1" rule="$2" hint="$3" code
  shift 3
  case "${GATE_TIER:-ci}:$tier" in hook:ci | hook:nightly | ci:nightly) return 0 ;; esac
  "$@" || {
    code=$?
    finding "$rule" . "$1${2:+ $2} failed (its output is above)" "$hint"
    exit "$code"
  }
}

if [ ! -d .github/workflows ] || [ -z "$(find .github/workflows -maxdepth 1 -type f \( -name '*.yml' -o -name '*.yaml' \))" ]; then
  echo "gha-validate: no workflows, nothing to check"
  exit 0
fi

SELF_REF='^([[:space:]]*(-[[:space:]]+)?uses:[[:space:]]*["'\'']?)\$/'

run_actionlint() {
  local f status=0
  if ! grep -Eqs "$SELF_REF" .github/workflows/*.yml .github/workflows/*.yaml; then
    actionlint
    return
  fi
  for f in .github/workflows/*.yml .github/workflows/*.yaml; do
    [ -f "$f" ] || continue
    sed -E "s#${SELF_REF}#\1./#" "$f" | actionlint -stdin-filename "$f" - || status=1
  done
  return "$status"
}

need python3
need actionlint
need zizmor
[ -f "$HERE/workflow-check.py" ] || fail "workflow-check.py not found next to this script" 2

python3 "$HERE/workflow-check.py" .
step hook gha-actionlint "fix each actionlint finding above (the rule name is in brackets)" run_actionlint
step hook gha-zizmor "fix each zizmor finding above, or set a documented ignore in zizmor.yml" zizmor .github/workflows
echo "gha-validate: all checks passed"
