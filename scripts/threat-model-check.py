#!/usr/bin/env python3
"""Audit a repo's threat model. Pack: repo-governance (rules rg-threat-model, rg-threat-model-llm, rg-threat-model-fresh).

    threat-model-check.py [ROOT] [--today YYYY-MM-DD]

Reads ROOT/docs/threat-model.md. Exit 0 when clean, 1 with one line per failure:
`<rule-id> <path> <what>; fix: <hint>`. Offline. The freshness rule runs `git log`; it is skipped (said on stderr) when ROOT has
no .github/risk-zones.yaml `high:` list or no git history.

rg-threat-model       The file has the headings Assets, Entry points (trust boundaries), Threats and Mitigations, and a
                        `reviewed: YYYY-MM-DD` line (front matter or body) that is not future and not over 180 days old.
                        Each threat is a line that starts with an id (`T1`, `T2`, ...) in the Threats section. Each id
                        appears in Mitigations as `T1 mitigated: <text with a `path` that exists>`,
                        `T1 accepted risk: <reason>` or `T1 open: <reason>`. An id there that is not a threat fails.

rg-threat-model-llm   A repo with an LLM or agent signal (list below) has a heading with "LLM" and "agent" whose section
                        names OWASP, 2026, prompt injection, sensitive information disclosure, excessive agency, and the
                        lethal trifecta with its three legs (private data, untrusted content, external communication).

rg-threat-model-fresh `reviewed:` is at most 90 days before the newest commit, among the last 30, that touched a high-zone
                        file. Risk zones are the `high:` globs of .github/risk-zones.yaml.

LLM signals (a hit in a tracked file outside docs/, tests/ and *.md):
  a python import or a JS import/require of openai, anthropic, @anthropic-ai/*, litellm, langfuse, ollama, opencode,
  langchain*, langgraph, llama_index, google.generativeai, claude_agent_sdk; a manifest dependency with one of those
  names or `llm`, `agent`, `agents`; the host api.openai.com, api.anthropic.com, openrouter.ai or
  generativelanguage.googleapis.com; an Ollama broker port (:11434 to :11437); the word opencode, litellm or langfuse.

These rules take no waiver: fix the model. (rg-waivers-need-reason: only binaries can be waived.)
"""
from __future__ import annotations

import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

MODEL = "docs/threat-model.md"
ZONES = ".github/risk-zones.yaml"
MAX_AGE_DAYS = 180
MAX_GAP_DAYS = 90
COMMITS = 30
REQUIRED = {"Assets": "assets", "Entry points / trust boundaries": "entry point", "Threats": "threats",
            "Mitigations": "mitigations"}
STATUSES = ("mitigated:", "accepted risk:", "open:")
LLM_TERMS = ["owasp", "2026", "prompt injection", "sensitive information disclosure", "excessive agency",
             "lethal trifecta", "private data", "untrusted content", "external communication"]
LLM_NAMES = r"openai|anthropic|litellm|langfuse|ollama|opencode|langchain[\w-]*|langgraph|llama_index|google\.generativeai|claude_agent_sdk"
LLM_PATTERNS = [re.compile(p, re.I | re.M) for p in (
    rf"^\s*(?:import|from)\s+(?:{LLM_NAMES})\b",
    rf"""(?:from|import|require\()\s*\(?\s*['"](?:{LLM_NAMES}|@anthropic-ai/[\w-]+|@langchain/\S+)['"]""",
    r"""^\s*["']?(?:openai|anthropic|litellm|langfuse|ollama|llm|agents?|langchain[\w-]*|langgraph|claude-agent-sdk)["']?\s*(?:==|>=|~=|:\s*["'][\^~]?\d)""",
    r"\b(?:api\.openai\.com|api\.anthropic\.com|openrouter\.ai|generativelanguage\.googleapis\.com)\b",
    r":1143[4-7]\b",
    r"\b(?:opencode|litellm|langfuse)\b")]
TEXT_EXT = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".toml", ".txt", ".json", ".yaml", ".yml", ".sh", ".bash",
            ".tf", ".cfg", ".ini", ".env", ".conf", ""}
SKIP_PARTS = {"docs", "tests", "test", "node_modules", "vendor", ".git", "dist", "build", "__pycache__"}
MAX_BYTES = 512 * 1024
THREAT_LINE = re.compile(r"^\s*(?:[-*]\s+|\|\s*)?\**(T\d+)\b")


def finding(rule: str, message: str, hint: str) -> str:
    return f"{rule} {MODEL} {message}; fix: {hint}"


def sections(text: str) -> dict[str, str]:
    """Heading text (lowercase) to the body under it, up to the next heading of any level."""
    out: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        head = re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if head:
            current = head.group(1).lower()
            out.setdefault(current, [])
        elif current is not None:
            out[current].append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def find_section(secs: dict[str, str], token: str) -> str | None:
    return next((body for name, body in secs.items() if token in name), None)


