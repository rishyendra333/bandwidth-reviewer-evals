"""Command line: `uv run evals <command>`. `uv run evals --help` lists commands."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from . import adapters, importers, judge, mine
from .match import match_case
from .score import compare, report, score
from .store import RUNS_DIR, load_cases, read_predictions, write_predictions

DEFAULT_REVIEWER = Path(__file__).resolve().parents[3] / "blast-radius-demo" / ".github" / "bandwidth-reviewer"


def cmd_import(a) -> None:
    if a.what in ("swe-prbench", "all"):
        print(f"swe-prbench: {importers.import_swe_prbench()} cases")
    if a.what in ("qodo", "all"):
        print(f"qodo: {importers.import_qodo(resolve_shas=a.resolve_shas)} cases")
    if a.what in ("fixtures", "all"):
        print(f"fixtures: {importers.import_blast_fixtures(Path(a.reviewer))} cases")


def cmd_mine(a) -> None:
    found, clean = mine.mine_repo(a.repo, limit=a.limit, clean_limit=a.clean)
    print(f"{a.repo}: {found} cases with fixed comments, {clean} clean candidates (labels are weak; confirm them)")


def cmd_stats(a) -> None:
    cases = load_cases(a.source, a.split)
    print(f"{len(cases)} cases")
    for name, key in (("source", lambda c: c.source), ("split", lambda c: c.split)):
        print(f"  by {name}: {dict(Counter(map(key, cases)))}")
    exp = Counter(e.agent for c in cases for e in c.expected)
    print(f"  expected issues by agent: {dict(exp)}  (clean cases: {sum(c.clean for c in cases)})")


def cmd_run_blast(a) -> None:
    preds = adapters.run_blast_radius(Path(a.reviewer), arms=a.arms, runs=a.runs, llm=not a.no_llm)
    # One file per arm: scoring groups runs by case, so arms must not share a file.
    by_arm: dict[str, list] = {}
    for p in preds:
        by_arm.setdefault(p.reviewer.split("@")[-1], []).append(p)
    for arm, arm_preds in by_arm.items():
        out = Path(a.out_dir) / f"{arm}.jsonl"
        write_predictions(out, arm_preds)
        print(f"{len(arm_preds)} predictions -> {out}")


def _load(a):
    cases = load_cases(a.source, a.split, a.agent)
    return cases, {c.id: c for c in cases}


def cmd_score(a) -> None:
    cases, _ = _load(a)
    preds = read_predictions(Path(a.predictions))
    text = report(score(cases, preds, judge.load_verdicts()), f"Eval report: {Path(a.predictions).name}")
    out = Path(a.out or Path(a.predictions).with_suffix(".md"))
    out.write_text(text)
    print(text)
    print(f"Report written to {out}")


def cmd_compare(a) -> None:
    cases, _ = _load(a)
    pa, pb = read_predictions(Path(a.a)), read_predictions(Path(a.b))
    common = {p.case_id for p in pa} & {p.case_id for p in pb}
    cases = [c for c in cases if c.id in common]
    verdicts = judge.load_verdicts()
    ta, tb = score(cases, pa, verdicts), score(cases, pb, verdicts)
    keys = {(c.id, e.id) for c in cases for e in c.expected}
    print(compare(ta, tb, keys, Path(a.a).stem, Path(a.b).stem))


def _unjudged(a):
    cases, by_id = _load(a)
    verdicts = judge.load_verdicts()
    items = []
    for p in read_predictions(Path(a.predictions)):
        case = by_id.get(p.case_id)
        if not case:
            continue
        cm = match_case(case, p.findings)
        items += [(case, cm.findings[i]) for i in cm.unmatched
                  if judge.finding_key(case.id, cm.findings[i]) not in verdicts]
    return items


def cmd_judge(a) -> None:
    items = _unjudged(a)[: a.limit]
    if not items:
        print("Nothing to judge: every finding is matched or already has a verdict.")
        return
    client = judge.bedrock_client()
    for case, f in items:
        v = judge.judge_finding(client, a.model, case, f)
        judge.record(judge.finding_key(case.id, f), case.id, v, by="model", model=a.model)
        print(f"{case.id}: {v['verdict']} {v.get('expected_id') or ''} {v.get('reason', '')[:80]}")
    print(f"Judged {len(items)} findings. Have two people re-label a random 10% of these to check the judge agrees.")


def cmd_labels(a) -> None:
    if a.action == "export":
        items = _unjudged(a)
        print(f"{judge.write_queue(items)} findings -> {judge.QUEUE_PATH}. Fill in `verdict`, then `evals labels apply`.")
    else:
        print(f"Applied {judge.apply_queue()} human verdicts.")


def main() -> None:
    ap = argparse.ArgumentParser(prog="evals", description="Bandwidth reviewer evals")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def filters(p):
        p.add_argument("--source", nargs="*", help="case sources (folders under cases/)")
        p.add_argument("--split", choices=["dev", "test", "holdout"])
        p.add_argument("--agent", help="only cases with expected issues for this agent (plus clean cases)")

    p = sub.add_parser("import", help="import public benchmarks and fixtures into cases/")
    p.add_argument("what", choices=["swe-prbench", "qodo", "fixtures", "all"])
    p.add_argument("--resolve-shas", action="store_true", help="qodo: look up base/head SHAs with gh (100 calls)")
    p.add_argument("--reviewer", default=str(DEFAULT_REVIEWER), help="blast-radius reviewer folder (fixtures)")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("mine", help="mine review comments that led to a fix from a GitHub repo")
    p.add_argument("repo", help="owner/name")
    p.add_argument("--limit", type=int, default=30, help="merged PRs to scan")
    p.add_argument("--clean", type=int, default=10, help="max clean-PR candidates to keep")
    p.set_defaults(func=cmd_mine)

    p = sub.add_parser("stats", help="count cases")
    filters(p)
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("run-blast-radius", help="run the blast-radius prototype on its fixtures")
    p.add_argument("--reviewer", default=str(DEFAULT_REVIEWER))
    p.add_argument("--arms", default="3")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--no-llm", action="store_true", help="rules only, no Bedrock")
    p.add_argument("--out-dir", default=str(RUNS_DIR), help="writes <arm>.jsonl per arm")
    p.set_defaults(func=cmd_run_blast)

    p = sub.add_parser("score", help="score a predictions file")
    p.add_argument("predictions")
    p.add_argument("--out")
    filters(p)
    p.set_defaults(func=cmd_score)

    p = sub.add_parser("compare", help="paired comparison of two predictions files")
    p.add_argument("a")
    p.add_argument("b")
    filters(p)
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("judge", help="LLM-judge unmatched findings on Bedrock")
    p.add_argument("predictions")
    p.add_argument("--model", required=True, help="Bedrock model ID for the judge")
    p.add_argument("--limit", type=int, default=200)
    filters(p)
    p.set_defaults(func=cmd_judge)

    p = sub.add_parser("labels", help="export unjudged findings for people, or apply their verdicts")
    p.add_argument("action", choices=["export", "apply"])
    p.add_argument("predictions", nargs="?")
    filters(p)
    p.set_defaults(func=cmd_labels)

    a = ap.parse_args()
    if a.cmd == "labels" and a.action == "export" and not a.predictions:
        ap.error("labels export needs a predictions file")
    a.func(a)


if __name__ == "__main__":
    main()
