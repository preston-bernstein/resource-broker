#!/usr/bin/env bash
# Validation gate for service logging and observability. Pack: logging, rules log-canonical-line (print), log-compose-rotation,
# obs-metrics-endpoint, obs-slo-file and obs-rules-valid.
#
#   logging-validate.sh [ROOT]
#
# Runs logging-check.py and obs-check.py (next to this script) on ROOT. logging-check.py reads ROOT/.logging-allow for
# waivers; obs-check.py has none (a repo with no HTTP service is exempt by detection). obs-check.py runs promtool when
# the repo has Prometheus rule files.
# Exit codes: 0 pass, 1 findings, 2 not set up (a checker is missing, or PyYAML), 127 python3 or promtool missing.
# Nothing is skipped.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${1:-.}"

fail() {
  echo "logging-validate: $*" >&2
  exit "${2:-1}"
}

command -v python3 >/dev/null 2>&1 || fail "missing tool: python3 (the gate never skips a step)" 127
for checker in logging-check.py obs-check.py; do
  [ -f "$HERE/$checker" ] || fail "$checker not found next to this script" 2
done

cd "$ROOT"
status=0
python3 -I "$HERE/logging-check.py" . || status=1
# No -I here: obs-check.py needs PyYAML, which may live in the user site. The script's own folder is the only path added.
obs=0
python3 "$HERE/obs-check.py" . || obs=$?
[ "$status" -eq 0 ] || exit 1
[ "$obs" -eq 0 ] || exit "$obs"
echo "logging-validate: all checks passed"
