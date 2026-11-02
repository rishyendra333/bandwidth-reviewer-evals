"""Source A: mine human review comments that led to a fix (eval-design.md section 2).

A reviewer left an inline comment, and a later commit in the same PR changed the commented lines: the
comment pointed at a real issue. Each such comment becomes an expected finding on the PR as it was when
the comment was written (base = PR base, head = the commented commit). Labels are `weak` until a person
confirms them.

Uses the GitHub CLI (`gh api`), so it needs `gh auth login`. About 3 + N API calls per PR.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import defaultdict
from functools import lru_cache

from .categorize import categorize
from .schema import Case, Expected
from .store import split_for, write_case

HUNK_OLD = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.M)
MIN_WORDS = 8
LINE_SLACK = 3


def gh(path: str, paginate: bool = False) -> list | dict:
    args = ["gh", "api", "-H", "Accept: application/vnd.github+json", path]
    if paginate:
        args[2:2] = ["--paginate", "--slurp"]
    out = subprocess.run(args, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"gh api {path} failed: {out.stderr.strip()[:300]}")
    data = json.loads(out.stdout)
    if paginate:  # --slurp wraps each page in a list
        return [item for page in data for item in page]
    return data


@lru_cache(maxsize=4096)
def commit_files(repo: str, sha: str) -> tuple[tuple[str, str], ...]:
    data = gh(f"repos/{repo}/commits/{sha}")
    return tuple((f["filename"], f.get("patch") or "") for f in data.get("files", []))


def touches(patch: str, line: int) -> bool:
    """Does this patch change old-side lines within LINE_SLACK of `line`?"""
    for m in HUNK_OLD.finditer(patch):
        start, length = int(m.group(1)), int(m.group(2) or 1)
        if start - LINE_SLACK <= line <= start + max(length, 1) + LINE_SLACK:
            return True
    return False


def is_human(c: dict) -> bool:
    user = c.get("user") or {}
    return user.get("type") != "Bot" and not user.get("login", "").endswith("[bot]")


def mine_repo(repo: str, limit: int = 50, clean_limit: int = 10) -> tuple[int, int]:
    """Write cases for up to `limit` merged PRs of `repo` ("owner/name"). Returns (fixed-comment cases, clean cases)."""
    found, clean = 0, 0
    page = 1
    seen = 0
    while seen < limit:
        prs = gh(f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=50&page={page}")
        if not prs:
            break
        page += 1
        for pr in prs:
            if not pr.get("merged_at") or seen >= limit:
                continue
            seen += 1
            n = pr["number"]
            comments = [c for c in gh(f"repos/{repo}/pulls/{n}/comments?per_page=100", paginate=True)
                        if is_human(c) and not c.get("in_reply_to_id") and len(c["body"].split()) >= MIN_WORDS]
            commits = gh(f"repos/{repo}/pulls/{n}/commits?per_page=100", paginate=True)
            if not comments:
                if clean < clean_limit:
                    write_case(Case(
                        id=f"mined-{repo.replace('/', '-')}-{n}-clean", source="mined", label_quality="weak",
                        split=split_for(repo, public=True), repo=f"https://github.com/{repo}.git",
                        pr_url=pr["html_url"], base=pr["base"]["sha"], head=pr["head"]["sha"], title=pr["title"],
                        clean=True, tags=["clean-candidate"],
                        notes="No human inline comments. Clean only if no fix or revert followed; confirm.",
                    ))
                    clean += 1
                continue
            order = {c["sha"]: i for i, c in enumerate(commits)}
            by_commit: dict[str, list[Expected]] = defaultdict(list)
            for c in comments:
                at = c.get("original_commit_id")
                line = c.get("original_line") or c.get("line")
                if at not in order or not line:
                    continue
                later = [x["sha"] for x in commits[order[at] + 1:]]
                fixed_by = next((sha for sha in later
                                 for path, patch in commit_files(repo, sha)
                                 if path == c["path"] and touches(patch, line)), None)
                if not fixed_by:
                    continue
                by_commit[at].append(Expected(
                    id=f"c{c['id']}", agent=categorize(c["body"]), file=c["path"], start_line=line, end_line=line,
                    title=c["body"].split("\n")[0][:120], description=c["body"], evidence_url=c["html_url"],
                    category_confidence="keyword",
                ))
            for at, expected in by_commit.items():
                write_case(Case(
                    id=f"mined-{repo.replace('/', '-')}-{n}-{at[:8]}", source="mined", label_quality="weak",
                    split=split_for(repo, public=True), repo=f"https://github.com/{repo}.git",
                    pr_url=pr["html_url"], base=pr["base"]["sha"], head=at, title=pr["title"], expected=expected,
                    notes="Comment lines were changed by a later commit in the PR. Confirm before promoting.",
                ))
                found += 1
    return found, clean
