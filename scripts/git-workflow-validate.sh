#!/usr/bin/env bash
# One command checks the git workflow of a branch: `bash scripts/git-workflow-validate.sh [.]`.
# Developers, the pre-push hook, the story-runner gate and the PR opener run this same command.
#
# It checks the commits on the current branch that are not on the base branch (origin/main, then main):
#   1. Each commit message is a Conventional Commit (commitlint, rules in commitlint.config.json beside this script).
#   2. No commit carries Claude or Anthropic attribution.
#   3. No commit touches more than GITWF_MAX_FILES files (default 15; lockfiles do not count).
# It also checks that the branch is named `type/slug` (main, the base branch and a detached HEAD are skipped), and,
# when GITWF_PR_TITLE is set, that the PR title is a Conventional Commit. The title becomes the squash commit on main.
# The PR rules (title, GITWF_PR_BASE) run only on a pull request. When GITHUB_EVENT_NAME names another event (a push
# to main, a schedule), both are ignored with a note on stderr, because the workflow env is empty there. On a
# pull_request event an empty title still fails. Locally GITHUB_EVENT_NAME is unset and the variables decide.
#
# A commit that needs more files, or a message the linter cannot accept, goes in `.gitwf-allow`:
# `<sha prefix> # <reason>`. A line without a reason is not honored. Attribution can never be waived.
# A missing commitlint fails with exit 127.
#
# It then runs gw-check.py (next to this script) for the risk rules: gw-risk-zones, gw-risk-label (printed, never a
# finding), gw-pr-base-main and gw-small-batch. `--risk-label` prints only the risk tier (high, medium or low) of the
# diff against origin/<default> and exits; the runner can use it to require human review. Needs python3 (127 if missing).
# sh-allow: nostrict the git probes (rev-parse, symbolic-ref, diff-tree) may fail by design and fall back
set -u
COMMITLINT="${GITWF_COMMITLINT:-commitlint}"
MAX_FILES="${GITWF_MAX_FILES:-15}"
BASE_BRANCH="${GITWF_BASE_BRANCH:-main}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG="${GITWF_COMMITLINT_CONFIG:-$HERE/commitlint.config.json}"
BRANCH_RE='^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert|story|dependabot|renovate)/[a-z0-9][a-z0-9._/_-]*$'
ATTRIBUTION_RE='^co-authored-by:.*(claude|anthropic)|generated (with|by).*(claude|anthropic)|noreply@anthropic\.com'
LOCKFILE_RE='(^|/)([^/]*\.lock|package-lock\.json|pnpm-lock\.yaml|go\.sum)$'
problems=0

# problem RULE WHERE WHAT HINT: one finding line for an agent, `<rule-id> <path> <what>; fix: <hint>`.
problem() {
  printf '%s %s %s; fix: %s\n' "$1" "$2" "$3" "$4" >&2
  problems=$((problems + 1))
}

