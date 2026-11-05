"""Source B: bug fixes traced back to the PR that caused them (`evals trace`), an SZZ-lite builder.

For a repo:
1. Find merged PRs whose title says fix, revert, regression, broke or hotfix (GitHub search, `--since`).
2. Take the lines each fix removed or changed (old side of its diff, at the fix's merge base).
3. Blame them there (GitHub GraphQL `blame`, so no local history is needed) to find the PR that introduced
   them.
4. Map each blamed line to the introducing PR's head through that PR's own added lines, and write a case on
   the introducing PR: the expected issues are those lines, with the fix PR as evidence.

Labels are `weak` (SZZ often blames the wrong commit), so a person confirms holdout cases before a release
decision rests on them. Every fix costs about 5–10 API calls; the run stops when the hourly budget gets low.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import defaultdict
from pathlib import PurePosixPath

from . import mirrors
from .categorize import categorize
from .schema import Case, Expected
from .store import CASES_DIR, load_cases, split_for, write_case

KEYWORDS = ("fix", "revert", "regression", "broke", "hotfix")
FIX_TITLE = re.compile(r"\b(fix(e[sd])?|revert(s|ed)?|regression|broke(n)?|hotfix)\b", re.I)
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
CODE_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".java", ".kt", ".rb", ".php", ".cs", ".rs", ".scala",
            ".c", ".cc", ".cpp", ".h", ".swift", ".ex", ".exs", ".sql", ".yaml", ".yml"}
SKIP_PARTS = {"test", "tests", "spec", "__tests__", "testdata", "fixtures", "docs", "vendor", "node_modules"}
MAX_INTRO_FILES = 300
MAX_ITEMS = 5
SEARCH_PAUSE = 2.2

BLAME_QUERY = """query($owner:String!,$name:String!,$oid:GitObjectID!,$path:String!){
 repository(owner:$owner,name:$name){ object(oid:$oid){ ... on Commit { blame(path:$path){ ranges{
  startingLine endingLine commit{ oid associatedPullRequests(first:3){ nodes{ number mergedAt baseRefName } } }
 } } } } } }"""


class BudgetLow(RuntimeError):
    pass


def _graphql(query: str, **variables: str) -> dict:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        args += ["-f", f"{k}={v}"]
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode != 0:
        raise mirrors.MirrorError(f"graphql: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout)


def is_code(path: str) -> bool:
    p = PurePosixPath(path)
    return p.suffix in CODE_EXT and not ({s.lower() for s in p.parts} & SKIP_PARTS) \
        and not p.name.startswith(("test_", "test.")) and "_test." not in p.name and ".test." not in p.name


def removed_lines(patch: str) -> list[tuple[int, str]]:
    """(old-side line number, text) for every removed line in a unified diff patch."""
    out, old = [], 0
    for ln in patch.splitlines():
        m = HUNK.match(ln)
        if m:
            old = int(m.group(1))
            continue
        if ln.startswith("-"):
            out.append((old, ln[1:]))
            old += 1
        elif ln.startswith("+") or ln.startswith("\\"):
            continue
        else:
            old += 1
    return out


def added_lines(patch: str) -> list[tuple[int, str]]:
    """(new-side line number, text) for every added line."""
    out, new = [], 0
    for ln in patch.splitlines():
        m = HUNK.match(ln)
        if m:
            new = int(m.group(2))
            continue
        if ln.startswith("+"):
            out.append((new, ln[1:]))
            new += 1
        elif ln.startswith("-") or ln.startswith("\\"):
            continue
        else:
            new += 1
    return out


def meaningful(text: str) -> bool:
    s = text.strip()
    return len(s) >= 4 and s not in {"else:", "} else {", "return", "pass", "break", "continue"} \
        and not s.startswith(("#", "//", "/*", "*", "import ", "from "))


def ranges(lines: list[int], gap: int = 2) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for n in sorted(set(lines)):
        if out and n - out[-1][1] <= gap:
            out[-1][1] = n
        else:
            out.append([n, n])
    return [(a, b) for a, b in out]


def find_fixes(repo: str, since: str, limit: int) -> list[int]:
    """Merged PR numbers with fix-like titles, newest first."""
    seen: dict[int, str] = {}
    for kw in KEYWORDS:
        q = f"repo:{repo} is:pr is:merged merged:>={since} {kw} in:title"
        data = mirrors.gh_json(f"search/issues?q={_quote(q)}&sort=updated&order=desc&per_page=100")
        time.sleep(SEARCH_PAUSE)  # the search API allows 30 calls a minute
        for item in data.get("items", []):
            if FIX_TITLE.search(item.get("title", "")):
                seen.setdefault(item["number"], item.get("closed_at") or "")
        if len(seen) >= limit:
            break  # enough candidates: search calls are scarce (30 an hour), so don't spend the rest
    return [n for n, _ in sorted(seen.items(), key=lambda kv: kv[1], reverse=True)][:limit]


def _quote(q: str) -> str:
    from urllib.parse import quote
    return quote(q, safe="")


def blame_fix(repo: str, fix: dict, files: list[dict]) -> dict[int, list[tuple[str, int, str]]]:
    """intro PR number → [(path, old line, text)] for the fix's removed lines."""
    owner, name = repo.split("/")
    base = mirrors.gh_json(f"repos/{repo}/compare/{fix['base']['sha']}...{fix['head']['sha']}")
    mb = base["merge_base_commit"]["sha"]
    by_pr: dict[int, list[tuple[str, int, str]]] = defaultdict(list)
    for f in files:
        if f.get("status") in ("added",) or not f.get("patch"):
            continue
        path = f.get("previous_filename") or f["filename"]
        if not is_code(path):
            continue
        lines = [(n, t) for n, t in removed_lines(f["patch"]) if meaningful(t)]
        if not lines:
            continue
        try:
            data = _graphql(BLAME_QUERY, owner=owner, name=name, oid=mb, path=path)
        except mirrors.MirrorError:
            continue
        blame = (((data.get("data") or {}).get("repository") or {}).get("object") or {}).get("blame") or {}
        for n, text in lines:
            r = next((r for r in blame.get("ranges", []) if r["startingLine"] <= n <= r["endingLine"]), None)
            prs = [p for p in ((r or {}).get("commit") or {}).get("associatedPullRequests", {}).get("nodes", [])
                   if p.get("mergedAt")]
            if prs and prs[0]["number"] != fix["number"]:
                by_pr[prs[0]["number"]].append((path, n, text))
    return by_pr


