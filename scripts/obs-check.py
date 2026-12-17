#!/usr/bin/env python3
"""Audit a repo's metrics, SLO files and Prometheus rules. Pack: logging (the observability rules).

    obs-check.py [ROOT]

Prints one line per problem as `RULE-ID path: message; fix: hint`. Exit 0 when clean, 1 with findings, 2 when PyYAML is
missing, 127 when the repo has Prometheus rule files and promtool is not installed. Offline.

How a repo is judged. A service is a Dockerfile (not *.dev, *.example, *.test or *.local, and not under a docs, example,
template or test folder) whose last stage has an EXPOSE line or starts uvicorn, gunicorn, hypercorn, daphne or waitress.
A last stage that is nginx, httpd, caddy or lighttpd with no CMD is a static site and is not a service.

A Dockerfile with no EXPOSE counts too when a Kubernetes Deployment, StatefulSet or DaemonSet in the repo gives an image
from the repo's in-house registry a containerPort and the image name ends in the Dockerfile's folder name. The registry
host is not in this script (it is copied into public repos). Set it in ROOT/.logging-config as
{"inhouse_registry": "<host>"} or in the OBS_INHOUSE_REGISTRY environment variable, which wins. With neither set this
one rule is skipped and a note says so on stderr; the other checks run as usual. A config that is not valid JSON exits 2.

A repo with no service (a CronJob image, a CLI, a library) has nothing to check. It is exempt by detection, never by
waiver.

So is an image whose server is not this repo's code. One copies nothing from the build context and has no source beside
it (it only installs a published package). Another runs `git clone` or `git fetch` of an https URL, and none of the
repo's own source starts a server (it runs an upstream app).

The service's source is its Dockerfile's folder plus every path the image COPYs from the context. For a Dockerfile at the
root it is the whole repo.

Rules:
  obs-metrics-endpoint  the service's source has a /metrics route or a known Prometheus or OpenTelemetry client
  obs-slo-file          the service's folder has slo.yaml or observability/slo.yaml that follows logging-detail.md
  obs-rules-valid       every Prometheus rule file passes `promtool check rules`; every rule test passes `promtool test rules`
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

try:
    import yaml
except ImportError:  # main() says so and exits 2: the gate never skips a step
    yaml = None

SKIP_DIRS = {"node_modules", "vendor", "__pycache__", "dist", "build", "venv", "target", "coverage"}
NON_SERVICE_DIRS = {"docs", "example", "examples", "template", "templates", "fixtures", "testdata", "test", "tests", "__tests__"}
NON_SERVICE_SUFFIXES = {"dev", "example", "test", "local", "dockerignore"}
SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".java", ".kt", ".rb", ".rs"}
INSTRUCTION = re.compile(r"^(CMD|ENTRYPOINT)\b", re.I)
SERVER_CMD = re.compile(r"\b(uvicorn|gunicorn|hypercorn|daphne|waitress-serve)\b")
STATIC_BASE = re.compile(r"\b(nginx|httpd|caddy|lighttpd)\b", re.I)
REGISTRY_ENV = "OBS_INHOUSE_REGISTRY"
REGISTRY_CONFIG = ".logging-config"
WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet"}
# Evidence is a route call, a constant that holds the path, or a client import, so a comment that names /metrics or a library does not count.
METRICS_EVIDENCE = re.compile(
    r"""\(\s*[fr]?['"`]/metrics/?['"`]|=\s*['"`]/metrics/?['"`]|promhttp\.|make_asgi_app|generate_latest|start_http_server"""
    r"""|(?:from|import|require\()\s*['"]?(?:prometheus_client|prom-client|prometheus_fastapi_instrumentator)"""
    r"""|from\s+['"](?:prom-client|@opentelemetry/exporter-prometheus)['"]"""
    r"""|prometheus/client_golang|otel/exporters/prometheus|micrometer-registry-prometheus""")
UPSTREAM_FETCH = re.compile(r"git\s+(?:clone|fetch)\b[^\n]*https?://")
OWN_SERVER_CODE = re.compile(r"createServer\(|\bexpress\(|\bfastify\(|new Hono\(|FastAPI\(|Flask\(|ListenAndServe|uvicorn\.run")
COPY_LINE = re.compile(r"^(?:COPY|ADD)\s+(.*)$", re.I)
SLO_NAMES = ("slo.yaml", "slo.yml", "observability/slo.yaml", "observability/slo.yml")
SLO_TYPES = {"availability", "latency"}
WINDOW = re.compile(r"^(\d{1,2})d$")
ALERT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
METRIC_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
LOKI_DIRS = {"loki"}
PROMTOOL_TIMEOUT_S = 240
PROMTOOL_JOBS = min(8, os.cpu_count() or 1)   # rule tests are separate processes; one at a time took 280 s on 18 files


@dataclass
class Service:
    dockerfile: str
    folder: str


def finding(rule: str, path: str, message: str, hint: str) -> str:
    return f"{rule} {path}: {message}; fix: {hint}"


def walk(root: Path) -> list[str]:
    """Every file under root as a posix path relative to it. Dot-dirs and vendored dirs are skipped."""
    found = []
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
        rel = Path(base).relative_to(root)
        found += [(rel / n).as_posix() for n in sorted(names)]
    return found


def is_dockerfile(rel: str) -> bool:
    path = Path(rel)
    m = re.fullmatch(r"Dockerfile(?:\.([A-Za-z0-9_-]+))?", path.name)
    if not m or (m.group(1) or "") in NON_SERVICE_SUFFIXES:
        return False
    return not NON_SERVICE_DIRS.intersection(path.parts[:-1])


def last_stage(text: str) -> list[str]:
    """The instruction lines from the last FROM on, backslash continuations joined, comments dropped."""
    joined = re.sub(r"\\\s*\n", " ", text)
    lines = [ln.strip() for ln in joined.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    starts = [i for i, ln in enumerate(lines) if re.match(r"FROM\s", ln, re.I)]
    return lines[starts[-1]:] if starts else lines


def is_static_site(stage: list[str]) -> bool:
    has_command = any(INSTRUCTION.match(ln) for ln in stage)
    return bool(stage) and not has_command and bool(STATIC_BASE.search(stage[0]))


def serves_http(stage: list[str]) -> bool:
    if is_static_site(stage):
        return False
    exposes = any(re.match(r"EXPOSE\s", ln, re.I) for ln in stage)
    starts_server = any(INSTRUCTION.match(ln) and SERVER_CMD.search(ln) for ln in stage)
    return exposes or starts_server


def parse_yaml_docs(path: Path) -> list:
    try:
        return [d for d in yaml.safe_load_all(path.read_text(errors="replace")) if isinstance(d, dict)]
    except (yaml.YAMLError, OSError):
        return []


class SetupError(Exception):
    """The repo's config cannot be read; the gate is not set up (exit 2)."""


def inhouse_registry(root: Path) -> str:
    """The in-house registry prefix (host plus slash) from the environment or ROOT/.logging-config, or "" when unset."""
    host = os.environ.get(REGISTRY_ENV, "").strip()
    config = root / REGISTRY_CONFIG
    if not host and config.is_file():
        try:
            host = str(json.loads(config.read_text()).get("inhouse_registry", "")).strip()
        except (ValueError, AttributeError, OSError) as err:
            raise SetupError(f"{REGISTRY_CONFIG} must be a JSON object like {{\"inhouse_registry\": \"host\"}}: {err}") from err
    return host.rstrip("/") + "/" if host else ""


def port_images(doc: dict, registry: str) -> list[str]:
    """In-house images of a workload's containers that declare a port."""
    spec = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
    return [c["image"] for c in spec.get("containers") or []
            if isinstance(c, dict) and c.get("ports") and str(c.get("image", "")).startswith(registry)]


def workload_images(root: Path, files: list[str]) -> list[str]:
    registry = inhouse_registry(root)
    if not registry:
        print(f"obs-check: no in-house registry set ({REGISTRY_ENV} or {REGISTRY_CONFIG}); "
              "skipping the rule that finds services from Kubernetes ports", file=sys.stderr)
        return []
    images = []
    for rel in (f for f in files if f.endswith((".yaml", ".yml"))):
        for doc in parse_yaml_docs(root / rel):
            if doc.get("kind") in WORKLOADS:
                images += port_images(doc, registry)
    return images


def image_named(images: list[str], folder: str) -> bool:
    name = Path(folder).name
    return folder != "." and any(i.split("@")[0].split(":")[0].endswith("/" + name) for i in images)


def is_quiet(stage: list[str]) -> bool:
    """A Dockerfile that neither serves HTTP by itself nor builds a static site: only a manifest can make it a service."""
    return not serves_http(stage) and not is_static_site(stage)


def named_by_manifest(root: Path, files: list[str], quiet: list[str]) -> set[str]:
    images = workload_images(root, files) if quiet else []
    return {f for f in quiet if image_named(images, Path(f).parent.as_posix())}


def http_dockerfiles(root: Path, files: list[str]) -> list[str]:
    """Dockerfiles that serve HTTP by their own last stage, or that a workload's port names."""
    dockerfiles = [f for f in files if is_dockerfile(f)]
    stages = {f: last_stage((root / f).read_text(errors="replace")) for f in dockerfiles}
    named = named_by_manifest(root, files, [f for f in dockerfiles if is_quiet(stages[f])])
    return [f for f in dockerfiles if f in named or serves_http(stages[f])]


def find_services(root: Path, files: list[str]) -> list[Service]:
    services = [Service(f, Path(f).parent.as_posix()) for f in http_dockerfiles(root, files)]
    return [sv for sv in services if not is_wrapper(root, files, sv)]


def in_folder(rel: str, folder: str) -> bool:
    return folder == "." or rel.startswith(folder + "/")


def is_test_file(rel: str) -> bool:
    path = Path(rel)
    if NON_SERVICE_DIRS.intersection(path.parts[:-1]):
        return True
    return bool(re.search(r"(^test_|_test\.|\.test\.|\.spec\.|^conftest\.)", path.name))


def copy_sources(text: str) -> list[str]:
    """The source operands of every COPY or ADD that reads from the build context (not --from)."""
    found = []
    for line in re.sub(r"\\\s*\n", " ", text).splitlines():
        m = COPY_LINE.match(line.strip())
        if m and "--from" not in m.group(1):
            args = [a for a in m.group(1).split() if not a.startswith("--")]
            found += args[:-1]
    return found


def copied_paths(root: Path, dockerfile: str) -> list[str]:
    """Paths the image copies from the build context, as repo-relative paths.

    The context is the Dockerfile's folder, or the repo root when the path is not found beside the Dockerfile.
    """
    folder = Path(dockerfile).parent
    found = []
    for src in copy_sources((root / dockerfile).read_text(errors="replace")):
        clean = src.rstrip("/*")
        candidates = [(folder / clean).as_posix(), clean]
        found += [c for c in candidates if "*" not in c and (root / c).exists()][:1]
    return [Path(f).as_posix() for f in found]


def is_wrapper(root: Path, files: list[str], service: Service) -> bool:
    """An image whose server is not this repo's code: it installs a published package, or fetches an upstream app.

    The first copies nothing from the build context and has no source beside it. The second runs `git clone` or
    `git fetch` of an https URL and none of the repo's own source defines a server.
    """
    own = service_sources(root, files, service)
    if not copied_paths(root, service.dockerfile) and not own:
        return True
    text = (root / service.dockerfile).read_text(errors="replace")
    return bool(UPSTREAM_FETCH.search(text)) and not any(OWN_SERVER_CODE.search(t) for t in own.values())


def service_sources(root: Path, files: list[str], service: Service) -> dict[str, str]:
    roots = [service.folder, *copied_paths(root, service.dockerfile)]
    return {f: (root / f).read_text(errors="replace") for f in files
            if any(in_folder(f, r) or f == r for r in roots) and Path(f).suffix in SOURCE_SUFFIXES and not is_test_file(f)}


def check_metrics(service: Service, sources: dict[str, str]) -> list[str]:
    if any(METRICS_EVIDENCE.search(text) for text in sources.values()):
        return []
    return [finding("obs-metrics-endpoint", service.dockerfile,
                    f"service in {service.folder} has no /metrics route and no Prometheus or OpenTelemetry client",
                    "serve /metrics with prom-client, prometheus_client or client_golang, with request count and latency")]


def slo_path(files: list[str], service: Service) -> str | None:
    prefix = "" if service.folder == "." else service.folder + "/"
    return next((prefix + n for n in SLO_NAMES if prefix + n in files), None)


def target_problems(index: int, obj: dict) -> list[str]:
    target, problems = obj.get("target"), []
    if not (isinstance(target, (int, float)) and not isinstance(target, bool) and 0 < target < 100):
        problems.append(f"objective {index} target must be a percent above 0 and below 100")
    m = WINDOW.match(str(obj.get("window", "")))
    if not (m and 1 <= int(m.group(1)) <= 90):
        problems.append(f"objective {index} window must be like 7d, 28d or 30d (1 to 90 days)")
    return problems


def metric_problems(index: int, obj: dict, source: str) -> list[str]:
    problems = []
    if not ALERT_NAME.match(str(obj.get("alert", ""))):
        problems.append(f"objective {index} needs alert: the name of the alert rule that fires on burn")
    metric = str(obj.get("metric", ""))
    if not METRIC_NAME.match(metric):
        problems.append(f"objective {index} needs metric: the Prometheus metric it is measured from")
    elif metric not in source:
        problems.append(f"objective {index} metric {metric} does not appear in the service source")
    return problems


def objective_problems(index: int, obj: object, source: str) -> list[str]:
    if not isinstance(obj, dict):
        return [f"objective {index} is not a mapping"]
    problems = []
    if obj.get("type") not in SLO_TYPES:
        problems.append(f"objective {index} type must be availability or latency")
    threshold = obj.get("threshold_ms")
    if obj.get("type") == "latency" and not (isinstance(threshold, (int, float)) and threshold > 0):
        problems.append(f"objective {index} latency needs a positive threshold_ms")
    return problems + target_problems(index, obj) + metric_problems(index, obj, source)


def slo_problems(data: object, source: str) -> list[str]:
    if not isinstance(data, dict):
        return ["the file is not a mapping"]
    problems = []
    if data.get("schema_version") != 1:
        problems.append("schema_version must be 1")
    if not str(data.get("service", "")).strip():
        problems.append("service name is missing")
    objectives = data.get("objectives")
    if not isinstance(objectives, list) or not objectives:
        return problems + ["objectives must be a list with at least one entry"]
    for i, obj in enumerate(objectives, 1):
        problems += objective_problems(i, obj, source)
    if not any(isinstance(o, dict) and o.get("type") == "availability" for o in objectives):
        problems.append("there is no availability objective")
    return problems


def check_slo(root: Path, files: list[str], service: Service, sources: dict[str, str]) -> list[str]:
    path = slo_path(files, service)
    if path is None:
        where = "" if service.folder == "." else service.folder + "/"
        return [finding("obs-slo-file", service.dockerfile, f"service in {service.folder} has no slo.yaml",
                        f"add {where}slo.yaml with an availability objective (schema in logging-detail.md)")]
    try:
        data = yaml.safe_load((root / path).read_text())
    except yaml.YAMLError as exc:
        return [finding("obs-slo-file", path, f"not valid YAML ({str(exc).splitlines()[0]})", "fix the YAML")]
    source = "\n".join(sources.values())
    return [finding("obs-slo-file", path, p, "match the schema in logging-detail.md") for p in slo_problems(data, source)]


def rule_entries(doc: dict) -> list:
    groups = doc.get("groups")
    if not isinstance(groups, list):
        return []
    return [r for g in groups if isinstance(g, dict) for r in g.get("rules") or []]


def is_rule_file(doc: dict) -> bool:
    rules = rule_entries(doc)
    return bool(rules) and all(isinstance(r, dict) and ("alert" in r or "record" in r) for r in rules)


def is_rule_test(doc: dict) -> bool:
    return isinstance(doc.get("rule_files"), list) and isinstance(doc.get("tests"), list)


def classify_rule_files(root: Path, files: list[str]) -> tuple[list[str], list[str]]:
    """(rule files, rule test files). Loki rule folders are skipped: their expressions are LogQL, not PromQL."""
    rules, tests = [], []
    for rel in (f for f in files if f.endswith((".yaml", ".yml")) and not LOKI_DIRS.intersection(Path(f).parts)):
        for doc in parse_yaml_docs(root / rel)[:1]:
            if is_rule_test(doc):
                tests.append(rel)
            elif is_rule_file(doc):
                rules.append(rel)
    return rules, tests


def promtool(args: list[str], cwd: Path) -> str:
    """The first lines of promtool's output when it fails, else an empty string."""
    try:
        run = subprocess.run(["promtool", *args], cwd=cwd, capture_output=True, text=True, timeout=PROMTOOL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f"timed out after {PROMTOOL_TIMEOUT_S} seconds"
    if run.returncode == 0:
        return ""
    return " | ".join((run.stdout + run.stderr).strip().splitlines()[:4])


def check_rules(root: Path, rules: list[str], tests: list[str]) -> list[str]:
    problems = []
    for rel in rules:
        out = promtool(["check", "rules", rel], root)
        if out:
            problems.append(finding("obs-rules-valid", rel, f"promtool check rules failed: {out}",
                                    "fix the rule file until `promtool check rules` passes"))
    with ThreadPoolExecutor(PROMTOOL_JOBS) as pool:
        results = pool.map(lambda rel: promtool(["test", "rules", Path(rel).name], root / Path(rel).parent), tests)
        outputs = list(zip(tests, results))
    for rel, out in outputs:
        if out:
            problems.append(finding("obs-rules-valid", rel, f"promtool test rules failed: {out}",
                                    "fix the rule or the test until `promtool test rules` passes"))
    return problems


def audit(root: Path) -> list[str]:
    files = walk(root)
    problems = []
    for service in find_services(root, files):
        sources = service_sources(root, files, service)
        problems += check_metrics(service, sources) + check_slo(root, files, service, sources)
    rules, tests = classify_rule_files(root, files)
    if (rules or tests) and not shutil.which("promtool"):
        print("obs-check: promtool is not installed, so the rule files are unchecked (the gate never skips a step)",
              file=sys.stderr)
        raise SystemExit(127)
    return problems + check_rules(root, rules, tests)


def main(argv: list[str]) -> int:
    if yaml is None:
        print("obs-check: PyYAML is not installed", file=sys.stderr)
        return 2
    try:
        problems = audit(Path(argv[0] if argv else "."))
    except SetupError as err:
        print(f"obs-check: {err}", file=sys.stderr)
        return 2
    for line in problems:
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
