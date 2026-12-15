#!/usr/bin/env bash
# Validation gate for any codebase. Pack: core, rule core-one-gate.
#
#   core-validate.sh [ROOT]
#
# Order: core-check.py (file size, grab-bag names, short AGENTS.md) -> lizard (complexity, length, params, nesting)
#        -> jscpd (duplication).
# Every tool is checked before any step runs. A missing tool fails the gate with exit 127. Nothing is skipped.
# Tighten a limit with an environment variable; loosening one needs a reason in the PR.
#   CORE_CCN=10 CORE_COGNITIVE=15 CORE_LENGTH=50 CORE_PARAMS=4 CORE_NESTING=4 CORE_DUP_THRESHOLD=3 CORE_MAX_LINES=750
#   CORE_EXCLUDE="space separated globs"  (added to the defaults: vendored, generated, build output, tests data)
set -euo pipefail

ROOT="${1:-.}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

fail() {
  echo "core-validate: $*" >&2
  exit "${2:-1}"
}
# A finding line for an agent: <rule-id> <path>[:line] <what>; fix: <hint>. Printed after the tool's own output.
finding() { printf '%s %s %s; fix: %s\n' "$1" "$2" "$3" "$4" >&2; }
need() { command -v "$1" >/dev/null 2>&1 || fail "missing tool: $1 (the gate never skips a step)" 127; }

need python3
need lizard
need jscpd

