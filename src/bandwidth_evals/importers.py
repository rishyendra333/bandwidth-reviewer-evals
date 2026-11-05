"""Turn public benchmarks and our own fixtures into Case files under cases/<source>/."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import yaml

from .categorize import categorize
from .schema import Case, Expected, MustNotFlag
from .store import CASES_DIR, RAW_DIR, ROOT, split_for, write_case

DATASETS = {"swe-prbench": "foundry-ai/swe-prbench", "qodo": "Qodo/PR-Review-Bench"}  # Hugging Face dataset ids

HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def line_from_hunk(diff_hunk: str | None) -> int | None:
    """GitHub's `diff_hunk` ends at the commented line; count new-side lines to find its number."""
    if not diff_hunk:
        return None
    lines = diff_hunk.splitlines()
    m = HUNK_HEADER.match(lines[0]) if lines else None
    if not m:
        return None
    n = int(m.group(1)) - 1
    for ln in lines[1:]:
        if not ln.startswith("-"):
            n += 1
    return max(n, 1)


def download(which: str = "all") -> list[tuple[str, Path, int]]:
    """Download the public datasets into data/raw. Returns (name, folder, bytes) per dataset."""
    from huggingface_hub import snapshot_download
    names = list(DATASETS) if which == "all" else [which]
    out = []
    for name in names:
        folder = RAW_DIR / name
        snapshot_download(repo_id=DATASETS[name], repo_type="dataset", local_dir=str(folder))
        size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
        out.append((name, folder, size))
    return out


def keep_prepared(new: Case) -> Case:
    """Re-importing must not undo `evals prepare` or `evals categorize`: keep the existing file's SHAs and merge
    base when they're for the same PR, and its model- or human-sorted agents for the same expected items."""
    path = CASES_DIR / new.source / f"{new.id}.yml"
    if not path.exists():
        return new
    try:
        old = Case.model_validate(yaml.safe_load(path.read_text()))
    except Exception:  # noqa: BLE001  (a broken file is validate's problem; importing rewrites it)
        return new
    if new.base in (None, old.base) and old.base:
        new.base, new.head, new.merge_base = old.base, old.head, old.merge_base
    sorted_before = {e.id: e for e in old.expected if e.category_confidence in ("model", "human")}
    for e in new.expected:
        if e.id in sorted_before:
            e.agent, e.category_confidence = sorted_before[e.id].agent, sorted_before[e.id].category_confidence
    return new


def import_swe_prbench(raw: Path = RAW_DIR / "swe-prbench" / "dataset") -> int:
    """SWE-PRBench: ground truth is substantive human review comments on merged PRs (CC BY 4.0)."""
    count = 0
    for line in (raw / "prs.jsonl").read_text().splitlines():
        pr = json.loads(line)
        ann_path = raw / "annotations" / f"{pr['task_id']}_human.json"
        if not ann_path.exists():
            continue
        ann = json.loads(ann_path.read_text())
        substantive = set(ann["substantive_comment_ids"])
        expected = []
        for c in ann["comments"]:
            if c["comment_id"] not in substantive or c.get("is_reply"):
                continue
            line_no = c.get("line") or line_from_hunk(c.get("diff_hunk"))
            expected.append(Expected(
                id=c["comment_id"], agent=categorize(c["body"]), file=c["file"],
                start_line=line_no, end_line=line_no, title=c["body"].split("\n")[0][:120],
                description=c["body"], evidence_url=pr["pr_url"], category_confidence="keyword",
            ))
        if not expected:
            continue  # no substantive human comments: no ground truth, and not known to be clean either
        write_case(keep_prepared(Case(
            id=f"swe-prbench-{pr['task_id']}", source="swe-prbench", label_quality="confirmed",
            split=split_for(pr["repo"], public=True), repo=pr["repo_clone_url"], pr_url=pr["pr_url"],
            base=pr["base_commit"], head=pr["head_commit"], language=pr.get("language"), title=pr["title"],
            tags=[t for t in (pr.get("pr_type"), pr.get("difficulty")) if t], expected=expected,
            notes="Human comments are incomplete: unmatched findings need judging, not automatic FP.",
        )))
        count += 1
    return count


