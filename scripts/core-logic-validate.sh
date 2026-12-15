#!/usr/bin/env bash
# Validation gate for dependency rules. Pack: core-logic, rules cl-core-no-io, cl-deps-inward, cl-no-cycles and
# cl-feature-independence.
#
#   core-logic-validate.sh [ROOT]
#
# Finds each TypeScript/JavaScript (package.json), Python (pyproject.toml) and Go (go.mod) project under ROOT. Each one
# needs its own dependency contract; the gate runs the contract's tool:
#   TS/JS   .dependency-cruiser.{cjs,js,mjs,json}   depcruise     (templates/dependency-cruiser.core.cjs)
#   Python  .importlinter, [tool.importlinter]      lint-imports  (templates/importlinter.core.ini)
#   Go      .go-arch-lint.yml                       go-arch-lint  (templates/go-arch-lint.core.yml), plus depguard
#           through golangci-lint when the golangci config names it (templates/golangci-depguard.core.yml)
# Waive a project in ROOT/.core-logic-allow: `<project-dir> # <reason>` (`.` is the root). The file may only shrink.
# Exit codes: 0 pass, 1 findings, 2 not set up (not a git repo, or no project of these languages), 127 a tool is missing
# (for TS/JS, depcruise and, with a tsconfig.json, typescript 6.x: each project needs its own, `npm i -D dependency-cruiser typescript@6`).
# Nothing is skipped: every tool a contract needs is checked before any step runs.
set -euo pipefail

ROOT="${1:-.}"
STATUS=0
RUNS=()

fail() {
  echo "core-logic-validate: $*" >&2
  exit "${2:-1}"
}

# finding RULE WHERE WHAT HINT: one finding line for an agent, `<rule-id> <path> <what>; fix: <hint>`.
finding() {
  printf '%s %s %s; fix: %s\n' "$1" "$2" "$3" "$4" >&2
  STATUS=1
}

has() { command -v "$1" >/dev/null 2>&1; }

# Tool output may carry color codes; findings are read by people and agents.
plain() { sed "s/$(printf '\033')\[[0-9;]*m//g"; }

absolute() { echo "$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"; }

# The tool for a project: its own install first (node_modules/.bin, .venv/bin), then PATH. Prints nothing when absent.
tool_for() { # DIR TOOL
  local dir="$1" tool="$2" candidate
  for candidate in "$dir/node_modules/.bin/$tool" "$dir/.venv/bin/$tool"; do
    if [ -x "$candidate" ]; then
      absolute "$candidate"
      return 0
    fi
  done
  command -v "$tool" 2>/dev/null || true
}

has_package() { # DIR NAME -> 0 when DIR/node_modules/NAME, or one in a parent folder (a hoisted install), exists
  local folder
  folder="$(cd "$1" && pwd)"
  while :; do
    [ -f "$folder/node_modules/$2/package.json" ] && return 0
    [ "$folder" = "/" ] && return 1
    folder="$(dirname "$folder")"
  done
}

first_file() { # DIR NAME... -> the first name that exists in DIR
  local dir="$1" name
  shift
  for name in "$@"; do
    if [ -f "$dir/$name" ]; then
      echo "$name"
      return 0
    fi
  done
}

waived() { # DIR
  local pattern
  [ -f "$ROOT/.core-logic-allow" ] || return 1
  pattern="$(printf '%s' "$1" | sed 's/[][\.*^$]/\\&/g')"
  grep -Eq "^${pattern}[[:space:]]+#[[:space:]]*[^[:space:]]" "$ROOT/.core-logic-allow"
}

