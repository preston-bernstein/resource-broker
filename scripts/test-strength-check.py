#!/usr/bin/env python3
"""Test-strength checks for one git repo. Packs: typescript (ts-), javascript-node (js-), python-uv (py-), go (go-).

    test-strength-check.py LANG STEP [ROOT]

LANG is ts, js, py or go. STEP is one of:

  static    shuffled tests and property tests, read from config and tracked files. Nothing runs.
  reset     delete the coverage reports this script reads, so a stale one can never pass the next step.
  coverage  changed-line coverage: the share of lines changed against origin/<default> that the tests ran.

The same file ships in all four packs. Standard library only, no network. Run it with `python3 -I`.
Prints one finding per line: `<rule-id> <path> <what>; fix: <hint>`.
Exit 0 clean, 1 findings, 2 not set up (not a git repo, no origin/<default> ref for the coverage step).

Rules, with `<l>` the language prefix:

  * <l>-shuffled-tests: the test command randomizes order.

    vitest `sequence.shuffle` (config or flag), jest `randomize` (config or `--randomize`) and pytest-randomly
    in the dependencies. Every `go test` line in a Makefile, script or workflow carries `-shuffle`.

  * <l>-property-tests: a test file imports a property library the project depends on.

    The libraries are fast-check, hypothesis, and for Go pgregory.net/rapid or testing/quick. With a core-logic
    contract, the test is one of the core's: it sits in the core folders or imports a core module.

  * <l>-changed-line-coverage: enough changed lines are covered.

    The share is at least TEST_STRENGTH_CHANGED_MIN percent (default 80) of the changed lines the report
    instruments. Reports read: coverage/coverage-final.json (istanbul), coverage.xml (coverage.py) and
    coverage.out or cover.out (go test -coverprofile). A changed file that is not in the report is skipped.

Waive in ROOT/.test-strength-allow, one per line: `<rule-id> <glob> # <reason>`.

The glob matches a project folder (`.` is the root) for the first two rules and a changed file for coverage.
A line with no reason is a finding.
"""
from __future__ import annotations

import configparser
import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import namedtuple
from pathlib import Path

ALLOW_FILE = ".test-strength-allow"
DEFAULT_MIN_PERCENT = 80
SKIP_DIRS = {"node_modules", ".git", ".venv", "vendor", "__pycache__", "dist", "build"}
NON_SOURCE_DIRS = SKIP_DIRS | {"coverage", "testdata", "fixtures", "__mocks__", "e2e", "scripts", "docs", "migrations"}
REPORT_NAMES = {"ts": ("coverage-final.json",), "js": ("coverage-final.json",), "py": ("coverage.xml",),
                "go": ("coverage.out", "cover.out")}
EXTENSIONS = {"ts": (".ts", ".tsx", ".mts", ".cts"), "js": (".js", ".jsx", ".mjs", ".cjs"), "py": (".py",), "go": (".go",)}
TEST_FILE = {
    "ts": re.compile(r"\.(test|spec)\.[cm]?tsx?$|(^|/)__tests__/"),
    "js": re.compile(r"\.(test|spec)\.[cm]?jsx?$|(^|/)__tests__/"),
    "py": re.compile(r"(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$|(^|/)tests?/"),
    "go": re.compile(r"_test\.go$"),
}
GENERATED = re.compile(r"\.d\.ts$|\.config\.[cm]?[jt]s$|\.pb\.go$|_gen\.go$|(^|/)mock_[^/]*\.go$|(^|/)setup\.py$")
PROPERTY_IMPORT = {
    "ts": re.compile(r"""["'](fast-check|@fast-check/[\w-]+)["']"""),
    "js": re.compile(r"""["'](fast-check|@fast-check/[\w-]+)["']"""),
    "py": re.compile(r"^\s*(from|import)\s+hypothesis\b", re.M),
    "go": re.compile(r'"(pgregory\.net/rapid|testing/quick)"'),
}
PROPERTY_LIBRARY = {"ts": "fast-check", "js": "fast-check", "py": "hypothesis", "go": "pgregory.net/rapid or testing/quick"}
SHUFFLE_FLAG = re.compile(r"--sequence\.shuffle(\.\w+)?(?!=false)(?![\w.])|--randomize\b")
SHUFFLE_CONFIG = re.compile(r"\bshuffle\s*:\s*(true\b|\{)|\brandomize\s*:\s*true\b|\"randomize\"\s*:\s*true")
RUNNER_WORDS = ("vitest", "jest", "backstage-cli")
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@")