def choose_agent(fix: dict, fix_files: set[str], intro_files: list[dict]) -> tuple[str, str]:
    agent = categorize(f"{fix.get('title', '')}\n{fix.get('body') or ''}")
    if agent == "security":
        return agent, "keyword"
    main = max(intro_files, key=lambda f: f.get("changes", 0))["filename"] if intro_files else None
    if main and main not in fix_files:
        return "blast-radius", "keyword"  # the fix landed away from where the change was made
    return agent, "keyword"


def build_case(repo: str, intro_no: int, blamed: list[tuple[str, int, str]], fix: dict,
               fix_files: set[str]) -> Case | None:
    intro = mirrors.gh_json(f"repos/{repo}/pulls/{intro_no}")
    if not intro.get("merged_at"):
        return None
    files = mirrors.gh_json(f"repos/{repo}/pulls/{intro_no}/files?per_page=100")
    if len(files) >= MAX_INTRO_FILES:
        return None
    added = {f["filename"]: added_lines(f.get("patch") or "") for f in files}
    hits: dict[str, list[int]] = defaultdict(list)
    for path, old_n, text in blamed:
        cands = [n for n, t in added.get(path, []) if t.strip() == text.strip()]
        if cands:
            hits[path].append(min(cands, key=lambda n: abs(n - old_n)))
    if not hits:
        return None
    agent, conf = choose_agent(fix, fix_files, files)
    expected = []
    for path, lines in hits.items():
        for a, b in ranges(lines):
            expected.append(Expected(
                id=f"f{fix['number']}-{len(expected) + 1}", agent=agent, file=path, start_line=a, end_line=b,
                title=f"Fixed later by #{fix['number']}: {fix.get('title', '')[:90]}",
                description=f"{fix.get('title', '')}\n\n{(fix.get('body') or '')[:600]}".strip(),
                evidence_url=fix.get("html_url"), category_confidence=conf))
    return Case(
        id=f"traced-{repo.replace('/', '-')}-{intro_no}", source="traced", label_quality="weak",
        split=split_for(repo, public=False), repo=f"https://github.com/{repo}.git", pr_url=intro["html_url"],
        base=intro["base"]["sha"], head=intro["head"]["sha"], title=intro.get("title", ""),
        tags=["traced"], expected=expected[:MAX_ITEMS],
        notes="SZZ-lite: lines a later fix changed, blamed to this PR. Weak until a person confirms.")


def _merge(old: Case, new: Case) -> Case:
    ids = {e.id for e in old.expected}
    old.expected += [e for e in new.expected if e.id not in ids]
    old.expected = old.expected[: MAX_ITEMS * 3]
    return old


def trace_repo(repo: str, since: str, limit: int = 30, min_remaining: int = 500) -> tuple[int, list[str]]:
    """Write traced cases for up to `limit` fix PRs. Returns (cases written or updated, notes)."""
    notes: list[str] = []
    existing = {c.id: c for c in load_cases(["traced"])} if (CASES_DIR / "traced").exists() else {}
    written = 0
    try:
        fixes = find_fixes(repo, since, limit)
    except mirrors.MirrorError as e:
        return 0, [f"{repo}: search failed ({e})"]
    for n in fixes:
        if mirrors.rate_limit_remaining() < min_remaining:
            notes.append(f"{repo}: stopped at fix #{n}: under {min_remaining} GitHub API calls left this hour")
            break
        try:
            fix = mirrors.gh_json(f"repos/{repo}/pulls/{n}")
            files = mirrors.gh_json(f"repos/{repo}/pulls/{n}/files?per_page=100")
            by_pr = blame_fix(repo, fix, files)
            fix_files = {f["filename"] for f in files}
            for intro_no, blamed in sorted(by_pr.items()):
                case = build_case(repo, intro_no, blamed, fix, fix_files)
                if not case:
                    continue
                if case.id in existing:
                    case = _merge(existing[case.id], case)
                existing[case.id] = case
                write_case(case)
                written += 1
        except (mirrors.MirrorError, KeyError) as e:
            notes.append(f"{repo}#{n}: skipped ({e})")
    notes.append(f"{repo}: {len(fixes)} fix PRs scanned, {written} cases written or updated")
    return written, notes