# .core-config: CORE_* overrides, one per line, each with a reason: CORE_DUP_THRESHOLD=9  # why
# CORE_EXCLUDE may appear on several lines (one glob each, each with its reason); the globs add up.
if [ -f .core-config ]; then
  exclude_from_env="${CORE_EXCLUDE+x}"
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in "" | "#"*) continue ;; esac
    if [[ "$line" =~ ^(CORE_[A-Z_]+)=([A-Za-z0-9_.*/-]+)[[:space:]]+#[[:space:]]*[^[:space:]].*$ ]]; then
      cfg_name="${BASH_REMATCH[1]}"
      cfg_val="${BASH_REMATCH[2]}"
      if [ "$cfg_name" = CORE_EXCLUDE ] && [ -z "$exclude_from_env" ]; then
        export CORE_EXCLUDE="${CORE_EXCLUDE:+$CORE_EXCLUDE }$cfg_val"
      else
        [ -n "${!cfg_name+x}" ] || export "$cfg_name=$cfg_val" # the environment wins over the file
      fi
    else
      fail ".core-config: each line must be CORE_NAME=value  # reason (got: $line)" 2
    fi
  done <.core-config
fi

CCN="${CORE_CCN:-10}"
COG="${CORE_COGNITIVE:-15}"
LEN="${CORE_LENGTH:-50}"
PARAMS="${CORE_PARAMS:-4}"
NEST="${CORE_NESTING:-4}"
DUP="${CORE_DUP_THRESHOLD:-3}"
DUP_TOKENS="${CORE_DUP_MIN_TOKENS:-50}"
DUP_LINES="${CORE_DUP_MIN_LINES:-5}"

EXCLUDES=(-x "*/node_modules/*" -x "*/vendor/*" -x "*/dist/*" -x "*/build/*" -x "*/target/*" -x "*/.venv/*" -x "*/venv/*"
  -x "*.min.js" -x "*/generated/*" -x "*/__generated__/*" -x "*.lock" -x "*/.yarn/*")
JSCPD_IGNORE="**/node_modules/**,**/vendor/**,**/dist/**,**/build/**,**/target/**,**/.venv/**,**/venv/**,**/*.min.js,**/generated/**,**/*.lock,**/.yarn/**"
JSCPD_IGNORE="$JSCPD_IGNORE,**/__generated__/**,**/*.generated.*,**/generated.ts,**/fixtures/**,**/testdata/**"
# Duplication is a rule about code: documents, data and configuration files are not counted.
JSCPD_FORMATS="python,javascript,jsx,typescript,tsx,go,java,kotlin,rust,ruby,php,swift,csharp,c,cpp,c-header,cpp-header,bash,sql"
for glob in ${CORE_EXCLUDE:-}; do
  EXCLUDES+=(-x "$glob")
  JSCPD_IGNORE="$JSCPD_IGNORE,$glob"
done

# A git submodule is third-party code the repo pins: lizard and jscpd skip it, as core-check.py does.
if [ -f .gitmodules ]; then
  while IFS= read -r sub; do
    [ -n "$sub" ] || continue
    EXCLUDES+=(-x "*/$sub/*")
    JSCPD_IGNORE="$JSCPD_IGNORE,**/$sub/**"
  done < <(sed -n 's/^[[:space:]]*path[[:space:]]*=[[:space:]]*//p' .gitmodules | sed 's#/*$##')
fi

# CORE_WRITE_BASELINE=1 records today's over-limit functions in .core-baseline.json (same limits and excludes as the gate) and stops.
if [ "${CORE_WRITE_BASELINE:-}" = "1" ]; then
  python3 "$HERE/core-lizard.py" --write --baseline .core-baseline.json --ccn "$CCN" --length "$LEN" --params "$PARAMS" \
    --cognitive "$COG" --nesting "$NEST" "${EXCLUDES[@]}" -- .
  exit $?
fi

python3 "$HERE/core-check.py" . || fail "core-check found problems (listed above)"

# One finding line per lizard limit that its warnings show was crossed. The -w line carries CCN, PARAM and length;
# a warning that crosses none of those came from the cognitive or nesting limit.
lizard_findings() { # LIZARD_OUTPUT
  local rule where what hint
  while IFS='|' read -r rule where what; do
    case "$rule" in
      core-cyclomatic-10) hint="split the function by decision, or use a lookup table" ;;
      core-function-length-50) hint="extract the steps into smaller functions" ;;
      core-params-4) hint="group the values that travel together into one type" ;;
      *) hint="flatten nesting with guard clauses, then split the function" ;;
    esac
    finding "$rule" "$where" "$what" "$hint"
  done < <(printf '%s\n' "$1" | awk -v ccn="$CCN" -v len="$LEN" -v par="$PARAMS" '
    function num(line, name) { return match(line, "[0-9]+ " name) ? substr(line, RSTART, RLENGTH) + 0 : 0 }
    function note(rule, where, n) { if (!(rule in first)) first[rule] = where; count[rule]++ }
    /: warning: / {
      where = $1; sub(/^\.\//, "", where); sub(/:$/, "", where)
      hit = 0
      if (num($0, "CCN") > ccn) { note("core-cyclomatic-10", where); hit = 1 }
      if (num($0, "length") > len) { note("core-function-length-50", where); hit = 1 }
      if (num($0, "PARAM") > par) { note("core-params-4", where); hit = 1 }
      if (!hit) note("core-cognitive-15", where)
    }
    END {
      for (rule in count) printf "%s|%s|lizard flagged %d function(s) over this limit\n", rule, first[rule], count[rule]
      if (length(count) == 0) print "core-cyclomatic-10|.|lizard failed without a warning line"
    }')
}

# -w prints only functions over a limit. Exit 1 when any warning fires.
# A repo with a .core-baseline.json fails only on new or worse functions (core-lizard.py); write one with
# `python3 core-lizard.py --write --baseline .core-baseline.json -- .` and a _reason.
if [ -f .core-baseline.json ]; then
  python3 "$HERE/core-lizard.py" --baseline .core-baseline.json --ccn "$CCN" --length "$LEN" --params "$PARAMS" \
    --cognitive "$COG" --nesting "$NEST" "${EXCLUDES[@]}" -- . \
    || fail "lizard: a function is new or worse than .core-baseline.json"
else
  lizard_status=0
  lizard_out="$(lizard -C "$CCN" -L "$LEN" -a "$PARAMS" -Ecognitive -ENS \
    -T "cognitive_complexity=$COG" -T "max_nested_structures=$NEST" -w "${EXCLUDES[@]}" . 2>&1)" || lizard_status=$?
  [ -z "$lizard_out" ] || printf '%s\n' "$lizard_out"
  if [ "$lizard_status" -ne 0 ]; then
    lizard_findings "$lizard_out"
    fail "lizard: a function is too complex, long, nested or has too many parameters"
  fi
fi

jscpd_status=0
jscpd --min-tokens "$DUP_TOKENS" --min-lines "$DUP_LINES" --threshold "$DUP" --silent --format "$JSCPD_FORMATS" --ignore "$JSCPD_IGNORE" . || jscpd_status=$?
if [ "$jscpd_status" -ne 0 ]; then
  finding core-duplication-3pct . "jscpd found duplicated code over ${DUP}%" "extract the shared part into one function"
  fail "jscpd: duplicated code is over ${DUP}%"
fi
echo "core-validate: all checks passed"