def _gh_pr_shas(pr_url: str) -> tuple[str | None, str | None]:
    m = re.match(r"https://github.com/([^/]+/[^/]+)/pull/(\d+)", pr_url)
    if not m:
        return None, None
    out = subprocess.run(["gh", "api", f"repos/{m.group(1)}/pulls/{m.group(2)}", "--jq", "[.base.sha,.head.sha]"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return None, None
    base, head = json.loads(out.stdout)
    return base, head


def import_qodo(raw: Path = RAW_DIR / "qodo", resolve_shas: bool = False) -> int:
    """Qodo PR-Review-Bench: real PRs with injected issues (MIT). Every issue is known, so recall is exact."""
    count = 0
    for line in (raw / "git_code_review_bench_100_w_open_prs.jsonl").read_text().splitlines():
        row = json.loads(line)
        url = row["pr_url_to_review"]
        owner_repo, number = re.match(r"https://github.com/([^/]+/[^/]+)/pull/(\d+)", url).groups()
        base, head = _gh_pr_shas(url) if resolve_shas else (None, None)
        expected = []
        for i, issue in enumerate(row["issues"], 1):
            is_rule = bool(issue.get("rule_name"))
            text = f"{issue['title']}\n{issue['description']}"
            expected.append(Expected(
                id=f"q{i}", agent="conventions" if is_rule else categorize(text), file=issue["file_path"],
                start_line=_line(issue.get("start_line")), end_line=_line(issue.get("end_line")),
                rule=issue.get("rule_name"),
                title=issue["title"], description=issue["description"], evidence_url=url,
                category_confidence="exact" if is_rule else "keyword",
            ))
        write_case(keep_prepared(Case(
            id=f"qodo-{row['repo'].lower()}-{number}", source="qodo", label_quality="tool",
            split=split_for(row["repo"], public=True), repo=f"https://github.com/{owner_repo}.git", pr_url=url,
            base=base, head=head or f"refs/pull/{number}/head", title=row["repo"], tags=["injected"],
            expected=expected,
            notes="Injected issues; rule violations use the repo rules in data/raw/qodo/rules_for_repo.jsonl.",
        )))
        count += 1
    return count


def _line(n: int | None) -> int | None:
    return None if n is None else max(1, int(n))  # a few benchmark rows use 0 for "first line"


def _split_symbol(s: str) -> tuple[str | None, str]:
    path, _, name = s.rpartition(":")
    return (path or None), name


def import_blast_fixtures(reviewer_root: Path) -> int:
    """The blast-radius prototype's planted fixture branches (eval/fixtures/*.yml in its repo)."""
    repo_root = reviewer_root.parents[1]
    count = 0
    for p in sorted((reviewer_root / "eval" / "fixtures").glob("*.yml")):
        raw = yaml.safe_load(p.read_text())
        name = p.stem
        expected = []
        for i, e in enumerate(raw.get("expected", []), 1):
            path, _ = _split_symbol(e["symbol"]) if ":" in e["symbol"] and "#" not in e["symbol"] else (None, "")
            expected.append(Expected(
                id=f"e{i}", agent="blast-radius", file=path, symbol=e["symbol"], affected=e.get("affected", []),
                rule=e.get("rule"), title=", ".join(e.get("change", [])),
            ))
        must_not = [MustNotFlag(file=_split_symbol(s)[0], symbol=s) for s in raw.get("must_not_flag", [])]
        write_case(Case(
            id=f"fixture-{name}", source="fixture", label_quality="confirmed", split="dev", repo=os.path.relpath(repo_root, ROOT),
            base="main", head=raw.get("branch", f"fixture/{name}"), title=raw.get("notes", "")[:120],
            tags=["planted", "blast-radius"], clean=not expected, max_inline=raw.get("max_inline"),
            expected=expected, must_not_flag=must_not, notes=raw.get("notes", ""),
        ))
        count += 1
    return count
