#!/usr/bin/env python3
"""Mutation tests on changed code only, for the core-logic pack, rule cl-mutation-changed.

    core-logic-mutation.py [ROOT] [--base REF]

Takes the source files that differ from REF (default: the merge-base with origin/main, else HEAD~1), skips tests and
config files, and mutates just those files with the project's own tool. A file counts only when its project has the
language's manifest (package.json, pyproject.toml, go.mod). Added and modified files count; a file moved with at least
90% of its lines unchanged is not changed code (git diff -M90% --diff-filter=AM), so a move-only commit has nothing
to mutate:
    TS/JS  Stryker (--mutate <files> --incremental)   needs stryker.config.json or stryker.conf.json (the typescript pack ships one)
    Python mutmut (run <module>.*)                    needs [tool.mutmut] (the python-uv pack ships one)
    Go     go-mutesting <files>
A project passes when its mutation score is at least CORE_LOGIC_MUTATION_MIN percent (default 80).
Exit codes: 0 pass or nothing changed, 1 a score under the floor or a project without a mutation config, 2 not a git
repo, 127 a tool is missing (every tool is checked before any run). Standard library only.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

LANGS = {".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js", ".ts": "js", ".tsx": "js", ".py": "py", ".go": "go"}
MANIFEST = {"js": "package.json", "py": "pyproject.toml", "go": "go.mod"}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "testdata", "e2e"}
TEST_NAME = re.compile(r"(\.(test|spec)\.[cm]?[jt]sx?$)|(^test_.*\.py$)|(_test\.(py|go)$)|(^conftest\.py$)|(\.d\.ts$)")
# Tool config is not logic: vitest.config.ts, stryker.conf.json, .dependency-cruiser.cjs, eslint.config.mjs.
CONFIG_NAME = re.compile(r"(\.(config|conf)\.[cm]?[jt]s$)|(^\.?(stryker|dependency-cruiser)[.\w-]*\.[cm]?[jt]s$)|(^\.eslintrc\.[cm]?js$)")
STRYKER_CONFIGS = ["stryker.config.json", "stryker.config.mjs", "stryker.config.js", "stryker.config.cjs", "stryker.conf.json",
                   "stryker.conf.mjs", "stryker.conf.js", "stryker.conf.cjs", ".stryker.conf.json"]
STRYKER_HINT = ("If the project's vitest config uses `projects`, point Stryker at one workspace: put stryker.conf.json in that "
                "workspace's package (next to its package.json) or set vitest.configFile in it.")


def run(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def is_git_repo(root):
    return run(["git", "rev-parse", "--is-inside-work-tree"], root).returncode == 0


def default_base(root):
    base = run(["git", "merge-base", "HEAD", "origin/main"], root)
    return base.stdout.strip() if base.returncode == 0 else "HEAD~1"


def is_source(path):
    parts = Path(path).parts
    return Path(path).suffix in LANGS and not TEST_NAME.search(parts[-1]) and not CONFIG_NAME.search(parts[-1]) and not TEST_DIRS.intersection(parts[:-1])


def changed_sources(root, base):
    diff = run(["git", "diff", "-M90%", "--name-only", "--diff-filter=AM", base], root)
    if diff.returncode != 0:
        raise SystemExit(f"core-logic-mutation: cannot diff against {base}: {diff.stderr.strip()}")
    return [p for p in diff.stdout.splitlines() if is_source(p)]


def project_of(root, path, lang):
    """The nearest folder at or above the file that holds the language's manifest; None when none does."""
    folder = Path(path).parent
    while True:
        if (root / folder / MANIFEST[lang]).is_file():
            return folder
        if folder == Path("."):
            return None
        folder = folder.parent


def group_by_project(root, paths):
    groups = defaultdict(list)
    for path in paths:
        lang = LANGS[Path(path).suffix]
        folder = project_of(root, path, lang)
        if folder is None:
            continue
        groups[(lang, folder)].append(str(Path(path).relative_to(folder)))
    return groups


def tool(project, name):
    for local in (project / "node_modules" / ".bin" / name, project / ".venv" / "bin" / name):
        if local.is_file():
            return str(local)
    return shutil.which(name)