Finding = namedtuple("Finding", "rule key where message fix")
Project = namedtuple("Project", "dir lang")


class NotSetUp(Exception):
    """The check cannot run here (exit 2)."""


def render(finding: Finding) -> str:
    return f"{finding.rule} {finding.where} {finding.message}; fix: {finding.fix}"


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), "-c", "core.quotepath=off", *args], capture_output=True, text=True)


def tracked_files(root: Path) -> list[str]:
    out = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if out.returncode != 0:
        raise NotSetUp(f"{root} is not a git repo")
    names = [n for n in out.stdout.split("\0") if n]
    return sorted(n for n in names if (root / n).is_file() and not SKIP_DIRS & set(n.split("/")[:-1]))


def read(root: Path, rel: str) -> str:
    return (root / rel).read_text(encoding="utf-8", errors="replace")


def under(path: str, folder: str) -> bool:
    return folder == "." or path.startswith(folder + "/")


def relative_to(path: str, folder: str) -> str:
    return path if folder == "." else path[len(folder) + 1:]


def in_dir(folder: str, name: str) -> str:
    return name if folder == "." else f"{folder}/{name}"


# ---- waivers

def load_waivers(root: Path, lang: str) -> tuple[list[tuple[str, str]], list[Finding]]:
    path = root / ALLOW_FILE
    if not path.is_file():
        return [], []
    waivers, bad = [], []
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        line, _, reason = raw.partition("#")
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 2 or not reason.strip():
            bad.append(Finding(f"{lang}-waiver-needs-reason", ALLOW_FILE, f"{ALLOW_FILE}:{number}",
                               f"waiver '{line.strip()}' needs `<rule-id> <glob> # <reason>`",
                               "add a specific reason after #, or delete the line"))
            continue
        waivers.append((parts[0], parts[1]))
    return waivers, bad


def waived(rule: str, key: str, waivers: list[tuple[str, str]]) -> bool:
    return any(r == rule and fnmatch.fnmatch(key, glob) for r, glob in waivers)


# ---- projects

def package_json(root: Path, rel: str) -> dict:
    try:
        data = json.loads(read(root, rel))
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def js_runner_known(data: dict) -> bool:
    deps = set(data.get("dependencies", {})) | set(data.get("devDependencies", {}))
    script = str(data.get("scripts", {}).get("test", ""))
    return bool({"vitest", "jest"} & deps) or any(w in script for w in RUNNER_WORDS)


def js_projects(root: Path, files: list[str], lang: str) -> list[Project]:
    found = []
    for rel in files:
        if posixpath.basename(rel) != "package.json" or not js_runner_known(package_json(root, rel)):
            continue
        folder = posixpath.dirname(rel) or "."
        siblings = [posixpath.basename(f) for f in files if posixpath.dirname(f) == posixpath.dirname(rel)]
        has_tsconfig = any(re.fullmatch(r"tsconfig(\.[\w-]+)?\.json", name) for name in siblings)
        if has_tsconfig == (lang == "ts"):
            found.append(Project(folder, lang))
    return found


def manifest_projects(files: list[str], manifest: str, lang: str) -> list[Project]:
    return [Project(posixpath.dirname(f) or ".", lang) for f in files if posixpath.basename(f) == manifest]


def find_projects(root: Path, files: list[str], lang: str) -> list[Project]:
    if lang in ("ts", "js"):
        return js_projects(root, files, lang)
    if lang == "go":
        return manifest_projects(files, "go.mod", lang)
    return [p for p in manifest_projects(files, "pyproject.toml", lang) if "pytest" in read(root, in_dir(p.dir, "pyproject.toml"))]


def owned_files(project: Project, projects: list[Project], files: list[str]) -> list[str]:
    nested = [p.dir for p in projects if p.dir != project.dir and under(p.dir, project.dir)]
    return [f for f in files if under(f, project.dir) and not any(under(f, n) for n in nested)]


def test_files(project: Project, owned: list[str]) -> list[str]:
    pattern = TEST_FILE[project.lang]
    return [f for f in owned if f.endswith(EXTENSIONS[project.lang]) and pattern.search(relative_to(f, project.dir))]


