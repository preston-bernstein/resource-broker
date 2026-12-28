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
#   scripts/gates.sh run --matching [--tier TIER] [GATE...] [-- ARGS]   run the gate of every stack pack whose detect rule matches
#                                       this repo (the rules come from the bundle's packs.json, generated from the packs), plus
#                                       the GATEs named and the gates listed in .gates-extra. A matching pack with no gate in
#                                       the bundle fails the run. A repo can add gates, never remove one: there is no opt-out.
#                                       It also fails when a workflow's `uses: .../gates.yml@SHA` differs from the SHA in .gates-pin.
#   scripts/gates.sh matching           print the gates `run --matching` would run, one per line, with the pack each comes from
#   scripts/gates.sh install --matching [GATE...]   install the tools for those gates
#   scripts/gates.sh bump VERSION SHA   write a new pin
#   scripts/gates.sh adopt [--delete]   list (or git rm) the copied gate files the bundle replaces
#
# The bundle keeps each pack's files in a folder of their own (core/, logging/, writing/ and so on); gates.sh, MANIFEST.json,
# SHA256SUMS, tiers.tsv and tools/ sit at the top. A bundle from before that layout is flat; both are found the same way.
# GATE is one of: core gha go docker writing shell py layout repo-governance agent-safety supply-chain logging core-logic
# performance git-workflow js ts k8s architecture pg java react pods. (js is the javascript-node pack, ts the typescript pack,
# k8s the kubernetes-k3s pack, pg the postgres pack, java the java-spring pack, react the react-frontend pack, pods the
# architecture-boundaries pack.) `gates.sh matching` lists the gates of the bundle you pinned.
# .gates-extra (repo root, optional): one gate name per line, `#` starts a comment. Those gates run in `--matching` too.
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
  local max="${GATE_DOWNLOAD_MAX_S:-120}"
  curl -fsSL --retry 3 --retry-all-errors --connect-timeout 15 --retry-max-time "$max" --max-time "$max" "$BASE_URL/$sha" -o "$tmp/bundle.tgz"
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

# A gate GATE is the bundle file GATE-validate.sh. A name the bundle has no such file for is refused when it runs.
gate_script() {
  grep -Eq '^[a-z][a-z0-9-]*$' <<<"$1" || die "unknown gate: $1 (a gate name is lowercase letters, digits and dashes; see gates.sh matching)" 2
  printf '%s-validate.sh' "$1"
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
  script="$(bundle_file "$dir" "$name")" || die "unknown gate $gate: the bundle has no $name (a misspelled name, or a pin from before this gate)" 2
  gate_in_tier "$dir" "$gate" "${GATE_TIER:-ci}" || {
    log "gate $gate: no rule in tier ${GATE_TIER:-ci} or below, skipped"
    return 0
  }
  log "gate $gate"
  bash "$script" "$@"
}

# Print "PACK<TAB>GATE" for every pack that matches this repo. The rules are the bundle's packs.json.
matching_rows() { # DIR
  local matcher
  matcher="$(bundle_file "$1" match-packs.py)" || die "the bundle has no match-packs.py: the pin is from before --matching (bump it)" 2
  [ -f "$1/packs.json" ] || die "the bundle has no packs.json: the pin is from before --matching (bump it)" 2
  need python3
  python3 -I "$matcher" "$1/packs.json" "$ROOT"
}