have_commitlint() {
  case "$COMMITLINT" in
    */*) [ -x "$COMMITLINT" ] ;;
    *) command -v "$COMMITLINT" >/dev/null 2>&1 ;;
  esac
}

# lint_message <label>: reads a message on stdin (never through a pipe: the problem count must stay in this shell), prints commitlint's findings and returns 1 when it fails
lint_message() { # RULE WHERE WHAT: the message is on stdin
  local out
  if out="$("$COMMITLINT" --config "$CONFIG" 2>&1)"; then return 0; fi
  printf '%s\n' "$out" | sed -n '/^[✖⚠]/p' | sed 's/^/    /' >&2
  problem "$1" "$2" "$3 is not a Conventional Commit" "write type(scope): subject, with a type from the commitlint output above"
  return 1
}

# waived <sha>: succeeds when .gitwf-allow lists the commit with a reason
waived() {
  [ -f .gitwf-allow ] || return 1
  local line sha reason
  while IFS= read -r line; do
    sha="${line%%#*}"
    sha="${sha//[[:space:]]/}"
    [ -n "$sha" ] || continue
    case "$1" in "$sha"*) ;; *) continue ;; esac
    reason="${line#*#}"
    if [ "$reason" = "$line" ] || [ -z "${reason//[[:space:]]/}" ]; then
      problem gitwf-atomic-size "./.gitwf-allow" "waiver for $sha has no reason" "add ' # <reason>' after the sha"
      return 1
    fi
    return 0
  done <.gitwf-allow
  return 1
}

check_branch() {
  local branch
  branch="$(git symbolic-ref --short -q HEAD 2>/dev/null || true)"
  case "$branch" in "" | main | master | "$BASE_BRANCH") return 0 ;; esac
  if ! printf '%s' "$branch" | grep -Eq "$BRANCH_RE"; then
    problem gitwf-branch-name "$branch" "branch is not named type/slug" "rename it with a type: feat fix docs style refactor perf test build ci chore revert, or story/ dependabot/ renovate/"
  fi
}

# skip_pr_rules_off_pr: forget the PR title and base on an event that is not a pull request.
skip_pr_rules_off_pr() {
  case "${GITHUB_EVENT_NAME:-pull_request}" in pull_request | pull_request_target) return 0 ;; esac
  echo "git-workflow: skipping the PR rules (title, base): the event is '$GITHUB_EVENT_NAME', not pull_request" >&2
  unset GITWF_PR_TITLE GITWF_PR_BASE
}

check_title() {
  [ "${GITWF_PR_TITLE+set}" = set ] || return 0
  lint_message gitwf-pr-title . "PR title '$GITWF_PR_TITLE'" <<<"$GITWF_PR_TITLE" || true
}

check_commit() {
  local sha="$1" short subject message files
  short="$(git rev-parse --short=7 "$sha")"
  subject="$(git log -1 --format=%s "$sha")"
  message="$(git log -1 --format=%B "$sha")"
  if printf '%s' "$message" | grep -Eiq "$ATTRIBUTION_RE"; then
    problem gitwf-no-attribution "$short" "commit '$subject' carries agent attribution (Claude or Anthropic)" "remove the attribution from the commit message"
  fi
  waived "$sha" && return 0
  lint_message gitwf-conventional-commits "$short" "commit '$subject'" <<<"$message" || true
  files="$(git diff-tree --no-commit-id --name-only -r --root "$sha" | grep -Evc "$LOCKFILE_RE")"
  if [ "$files" -gt "$MAX_FILES" ]; then
    problem gitwf-atomic-size "$short" "commit '$subject' touches $files files (limit $MAX_FILES)" "split it, or add '$short # reason' to .gitwf-allow"
  fi
}

if ! git rev-parse --git-dir >/dev/null 2>&1; then
  echo "git-workflow: not a git repository" >&2
  exit 2
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "git-workflow: python3 not found (the risk checks never skip)" >&2
  exit 127
fi
if [ "${1:-}" = "--risk-label" ]; then
  exec python3 -I "$HERE/gw-check.py" label .
fi
if ! have_commitlint; then
  echo "git-workflow: commitlint not found. Install it: npm i -g @commitlint/cli" >&2
  exit 127
fi

skip_pr_rules_off_pr
check_title
base=""
for ref in "origin/$BASE_BRANCH" "$BASE_BRANCH"; do
  if git rev-parse --verify -q "$ref^{commit}" >/dev/null; then
    base="$ref"
    break
  fi
done
if [ -z "$base" ]; then
  echo "git-workflow: no base branch ($BASE_BRANCH) to compare with; commits and branch name not checked"
else
  check_branch
  commits="$(git rev-list --no-merges --reverse "$base..HEAD")"
  if [ -z "$commits" ]; then
    echo "git-workflow: no commits ahead of $base"
  else
    while IFS= read -r sha; do check_commit "$sha"; done <<<"$commits"
  fi
fi

risk_status=0
python3 -I "$HERE/gw-check.py" check . || risk_status=$?
case "$risk_status" in
  0) ;;
  1) problems=$((problems + 1)) ;;
  *) exit "$risk_status" ;;
esac

if [ "$problems" -gt 0 ]; then
  echo "git-workflow: $problems problem(s)" >&2
  exit 1
fi
echo "git-workflow: ok"
