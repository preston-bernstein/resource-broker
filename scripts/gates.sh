#!/usr/bin/env bash
# Fetch the shared gate scripts at the pinned version and run them. Pack: core, rule core-gates-fetched.
#
#   scripts/gates.sh fetch              download the pinned bundle into the cache (nothing happens when it is cached)
#   scripts/gates.sh path [FILE]        print the cached bundle folder, or the path of FILE in it. FILE is a bare name
#                                       (logging-check.py: found at the top or in any pack folder) or a path (core/core-validate.sh)
#   scripts/gates.sh install GATE...    install the pinned tools the gates need (linux amd64 CI runners; use brew on a Mac)
#   scripts/gates.sh run [--tier TIER] GATE... [-- ARGS]   run each gate in this repo; ARGS go to the gate script
#                                       --tier hook|ci|nightly runs only the checks up to that tier (hook: under 5 s, for
#                                       pre-commit; ci: the PR gate, the default; nightly: everything). A gate with no
#                                       rule at or below TIER is skipped. The tier reaches the gate script as GATE_TIER.
#   scripts/gates.sh bump VERSION SHA   write a new pin
#   scripts/gates.sh adopt [--delete]   list (or git rm) the copied gate files the bundle replaces
#
# The bundle keeps each pack's files in a folder of their own (core/, logging/, writing/ and so on); gates.sh, MANIFEST.json,
# SHA256SUMS, tiers.tsv and tools/ sit at the top. A bundle from before that layout is flat; both are found the same way.
# GATE is one of: core gha go docker writing shell py layout repo-governance agent-safety supply-chain logging core-logic
# performance git-workflow js ts k8s architecture. (js is the javascript-node pack, ts the typescript pack, k8s the
# kubernetes-k3s pack.)
# The pin is .gates-pin at the repo root: a ci-workflows commit SHA, never a branch. The bundle is cached in
# ${GATES_HOME:-~/.cache/gates}/<sha>, so a gate runs offline after the first fetch. Every file is checked against the
# bundle's SHA256SUMS before the cache is used. GATES_SHA overrides the pin (for a local test of a new bundle).
set -euo pipefail

PROG="${0##*/}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO="${GATES_REPO:-preston-bernstein/ci-workflows}"
BASE_URL="${GATES_BASE_URL:-https://codeload.github.com/$REPO/tar.gz}"
CACHE="${GATES_HOME:-${XDG_CACHE_HOME:-$HOME/.cache}/gates}"
tmp=""

log() { printf '%s: %s\n' "$PROG" "$*" >&2; }
die() {
  log "error: $1"
  exit "${2:-1}"
}
need() { command -v "$1" >/dev/null 2>&1 || die "missing tool: $1" 127; }
cleanup() { [ -z "$tmp" ] || rm -rf "$tmp"; }

pin_value() { sed -n "/^$1=/{s/^$1=\([^ #]*\).*/\1/p;q;}" "$ROOT/.gates-pin"; }

pinned_sha() {
  local sha="${GATES_SHA:-}"
  [ -n "$sha" ] || { [ -f "$ROOT/.gates-pin" ] && sha="$(pin_value GATES_SHA)"; } || true
  grep -Eq '^[0-9a-f]{40}$' <<<"$sha" || die "no 40-character GATES_SHA in .gates-pin (a branch or tag is not a pin)" 2
  printf '%s' "$sha"
}

verify_sums() { # DIR: every file must match SHA256SUMS
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$1" && sha256sum -c --quiet SHA256SUMS)
  else
    (cd "$1" && shasum -a 256 -c --quiet SHA256SUMS)
  fi
}

download() { # SHA DEST_DIR: the commit's tarball, unpacked, gates/ moved to DEST_DIR
  local sha="$1" dest="$2"
  need curl
  need tar
  curl -fsSL --retry 3 --retry-all-errors --connect-timeout 15 "$BASE_URL/$sha" -o "$tmp/bundle.tgz"
  mkdir "$tmp/x"
  tar -xzf "$tmp/bundle.tgz" -C "$tmp/x"
  mv "$tmp/x"/*/gates "$dest"
}

fetch() {
  local sha dir
  sha="$(pinned_sha)"
  dir="$CACHE/$sha"
  if [ -f "$dir/SHA256SUMS" ]; then
    printf '%s' "$dir"
    return 0
  fi
  mkdir -p "$CACHE"
  tmp="$(mktemp -d "$CACHE/.fetch.XXXXXX")"
  trap cleanup EXIT
  download "$sha" "$tmp/gates" || die "cannot fetch $REPO at $sha"
  verify_sums "$tmp/gates" || die "checksum mismatch in the bundle for $sha"
  mv "$tmp/gates" "$dir" 2>/dev/null || [ -f "$dir/SHA256SUMS" ] || die "cannot place the bundle in $dir"
  log "fetched gates $sha into $dir"
  printf '%s' "$dir"
}

# Print the path of a bundle file: FILE as given (a top-level file or a folder path), else a bare name in one pack folder.
bundle_file() { # DIR FILE
  local dir="$1" name="$2" hit
  for hit in "$dir/$name" "$dir"/*/"$name"; do
    if [ -f "$hit" ]; then
      printf '%s' "$hit"
      return 0
    fi
  done
  return 1
}

