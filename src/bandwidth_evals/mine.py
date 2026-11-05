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

import yaml

from .categorize import categorize
from .schema import Case, Expected
from .store import CASES_DIR, split_for, write_case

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


def require_login() -> None:
    out = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
    if out.returncode != 0:
        if "not logged" in (out.stdout + out.stderr).lower():
            raise SystemExit("error: the GitHub CLI isn't logged in. Run `gh auth login`, then try again.")
        raise SystemExit("error: can't reach GitHub (offline?). Check your connection, then try again.")


def merge_existing(new: Case) -> Case:
    """On a re-run, keep what people and `prepare` already added to a mined case.

    Kept from the existing file: the merge base (when base and head are unchanged), a `confirmed` label, edited
    notes, extra tags, and expected items (including a person's agent corrections). New expected items are added.
    """
    path = CASES_DIR / new.source / f"{new.id}.yml"
    if not path.exists():
        return new
    try:
        old = Case.model_validate(yaml.safe_load(path.read_text()))
    except Exception:  # noqa: BLE001  (a broken file is validate's problem; mining just rewrites it)
        return new
    if old.base == new.base and old.head == new.head and old.merge_base:
        new.merge_base = old.merge_base
    if old.label_quality == "confirmed":
        new.label_quality = "confirmed"
    if old.notes and old.notes != new.notes:
        new.notes = old.notes
    new.tags = list(dict.fromkeys(old.tags + new.tags))
    by_id = {e.id: e for e in old.expected}
    new.expected = list(old.expected) + [e for e in new.expected if e.id not in by_id]
    if old.clean != new.clean:
        new.clean = old.clean if old.label_quality == "confirmed" else new.clean
    return new


def _write(case: Case) -> None:
    write_case(merge_existing(case))


def is_human(c: dict) -> bool:
    user = c.get("user") or {}
    return user.get("type") != "Bot" and not user.get("login", "").endswith("[bot]")


def mine_repo(repo: str, limit: int = 50, clean_limit: int = 10, since: str | None = None) -> tuple[int, int]:
    """Write cases for up to `limit` merged PRs of `repo` ("owner/name"). Returns (fixed-comment cases, clean cases).

    `since` (ISO date, e.g. "2026-07-01") keeps only PRs merged on or after it: newer PRs are less likely to
    be in a model's training data.
    """
    found, clean = 0, 0
    page = 1
    seen = 0
    done = False
    while seen < limit and not done:
        prs = gh(f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=50&page={page}")
        if not prs:
            break
        page += 1
        for pr in prs:
            if since and pr["updated_at"][:10] < since:
                done = True  # sorted by last update, and a PR is updated when merged: the rest are older
                break
            if not pr.get("merged_at") or seen >= limit or (since and pr["merged_at"][:10] < since):
                continue
            seen += 1
            n = pr["number"]
            comments = [c for c in gh(f"repos/{repo}/pulls/{n}/comments?per_page=100", paginate=True)
                        if is_human(c) and not c.get("in_reply_to_id") and len(c["body"].split()) >= MIN_WORDS]
            commits = gh(f"repos/{repo}/pulls/{n}/commits?per_page=100", paginate=True)
            if not comments:
                if clean < clean_limit:
                    _write(Case(
                        id=f"mined-{repo.replace('/', '-')}-{n}-clean", source="mined", label_quality="weak",
                        split=split_for(repo, public=False), repo=f"https://github.com/{repo}.git",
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
                _write(Case(
                    id=f"mined-{repo.replace('/', '-')}-{n}-{at[:8]}", source="mined", label_quality="weak",
                    split=split_for(repo, public=False), repo=f"https://github.com/{repo}.git",
                    pr_url=pr["html_url"], base=pr["base"]["sha"], head=at, title=pr["title"], expected=expected,
                    notes="Comment lines were changed by a later commit in the PR. Confirm before promoting.",
                ))
                found += 1
    return found, clean
