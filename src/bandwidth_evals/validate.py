"""Check every case file, and every committed label and result file (used in CI). Errors fail; warnings print.

Case checks: parses, no unknown keys, ids and file names agree, splits follow the repo hash, no duplicate
cases, line ranges and paths make sense, synthetic recipes can be built. Every committed file under cases/,
labels/, results/ and baselines/ is also scanned for credential-looking strings, because GitHub's push
protection (and anyone reading the repo) would treat a real-format key as a leak.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import yaml
from pydantic import ValidationError

from . import store
from .schema import Case

SHA = re.compile(r"^[0-9a-f]{40}$")
# Real-format credentials. A match that itself contains EXAMPLE (AWS's documented placeholder) is allowed.
CREDENTIAL = re.compile("|".join([
    r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[0-9A-Z]{16}\b",          # AWS access key ids  # gitleaks:allow
    r"(?i:aws_?secret_?access_?key)[\"'\s:=]+[A-Za-z0-9/+]{40}",             # AWS secret keys     # gitleaks:allow
    r"\bgh[opsu]_[0-9A-Za-z]{36}\b", r"\bgithub_pat_[0-9A-Za-z_]{22,}",       # GitHub tokens       # gitleaks:allow
    r"\bbedrock-api-key-[A-Za-z0-9+/=_-]{20,}", r"\bABSK[A-Za-z0-9+/]{40,}",  # Bedrock API keys    # gitleaks:allow
    r"\bAIza[0-9A-Za-z_-]{35}\b",                                             # Google API keys     # gitleaks:allow
    r"\bxox[abposr]-[0-9A-Za-z-]{10,}", r"\bxapp-[0-9A-Za-z-]{10,}",          # Slack tokens        # gitleaks:allow
    r"\b(?:sk|rk)_live_[0-9A-Za-z]{10,}",                                     # Stripe keys         # gitleaks:allow
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----",                            # PEM private keys    # gitleaks:allow
]))
OWN_SOURCES = {"mined", "traced", "tool", "planted", "production"}  # split = the repo's hash split
PUBLIC_BENCHMARKS = {"swe-prbench", "qodo", "fixture"}               # never in holdout
SCANNED_DIRS = ("labels", "results", "baselines")
HOLDOUT_MIN_PER_AGENT = 50


def credentials_in(text: str) -> list[str]:
    return [m.group(0) for m in CREDENTIAL.finditer(text) if "EXAMPLE" not in m.group(0)]


def _strings(obj) -> list[str]:
    """Every string inside parsed YAML/JSON, so escapes (\\x41KIA…) and folded lines are caught as well."""
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for k, v in obj.items() for s in _strings(k) + _strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in _strings(v)]
    return []


def _parsed(path: Path, raw: str):
    try:
        if path.suffix in (".yml", ".yaml"):
            return yaml.safe_load(raw)
        if path.suffix == ".jsonl":
            return [json.loads(line) for line in raw.splitlines() if line.strip()]
        if path.suffix == ".json":
            return json.loads(raw)
    except (yaml.YAMLError, ValueError):
        return None
    return None


def scan_file(path: Path) -> bool:
    """True if the file holds a credential-looking string (raw text, or any parsed string value)."""
    raw = path.read_text(errors="replace")
    if credentials_in(raw):
        return True
    return any(credentials_in(s) for s in _strings(_parsed(path, raw)))


def _bad_path(p: str | None) -> bool:
    return bool(p) and (p.startswith("/") or ".." in Path(p).parts)


def _check_recipe(case: Case, rel) -> list[str]:
    from . import synth
    errors = []
    if not SHA.match(case.synthetic.parent):
        errors.append(f"{rel}: synthetic.parent must be a commit SHA")
    if not case.synthetic.edits:
        errors.append(f"{rel}: synthetic recipe has no edits")
    for i, edit in enumerate(case.synthetic.edits):
        where = f"{rel}: synthetic.edits[{i}]"
        if (edit.text is None) == (edit.generator is None):
            errors.append(f"{where}: needs exactly one of `text` or `generator`")
        elif edit.generator is not None:
            try:
                synth.render_generator(edit.generator, "python", edit.indent)  # pure: no git, no network
            except Exception as e:  # noqa: BLE001  (unknown kind, bad seed...)
                errors.append(f"{where}: generator {edit.generator!r} can't be built: {e}")
        if edit.start_line < 1 or edit.end_line < edit.start_line - 1:
            errors.append(f"{where}: bad line range {edit.start_line}..{edit.end_line}")
        if _bad_path(edit.path):
            errors.append(f"{where}: path {edit.path!r} must be relative to the repo root")
    return errors


def _check_ranges(case: Case, rel) -> list[str]:
    errors = []
    items = [("expected", e.id, e) for e in case.expected] + \
            [("must_not_flag", str(i), m) for i, m in enumerate(case.must_not_flag)]
    for kind, ident, item in items:
        if item.start_line is not None and item.start_line < 1:
            errors.append(f"{rel}: {kind} {ident}: start_line {item.start_line} (lines start at 1)")
        if item.start_line is not None and item.end_line is not None and item.end_line < item.start_line:
            errors.append(f"{rel}: {kind} {ident}: end_line {item.end_line} is before start_line {item.start_line}")
        if _bad_path(item.file):
            errors.append(f"{rel}: {kind} {ident}: path {item.file!r} must be relative to the repo root")
    return errors


def validate() -> tuple[list[str], list[str]]:
    from .mirrors import owner_repo
    errors, warnings = [], []
    ids: dict[str, list[str]] = defaultdict(list)
    content: dict[str, list[str]] = defaultdict(list)
    holdout: Counter = Counter()  # expected issues per agent in the holdout split
    for path in sorted(store.CASES_DIR.glob("*/*.yaml")):
        errors.append(f"{path.relative_to(store.CASES_DIR.parent)}: case files must end in .yml (this one is skipped)")
    for path in sorted(store.CASES_DIR.glob("*/*.yml")):
        rel = path.relative_to(store.CASES_DIR.parent)
        raw = path.read_text(errors="replace")
        if scan_file(path):
            errors.append(f"{rel}: contains a credential-looking string; store synthetic secrets as generators")
        try:
            case = Case.model_validate(yaml.safe_load(raw))
        except (ValidationError, yaml.YAMLError, TypeError) as e:
            errors.append(f"{rel}: {str(e).splitlines()[0]}"
                          + (f" ({str(e).splitlines()[1].strip()})" if len(str(e).splitlines()) > 1 else ""))
            continue
        ids[case.id].append(str(rel))
        digest = hashlib.sha256(json.dumps(case.model_dump(mode="json", exclude={"id"}), sort_keys=True).encode())
        content[digest.hexdigest()].append(str(rel))
        if path.stem != case.id:
            errors.append(f"{rel}: file name doesn't match id {case.id!r}")
        if path.parent.name != case.source:
            errors.append(f"{rel}: in folder {path.parent.name!r} but source is {case.source!r}")
        dup = [k for k, n in Counter(e.id for e in case.expected).items() if n > 1]
        if dup:
            errors.append(f"{rel}: duplicate expected ids {dup}")
        if case.clean and case.expected:
            errors.append(f"{rel}: clean cases can't have expected issues")
        if not case.clean and not case.expected:
            warnings.append(f"{rel}: no expected issues and not marked clean")
        errors += _check_ranges(case, rel)
        if case.synthetic:
            errors += _check_recipe(case, rel)
            if "synthetic" not in case.tags:
                warnings.append(f"{rel}: has a synthetic recipe but no `synthetic` tag")
        elif "synthetic" in case.tags:
            errors.append(f"{rel}: tagged `synthetic` but has no recipe, so its head can't be rebuilt")
        if case.split == "holdout" and case.source in PUBLIC_BENCHMARKS:
            errors.append(f"{rel}: public benchmark cases can't be in holdout")
        repo = owner_repo(case)
        if case.source in OWN_SOURCES and repo and case.split != store.split_for(repo, public=False):
            errors.append(f"{rel}: split {case.split!r} but {repo} hashes to "
                          f"{store.split_for(repo, public=False)!r}; one repo's cases must share a split")
        if case.split == "holdout":
            holdout.update(e.agent for e in case.expected)
        if case.source != "fixture":
            if not (case.base and SHA.match(case.base) and case.head and SHA.match(case.head)):
                warnings.append(f"{rel}: base/head aren't SHAs yet (run `evals prepare`)")
            elif not case.merge_base:
                warnings.append(f"{rel}: no merge_base yet (run `evals prepare`)")
    errors += [f"duplicate case id {i!r} in {', '.join(files)}" for i, files in ids.items() if len(files) > 1]
    errors += [f"identical cases under different ids: {', '.join(files)}" for files in content.values() if len(files) > 1]
    root = store.CASES_DIR.parent
    for d in SCANNED_DIRS:
        for path in sorted((root / d).rglob("*")) if (root / d).exists() else []:
            if path.is_file() and path.suffix in (".yml", ".yaml", ".json", ".jsonl", ".md", ".txt") and scan_file(path):
                errors.append(f"{path.relative_to(root)}: contains a credential-looking string (a reviewer may have "
                              "quoted an injected secret); remove it before committing")
    small = {a: holdout[a] for a in ("security", "tests", "conventions", "blast-radius", "infra")
             if holdout[a] < HOLDOUT_MIN_PER_AGENT}
    if small:
        warnings.append("holdout is small for release decisions (expected issues per agent, want "
                        f">= {HOLDOUT_MIN_PER_AGENT}): " + ", ".join(f"{a} {n}" for a, n in small.items())
                        + ". Mine more repos: see RUNBOOK.md step 2.")
    return errors, warnings