# ---- shuffled tests

def js_shuffle_text(root: Path, project: Project, files: list[str]) -> str:
    names = [f for f in files if posixpath.dirname(f) == (project.dir if project.dir != "." else "")]
    configs = [f for f in names if re.match(r"(vitest|vite|jest)\.(config|workspace)\.", posixpath.basename(f))]
    data = package_json(root, in_dir(project.dir, "package.json"))
    scripts = " ".join(str(v) for v in data.get("scripts", {}).values())
    return "\n".join([read(root, f) for f in configs] + [json.dumps(data.get("jest", {})), scripts])


def js_shuffle(root: Path, project: Project, files: list[str]) -> str | None:
    text = js_shuffle_text(root, project, files)
    if SHUFFLE_CONFIG.search(text) or SHUFFLE_FLAG.search(text):
        return None
    return "test order is not randomized"


def py_shuffle(root: Path, project: Project, _files: list[str]) -> str | None:
    text = read(root, in_dir(project.dir, "pyproject.toml"))
    if "no:randomly" in text:
        return "pytest-randomly is switched off with -p no:randomly"
    if re.search(r"""["']pytest-randomly\b""", text):
        return None
    return "pytest-randomly is not a dependency, so test order is not randomized"


def runs_go_tests(line: str) -> bool:
    return bool(re.search(r"\bgo test\b", line)) and not line.lstrip().startswith("#") and not re.search(r"-shuffle|-list\b", line)


def holds_commands(rel: str) -> bool:
    """A Makefile, a shell script or a CI workflow: files whose `go test` lines are commands, not prose."""
    base = posixpath.basename(rel)
    return base == "Makefile" or base.endswith((".mk", ".sh")) or (rel.startswith((".github/", ".gitlab-ci")) and base.endswith((".yml", ".yaml")))


def go_shuffle_lines(root: Path, files: list[str]) -> list[tuple[str, int]]:
    """Each `go test` line that runs tests with no -shuffle flag, as (file, line number)."""
    found = []
    for rel in files:
        if not holds_commands(rel):
            continue
        text = read(root, rel)
        if re.search(r"GOFLAGS\S*\s*[:=]?\s*\S*-shuffle", text):
            continue
        found += [(rel, n) for n, line in enumerate(text.splitlines(), 1) if runs_go_tests(line)]
    return found


SHUFFLE_FIX = {"ts": "set `sequence: { shuffle: true }` in the vitest config (or pass --sequence.shuffle)",
               "js": "set `sequence: { shuffle: true }` in the vitest config or `randomize: true` in the jest config",
               "py": "add pytest-randomly to the dev dependencies"}


def shuffle_findings(root: Path, lang: str, projects: list[Project], files: list[str]) -> list[Finding]:
    rule = f"{lang}-shuffled-tests"
    if lang == "go":
        return [Finding(rule, ".", f"{rel}:{n}", "go test runs without -shuffle", "add -shuffle=on to the go test command")
                for rel, n in go_shuffle_lines(root, files)]
    check = py_shuffle if lang == "py" else js_shuffle
    out = []
    for project in projects:
        if not test_files(project, owned_files(project, projects, files)):
            continue
        problem = check(root, project, files)
        if problem:
            out.append(Finding(rule, project.dir, project.dir, problem, SHUFFLE_FIX[lang]))
    return out


# ---- property tests

def depends_on(root: Path, project: Project, files: list[str]) -> bool:
    """The property library is declared by the project or a parent folder (JavaScript, Python). Go needs no module for quick."""
    if project.lang == "go":
        return True
    manifest = "package.json" if project.lang in ("ts", "js") else "pyproject.toml"
    folder = project.dir
    while True:
        rel = in_dir(folder, manifest)
        if rel in files and re.search(r"""["']fast-check["']|["']hypothesis\b""", read(root, rel)):
            return True
        if folder == ".":
            return False
        folder = posixpath.dirname(folder) or "."


def core_regexes_ts(root: Path, project: Project, files: list[str]) -> list[str] | None:
    for name in (".dependency-cruiser.cjs", ".dependency-cruiser.js", ".dependency-cruiser.mjs"):
        rel = in_dir(project.dir, name)
        found = re.search(r"""const\s+CORE\s*=\s*["']([^"']+)["']""", read(root, rel)) if rel in files else None
        if found:
            return [found.group(1)]
    return None