gate_script() {
  case "$1" in
    core | gha | go | docker | writing | shell | py | layout | repo-governance | agent-safety | supply-chain | logging | core-logic | performance | git-workflow | js | ts | k8s | architecture) printf '%s-validate.sh' "$1" ;;
    *) die "unknown gate: $1 (core gha go docker writing shell py layout repo-governance agent-safety supply-chain logging core-logic performance git-workflow js ts k8s architecture)" 2 ;;
  esac
}

tier_rank() {
  case "$1" in hook) echo 1 ;; ci) echo 2 ;; nightly) echo 3 ;; *) die "unknown tier: $1 (hook, ci or nightly)" 2 ;; esac
}

# True when the bundle's tiers.tsv lists a rule of GATE at or below TIER. A bundle without the table runs every gate.
gate_in_tier() { # DIR GATE TIER
  local dir="$1" gate="$2" limit row_gate row_tier
  [ -f "$dir/tiers.tsv" ] || return 0
  limit="$(tier_rank "$3")"
  while IFS="$(printf '\t')" read -r row_gate row_tier; do
    [ "$row_gate" = "$gate" ] || continue
    [ "$(tier_rank "$row_tier")" -le "$limit" ] && return 0
  done <"$dir/tiers.tsv"
  return 1
}

run_one() { # DIR GATE ARGS...
  local dir="$1" gate="$2" name script
  shift 2
  name="$(gate_script "$gate")" || exit $?
  script="$(bundle_file "$dir" "$name")" || die "the bundle has no $name (is the pin from before this gate?)" 2
  gate_in_tier "$dir" "$gate" "${GATE_TIER:-ci}" || {
    log "gate $gate: no rule in tier ${GATE_TIER:-ci} or below, skipped"
    return 0
  }
  log "gate $gate"
  bash "$script" "$@"
}

cmd_run() {
  local dir gate status=0 code
  local -a gates=()
  if [ "${1:-}" = "--tier" ]; then
    [ "$#" -ge 2 ] || die "usage: $PROG run [--tier TIER] GATE... [-- ARGS]" 2
    tier_rank "$2" >/dev/null
    export GATE_TIER="$2"
    shift 2
  fi
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    gates+=("$1")
    shift
  done
  [ "$#" -eq 0 ] || shift
  [ "${#gates[@]}" -gt 0 ] || die "usage: $PROG run GATE... [-- ARGS]" 2
  dir="$(fetch)"
  cd "$ROOT"
  PATH="$CACHE/tools-$(basename "$dir")/bin:$PATH"
  for gate in "${gates[@]}"; do
    run_one "$dir" "$gate" "$@" || {
      code=$?
      [ "$status" -ne 0 ] || status=$code
    }
  done
  return "$status"
}

cmd_install() {
  local dir
  [ "$#" -gt 0 ] || die "usage: $PROG install GATE..." 2
  dir="$(fetch)"
  GATE_HOME="$CACHE/tools-$(basename "$dir")" bash "$dir/tools/install.sh" "$@" >/dev/null
}

cmd_path() { # [FILE]
  local dir
  dir="$(fetch)"
  if [ "$#" -eq 0 ]; then
    printf '%s' "$dir"
    return 0
  fi
  bundle_file "$dir" "$1" || die "the bundle has no file named $1" 1
}

cmd_adopt() {
  local dir
  dir="$(fetch)"
  python3 -I "$dir/tools/adopt.py" "$ROOT" "$@"
}

cmd_bump() {
  [ "$#" -eq 2 ] || die "usage: $PROG bump VERSION SHA" 2
  grep -Eq '^[0-9a-f]{40}$' <<<"$2" || die "SHA must be 40 hex characters" 2
  sed -i.bak -e "s/^GATES_VERSION=.*/GATES_VERSION=$1/" -e "s/^GATES_SHA=.*/GATES_SHA=$2/" "$ROOT/.gates-pin"
  rm -f "$ROOT/.gates-pin.bak"
}

main() {
  local cmd="${1:-}"
  [ "$#" -eq 0 ] || shift
  case "$cmd" in
    fetch) fetch >/dev/null ;;
    path) cmd_path "$@" ;;
    install) cmd_install "$@" ;;
    run) cmd_run "$@" ;;
    bump) cmd_bump "$@" ;;
    adopt) cmd_adopt "$@" ;;
    *) die "usage: $PROG fetch|path|install|run|bump|adopt (see the header of this script)" 2 ;;
  esac
}

main "$@"