check_waiver_file() {
  local line
  [ -f "$ROOT/.core-logic-allow" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in "" | "#"*) continue ;; esac
    [[ "$line" =~ ^[^[:space:]]+[[:space:]]+#[[:space:]]*[^[:space:]] ]] \
      || finding cl-deps-inward .core-logic-allow "a waiver has no reason (got: ${line%% *})" "write one waiver per line: <dir> # <reason>"
  done <"$ROOT/.core-logic-allow"
}

project_dirs() { # MANIFEST -> each directory, relative to ROOT, that tracks that file
  # Same scan as the pack's detect rule: dot-dirs (except .github) and vendored dirs are skipped.
  git -C "$ROOT" ls-files -- "$1" "**/$1" | grep -Ev '(^|/)(node_modules|vendor|testdata|fixtures)/' | awk -F/ '{ ok = 1; for (i = 1; i < NF; i++) if (substr($i, 1, 1) == "." && $i != ".github") ok = 0; if (ok) print }' | while IFS= read -r path; do
    dirname "$path"
  done | sort -u
}

no_contract() { # DIR TEMPLATE
  finding cl-deps-inward "$1" "no dependency contract" "copy templates/$2 and name your core and edge modules"
}

# ---- TypeScript and JavaScript

plan_js() {
  local dir="$1" cfg
  cfg="$(first_file "$ROOT/$dir" .dependency-cruiser.cjs .dependency-cruiser.js .dependency-cruiser.mjs .dependency-cruiser.json)"
  if [ -z "$cfg" ]; then
    no_contract "$dir" dependency-cruiser.core.cjs
    return 0
  fi
  [ -n "$(tool_for "$ROOT/$dir" depcruise)" ] || fail "missing tool: depcruise for $dir. Each project needs its own: cd $dir && npm i -D dependency-cruiser typescript@6 (the gate looks in $dir/node_modules/.bin, then PATH; it never skips a step)" 127
  if [ -f "$ROOT/$dir/tsconfig.json" ] && ! has_package "$ROOT/$dir" typescript; then
    fail "missing tool: typescript for $dir (depcruise cannot read TypeScript without it). Each project needs its own: cd $dir && npm i -D typescript@6 (the gate looks in $dir/node_modules, then each parent folder's; it never skips a step)" 127
  fi
  RUNS+=("js:$dir:$cfg")
}

run_js() { # DIR CFG
  local dir="$1" cfg="$2" bin src out code=0
  bin="$(tool_for "$ROOT/$dir" depcruise)"
  src="${CORE_LOGIC_SRC:-}"
  if [ -z "$src" ]; then
    for src in src lib .; do [ -d "$ROOT/$dir/$src" ] && break; done
  fi
  out="$(cd "$ROOT/$dir" && "$bin" --config "$cfg" "$src" 2>&1)" || code=$?
  if [ "$code" -ne 0 ]; then
    echo "$out" >&2
    finding cl-deps-inward "$dir" "depcruise found dependency violations" "fix each violation above; its rule name says which (no-io, inward, cycles, independence)"
  elif grep -q 'missing-tsc-transpiler' <<<"$out"; then
    echo "$out" >&2
    finding cl-deps-inward "$dir" "depcruise cannot read TypeScript here, so it checked nothing" "install typescript 6.x in the project"
  elif grep -Eq '\(0 modules' <<<"$out"; then
    finding cl-deps-inward "$dir" "depcruise cruised 0 modules under '$src'" "set CORE_LOGIC_SRC to your source folder"
  fi
}

# ---- Python

plan_py() {
  local dir="$1" cfg=""
  cfg="$(first_file "$ROOT/$dir" .importlinter)"
  if [ -z "$cfg" ] && [ -f "$ROOT/$dir/pyproject.toml" ] && grep -q '^\[tool\.importlinter\]' "$ROOT/$dir/pyproject.toml"; then
    cfg=pyproject.toml
  fi
  if [ -z "$cfg" ] && [ -f "$ROOT/$dir/setup.cfg" ] && grep -q '^\[importlinter\]' "$ROOT/$dir/setup.cfg"; then
    cfg=setup.cfg
  fi
  if [ -z "$cfg" ]; then
    no_contract "$dir" importlinter.core.ini
    return 0
  fi
  if grep -q 'your_pkg' "$ROOT/$dir/$cfg"; then
    finding cl-deps-inward "$dir/$cfg" "the contract still names your_pkg" "replace it with your package and name your core and edge modules"
    return 0
  fi
  [ -n "$(tool_for "$ROOT/$dir" lint-imports)" ] || fail "missing tool: lint-imports for $dir (uv add --dev import-linter; the gate never skips a step)" 127
  RUNS+=("py:$dir:$cfg")
}

run_py() { # DIR CFG
  local dir="$1" bin out code=0
  bin="$(tool_for "$ROOT/$dir" lint-imports)"
  # A src/ layout is importable without an install; import-linter needs the package on the path.
  out="$(cd "$ROOT/$dir" && PYTHONPATH=".:src${PYTHONPATH:+:$PYTHONPATH}" "$bin" 2>&1)" || code=$?
  if [ "$code" -ne 0 ]; then
    echo "$out" >&2
    finding cl-deps-inward "$dir" "import-linter found broken contracts" "fix each broken contract above"
  fi
}

# ---- Go

names_depguard() { # DIR
  local cfg
  cfg="$(first_file "$ROOT/$1" .golangci.yml .golangci.yaml)"
  [ -n "$cfg" ] && grep -q 'depguard' "$ROOT/$1/$cfg"
}

plan_go() {
  local dir="$1" cfg
  cfg="$(first_file "$ROOT/$dir" .go-arch-lint.yml .go-arch-lint.yaml)"
  if [ -z "$cfg" ]; then
    no_contract "$dir" go-arch-lint.core.yml
    return 0
  fi
  has go || fail "missing tool: go (the gate never skips a step)" 127
  has go-arch-lint || fail "missing tool: go-arch-lint for $dir (go install github.com/fe3dback/go-arch-lint; the gate never skips a step)" 127
  if names_depguard "$dir"; then
    has golangci-lint || fail "missing tool: golangci-lint for $dir (its config names depguard; the gate never skips a step)" 127
  fi
  RUNS+=("go:$dir:$cfg")
}

run_go() { # DIR CFG
  local dir="$1" out code=0
  out="$(cd "$ROOT/$dir" && go-arch-lint check --project-path . 2>&1)" || code=$?
  if [ "$code" -ne 0 ]; then
    echo "$out" | plain >&2
    finding cl-deps-inward "$dir" "go-arch-lint found dependency violations" "fix each violation above"
  fi
  if names_depguard "$dir"; then
    code=0
    out="$(cd "$ROOT/$dir" && golangci-lint run --enable-only depguard ./... 2>&1)" || code=$?
    if [ "$code" -ne 0 ]; then
      echo "$out" >&2
      finding cl-core-no-io "$dir" "depguard found a banned import" "remove the import the core must not use"
    fi
  fi
  # cl-no-cycles: the compiler rejects an import cycle, and `go list` reports it without building.
  out="$(cd "$ROOT/$dir" && go list ./... 2>&1 >/dev/null)" || true
  if grep -q 'import cycle' <<<"$out"; then
    echo "$out" >&2
    finding cl-no-cycles "$dir" "import cycle" "break the cycle shown above by moving the shared code to a lower layer"
  fi
}

# ---- main

has git || fail "missing tool: git" 127
git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail "not a git repo: $ROOT" 2

check_waiver_file
FOUND=0
for kind in js py go; do
  case "$kind" in
    js) manifest=package.json ;;
    py) manifest=pyproject.toml ;;
    go) manifest=go.mod ;;
  esac
  while IFS= read -r dir; do
    [ -n "$dir" ] || continue
    FOUND=1
    waived "$dir" || "plan_$kind" "$dir"
  done < <(project_dirs "$manifest")
done
[ "$FOUND" -eq 1 ] || fail "no TypeScript, JavaScript, Python or Go project found under $ROOT" 2

for run in ${RUNS[@]+"${RUNS[@]}"}; do
  IFS=: read -r kind dir cfg <<<"$run"
  "run_$kind" "$dir" "$cfg"
done

[ "$STATUS" -eq 0 ] || exit "$STATUS"
echo "core-logic-validate: all checks passed"
