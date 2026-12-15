#!/usr/bin/env python3
"""Risk, base and batch-size checks for a branch. Pack: git-workflow.

    gw-check.py check [ROOT]    run the four checks; findings go to stderr as `<rule-id> <path> <what>; fix: <hint>`
    gw-check.py label [ROOT]    print the risk tier (high, medium or low) on stdout, the touched zone files on stderr

Standard library only. Works offline: it reads `git ls-files` and the fetched `origin/<default>` ref. Exit 0 clean,
1 findings, 2 not set up (not a git repo, no zones file, or no base ref for `label`).
Rules:

  * gw-risk-zones: `.github/risk-zones.yaml` exists, parses, lists at least one `high` glob, and every glob matches a
    tracked file. Format: top-level keys `high:` and optional `medium:`, each a list of globs. `**` crosses folders,
    `*` does not, a glob with no `/` matches that name at any depth, and a name also covers a folder of that name.

  * gw-risk-label: the diff against `origin/<default>` (three dots, so only this branch's changes) gets a tier. Zones
    come from the base, so a branch cannot hide a change by editing the file. Editing the zones file is `high`.
    `check` prints `gw-risk-label: tier=<tier>` on stdout; it is never a finding.

  * gw-pr-base-main: the branch shares history with the base, contains no commit of another unmerged `origin/*`
    branch (a stacked PR), and, when `GITWF_PR_BASE` is set, the PR targets the default branch. On a CI checkout of
    the PR merge ref (a detached merge commit) the branch's own `origin/<branch>` is the merge's second parent, or
    is named by GITHUB_HEAD_REF; it is not a stack.

  * gw-small-batch: lines changed (added plus deleted) at most GITWF_MAX_LINES (800) and files changed at most
    GITWF_MAX_PR_FILES (30). Lockfiles, generated files (name patterns or `linguist-generated`) and binaries do not
    count. A rename with no content change costs one line, and ten of them one file; a rename with edits counts
    its edited lines and one file. A one-off waiver goes in `.gitwf-allow` as `batch:<branch> # <reason>`.

The default branch is GITWF_BASE_BRANCH, else the `origin/HEAD` target, else `main`.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys
from pathlib import Path

ZONES_FILE = ".github/risk-zones.yaml"
TIERS = ("high", "medium")
LOCKFILE_RE = re.compile(r"(^|/)([^/]*\.lock|package-lock\.json|pnpm-lock\.yaml|go\.sum|Cargo\.lock|poetry\.lock)$")
GENERATED_GLOBS = ("*.min.js", "*.min.css", "*.map", "*_pb2.py", "*_pb2_grpc.py", "*.pb.go", "*.snap", "*.generated.*",
                   "*_generated.*", "*/dist/*", "dist/*", "*/__snapshots__/*", "CATALOG.md")
DEFAULT_MAX_LINES = 800
DEFAULT_MAX_FILES = 30
RENAME_LINES = 1        # a pure rename moves bytes, it does not write them: it costs a line, and a tenth of a file
RENAME_FILES_PER_UNIT = 10


def git(root: Path, *args: str) -> tuple[int, str]:
    run = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    return run.returncode, run.stdout


def finding(rule: str, message: str, hint: str) -> str:
    """One finding line for an agent: `<rule-id> <path> <what>; fix: <hint>`. A message that opens with the zones file names it as the path."""
    where, what = (ZONES_FILE, message[len(ZONES_FILE):].strip()) if message.startswith(ZONES_FILE) else (".", message)
    return f"{rule} {where} {what or 'has a problem'}; fix: {hint}"


# ---------------------------------------------------------------- zones file

def parse_zones(text: str) -> tuple[dict[str, list[str]], str | None]:
    """The zones file as {tier: [glob]}, and an error message (None when it parses). A small YAML subset on purpose."""
    zones: dict[str, list[str]] = {}
    tier = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"\s+#.*$", "", raw).rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        head = re.fullmatch(r"(\w+):", line)
        item = re.fullmatch(r"\s+-\s+(\"[^\"]+\"|'[^']+'|[^\s\"'\[\]{}:#][^\s\"'\[\]{}#]*)", line)
        if head and not line.startswith(" "):
            tier = head.group(1)
            if tier not in TIERS:
                return zones, f"line {number}: unknown key '{tier}' (use high or medium)"
            zones.setdefault(tier, [])
        elif item and tier:
            zones[tier].append(item.group(1).strip("\"'"))
        else:
            return zones, f"line {number}: cannot read '{raw.strip()}' (expected 'high:' or a list item '  - glob')"
    return zones, None


def glob_regex(glob: str) -> re.Pattern:
    """A gitignore-like glob as a regex over a repo-relative path. No `/` in the glob: match the name at any depth."""
    glob = glob.strip("/")
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif glob.startswith("**", i):
            out, i = out + ".*", i + 2
        elif glob[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif glob[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(glob[i]), i + 1
    prefix = "" if "/" in glob else "(?:.*/)?"
    return re.compile(prefix + out + "(?:/.*)?")


def tier_of(path: str, zones: dict[str, list[str]]) -> str:
    for tier in TIERS:
        if any(glob_regex(g).fullmatch(path) for g in zones.get(tier, [])):
            return tier
    return "low"


def check_zones(root: Path, tracked: list[str]) -> list[str]:
    path = root / ZONES_FILE
    hint = f"create {ZONES_FILE} with a high: list of globs for auth, secrets, migrations, CI, infra and payment code"
    if not path.is_file():
        return [finding("gw-risk-zones", f"{ZONES_FILE} is missing", hint)]
    zones, error = parse_zones(path.read_text())
    if error:
        return [finding("gw-risk-zones", f"{ZONES_FILE} {error}", "fix the file; see git-workflow-detail.md for the format")]
    if not zones.get("high"):
        return [finding("gw-risk-zones", f"{ZONES_FILE} lists no high zone", hint)]
    return [finding("gw-risk-zones", f"{ZONES_FILE} glob '{g}' matches no tracked file", "fix the glob or remove it")
            for tier in TIERS for g in zones.get(tier, []) if not any(glob_regex(g).fullmatch(p) for p in tracked)]


# ---------------------------------------------------------------- base and diff

def base_branch(root: Path) -> str:
    if os.environ.get("GITWF_BASE_BRANCH"):
        return os.environ["GITWF_BASE_BRANCH"]
    code, out = git(root, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")
    return out.strip().removeprefix("origin/") if code == 0 and out.strip() else "main"


def base_ref(root: Path) -> str | None:
    ref = f"origin/{base_branch(root)}"
    return ref if git(root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")[0] == 0 else None


def changed_paths(root: Path, base: str) -> list[str]:
    code, out = git(root, "diff", "--name-only", "--no-renames", f"{base}...HEAD")
    return [p for p in out.splitlines() if p] if code == 0 else []


def zones_at_base(root: Path, base: str) -> dict[str, list[str]] | None:
    code, text = git(root, "show", f"{base}:{ZONES_FILE}")
    if code != 0:
        path = root / ZONES_FILE
        text = path.read_text() if path.is_file() else ""
    zones, error = parse_zones(text)
    return None if error or not text else zones


def risk_tier(root: Path, base: str) -> tuple[str, list[str]] | None:
    zones = zones_at_base(root, base)
    if zones is None:
        return None
    paths = changed_paths(root, base)
    ranks = {p: tier_of(p, zones) for p in paths}
    ranks.update({p: "high" for p in paths if p == ZONES_FILE})
    tier = next((t for t in (*TIERS, "low") if t in ranks.values()), "low")
    return tier, sorted(p for p, t in ranks.items() if t == tier and tier != "low")


# ---------------------------------------------------------------- base and batch checks

def current_branch(root: Path) -> str:
    """The checked-out branch; on a detached CI checkout of a PR merge ref, the PR's head branch (GITHUB_HEAD_REF)."""
    return git(root, "symbolic-ref", "--short", "-q", "HEAD")[1].strip() or os.environ.get("GITHUB_HEAD_REF", "")