def core_modules_py(root: Path, project: Project, files: list[str]) -> list[str] | None:
    rel = in_dir(project.dir, ".importlinter")
    if rel not in files:
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(read(root, rel))
        modules = parser.get("importlinter:contract:cl-core-no-io", "source_modules")
    except (configparser.Error, ValueError):
        return None
    return modules.split() or None


def core_dirs_go(root: Path, project: Project, files: list[str]) -> list[str] | None:
    rel = in_dir(project.dir, ".go-arch-lint.yml")
    if rel not in files:
        return None
    text = read(root, rel)
    core = re.search(r"^\s+core:\s*\{\s*in:\s*\[?\s*([^\s,}\]]+)", text, re.M)
    if not core:
        return None
    workdir = re.search(r"^workdir:\s*(\S+)", text, re.M)
    folder = core.group(1).split("/**")[0].rstrip("/")
    return [posixpath.normpath(posixpath.join(project.dir, workdir.group(1) if workdir else "", folder))]


def imports_core_ts(text: str, rel: str, regexes: list[str]) -> bool:
    if any(re.search(rx, rel) for rx in regexes):
        return True
    for spec in re.findall(r"""(?:from|import|require\()\s*["'](\.{1,2}/[^"']+)["']""", text):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
        if any(re.search(rx, target) or re.search(rx, target + "/") for rx in regexes):
            return True
    return False


def imports_core_py(text: str, rel: str, modules: list[str]) -> bool:
    for module in modules:
        if re.search(rf"^\s*(from|import)\s+{re.escape(module)}([.\s]|$)", text, re.M):
            return True
        parent, _, leaf = module.rpartition(".")
        if parent and re.search(rf"^\s*from\s+{re.escape(parent)}\s+import\s+[^\n]*\b{re.escape(leaf)}\b", text, re.M):
            return True
        if "/" + module.replace(".", "/") + "/" in "/" + rel:
            return True
    return False


def imports_core_go(_text: str, rel: str, folders: list[str]) -> bool:
    return any(under(rel, d) for d in folders)


def core_scope(root: Path, project: Project, files: list[str]):
    """The core folders or modules the project's dependency contract names, and the function that says a test is in them."""
    if project.lang in ("ts", "js"):
        return core_regexes_ts(root, project, files), imports_core_ts
    if project.lang == "py":
        return core_modules_py(root, project, files), imports_core_py
    return core_dirs_go(root, project, files), imports_core_go


def property_problem(root: Path, project: Project, tests: list[str], files: list[str]) -> str | None:
    library = PROPERTY_LIBRARY[project.lang]
    if not depends_on(root, project, files):
        return f"the project does not depend on {library}"
    scope, in_core = core_scope(root, project, files)
    for rel in tests:
        text = read(root, rel)
        local = rel if project.lang == "go" else relative_to(rel, project.dir)
        if PROPERTY_IMPORT[project.lang].search(text) and (scope is None or in_core(text, local, scope)):
            return None
    where = f"a test of the core ({', '.join(scope)})" if scope else "a test file"
    return f"no property test: {where} must import {library}"


def property_findings(root: Path, lang: str, projects: list[Project], files: list[str]) -> list[Finding]:
    out = []
    for project in projects:
        tests = test_files(project, owned_files(project, projects, files))
        problem = property_problem(root, project, tests, files) if tests else None
        if problem:
            out.append(Finding(f"{lang}-property-tests", project.dir, project.dir, problem,
                               "write a property test for a pure core function: state an invariant and let the library generate inputs"))
    return out


def check_static(root: Path, lang: str) -> list[Finding]:
    files = tracked_files(root)
    projects = find_projects(root, files, lang)
    waivers, bad = load_waivers(root, lang)
    found = shuffle_findings(root, lang, projects, files) + property_findings(root, lang, projects, files)
    return [f for f in found if not waived(f.rule, f.key, waivers)] + bad


# ---- changed-line coverage

