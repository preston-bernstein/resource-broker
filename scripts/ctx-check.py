#!/usr/bin/env python3
"""Check that the files an agent reads first are true and small. Pack: layout (agent-context rules).

    ctx-check.py [ROOT]

Standard library only. Reads `git ls-files`. Prints one finding per line as `<rule-id> <where> <message>`, each message
ending in a fix hint. Exit 0 clean, 1 findings, 2 not a git repo. `CTX_TODAY=YYYY-MM-DD` replaces today's date (tests).

Rules:

  * ctx-stale-refs: in root AGENTS.md, root CLAUDE.md and docs/runbooks/*.md, every backticked path, every local
    Markdown link and every `make X`, `npm run X`, `pnpm run X`, `yarn run X` or `./script` command must resolve in
    the repo. A path counts when it has a slash and ends in a file extension or `/`, or starts `./` or `../`, or starts
    with a top-level repo folder; or when it is a bare file name with an extension. Absolute, `~` and `$` paths, URLs,
    globs and `<placeholders>` are skipped, and so is anything git ignores. `./script` must also be executable.
    Paths in fenced code blocks are not checked (they are examples); commands in fenced blocks are.

  * ctx-reviewed-date: root AGENTS.md and CLAUDE.md each carry a `last-reviewed: YYYY-MM-DD` line, no older than 180
    days and not in the future. At least one of the two files must be tracked in git; a repo that gitignores both
    fails like a repo with neither.

  * ctx-docs-budget: tracked Markdown under docs/, outside docs/archive/ and outside any `adr` folder, totals at most 60
    files and 350 KiB. ADRs are an append-only, indexed decision log, so they are not counted. AGENTS.md and CLAUDE.md
    must not link to a file inside docs/archive/.

  * ctx-skills-pinned: each .claude/skills/*/SKILL.md and .agents/skills/*/SKILL.md has front matter with `source:`.
    `source: local` means the repo wrote it. Any other source also needs `version:` or `sha:` and a `reviewed:` date
    within 180 days.

Waivers go in `.layout-allow` (shared with layout-check.py): `<rule-id> <glob> # <reason>`. The glob is matched against
the missing reference, the file, the skill folder or `docs`. A line with no reason waives nothing.
"""
from __future__ import annotations

import importlib.util
import json
import os
import posixpath
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from urllib.parse import unquote

MAX_REVIEW_DAYS = 180
MAX_DOCS_FILES = 60
MAX_DOCS_BYTES = 350 * 1024
AGENT_FILES = ("AGENTS.md", "CLAUDE.md")
SKILL_FILE = re.compile(r"^\.(?:claude|agents)/skills/[^/]+/SKILL\.md$")
FILE_EXTENSIONS = (".md", ".py", ".sh", ".bash", ".yaml", ".yml", ".json", ".toml", ".ts", ".tsx", ".js", ".mjs", ".cjs",
                   ".go", ".tf", ".txt", ".sql", ".ini", ".cfg", ".conf", ".lock", ".mod", ".sum", ".html", ".css", ".j2",
                   ".hcl", ".rs", ".service", ".timer")
