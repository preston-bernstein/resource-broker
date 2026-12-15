#!/usr/bin/env python3
"""Check the files that make a repo governable, offline. Pack: repo-governance.

    repo-governance-check.py [ROOT]

Standard library only. Reads `git ls-files`, so untracked and ignored files are never judged. Prints one finding per
line as `<rule-id> <path> <message>; <fix hint>`. Exit 0 clean, 1 findings, 2 not a git repo.

Rules:


  * rg-security-policy: SECURITY.md (root, .github/ or docs/) names a way to report a vulnerability: a URL or an
    email address.

  * rg-codeowners: CODEOWNERS (.github/, root or docs/) has at least one owner line, and every tracked file under a
    `high:` glob of .github/risk-zones.yaml has an owner (last matching line wins, as on GitHub). No risk-zones
    file, or no `high:` list in it: that part is skipped with a note on stderr.

  * rg-dependency-update-tool: a Renovate or Dependabot config is tracked. Presence only; the age of the releases it
    takes is sc-cooldown-updater in the supply-chain pack.

  * rg-license-file: a LICENSE file sits at the root, unless `.repo-governance-config` says `visibility: private`.

  * rg-binary-artifacts: no tracked executable, library, class, jar, wheel or archive. Found by extension, and by
    the first bytes (ELF, Mach-O, PE, Java class) whatever the name.

  * rg-waivers-need-reason: waivers go in `.repo-governance-allow` as `rg-binary-artifacts <glob> # <reason>`. Only
    binaries can be waived. A line with no reason, or for another rule, is a finding and waives nothing.

Not here, because they need the GitHub API: branch protection, required reviews and checks, signed releases. The
weekly Scorecard CronJob in home-infra reports those.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from pathlib import Path

CONFIG_FILE = ".repo-governance-config"
ALLOW_FILE = ".repo-governance-allow"
ZONES_FILE = ".github/risk-zones.yaml"
WAIVABLE = "rg-binary-artifacts"
SECURITY_PLACES = ("SECURITY.md", ".github/SECURITY.md", "docs/SECURITY.md")
CODEOWNERS_PLACES = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
UPDATER_FILES = ("renovate.json", "renovate.json5", ".renovaterc", ".renovaterc.json", ".github/renovate.json",
                 ".github/renovate.json5", ".github/dependabot.yml", ".github/dependabot.yaml")
LICENSE_NAMES = ("LICENSE", "LICENSE.md", "LICENSE.txt", "LICENCE", "LICENCE.md", "LICENCE.txt", "COPYING",
                 "COPYING.md", "COPYING.txt", "UNLICENSE", "UNLICENSE.md", "UNLICENSE.txt")
CHANNEL = re.compile(r"https?://\S+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
BINARY_SUFFIXES = (".jar", ".war", ".ear", ".class", ".so", ".dll", ".dylib", ".exe", ".pyc", ".pyo", ".pyd", ".o",
                   ".a", ".lib", ".whl", ".egg", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz", ".zip", ".7z",
                   ".rar", ".node")
MAGIC_PREFIXES = (b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
                  b"\xca\xfe\xba\xbe")
ALLOW_LINE = re.compile(r"^(\S+)\s+(\S+)\s*(?:#\s*(.*))?$")


def finding(rule: str, path: str, message: str, hint: str) -> tuple[str, str, str]:
    return (rule, path, f"{message}; fix: {hint}")


def tracked_files(root: Path) -> list[str] | None:
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return [n for n in out.stdout.decode("utf-8", "replace").split("\0") if n]


def first_tracked(places: tuple[str, ...], files: set[str]) -> str | None:
    return next((p for p in places if p in files), None)


# ---------------------------------------------------------------- security policy

def security_findings(root: Path, files: set[str]) -> list[tuple[str, str, str]]:
    hint = "add SECURITY.md with a private reporting link, such as the repo's /security/advisories/new page"
    path = first_tracked(SECURITY_PLACES, files)
    if path is None:
        return [finding("rg-security-policy", "SECURITY.md", "no security policy is tracked", hint)]
    if not CHANNEL.search((root / path).read_text(errors="replace")):
        return [finding("rg-security-policy", path, "the policy names no way to report a vulnerability", hint)]
    return []


# ---------------------------------------------------------------- update tool and license

def updater_findings(files: set[str]) -> list[tuple[str, str, str]]:
    if first_tracked(UPDATER_FILES, files):
        return []
    return [finding("rg-dependency-update-tool", "renovate.json", "no Renovate or Dependabot config is tracked",
                    "add renovate.json (or .github/dependabot.yml) so dependencies update by PR")]


def read_visibility(root: Path) -> tuple[str | None, str | None]:
    """Return (visibility, error) from the config file. No file means the default: license required."""
    path = root / CONFIG_FILE
    if not path.is_file():
        return None, None
    for raw in path.read_text(errors="replace").splitlines():
        line = re.sub(r"\s+#.*$", "", raw).strip()
        match = re.fullmatch(r"visibility:\s*(\S+)", line)
        if match and match.group(1) in ("private", "public"):
            return match.group(1), None
        if line and not line.startswith("#"):
            return None, f"cannot read '{line}' (expected `visibility: private` or `visibility: public`)"
    return None, "has no `visibility:` line (use `visibility: private` or `visibility: public`)"


def license_findings(root: Path, files: set[str]) -> list[tuple[str, str, str]]:
    visibility, error = read_visibility(root)
    if error:
        return [finding("rg-license-file", CONFIG_FILE, error, f"correct {CONFIG_FILE}")]
    if visibility == "private" or any(name in files for name in LICENSE_NAMES):
        return []
    return [finding("rg-license-file", "LICENSE", "no LICENSE file at the root",
                    f"add a LICENSE file, or set `visibility: private` in {CONFIG_FILE} if the repo is private")]


# ---------------------------------------------------------------- codeowners

def parse_high_zones(text: str) -> list[str]:
    globs: list[str] = []
    in_high = False
    for raw in text.splitlines():
        line = re.sub(r"\s+#.*$", "", raw).rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        head = re.fullmatch(r"(\w+):", line)
        if head and not line.startswith(" "):
            in_high = head.group(1) == "high"
            continue
        item = re.fullmatch(r"\s+-\s+(\"[^\"]+\"|'[^']+'|\S+)", line)
        if in_high and item:
            globs.append(item.group(1).strip("\"'"))
    return globs


def glob_body(body: str) -> str:
    """The regex for a gitignore-like glob body (no leading or trailing slash); `**` crosses slashes, `*` does not."""
    out, i = "", 0
    while i < len(body):
        if body.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif body.startswith("**", i):
            out, i = out + ".*", i + 2
        elif body[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif body[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(body[i]), i + 1
    return out


def glob_regex(glob: str) -> re.Pattern:
    """A risk-zones glob as a regex. A folder or `dir/*` covers everything below it (the stricter reading)."""
    body = glob.strip("/")
    anchored = glob.startswith("/") or "/" in body
    return re.compile(("" if anchored else "(?:.*/)?") + glob_body(body) + "(?:/.*)?")


def owner_pattern(pattern: str) -> re.Pattern:
    """A CODEOWNERS pattern as a regex. As on GitHub, `docs/*` matches files directly in docs, not nested ones."""
    body = pattern.strip("/")
    anchored = pattern.startswith("/") or "/" in body
    shallow = "/" in body and body.endswith("/*") and not body.endswith("**")
    return re.compile(("" if anchored else "(?:.*/)?") + glob_body(body) + ("" if shallow else "(?:/.*)?"))


def parse_codeowners(text: str) -> list[tuple[re.Pattern, bool]]:
    """(pattern, has_owner) per line, in file order."""
    rules = []
    for raw in text.splitlines():
        parts = re.sub(r"(^|\s)#.*$", "", raw).split()
        if parts:
            rules.append((owner_pattern(parts[0]), len(parts) > 1))
    return rules


def has_owner(path: str, rules: list[tuple[re.Pattern, bool]]) -> bool:
    for pattern, owned in reversed(rules):
        if pattern.fullmatch(path):
            return owned
    return False


def codeowners_findings(root: Path, files: set[str]) -> list[tuple[str, str, str]]:
    hint = "add `* @owner` or one line per high-risk path to CODEOWNERS"
    path = first_tracked(CODEOWNERS_PLACES, files)
    if path is None:
        return [finding("rg-codeowners", "CODEOWNERS", "no CODEOWNERS file is tracked", hint)]
    rules = parse_codeowners((root / path).read_text(errors="replace"))
    if not any(owned for _, owned in rules):
        return [finding("rg-codeowners", path, "CODEOWNERS has no line with an owner", hint)]
    return zone_findings(root, files, path, rules)


def zone_findings(root: Path, files: set[str], path: str, rules: list[tuple[re.Pattern, bool]]) -> list[tuple[str, str, str]]:
    if ZONES_FILE not in files:
        print(f"rg-codeowners: {ZONES_FILE} is absent; skipped the high-risk coverage check", file=sys.stderr)
        return []
    globs = parse_high_zones((root / ZONES_FILE).read_text(errors="replace"))
    if not globs:
        print(f"rg-codeowners: {ZONES_FILE} lists no high zone; skipped the high-risk coverage check", file=sys.stderr)
        return []
    found = []
    for glob in globs:
        regex = glob_regex(glob)
        bare = [f for f in sorted(files) if regex.fullmatch(f) and not has_owner(f, rules)]
        if bare:
            found.append(finding("rg-codeowners", path, f"high-risk glob '{glob}' has files with no owner, such as {bare[0]}",
                                 f"add a CODEOWNERS line that covers {glob}"))
    return found


# ---------------------------------------------------------------- binaries and waivers

def load_waivers(root: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
    """Return (rule, glob) waivers that are valid, and a finding for each line that is not."""
    path = root / ALLOW_FILE
    if not path.is_file():
        return [], []
    waivers: list[tuple[str, str]] = []
    problems: list[tuple[str, str, str]] = []
    for number, raw in enumerate(path.read_text(errors="replace").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = ALLOW_LINE.match(line)
        hint = f"write `{WAIVABLE} <path-glob> # <reason>`"
        if not match or not (match.group(3) or "").strip():
            problems.append(finding("rg-waivers-need-reason", f"{ALLOW_FILE}:{number}", "the waiver has no reason", hint))
        elif match.group(1) != WAIVABLE:
            problems.append(finding("rg-waivers-need-reason", f"{ALLOW_FILE}:{number}",
                                    f"only {WAIVABLE} can be waived, not {match.group(1)}", hint))
        else:
            waivers.append((match.group(1), match.group(2)))
    return waivers, problems


def waived(path: str, waivers: list[tuple[str, str]]) -> bool:
    return any(fnmatch.fnmatch(path, glob) or path.startswith(glob.rstrip("/") + "/") for _, glob in waivers)


def is_executable_bytes(head: bytes) -> bool:
    if head.startswith(MAGIC_PREFIXES):
        return True
    return head.startswith(b"MZ") and b"\x00" in head


def is_binary(root: Path, path: str) -> bool:
    if path.lower().endswith(BINARY_SUFFIXES):
        return True
    full = root / path
    if full.is_symlink() or not full.is_file():
        return False
    with full.open("rb") as handle:
        return is_executable_bytes(handle.read(512))


def binary_findings(root: Path, files: list[str], waivers: list[tuple[str, str]]) -> list[tuple[str, str, str]]:
    return [finding("rg-binary-artifacts", f, "a binary file is tracked",
                    f"delete it and build or download it in CI, or waive it in {ALLOW_FILE} with a reason")
            for f in files if not waived(f, waivers) and is_binary(root, f)]


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".")
    files = tracked_files(root)
    if files is None:
        print(f"repo-governance-check: {root} is not a git repo (or git is missing)", file=sys.stderr)
        return 2
    tracked = set(files)
    waivers, problems = load_waivers(root)
    results = (security_findings(root, tracked) + codeowners_findings(root, tracked) + updater_findings(tracked)
               + license_findings(root, tracked) + binary_findings(root, files, waivers) + problems)
    for rule, path, message in sorted(results):
        print(f"{rule} {path} {message}")
    return 1 if results else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
