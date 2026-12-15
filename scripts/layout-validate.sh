#!/usr/bin/env bash
# Validation gate for repo layout and agent context. Pack: layout, rules layout-root-allow-list,
# layout-no-grab-bag-folders, layout-depth-and-folder-size, layout-no-tracked-junk, layout-short-agent-files,
# layout-waivers-need-reason, ctx-stale-refs, ctx-reviewed-date, ctx-docs-budget and ctx-skills-pinned.
#
#   layout-validate.sh [ROOT]
#
# Runs layout-check.py and ctx-check.py (next to this script) on ROOT, both every time. They read ROOT/.layout-allow
# for waivers. Exit codes: 0 pass, 1 findings, 2 not set up (a checker missing, or ROOT is not a git repo), 127 python3
# missing. Nothing is skipped.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${1:-.}"

fail() {
  echo "layout-validate: $*" >&2
  exit "${2:-1}"
}

command -v python3 >/dev/null 2>&1 || fail "missing tool: python3 (the gate never skips a step)" 127
for checker in layout-check.py ctx-check.py; do
  [ -f "$HERE/$checker" ] || fail "$checker not found next to this script" 2
done

status=0
for checker in layout-check.py ctx-check.py; do
  code=0
  python3 -I "$HERE/$checker" "$ROOT" || code=$?
  # A checker that could not run (2) outranks findings (1).
  if [ "$code" -eq 2 ] || { [ "$code" -ne 0 ] && [ "$status" -ne 2 ]; }; then status=$code; fi
done
[ "$status" -eq 0 ] || exit "$status"
echo "layout-validate: all checks passed"
