#!/usr/bin/env bash
# Validation gate for agent-written Go. Pack: go, rule go-one-gate-command.
#
#   go-validate.sh [ROOT]
#
# Order: test-strength static (shuffled tests, property tests) -> go mod verify (skipped when vendor/ exists) -> gofmt -l
# (must list nothing) -> go vet -> golangci-lint run -> go test -race -shuffle=on with a cover profile -> test-strength coverage.
# Copy test-strength-check.py next to this script. The cover profile is coverage.out in the module root (git-ignore it).
# Every tool is checked before any step runs. A missing tool fails the gate with exit 127. Nothing is skipped.
set -euo pipefail
# A git hook exports GIT_DIR, GIT_INDEX_FILE and the like. A test that runs git in a temp folder would inherit them
# and write into this repo instead, so drop git's repo-local variables before any tool runs.
while IFS= read -r v; do unset "$v"; done < <(git rev-parse --local-env-vars 2>/dev/null || true)

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${1:-.}"
cd "$ROOT"
strength() { python3 -I "$HERE/test-strength-check.py" go "$1" .; }

fail() {
  echo "go-validate: $*" >&2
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

if [ ! -f go.mod ]; then
  echo "go-validate: no go.mod, nothing to check"
  exit 0
fi

need go
need python3
[ -f "$HERE/test-strength-check.py" ] || fail "test-strength-check.py is missing next to this script (copy it from the pack templates)" 2
need gofmt
need golangci-lint

strength static

# go mod verify downloads modules. With vendor/ present the build uses the vendored copy (checked when it was vendored),
# so the gate stays offline-safe; the story-runner sandbox has no network.
if [ ! -f vendor/modules.txt ]; then
  step ci go-module-hygiene "run go mod tidy and commit go.mod and go.sum; a changed module needs a fresh download" go mod verify
fi
listed="$(gofmt -l .)"
unformatted="$(printf '%s\n' "$listed" | grep -v -e '^vendor/' -e '^$' || true)"
if [ -n "$unformatted" ]; then
  echo "$unformatted" >&2
  finding go-gofmt "$(printf '%s\n' "$unformatted" | head -n 1)" "file is not gofmt-formatted" "run gofmt -w on the files listed above"
  exit 1
fi
step ci go-vet "fix each go vet finding above" go vet ./...
step ci go-golangci-v2 "fix each golangci-lint finding above; never add a blanket //nolint" golangci-lint run ./...
strength reset
step ci go-tests-race "make the failing test pass, or fix the race it reports" go test -race -count=1 -shuffle=on -coverprofile=coverage.out -coverpkg=./... ./...
strength coverage
echo "go-validate: all checks passed"