def default_branch_ref(root: Path) -> str:
    head = git(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD").stdout.strip().replace("refs/remotes/", "")
    for ref in (head, "origin/main", "origin/master"):
        if ref and git(root, "rev-parse", "-q", "--verify", ref).returncode == 0:
            return ref
    raise NotSetUp("no origin/<default branch> ref to compare against (run git fetch)")


def parse_diff(text: str) -> dict[str, set[int]]:
    changed: dict[str, set[int]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
            continue
        hunk = HUNK.match(line)
        if hunk and current:
            start, count = int(hunk.group(1)), int(hunk.group(2) or 1)
            changed.setdefault(current, set()).update(range(start, start + count))
    return changed


def changed_lines(root: Path) -> dict[str, set[int]]:
    """Lines added or changed since the merge base with origin/<default>, in committed, staged, unstaged and new files."""
    base = default_branch_ref(root)
    fork = git(root, "merge-base", base, "HEAD").stdout.strip() or base
    changed = parse_diff(git(root, "diff", "-U0", "--no-color", "--no-ext-diff", "--diff-filter=AMR", fork).stdout)
    for rel in git(root, "ls-files", "-z", "--others", "--exclude-standard").stdout.split("\0"):
        if rel and (root / rel).is_file():
            changed[rel] = set(range(1, len(read(root, rel).splitlines()) + 1))
    return changed


def is_source(rel: str, lang: str) -> bool:
    parts = rel.split("/")
    return (rel.endswith(EXTENSIONS[lang]) and not NON_SOURCE_DIRS & set(parts[:-1])
            and not TEST_FILE[lang].search(rel) and not GENERATED.search(rel))


def is_code_line(text: str) -> bool:
    stripped = text.strip()
    return bool(stripped) and not stripped.startswith(("//", "#", "/*", "*", "*/"))


def merge_lines(into: dict[str, dict[int, bool]], rel: str, lines: dict[int, bool]) -> None:
    target = into.setdefault(rel, {})
    for number, hit in lines.items():
        target[number] = target.get(number, False) or hit


def under_root(path: str, base: Path, root: Path) -> str | None:
    full = Path(path) if os.path.isabs(path) else base / path
    try:
        return full.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


def load_istanbul(path: Path, root: Path, into: dict[str, dict[int, bool]]) -> None:
    for name, entry in json.loads(path.read_text()).items():
        rel = under_root(entry.get("path", name), root, root)
        if rel is None:
            continue
        lines: dict[int, bool] = {}
        for sid, loc in entry.get("statementMap", {}).items():
            number = loc["start"]["line"]
            lines[number] = lines.get(number, False) or entry["s"].get(sid, 0) > 0
        merge_lines(into, rel, lines)


def cobertura_file(cls: ET.Element, sources: list[str], base: Path, root: Path) -> str | None:
    name = cls.get("filename", "")
    candidates = [under_root(posixpath.join(src, name), base, root) for src in sources]
    return next((c for c in candidates if c and (root / c).is_file()), None)


def load_cobertura(path: Path, root: Path, into: dict[str, dict[int, bool]]) -> None:
    tree = ET.parse(path).getroot()
    sources = [s.text for s in tree.iter("source") if s.text] or ["."]
    for cls in tree.iter("class"):
        rel = cobertura_file(cls, sources, path.parent, root)
        if rel:
            merge_lines(into, rel, {int(n.get("number")): int(n.get("hits", 0)) > 0 for n in cls.iter("line")})


def go_modules(root: Path) -> dict[str, str]:
    """Module path -> folder (relative to ROOT) for every tracked go.mod."""
    found = {}
    for rel in tracked_files(root):
        if posixpath.basename(rel) == "go.mod":
            match = re.search(r"^module\s+(\S+)", read(root, rel), re.M)
            if match:
                found[match.group(1)] = posixpath.dirname(rel) or "."
    return found


def go_file(name: str, modules: dict[str, str]) -> str | None:
    best = max((m for m in modules if name.startswith(m + "/")), key=len, default=None)
    if best is None:
        return None
    return posixpath.normpath(posixpath.join(modules[best], name[len(best) + 1:]))


def load_gocover(path: Path, root: Path, into: dict[str, dict[int, bool]]) -> None:
    modules = go_modules(root)
    for line in path.read_text().splitlines()[1:]:
        match = re.match(r"(.+):(\d+)\.\d+,(\d+)\.\d+ \d+ (\d+)$", line)
        rel = go_file(match.group(1), modules) if match else None
        if rel:
            hit = int(match.group(4)) > 0
            merge_lines(into, rel, {n: hit for n in range(int(match.group(2)), int(match.group(3)) + 1)})


LOADERS = {"coverage-final.json": load_istanbul, "coverage.xml": load_cobertura, "coverage.out": load_gocover, "cover.out": load_gocover}


def report_paths(root: Path, lang: str) -> list[Path]:
    found = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        found += [Path(folder) / n for n in names if n in REPORT_NAMES[lang]]
    return sorted(found)


def load_reports(root: Path, lang: str) -> dict[str, dict[int, bool]]:
    covered: dict[str, dict[int, bool]] = {}
    for path in report_paths(root, lang):
        LOADERS[path.name](path, root, covered)
    return covered


def ranges(numbers: list[int]) -> str:
    out, start = [], None
    for index, number in enumerate(numbers):
        start = number if start is None else start
        if index + 1 == len(numbers) or numbers[index + 1] != number + 1:
            out.append(str(start) if start == number else f"{start}-{number}")
            start = None
    return ",".join(out)


def measure(root: Path, changed: dict[str, set[int]], covered: dict[str, dict[int, bool]]) -> tuple[int, int, dict[str, list[int]]]:
    """(lines run, lines instrumented, uncovered lines per file) over the changed lines the report instruments."""
    total = run = 0
    missed: dict[str, list[int]] = {}
    for rel, numbers in sorted(changed.items()):
        report = covered.get(rel)
        if report is None:
            continue
        source = read(root, rel).splitlines()
        for number in sorted(n for n in numbers if n in report and 0 < n <= len(source) and is_code_line(source[n - 1])):
            total += 1
            if report[number]:
                run += 1
            else:
                missed.setdefault(rel, []).append(number)
    return run, total, missed


def coverage_finding(lang: str, counts: tuple[int, int], missed: dict[str, list[int]], minimum: int) -> Finding:
    run, total = counts
    worst = max(missed, key=lambda rel: len(missed[rel]))
    detail = "; ".join(f"{rel}:{ranges(nums)}" for rel, nums in list(missed.items())[:5])
    message = f"{run * 100 // total}% of {total} changed lines are covered, the minimum is {minimum}% (not run: {detail})"
    return Finding(f"{lang}-changed-line-coverage", worst, worst, message, "write tests that run the uncovered lines")


NO_REPORT_FIX = ("make the test command write it: vitest coverage reporter json, jest --coverage, "
                 "pytest --cov-report=xml, go test -coverprofile=coverage.out")


def check_coverage(root: Path, lang: str) -> list[Finding]:
    waivers, bad = load_waivers(root, lang)
    rule = f"{lang}-changed-line-coverage"
    changed = {rel: n for rel, n in changed_lines(root).items() if is_source(rel, lang) and not waived(rule, rel, waivers)}
    if not changed:
        return bad
    covered = load_reports(root, lang)
    if not covered:
        names = " or ".join(REPORT_NAMES[lang])
        return [Finding(rule, ".", ".", f"no coverage report ({names}) was found, so changed lines cannot be measured", NO_REPORT_FIX)] + bad
    minimum = int(os.environ.get("TEST_STRENGTH_CHANGED_MIN", DEFAULT_MIN_PERCENT))
    run, total, missed = measure(root, changed, covered)
    if total and run * 100 < minimum * total:
        return [coverage_finding(lang, (run, total), missed, minimum)] + bad
    return bad


def reset_reports(root: Path, lang: str) -> list[Finding]:
    for path in report_paths(root, lang):
        path.unlink()
    return []


STEPS = {"static": check_static, "coverage": check_coverage, "reset": reset_reports}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in EXTENSIONS or argv[1] not in STEPS:
        sys.stderr.write("usage: test-strength-check.py ts|js|py|go static|reset|coverage [ROOT]\n")
        return 2
    root = Path(argv[2] if len(argv) > 2 else ".").resolve()
    try:
        found = STEPS[argv[1]](root, argv[0])
    except NotSetUp as err:
        sys.stderr.write(f"test-strength-check: not set up: {err}\n")
        return 2
    for finding in found:
        sys.stdout.write(render(finding) + "\n")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