def reviewed_date(text: str) -> date | None:
    found = re.search(r"^reviewed:\s*[\"']?(\d{4}-\d{2}-\d{2})", text, re.M)
    try:
        return date.fromisoformat(found.group(1)) if found else None
    except ValueError:
        return None


def structure_findings(secs: dict[str, str]) -> list[str]:
    hint = "copy the headings from templates/threat-model.example.md"
    return [finding("rg-threat-model", f"missing heading: {label}", hint)
            for label, token in REQUIRED.items() if find_section(secs, token) is None]


def age_findings(text: str, today: date) -> list[str]:
    hint = "re-read the code, update the model, then set `reviewed: YYYY-MM-DD` to today"
    reviewed = reviewed_date(text)
    if reviewed is None:
        return [finding("rg-threat-model", "no `reviewed: YYYY-MM-DD` line", hint)]
    if reviewed > today:
        return [finding("rg-threat-model", f"reviewed date {reviewed} is in the future", hint)]
    if today - reviewed > timedelta(days=MAX_AGE_DAYS):
        return [finding("rg-threat-model", f"reviewed {reviewed} is over {MAX_AGE_DAYS} days old", hint)]
    return []


def path_exists(root: Path, token: str) -> bool:
    token = token.split("::")[0].split("#")[0].strip()
    if not token:
        return False
    if any(c in token for c in "*?["):
        return next(root.glob(token), None) is not None
    return (root / token).exists()


def is_repo_relative(token: str) -> bool:
    """False for a route glob (`/api/*`), a URL or a home path: those name no file in the repo, so they are not checked."""
    return not (token.startswith(("/", "~", "\\")) or "://" in token or re.match(r"[A-Za-z]:", token))


def backticked_paths(text: str) -> list[str]:
    return [t for t in re.findall(r"`([^`]+)`", text)
            if is_repo_relative(t) and ("/" in t or re.search(r"\.\w{1,6}(?:::|#|$)", t))]


def status_problem(root: Path, status: str, rest: str) -> str | None:
    """None when the text after the status word is enough, else why it is not."""
    if status != "mitigated:":
        return None if len(rest.strip()) >= 15 else f"`{status}` needs a reason of at least 15 characters"
    paths = backticked_paths(rest)
    if not paths:
        return "`mitigated:` cites no `path` in backticks"
    if not any(path_exists(root, p) for p in paths):
        return f"`mitigated:` cites no path that exists ({', '.join(paths)})"
    return None


def mitigation_lines(root: Path, body: str) -> tuple[dict[str, bool], list[str]]:
    """(threat id -> has a status line, problems) for the Mitigations section."""
    hint = "write `- T<n> mitigated: <text with a `path`>`, `accepted risk: <reason>` or `open: <reason>`"
    seen: dict[str, bool] = {}
    problems: list[str] = []
    for line in body.splitlines():
        tid = THREAT_LINE.match(line)
        status = next((s for s in STATUSES if s in line.lower()), None)
        if not (tid and status):
            continue
        at = line.lower().index(status)
        seen[tid.group(1)] = True
        why = status_problem(root, status, line[at + len(status):])
        if why:
            problems.append(finding("rg-threat-model", f"{tid.group(1)}: {why}", hint))
    return seen, problems


def mapping_findings(root: Path, secs: dict[str, str]) -> list[str]:
    threats_body, mit_body = find_section(secs, "threats"), find_section(secs, "mitigations")
    if threats_body is None or mit_body is None:
        return []
    hint = "write `- T<n> mitigated: <text with a `path`>`, `accepted risk: <reason>` or `open: <reason>` under Mitigations"
    ids = [m.group(1) for m in map(THREAT_LINE.match, threats_body.splitlines()) if m]
    if not ids:
        return [finding("rg-threat-model", "the Threats section lists no threat id (T1, T2, ...)", hint)]
    seen, out = mitigation_lines(root, mit_body)
    return out + id_mismatch_findings(ids, seen, hint)


def id_mismatch_findings(ids: list[str], seen, hint: str) -> list[str]:
    """Threat ids and mitigation ids must match one to one."""
    out = [finding("rg-threat-model", f"{t} has no mitigated, accepted risk or open line", hint)
           for t in dict.fromkeys(ids) if t not in seen]
    out += [finding("rg-threat-model", f"{t} is in Mitigations but not in Threats", hint) for t in seen if t not in ids]
    if len(ids) != len(set(ids)):
        out.append(finding("rg-threat-model", "a threat id is used twice", hint))
    return out


def tracked_files(root: Path) -> list[str]:
    run = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True)
    if run.returncode == 0:
        return run.stdout.splitlines()
    return [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]