NOT_A_PATH = re.compile(r"[\s*?{}<>$()=|&;!\\\"'@]|\.\.\.|://|^[/~$-]")
FENCE = re.compile(r"^\s*(```|~~~)")
INLINE = re.compile(r"`([^`\n]+)`")
LINK = re.compile(r"\[[^\]\n]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
REVIEWED = re.compile(r"last-reviewed:\s*(\S+)")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
MAKE_TARGET = re.compile(r"^([^\s#:=$%.\t][^:=#\n]*?|\.PHONY)\s*:(?!=)", re.M)
DOC_EXTENSIONS = (".md", ".txt", ".json", ".yaml", ".yml", ".toml")
FILE_KINDS = ("path", "link", "exec")   # references to files, which git may ignore (build output)
FIX_PATH = "update the path or delete the line"
Finding = tuple[str, str, str, str]    # rule, where, message, waiver key


def load_layout_check():
    """Reuse the waiver reader from layout-check.py, which ships next to this file."""
    path = Path(__file__).resolve().with_name("layout-check.py")
    spec = importlib.util.spec_from_file_location("layout_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def today() -> date:
    return date.fromisoformat(os.environ.get("CTX_TODAY") or date.today().isoformat())


def git_index(root: Path) -> dict[str, str] | None:
    """Tracked path -> file mode, or None when ROOT is not a git repo."""
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-s", "-z"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    index = {}
    for entry in out.stdout.decode("utf-8", "replace").split("\0"):
        meta, _, name = entry.partition("\t")
        if name:
            index[name] = meta.split(" ", 1)[0]
    return index


class Repo:
    """What is in the repo: tracked files and folders, plus a way to ask git what it ignores."""

    def __init__(self, root: Path, index: dict[str, str]):
        self.root = root
        self.index = index
        self.folders = {p for name in index for p in self._parents(name)}
        self.basenames = {posixpath.basename(name) for name in index}

    @staticmethod
    def _parents(name: str) -> list[str]:
        parts = name.split("/")[:-1]
        return ["/".join(parts[:i + 1]) for i in range(len(parts))]

    def has(self, path: str) -> bool:
        path = path.rstrip("/")
        return path in self.index or path in self.folders

    def ignored(self, paths: list[str]) -> set[str]:
        if not paths:
            return set()
        both = [p for path in paths for p in (path, path.rstrip("/") + "/")]   # a `bin/` pattern needs the slash form
        out = subprocess.run(["git", "-C", str(self.root), "check-ignore", "-z", "--stdin"],
                             input="\0".join(both).encode(), capture_output=True)
        return set(out.stdout.decode("utf-8", "replace").split("\0")) - {""}


def candidates(ref: str, source: str) -> list[str]:
    """Repo-relative places a reference from SOURCE may mean: next to the file, then the repo root."""
    ref = ref.lstrip("/") if ref.startswith("/") else ref
    near = posixpath.normpath(posixpath.join(posixpath.dirname(source), ref))
    root = posixpath.normpath(ref)
    return [p for p in dict.fromkeys([near, root]) if not p.startswith("..")]


def bare_file_path(token: str) -> str | None:
    """TOKEN when it is a lone file name such as `Makefile.md`; None otherwise."""
    ext = next((e for e in FILE_EXTENSIONS if token.lower().endswith(e)), "")
    return token if ext and token[:-len(ext)].strip(".") else None


def path_from_token(token: str, top_folders: set[str]) -> str | None:
    """The path a backticked token names, or None when it is not a path."""
    token = re.sub(r"(?::\d+)+$|#.*$", "", token.strip())
    if not token or NOT_A_PATH.search(token):
        return None
    token = token.rstrip(",.;")
    if "/" not in token:
        return bare_file_path(token)
    first = token.split("/", 1)[0]
    looks_like_path = token.endswith("/") or token.startswith(("./", "../")) or token.lower().endswith(FILE_EXTENSIONS)
    return token if looks_like_path or first in top_folders else None


def link_target(raw: str) -> str | None:
    target = unquote(raw.strip("<>")).split("#", 1)[0].split("?", 1)[0]
    if not target or SCHEME.match(target):
        return None
    return target


def make_ref(words: list[str]) -> list[tuple[str, str]]:
    ok = len(words) >= 2 and words[0] == "make" and not words[1].startswith("-") and "=" not in words[1]
    return [("make", words[1])] if ok else []


def script_ref(words: list[str]) -> list[tuple[str, str]]:
    ok = len(words) >= 3 and words[0] in ("npm", "pnpm", "yarn", "bun") and words[1] == "run"
    return [("script", words[2])] if ok else []


def exec_ref(words: list[str]) -> list[tuple[str, str]]:
    program = words[0].rstrip(",.;")
    ok = program.startswith("./") and len(program) > 2 and not NOT_A_PATH.search(program) and not program.endswith(DOC_EXTENSIONS)
    return [("exec", program[2:])] if ok else []


def interpreter_ref(words: list[str]) -> list[tuple[str, str]]:
    if len(words) < 2 or words[0] not in ("bash", "sh", "python", "python3", "node"):
        return []
    args = [w for w in words[1:] if not w.startswith("-")]
    return [("path", args[0])] if args and not NOT_A_PATH.search(args[0]) else []


def command_refs(text: str) -> list[tuple[str, str]]:
    """(kind, name) for each make, npm run or ./script command at the start of TEXT."""
    words = re.sub(r"^\$\s+", "", text.strip()).split()
    if not words:
        return []
    for finder in (make_ref, script_ref, exec_ref, interpreter_ref):
        found = finder(words)
        if found:
            return found
    return []


def scan_lines(text: str) -> list[tuple[int, str, bool]]:
    """(line number, line, inside a fenced block) for each line."""
    fenced = False
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            fenced = not fenced
            continue
        out.append((number, line, fenced))
    return out


def references(text: str, top_folders: set[str]) -> list[tuple[int, str, str]]:
    """(line, kind, name) for each checkable reference in a Markdown file."""
    found: list[tuple[int, str, str]] = []
    for number, line, fenced in scan_lines(text):
        if fenced:
            found += [(number, kind, name) for kind, name in command_refs(line)]
            continue
        found += [(number, "link", t) for t in map(link_target, LINK.findall(line)) if t]
        for token in INLINE.findall(line):
            found += [(number, kind, name) for kind, name in command_refs(token)]
            path = path_from_token(token, top_folders)
            if path and not command_refs(token):
                found.append((number, "path", path))
    return found


def make_targets(root: Path, index: dict[str, str]) -> set[str] | None:
    files = [n for n in index if posixpath.basename(n) in ("Makefile", "makefile", "GNUmakefile") or n.endswith(".mk")]
    if not files:
        return None
    targets: set[str] = set()
    for name in files:
        for match in MAKE_TARGET.finditer((root / name).read_text(errors="replace")):
            targets.update(match.group(1).split())
    return targets


def package_scripts(root: Path, index: dict[str, str]) -> set[str] | None:
    files = [n for n in index if posixpath.basename(n) == "package.json"]
    if not files:
        return None
    names: set[str] = set()
    for name in files:
        try:
            names.update((json.loads((root / name).read_text()).get("scripts") or {}).keys())
        except (OSError, ValueError, AttributeError):
            continue
    return names


class Resolver:
    """Answers whether one reference from one file is real. Returns the problem, or None."""

    def __init__(self, root: Path, repo: Repo):
        self.repo = repo
        self.makes = make_targets(root, repo.index)
        self.scripts = package_scripts(root, repo.index)

    def problem(self, kind: str, name: str, source: str) -> str | None:
        if kind == "make":
            return self._named(name, self.makes, "Makefile", f"make {name}")
        if kind == "script":
            return self._named(name, self.scripts, "package.json", f"npm run {name}")
        if kind == "exec":
            return self._executable(name, source)
        return self._path(name, source, kind == "link")

    @staticmethod
    def _named(name: str, known: set[str] | None, home: str, shown: str) -> str | None:
        if known is None:
            return f"`{shown}` but the repo has no {home}; fix: {FIX_PATH}"
        return None if name in known else f"`{shown}` is not defined in {home}; fix: correct the name or delete the line"

    def _path(self, name: str, source: str, is_link: bool) -> str | None:
        places = candidates(name, source)
        if any(self.repo.has(p) for p in places):
            return None
        if "/" not in name and not is_link and name in self.repo.basenames:
            return None
        return f"`{name}` is not in the repo; fix: {FIX_PATH}"

    def _executable(self, name: str, source: str) -> str | None:
        places = candidates(name, source)
        hit = next((p for p in places if p in self.repo.index), None)
        if hit is None:
            return f"`./{name}` is not in the repo; fix: {FIX_PATH}"
        if self.repo.index[hit] != "100755":
            return f"`./{name}` is not executable; fix: run `git update-index --chmod=+x {hit}`"
        return None


def missing_refs(root: Path, repo: Repo) -> list[tuple[str, int, str, str, str]]:
    """(source, line, kind, name, message) for each reference that does not resolve."""
    top = {n.split("/", 1)[0] for n in repo.index if "/" in n}
    resolver = Resolver(root, repo)
    sources = [n for n in AGENT_FILES if n in repo.index]
    sources += sorted(n for n in repo.index if re.fullmatch(r"docs/runbooks/[^/]+\.md", n))
    missing = []
    for source in sources:
        for line, kind, name in references((root / source).read_text(errors="replace"), top):
            message = resolver.problem(kind, name, source)
            if message:
                missing.append((source, line, kind, name, message))
    return missing


def stale_ref_findings(root: Path, repo: Repo) -> list[Finding]:
    missing = missing_refs(root, repo)
    ignored = repo.ignored([c for _, _, k, n, _ in missing if k in FILE_KINDS for c in candidates(n, "")])
    return [("ctx-stale-refs", f"{source}:{line}", message, name) for source, line, kind, name, message in missing
            if not (kind in FILE_KINDS and any(c in ignored or c + "/" in ignored for c in candidates(name, "")))]


def review_findings(root: Path, repo: Repo) -> list[Finding]:
    present = [n for n in AGENT_FILES if n in repo.index]
    if not present:
        return [("ctx-reviewed-date", "AGENTS.md", "no tracked AGENTS.md or CLAUDE.md (a gitignored one does not count); fix: write a short one, stop ignoring it, and add `last-reviewed: YYYY-MM-DD`", "AGENTS.md")]
    return [f for name in present if (f := review_problem(name, (root / name).read_text(errors="replace")))]


def review_problem(name: str, text: str) -> Finding | None:
    fix = "re-read it against the repo, fix what is wrong, then set `last-reviewed: YYYY-MM-DD` to today"
    match = REVIEWED.search(text)
    if not match:
        return ("ctx-reviewed-date", name, f"no `last-reviewed: YYYY-MM-DD` line; fix: {fix}", name)
    try:
        reviewed = date.fromisoformat(match.group(1).rstrip("->").strip())
    except ValueError:
        return ("ctx-reviewed-date", name, f"`{match.group(0)}` is not a YYYY-MM-DD date; fix: {fix}", name)
    age = (today() - reviewed).days
    if age < 0:
        return ("ctx-reviewed-date", name, f"last-reviewed {reviewed} is in the future; fix: set it to the real review date", name)
    if age > MAX_REVIEW_DAYS:
        return ("ctx-reviewed-date", name, f"last reviewed {age} days ago (max {MAX_REVIEW_DAYS}); fix: {fix}", name)
    return None


def counts_toward_budget(name: str) -> bool:
    """Markdown under docs/ that is neither archived nor an ADR."""
    parts = name.split("/")
    return parts[0] == "docs" and parts[1] != "archive" and "adr" not in parts[1:-1] and name.lower().endswith(".md")


def docs_budget_findings(root: Path, repo: Repo) -> list[Finding]:
    docs = [n for n in repo.index if counts_toward_budget(n)]
    sizes = {n: (root / n).stat().st_size for n in docs if (root / n).is_file()}
    total = sum(sizes.values())
    found: list[Finding] = []
    if len(sizes) > MAX_DOCS_FILES or total > MAX_DOCS_BYTES:
        by_folder: dict[str, int] = {}
        for name, size in sizes.items():
            key = "/".join(name.split("/")[:2])
            by_folder[key] = by_folder.get(key, 0) + size
        biggest = max(by_folder, key=by_folder.get)
        found.append(("ctx-docs-budget", "docs", f"{len(sizes)} files and {total // 1024} KiB outside docs/archive and adr folders (max {MAX_DOCS_FILES} files, "
                      f"{MAX_DOCS_BYTES // 1024} KiB; largest: {biggest}); fix: move finished specs and old notes into docs/archive/", "docs"))
    return found + archive_link_findings(root, repo)


def archive_link_findings(root: Path, repo: Repo) -> list[Finding]:
    found = []
    for name in (n for n in AGENT_FILES if n in repo.index):
        for number, line, _ in scan_lines((root / name).read_text(errors="replace")):
            found += [("ctx-docs-budget", f"{name}:{number}", f"`{m}` is archived history; fix: delete the link or move the doc back out of docs/archive/", m)
                      for m in re.findall(r"docs/archive/[^\s)`>\"']+", line)]
    return found


def front_matter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return meta
        key, sep, value = line.partition(":")
        if sep and not line.startswith((" ", "\t")):
            meta[key.strip()] = value.strip().strip("\"'")
    return {}


def skill_problem(meta: dict[str, str]) -> str | None:
    if not meta.get("source"):
        return "no `source:` in the front matter; fix: add `source: local` if this repo wrote it, or the origin URL plus `version:`/`sha:` and `reviewed:`"
    if meta["source"] == "local":
        return None
    if not (meta.get("version") or meta.get("sha")):
        return "copied skill has no `version:` or `sha:`; fix: pin the exact release or commit you read"
    try:
        age = (today() - date.fromisoformat(meta.get("reviewed", ""))).days
    except ValueError:
        return "copied skill has no `reviewed: YYYY-MM-DD`; fix: read the skill, then add the date"
    if age < 0 or age > MAX_REVIEW_DAYS:
        return f"copied skill was reviewed {age} days ago (max {MAX_REVIEW_DAYS}); fix: re-read it and set `reviewed:` to today"
    return None


def skill_findings(root: Path, repo: Repo) -> list[Finding]:
    found = []
    for name in sorted(n for n in repo.index if SKILL_FILE.match(n)):
        message = skill_problem(front_matter((root / name).read_text(errors="replace")))
        if message:
            found.append(("ctx-skills-pinned", name, message, posixpath.dirname(name)))
    return found


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".")
    index = git_index(root)
    if index is None:
        print(f"ctx-check: {root} is not a git repo (or git is missing)", file=sys.stderr)
        return 2
    layout = load_layout_check()
    waivers, _ = layout.load_waivers(root)
    repo = Repo(root, index)
    results = (stale_ref_findings(root, repo) + review_findings(root, repo) + docs_budget_findings(root, repo)
               + skill_findings(root, repo))
    lines = [f"{rule} {where} {message}" for rule, where, message, key in results if not layout.waived(rule, key, waivers)]
    for line in sorted(lines):
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