def has_config(project, lang):
    if lang == "js":
        return any((project / name).is_file() for name in STRYKER_CONFIGS)
    if lang == "py":
        return any(f.is_file() and "mutmut" in f.read_text() for f in (project / "pyproject.toml", project / "setup.cfg"))
    return True


def module_name(path):
    parts = list(Path(path).with_suffix("").parts)
    if parts[0] == "src":
        parts = parts[1:]
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def score_of(killed, missed):
    return 100.0 if killed + missed == 0 else 100.0 * killed / (killed + missed)


class MutationRunFailed(Exception):
    pass


STRYKER_REPORT = Path("reports") / "mutation" / "mutation.json"


def stryker_score(project, output):
    path = project / STRYKER_REPORT
    if not path.is_file():
        raise MutationRunFailed(f"Stryker wrote no report. Its output:\n{output}\n{STRYKER_HINT}")
    report = json.loads(path.read_text())
    status = [m["status"] for f in report["files"].values() for m in f["mutants"]]
    return score_of(sum(s in ("Killed", "Timeout") for s in status), sum(s in ("Survived", "NoCoverage") for s in status))


def mutmut_score(project, modules, binary):
    out = run([binary, "results", "--all", "true"], project).stdout
    killed = missed = 0
    for line in out.splitlines():
        name, _, status = line.strip().partition(": ")
        if not any(name.startswith(m + ".") for m in modules):
            continue
        killed += status in ("killed", "timeout")
        missed += status in ("survived", "no tests")
    return score_of(killed, missed)


def go_score(output):
    match = re.search(r"mutation score is ([0-9.]+) .*total is (\d+)", output)
    if not match:
        raise SystemExit("core-logic-mutation: go-mutesting printed no score:\n" + output)
    return 100.0 if match.group(2) == "0" else float(match.group(1)) * 100


def mutate(lang, project, files, binary):
    """Run the tool on the files; return (output, score in percent)."""
    if lang == "js":
        (project / STRYKER_REPORT).unlink(missing_ok=True)  # a stale report must not pass for this run
        done = run([binary, "run", "--mutate", ",".join(files), "--incremental", "--reporters", "clear-text,json"], project)
        output = done.stdout + done.stderr
        return output, stryker_score(project, output)
    if lang == "py":
        modules = [module_name(f) for f in files]
        done = run([binary, "run", *[m + ".*" for m in modules]], project)
        return "mutating " + " ".join(modules) + "\n" + done.stdout, mutmut_score(project, modules, binary)
    done = run([binary, *files], project)
    return done.stdout + done.stderr, go_score(done.stdout)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--base")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if not is_git_repo(root):
        print(f"core-logic-mutation: not a git repo: {args.root}", file=sys.stderr)
        return 2
    groups = group_by_project(root, changed_sources(root, args.base or default_base(root)))
    if not groups:
        print("core-logic-mutation: no changed source files")
        return 0
    floor = float(os.environ.get("CORE_LOGIC_MUTATION_MIN", "80"))
    binaries, status = {}, 0
    for (lang, folder), _files in sorted(groups.items()):
        project = root / folder
        if not has_config(project, lang):
            print(f"core-logic-mutation: {folder}: no Stryker config or [tool.mutmut] section; copy the typescript or python-uv pack's template", file=sys.stderr)
            status = 1
            continue
        name = {"js": "stryker", "py": "mutmut", "go": "go-mutesting"}[lang]
        binaries[(lang, folder)] = tool(project, name)
        if not binaries[(lang, folder)]:
            print(f"core-logic-mutation: missing tool: {name} for {folder} (the runner never skips a step)", file=sys.stderr)
            return 127
    for (lang, folder), binary in sorted(binaries.items()):
        files = groups[(lang, folder)]
        try:
            output, score = mutate(lang, root / folder, files, binary)
        except MutationRunFailed as failure:
            print(f"core-logic-mutation: {folder}: {failure}", file=sys.stderr)
            status = 1
            continue
        print(output)
        print(f"core-logic-mutation: {folder}: {len(files)} changed file(s), mutation score {score:.1f} (floor {floor:.0f})")
        if score < floor:
            print(f"cl-mutation-changed {folder} mutation score {score:.1f} is under {floor:.0f}; fix: kill the surviving mutants", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