# Print the gates of .gates-extra, one per line. A line that is not a bare gate name (a "-gate" to remove one, say) is an error.
extra_gates() {
  local line
  [ -f "$ROOT/.gates-extra" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="$(sed -e 's/#.*//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' <<<"$line")"
    [ -n "$line" ] || continue
    grep -Eq '^[a-z][a-z0-9-]*$' <<<"$line" || die ".gates-extra: \"$line\" is not a gate name (it can add gates, never remove one)" 2
    printf '%s\n' "$line"
  done <"$ROOT/.gates-extra"
}

# Print the gates to run, each once and in order: matching packs first, then .gates-extra, then the GATEs given. A matching
# pack with no gate fails the listing (exit 1) after naming every such pack.
matching_gates() { # DIR GATE...
  local rows missing
  rows="$(matching_rows "$1")" || exit $?
  shift
  missing="$(awk -F '\t' '$2 == "-" { printf " %s", $1 }' <<<"$rows")"
  [ -z "$missing" ] || die "no gate in the bundle for the matching pack(s):$missing (the gate must be added to the bundle; there is no skip)" 1
  {
    awk -F '\t' '{ print $2 }' <<<"$rows"
    extra_gates
    [ "$#" -eq 0 ] || printf '%s\n' "$@"
  } | awk 'NF && !seen[$0]++'
}

cmd_matching() {
  local rows
  rows="$(matching_rows "$(fetch)")" || exit $?
  printf '%s\n' "$rows"
  ! grep -q "$(printf '\t')-\$" <<<"$rows" || die "a matching pack has no gate in the bundle (marked -); there is no skip" 1
}

# A repo that calls the shared gates.yml workflow pins it by commit SHA too. Renovate moves that SHA and .gates-pin together;
# if only one moves, CI runs a different bundle than a local run does.
check_workflow_pin() {
  local pin line
  [ -f "$ROOT/.gates-pin" ] || return 0
  pin="$(pin_value GATES_SHA)"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    [ "${line##*@}" = "$pin" ] || die "the reusable workflow is pinned to a different commit than .gates-pin (${line%%:*}: ${line##*@}, pin $pin); bump both together" 2
  done < <(grep -HoE 'preston-bernstein/ci-workflows/\.github/workflows/gates\.yml@[0-9a-f]{40}' "$ROOT"/.github/workflows/*.y*ml 2>/dev/null || true)
}

cmd_run() {
  local dir gate status=0 code matching=""
  local -a gates=()
  while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do
    case "$1" in
      --tier)
        [ "$#" -ge 2 ] || die "usage: $PROG run [--tier TIER] [--matching] GATE... [-- ARGS]" 2
        tier_rank "$2" >/dev/null
        export GATE_TIER="$2"
        shift
        ;;
      --matching) matching=1 ;;
      *) gates+=("$1") ;;
    esac
    shift
  done
  [ "$#" -eq 0 ] || shift
  [ -n "$matching" ] || [ "${#gates[@]}" -gt 0 ] || die "usage: $PROG run [--tier TIER] [--matching] GATE... [-- ARGS]" 2
  dir="$(fetch)"
  if [ -n "$matching" ]; then
    local listed
    check_workflow_pin
    listed="$(matching_gates "$dir" ${gates[@]+"${gates[@]}"})" || exit $?
    gates=()
    while IFS= read -r gate; do gates+=("$gate"); done <<<"$listed"
  fi
  cd "$ROOT"
  PATH="$CACHE/tools-$(basename "$dir")/bin:$PATH"
  local failed=()
  for gate in "${gates[@]}"; do
    run_one "$dir" "$gate" "$@" || {
      code=$?
      log "gate $gate failed (exit $code)"
      failed+=("$gate($code)")
      [ "$status" -ne 0 ] || status=$code
    }
  done
  if [ "${#failed[@]}" -eq 0 ]; then
    log "gates: ${#gates[@]} of ${#gates[@]} passed"
  else
    log "gates: ${#failed[@]} of ${#gates[@]} failed: ${failed[*]}"
  fi
  return "$status"
}

cmd_install() {
  local dir matching=""
  local -a wanted=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --matching) matching=1 ;;
      *) wanted+=("$1") ;;
    esac
    shift
  done
  [ -n "$matching" ] || [ "${#wanted[@]}" -gt 0 ] || die "usage: $PROG install [--matching] GATE..." 2
  dir="$(fetch)"
  if [ -n "$matching" ]; then
    local listed gate
    listed="$(matching_gates "$dir" ${wanted[@]+"${wanted[@]}"})" || exit $?
    wanted=()
    while IFS= read -r gate; do wanted+=("$gate"); done <<<"$listed"
  fi
  GATE_HOME="$CACHE/tools-$(basename "$dir")" bash "$dir/tools/install.sh" "${wanted[@]}" >/dev/null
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
    matching) cmd_matching ;;
    bump) cmd_bump "$@" ;;
    adopt) cmd_adopt "$@" ;;
    *) die "usage: $PROG fetch|path|install|run|matching|bump|adopt (see the header of this script)" 2 ;;
  esac
}

main "$@"