def merge_head_commit(root: Path) -> str | None:
    """The second parent when HEAD is a merge commit (the PR head on a merge-ref checkout), else None."""
    code, out = git(root, "rev-parse", "-q", "--verify", "HEAD^2^{commit}")
    return out.strip() if code == 0 and out.strip() else None


def stacked_on(root: Path, base: str) -> list[str]:
    """Other origin/* branches whose tip is in this branch's history but not in the base: the stack."""
    own = f"origin/{current_branch(root)}"
    own_tip = merge_head_commit(root)
    refs = git(root, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin")[1].split()
    stacked = []
    for ref in refs:
        if ref in (base, own, "origin/HEAD", "origin") or ref.endswith("/HEAD"):
            continue
        if own_tip and git(root, "rev-parse", f"{ref}^{{commit}}")[1].strip() == own_tip:
            continue
        in_head = git(root, "merge-base", "--is-ancestor", ref, "HEAD")[0] == 0
        in_base = git(root, "merge-base", "--is-ancestor", ref, base)[0] == 0
        if in_head and not in_base:
            stacked.append(ref)
    return stacked


def check_base(root: Path, base: str) -> list[str]:
    hint = "rebase or recut the branch from the base and open the PR against it"
    found = []
    if git(root, "merge-base", base, "HEAD")[0] != 0:
        found.append(finding("gw-pr-base-main", f"the branch shares no history with {base}", hint))
    for ref in stacked_on(root, base):
        found.append(finding("gw-pr-base-main", f"the branch contains unmerged commits of {ref} (a stacked PR)", hint))
    target = os.environ.get("GITWF_PR_BASE")
    if target and target != base_branch(root):
        found.append(finding("gw-pr-base-main", f"the PR targets '{target}', not '{base_branch(root)}'", hint))
    return found


def is_countable(root: Path, path: str) -> bool:
    if LOCKFILE_RE.search(path) or any(fnmatch.fnmatch(path, g) for g in GENERATED_GLOBS):
        return False
    attr = git(root, "check-attr", "linguist-generated", "--", path)[1]
    return not attr.strip().endswith(("set", "true"))


def pure_renames(root: Path, base: str) -> set[str]:
    """New paths of files renamed with no content change (git status R100)."""
    code, out = git(root, "diff", "--name-status", "-z", "-M", f"{base}...HEAD")
    fields = out.split("\0") if code == 0 else []
    renamed, i = set(), 0
    while i < len(fields) and fields[i]:
        status = fields[i]
        width = 3 if status[0] in "RC" else 2
        if status == "R100":
            renamed.add(fields[i + 2])
        i += width
    return renamed


def numstat_rows(root: Path, base: str) -> list[tuple[str, str, str]]:
    """(added, deleted, new path) per changed file, with renames followed so a moved file shows only its edits."""
    code, out = git(root, "diff", "--numstat", "-z", "-M", f"{base}...HEAD")
    fields = out.split("\0") if code == 0 else []
    rows, i = [], 0
    while i < len(fields) and fields[i]:
        added, deleted, path = fields[i].split("\t", 2)
        if path:
            rows.append((added, deleted, path))
            i += 1
        else:   # a rename: the line ends in a tab, then the old and the new path follow as their own fields
            rows.append((added, deleted, fields[i + 2]))
            i += 3
    return rows


def batch_size(root: Path, base: str) -> tuple[int, int]:
    """(lines changed, files changed) against the base, leaving out lockfiles, generated files and binaries."""
    moved = pure_renames(root, base)
    lines = files = renames = 0
    for added, deleted, path in numstat_rows(root, base):
        if not is_countable(root, path):
            continue
        if path in moved:
            renames += 1
        elif added != "-":
            lines, files = lines + int(added) + int(deleted), files + 1
    return lines + renames * RENAME_LINES, files + -(-renames // RENAME_FILES_PER_UNIT)


def batch_waiver(root: Path) -> tuple[bool, str | None]:
    """(waived, problem). A `batch:<branch> # reason` line in .gitwf-allow waives this branch; no reason is a problem."""
    allow = root / ".gitwf-allow"
    key = f"batch:{current_branch(root)}"
    for line in allow.read_text().splitlines() if allow.is_file() else []:
        if line.split("#")[0].strip() != key:
            continue
        if "#" not in line or not line.split("#", 1)[1].strip():
            return False, finding("gw-small-batch", f"waiver '{key}' in .gitwf-allow has no reason", "add '# <reason>'")
        return True, None
    return False, None


def check_batch(root: Path, base: str) -> list[str]:
    max_lines = int(os.environ.get("GITWF_MAX_LINES", DEFAULT_MAX_LINES))
    max_files = int(os.environ.get("GITWF_MAX_PR_FILES", DEFAULT_MAX_FILES))
    lines, files = batch_size(root, base)
    if lines <= max_lines and files <= max_files:
        return []
    waived, problem = batch_waiver(root)
    if waived:
        return []
    message = f"{lines} lines in {files} files against {base} (limit {max_lines} lines, {max_files} files)"
    return [problem or finding("gw-small-batch", message, "split the change into smaller PRs")]


# ---------------------------------------------------------------- commands

def run_check(root: Path) -> int:
    code, out = git(root, "ls-files")
    if code != 0:
        print("git-workflow: not a git repository", file=sys.stderr)
        return 2
    found = check_zones(root, out.splitlines())
    base = base_ref(root)
    if base is None:
        print(f"git-workflow: no origin/{base_branch(root)} to compare with; risk label, base and batch size not checked")
    else:
        tiered = risk_tier(root, base)
        print(f"gw-risk-label: tier={tiered[0] if tiered else 'unknown'}")
        found += check_base(root, base) + check_batch(root, base)
    for line in found:
        print(line, file=sys.stderr)
    return 1 if found else 0


def run_label(root: Path) -> int:
    base = base_ref(root)
    if git(root, "rev-parse", "--git-dir")[0] != 0 or base is None:
        print("gw-risk-label: not a git repository, or no origin/<default> ref", file=sys.stderr)
        return 2
    tiered = risk_tier(root, base)
    if tiered is None:
        print(f"gw-risk-label: no readable {ZONES_FILE}", file=sys.stderr)
        return 2
    print(tiered[0])
    for path in tiered[1]:
        print(f"  {path}", file=sys.stderr)
    return 0


def main(argv: list[str]) -> int:
    commands = {"check": run_check, "label": run_label}
    if not argv or argv[0] not in commands:
        print(__doc__, file=sys.stderr)
        return 2
    return commands[argv[0]](Path(argv[1] if len(argv) > 1 else ".").resolve())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