def read_candidate(root: Path, rel: str) -> str | None:
    path = Path(rel)
    if SKIP_PARTS & set(path.parts) or path.suffix not in TEXT_EXT or path.name.endswith(".md"):
        return None
    try:
        return (root / rel).read_text(errors="replace") if (root / rel).stat().st_size <= MAX_BYTES else None
    except OSError:
        return None


def llm_signal(root: Path) -> str | None:
    """The first tracked file that shows the repo calls an LLM or runs agents, else None."""
    for rel in tracked_files(root):
        text = read_candidate(root, rel)
        if text is not None and any(p.search(text) for p in LLM_PATTERNS):
            return rel
    return None


def llm_findings(root: Path, secs: dict[str, str]) -> list[str]:
    hit = llm_signal(root)
    if hit is None:
        return []
    hint = "add an `LLM / agent threats` section (see templates/threat-model.example.md)"
    body = next((b for n, b in secs.items() if "llm" in n and "agent" in n), None)
    if body is None:
        return [finding("rg-threat-model-llm", f"{hit} shows an LLM or agent, but there is no `LLM / agent threats` heading", hint)]
    missing = [t for t in LLM_TERMS if t not in body.lower()]
    if missing:
        return [finding("rg-threat-model-llm", f"the LLM / agent section does not mention: {', '.join(missing)}", hint)]
    return []


def high_globs(text: str) -> list[str]:
    globs, in_high = [], False
    for raw in text.splitlines():
        line = re.sub(r"\s+#.*$", "", raw).rstrip()
        head = re.fullmatch(r"(\w+):", line)
        item = re.fullmatch(r"\s+-\s+(\"[^\"]+\"|'[^']+'|\S+)", line)
        if head:
            in_high = head.group(1) == "high"
        elif in_high and item:
            globs.append(item.group(1).strip("\"'"))
    return globs


def glob_regex(glob: str) -> re.Pattern:
    """A gitignore-like glob as a regex: `**` crosses slashes, `*` does not, a folder covers what is below it."""
    body, out, i = glob.strip("/"), "", 0
    while i < len(body):
        if body.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif body.startswith("**", i):
            out, i = out + ".*", i + 2
        elif body[i] == "*":
            out, i = out + "[^/]*", i + 1
        else:
            out, i = out + re.escape(body[i]), i + 1
    return re.compile(("" if "/" in body else "(?:.*/)?") + out + "(?:/.*)?")


def newest_high_zone_commit(root: Path, patterns: list[re.Pattern]) -> tuple[date, str] | None:
    log = subprocess.run(["git", "-C", str(root), "log", f"-{COMMITS}", "--format=@%cs %h", "--name-only"],
                         capture_output=True, text=True)
    stamp = ("", "")
    for line in log.stdout.splitlines() if log.returncode == 0 else []:
        if line.startswith("@"):
            stamp = tuple(line[1:].split())
        elif line and any(p.fullmatch(line) for p in patterns):
            return date.fromisoformat(stamp[0]), stamp[1]
    return None


def zone_freshness_findings(root: Path, text: str) -> list[str]:
    zones, reviewed = root / ZONES, reviewed_date(text)
    if not zones.is_file() or reviewed is None:
        print(f"rg-threat-model-fresh: no {ZONES} or no reviewed date; skipped", file=sys.stderr)
        return []
    patterns = [glob_regex(g) for g in high_globs(zones.read_text())]
    newest = newest_high_zone_commit(root, patterns) if patterns else None
    if newest is None or newest[0] - reviewed <= timedelta(days=MAX_GAP_DAYS):
        return []
    return [finding("rg-threat-model-fresh", f"high-zone change {newest[1]} on {newest[0]} is over {MAX_GAP_DAYS} days after reviewed {reviewed}",
                    "re-read the changed high-zone files, update the model, then bump `reviewed:`")]


def audit(root: Path, today: date) -> list[str]:
    path = root / MODEL
    if not path.is_file():
        return [finding("rg-threat-model", "file is missing", "write docs/threat-model.md from templates/threat-model.example.md")]
    text = path.read_text(errors="replace")
    secs = sections(text)
    return (structure_findings(secs) + age_findings(text, today) + mapping_findings(root, secs)
            + llm_findings(root, secs) + zone_freshness_findings(root, text))


def parse_args(argv: list[str]) -> tuple[Path, date]:
    today, rest = date.today(), list(argv)
    if "--today" in rest:
        at = rest.index("--today")
        today = date.fromisoformat(rest[at + 1])
        del rest[at:at + 2]
    return Path(rest[0] if rest else ".").resolve(), today


def main(argv: list[str]) -> int:
    root, today = parse_args(argv)
    problems = audit(root, today)
    for line in problems:
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
