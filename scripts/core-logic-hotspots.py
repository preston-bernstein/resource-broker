#!/usr/bin/env python3
"""Hotspot report for the core-logic pack, rule cl-hotspots: files that change often AND are complex.

    core-logic-hotspots.py [ROOT] [--days 90] [--top 10]

Score is churn times complexity. Churn is how many commits touched the file in the last DAYS days. Complexity is the
highest cyclomatic number of any function in it, from lizard. Pick refactors from the top of the list.

Report only: exit 0 even when the list is long. Exit 2 when ROOT is not a git repo.

When lizard is not installed the report ranks by churn alone and says so on stderr. Standard library only.
"""
import argparse
import csv
import io
import shutil
import subprocess
import sys
from collections import Counter

CHUNK = 200  # files per lizard call, to stay under the argument length limit


def git(root, *args):
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True)


def churn_by_file(root, days):
    """Commits per file over the window, for files that still exist."""
    log = git(root, "log", f"--since={days}.days", "--name-only", "--pretty=format:").stdout
    counts = Counter(line for line in log.splitlines() if line.strip())
    tracked = set(git(root, "ls-files").stdout.splitlines())
    return {name: n for name, n in counts.items() if name in tracked}


def max_complexity(root, files):
    """Highest cyclomatic number per file. Files lizard does not read are missing from the result."""
    worst = {}
    for start in range(0, len(files), CHUNK):
        out = subprocess.run(["lizard", "--csv", *files[start:start + CHUNK]], cwd=root, capture_output=True, text=True).stdout
        for row in csv.reader(io.StringIO(out)):
            if len(row) >= 7 and row[1].isdigit():
                worst[row[6]] = max(worst.get(row[6], 0), int(row[1]))
    return worst


def rank(churn, complexity):
    """Rows of (score, churn, complexity or None, file), highest score first."""
    rows = [(n * (complexity.get(name) or 1), n, complexity.get(name), name) for name, n in churn.items()]
    return sorted(rows, key=lambda row: (-row[0], -row[1], row[3]))


def report(rows):
    print(f"{'score':>6} {'churn':>6} {'ccn':>4}  file")
    for score, churn, ccn, name in rows:
        print(f"{score:>6} {churn:>6} {'-' if ccn is None else ccn:>4}  {name}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", nargs="?", default=".")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--top", type=int, default=10)
    args = ap.parse_args(argv)
    if git(args.root, "rev-parse", "--is-inside-work-tree").returncode != 0:
        print(f"core-logic-hotspots: not a git repo: {args.root}", file=sys.stderr)
        return 2
    churn = churn_by_file(args.root, args.days)
    complexity = {}
    if shutil.which("lizard"):
        complexity = max_complexity(args.root, sorted(churn))
    else:
        print("core-logic-hotspots: lizard not found; ranking by churn only", file=sys.stderr)
    report(rank(churn, complexity)[: args.top])
    return 0


if __name__ == "__main__":
    sys.exit(main())
