#!/usr/bin/env python3
"""Check that a repo's tracked files are laid out cleanly. Pack: layout.

    layout-check.py [ROOT]

Standard library only. Reads `git ls-files`, so untracked and ignored files are never judged. Prints one finding per
line as `<rule-id> <path> <message>`. Exit 0 clean, 1 findings, 2 not a git repo.

Rules and limits:

  * layout-root-file: a tracked file at the repo root must be on the allow-list (README, AGENTS.md, CLAUDE.md,
    LICENSE, ci.sh, renovate.json, mkdocs.yml, package and lock files, pyproject.toml, uv.lock, go.mod, go.sum,
    Makefile, tool dotfiles, standard docs, container, JS/TS, Python, Go and infra config files; see ROOT_ALLOWED).
    Root folders are not limited.

  * layout-folder-name: no folder is named utils, helpers, misc, common, stuff, tmp, temp, old, backup or new.

  * layout-depth: no tracked file is more than 5 path segments deep.

  * layout-folder-size: no folder holds more than 40 tracked files directly. From 20 files it prints a
    `layout-folder-warn` line, which does not fail the run.

  * layout-junk: no tracked state, backup or retired file (tfstate, tfplan, bak, orig, rej, ~, .DS_Store,
    local-before, "retired" or "-old" in the name).

  * layout-agent-file: root AGENTS.md and CLAUDE.md are at most 200 lines.

Folders named node_modules, vendor, dist, build or .git are skipped, and so are the folders a pack vendors into the repo
(VENDORED_PATHS, today `.vale/styles` from the writing pack).

Waivers go in `.layout-allow`, one per line: `<rule-id> <path-glob> # <reason>`. A glob also covers everything under
a folder of that name. A line with no reason is a `layout-waiver` finding and waives nothing.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

SKIP_DIRS = {"node_modules", "vendor", "dist", "build", ".git"}
FORBIDDEN_NAMES = {"utils", "helpers", "misc", "common", "stuff", "tmp", "temp", "old", "backup", "new"}
MAX_DEPTH = 5
MAX_FOLDER_FILES = 40
WARN_FOLDER_FILES = 20
MAX_AGENT_LINES = 200
AGENT_FILES = ("AGENTS.md", "CLAUDE.md")
ROOT_ALLOWED = (
    "README*", "AGENTS.md", "CLAUDE.md", "LICENSE*", "ci.sh", "renovate.json", "mkdocs.yml", "package.json",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", "pyproject.toml", "uv.lock", "go.mod",
    "go.sum", "Makefile", ".gitignore", ".gitattributes", ".gitmodules", ".editorconfig", ".dockerignore",
    ".vale.ini", ".python-version", ".node-version", ".nvmrc", ".tool-versions", ".gates-pin",
    ".pre-commit-config.yaml", ".*rc", ".*rc.json", ".*rc.yaml", ".*rc.yml", ".*rc.js", ".*rc.cjs", ".*rc.mjs",
    ".*-allow", ".*-config", ".*-baseline.json",
    "CHANGELOG*", "CONTRIBUTING*", "SECURITY*", "CODEOWNERS", "NOTICE*",
    "Dockerfile", "Dockerfile.*", "*.Dockerfile", "compose.y*ml", "docker-compose.y*ml",
    "tsconfig*.json", "eslint.config.*", "prettier.config.*", "vitest.config.*", "vite.config.*", "jest.config.*",
    "playwright.config.*", "knip.json", "knip.jsonc", "turbo.json", "nx.json", "pnpm-workspace.yaml", "biome.json",
    "setup.cfg", "ruff.toml", "pytest.ini", "tox.ini", "noxfile.py", "requirements*.txt", "requirements*.in",
    "go.work", "go.work.sum", "flake.nix", "flake.lock", "justfile", "Taskfile.y*ml", "catalog-info.yaml",
    "app-config*.yaml", ".golangci.y*ml",
    ".gitleaks.toml", ".gitleaksignore", "uv.toml",
    # Root files other packs ship or read: core-logic and architecture-boundaries (dependency contracts, mutation
    # config), git-workflow, kubernetes-k3s, logging (slo) and supply-chain. scripts/tests/test_layout_root_files.py
    # scans every pack and fails when a root file one of them needs is missing here.
    ".dependency-cruiser.*", ".go-arch-lint.y*ml", ".importlinter", "stryker.*", "commitlint.config.*",
    ".kube-linter.y*ml", ".sops.y*ml", "slo.y*ml", "Cargo.toml", "Cargo.lock",
    # Root files the docker, kubernetes-k3s and postgres packs run their tools against: hadolint and trivy config run from
    # the root, Flux reads a kustomization.yaml where a Kustomization has `path: ./`, helm reads a root Chart.yaml.
    ".hadolint.y*ml", ".trivyignore*", "kustomization.y*ml", "Kustomization", "Chart.yaml", ".sqlfluff", ".squawk.toml",
    # Read at a repo root by fleet tooling (config-drift and bump-deployer), so no single repo can place them elsewhere.
    "drift-manifest.json", "deploy-components.json", "catalog-overrides.yaml",
    # Each of these tools looks for its file in the repo root (or the working directory) and nowhere else by default.
    # `.env.example` sits beside the `.env` that dotenv loads, and READMEs say `cp .env.example .env`.
    ".env.example", "trivy.yaml", ".prettierignore", ".copier-answers.yml", "copier.yml", "lefthook.yml",
    "release-please-config.json", ".release-please-manifest.json", "vercel.json", "netlify.toml", "hugo.toml",
    "backstage.json", ".nxignore", "migrations.json", "requirements*.lock", ".markdownlint*", ".lychee.toml",
    ".jscpd.json", "CODE_OF_CONDUCT*",
)
# Folders a pack vendors into the repo (pack.yaml `vendored_paths`). Their files are the pack's, not the repo's layout, so
# no rule counts them. Keep in step with the packs: test_layout_pack.py fails when a declared path is missing here.
VENDORED_PATHS = (".vale/styles",)
JUNK_NAMES = ("*.tfstate*", "*.tfplan", "tf.plan", "*.bak", "*.orig", "*.rej", "*~", ".DS_Store", "*.local-before-*")
JUNK_WORDS = ("retired", "-old")
ALLOW_FILE = ".layout-allow"
ALLOW_LINE = re.compile(r"^(\S+)\s+(\S+)\s*(?:#\s*(.*))?$")


def tracked_files(root: Path) -> list[str] | None:
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    names = [n for n in out.stdout.decode("utf-8", "replace").split("\0") if n]
    return [n for n in names if not SKIP_DIRS.intersection(n.split("/")) and not is_vendored(n)]


def is_vendored(path: str) -> bool:
    return any(path.startswith(v + "/") for v in VENDORED_PATHS)


def load_waivers(root: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """Return (rule, glob) waivers that carry a reason, and a finding line for each one that does not."""
    path = root / ALLOW_FILE
    if not path.is_file():
        return [], []
    waivers: list[tuple[str, str]] = []
    problems: list[str] = []
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = ALLOW_LINE.match(line)
        if not match or not (match.group(3) or "").strip():
            problems.append(f"layout-waiver {ALLOW_FILE}:{number} waiver has no reason; fix: write `<rule-id> <path-glob> # <reason>`")
            continue
        waivers.append((match.group(1), match.group(2)))
    return waivers, problems


def waived(rule: str, path: str, waivers: list[tuple[str, str]]) -> bool:
    for waiver_rule, glob in waivers:
        if waiver_rule == rule and (fnmatch.fnmatch(path, glob) or path.startswith(glob.rstrip("/") + "/")):
            return True
    return False


def root_file_findings(files: list[str]) -> list[tuple[str, str, str]]:
    return [("layout-root-file", f, "not on the root allow-list; fix: move it into a domain folder or waive it in .layout-allow with a reason")
            for f in files if "/" not in f and not any(fnmatch.fnmatchcase(f, g) for g in ROOT_ALLOWED)]


def folder_name_findings(files: list[str]) -> list[tuple[str, str, str]]:
    folders = {"/".join(f.split("/")[:i + 1]) for f in files for i in range(f.count("/"))}
    return [("layout-folder-name", d, f"folder name `{d.rsplit('/', 1)[-1]}` says nothing; fix: name it for the domain")
            for d in sorted(folders) if d.rsplit("/", 1)[-1].lower() in FORBIDDEN_NAMES]


def depth_findings(files: list[str]) -> list[tuple[str, str, str]]:
    deep = Counter(f.rsplit("/", 1)[0] for f in files if len(f.split("/")) > MAX_DEPTH)
    return [("layout-depth", d, f"{n} tracked file(s) more than {MAX_DEPTH} levels deep; fix: flatten the tree")
            for d, n in sorted(deep.items())]


def folder_size_findings(files: list[str]) -> list[tuple[str, str, str]]:
    counts = Counter(f.rsplit("/", 1)[0] if "/" in f else "." for f in files)
    found = []
    for folder, n in sorted(counts.items()):
        if n > MAX_FOLDER_FILES:
            found.append(("layout-folder-size", folder, f"{n} tracked files directly inside (max {MAX_FOLDER_FILES}); fix: split by domain"))
        elif n >= WARN_FOLDER_FILES:
            found.append(("layout-folder-warn", folder, f"warning: {n} tracked files directly inside; fix: split before {MAX_FOLDER_FILES}"))
    return found


def is_junk(name: str) -> bool:
    lower = name.lower()
    return any(fnmatch.fnmatchcase(name, g) for g in JUNK_NAMES) or any(w in lower for w in JUNK_WORDS)


def junk_findings(files: list[str]) -> list[tuple[str, str, str]]:
    return [("layout-junk", f, "state, backup or retired file in git; fix: delete it or keep it out of the tree")
            for f in files if is_junk(f.rsplit("/", 1)[-1])]


def agent_file_findings(root: Path, files: list[str]) -> list[tuple[str, str, str]]:
    found = []
    for name in AGENT_FILES:
        path = root / name
        if name not in files or not path.is_file():
            continue
        lines = len(path.read_text(errors="replace").splitlines())
        if lines > MAX_AGENT_LINES:
            found.append(("layout-agent-file", name, f"{lines} lines (max {MAX_AGENT_LINES}); fix: link out to docs instead"))
    return found


def audit(root: Path, files: list[str]) -> list[tuple[str, str, str]]:
    return (root_file_findings(files) + folder_name_findings(files) + depth_findings(files)
            + folder_size_findings(files) + junk_findings(files) + agent_file_findings(root, files))


def split_warnings(results: list[tuple[str, str, str]]) -> tuple[list[str], list[str]]:
    """Folder-size warnings print last and never fail the run; every other finding fails it."""
    lines = [(rule, f"{rule} {path} {message}") for rule, path, message in results]
    return ([l for r, l in lines if r != "layout-folder-warn"],
            [l for r, l in lines if r == "layout-folder-warn"])


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".")
    files = tracked_files(root)
    if files is None:
        print(f"layout-check: {root} is not a git repo (or git is missing)", file=sys.stderr)
        return 2
    waivers, problems = load_waivers(root)
    results = [r for r in audit(root, files) if not waived(r[0], r[1], waivers)]
    failing, warnings = split_warnings(results)
    for line in sorted(failing + problems) + warnings:
        print(line)
    return 1 if failing or problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
