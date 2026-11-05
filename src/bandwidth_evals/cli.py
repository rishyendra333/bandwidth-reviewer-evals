"""Command line: `uv run evals <command>`. `uv run evals --help` lists commands."""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from pathlib import Path

from . import (
    adapters,
    bedrock,
    calibrate,
    categorize,
    doctor,
    gate,
    importers,
    inject,
    judge,
    mine,
    mirrors,
    plant,
    runner,
    trace,
    validate,
)
from .match import match_case
from .schema import AGENTS
from .score import compare, report, score
from .store import (
    RUNS_DIR,
    PredictionsError,
    load_cases,
    read_predictions,
    split_for,
    write_predictions,
)

DEFAULT_REVIEWER = Path(__file__).resolve().parents[3] / "blast-radius-demo" / ".github" / "bandwidth-reviewer"


def cmd_import(a) -> None:
    if a.what in ("swe-prbench", "all"):
        print(f"swe-prbench: {importers.import_swe_prbench()} cases")
    if a.what in ("qodo", "all"):
        print(f"qodo: {importers.import_qodo(resolve_shas=a.resolve_shas)} cases")
    if a.what in ("fixtures", "all"):
        print(f"fixtures: {importers.import_blast_fixtures(Path(a.reviewer))} cases")


def _preds(path: str):
    """Read a predictions file, turning a missing or malformed file into a one-line error."""
    try:
        return read_predictions(Path(path))
    except PredictionsError as e:
        raise SystemExit(f"error: {e}") from None


def cmd_mine(a) -> None:
    mine.require_login()
    try:
        found, clean = mine.mine_repo(a.repo, limit=a.limit, clean_limit=a.clean, since=a.since)
    except RuntimeError as e:
        raise SystemExit(f"error: {e}") from None
    print(f"{a.repo}: {found} cases with fixed comments, {clean} clean candidates (labels are weak; confirm them)")


def cmd_stats(a) -> None:
    _check_agent(a)
    cases = load_cases(a.source, a.split)
    print(f"{len(cases)} cases")
    for name, key in (("source", lambda c: c.source), ("split", lambda c: c.split)):
        print(f"  by {name}: {dict(Counter(map(key, cases)))}")
    for kind, group in (("real", [c for c in cases if not c.is_synthetic]),
                        ("synthetic", [c for c in cases if c.is_synthetic])):
        exp = Counter(e.agent for c in group for e in c.expected)
        print(f"  {kind}: {len(group)} cases, expected issues by agent: {dict(exp) or 'none'}  "
              f"(clean cases: {sum(c.clean for c in group)})")
    for kind, synth_flag in (("real", False), ("synthetic", True)):
        hold = Counter(e.agent for c in cases if c.split == "holdout" and c.is_synthetic == synth_flag
                       for e in c.expected)
        print(f"  holdout (release set), {kind}: {dict(hold) or 'none'}")
    print(f"  (validate wants >= {validate.HOLDOUT_MIN_PER_AGENT} holdout issues per agent, real and synthetic together)")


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


def _check_agent(a) -> None:
    if getattr(a, "agent", None) and a.agent not in AGENTS:
        raise SystemExit(f"error: unknown agent {a.agent!r}; agents: {', '.join(AGENTS)}")


def _load(a):
    _check_agent(a)
    cases = load_cases(a.source, a.split, a.agent)
    return cases, {c.id: c for c in cases}


def cmd_score(a) -> None:
    cases, _ = _load(a)
    preds = _preds(a.predictions)
    verdicts = judge.load_verdicts()
    real, synthetic = [c for c in cases if not c.is_synthetic], [c for c in cases if c.is_synthetic]
    scored = {p.case_id for p in preds}
    text = report(score(real, preds, verdicts), f"Eval report: {Path(a.predictions).name}")
    if any(c.id in scored for c in synthetic):
        # Real and synthetic cases are never mixed into one headline number.
        text += "\n" + report(score(synthetic, preds, verdicts),
                               f"Synthetic cases (injected and planted), reported separately: "
                               f"{Path(a.predictions).name}").replace("# Synthetic", "## Synthetic", 1)
    out = Path(a.out or Path(a.predictions).with_suffix(".md"))
    out.write_text(text)
    print(text)
    print(f"Report written to {out}")


def cmd_compare(a) -> None:
    cases, _ = _load(a)
    pa, pb = _preds(a.a), _preds(a.b)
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
    for p in _preds(a.predictions):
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
    model = bedrock.default_model(a.model or os.environ.get("EVAL_JUDGE_MODEL"))
    client = judge.bedrock_client()
    for case, f in items:
        v = judge.judge_finding(client, model, case, f)
        v["finding"] = f"{f.file}:{f.line} {f.title}\n{f.body}".strip()[:1500]
        judge.record(judge.finding_key(case.id, f), case.id, v, by="model", model=model)
        print(f"{case.id}: {v['verdict']} {v.get('expected_id') or ''} {v.get('reason', '')[:80]}")
    print(f"Judged {len(items)} findings. Have two people re-label a random 10% of these to check the judge agrees.")


def cmd_labels(a) -> None:
    if a.action == "export":
        pending = judge.unapplied_rows()
        if pending and not a.force:
            raise SystemExit(f"{judge.QUEUE_PATH} has {pending} filled-in verdicts that haven't been applied. "
                             "Run `evals labels apply` first, or pass --force to overwrite them.")
        items = _unjudged(a)
        print(f"{judge.write_queue(items)} findings -> {judge.QUEUE_PATH}. Fill in `verdict`, then `evals labels apply`.")
    else:
        if not judge.QUEUE_PATH.exists():
            raise SystemExit(f"error: no label queue at {judge.QUEUE_PATH}; run `evals labels export PREDICTIONS` first")
        applied, skipped = judge.apply_queue()
        print(f"Applied {applied} human verdicts" + (f" ({skipped} already applied, skipped)." if skipped else "."))


def cmd_prepare(a) -> None:
    cases = runner.select(a.set, a.agent, a.source, a.limit) if a.set else load_cases(a.source, a.split, a.agent)
    todo = [c for c in cases if not mirrors.local_path(c) and not c.merge_base]
    if not todo:
        print("Nothing to prepare: every case has its SHAs and merge base.")
        return
    left, why = mirrors.rate_limit_status()
    if left is None:
        raise SystemExit(f"error: can't reach the GitHub API ({why}). Check `gh auth status` and your network.")
    print(f"{len(todo)} cases need preparing; GitHub API calls left this hour: {left}")
    if len(todo) * 2 > left:
        todo = todo[: max(0, left // 2 - 10)]
        print(f"Preparing only {len(todo)} now to stay under the rate limit; run again after it resets.")
    fails = 0
    for i, c in enumerate(todo, 1):
        try:
            done = mirrors.prepare(c)
            print(f"[{i}/{len(todo)}] {c.id}: {done}")
        except mirrors.MirrorError as e:
            fails += 1
            print(f"[{i}/{len(todo)}] {c.id}: FAILED {e}")
    if a.fetch:
        for c in cases:
            try:
                mirrors.ensure(c)
            except mirrors.MirrorError as e:
                fails += 1
                print(f"fetch {c.id}: FAILED {e}")
    print(f"Done. {fails} failed.")
    if fails:
        sys.exit(1)


def cmd_run(a) -> None:
    _check_agent(a)
    cases = runner.select(a.set, a.agent, a.source, a.limit, split=a.split)
    if a.only:
        unknown = set(a.only) - {c.id for c in cases}
        cases = [c for c in cases if c.id in set(a.only)]
        if unknown:
            print(f"warning: not in set {a.set!r} (or filtered out): {', '.join(sorted(unknown))}", file=sys.stderr)
    if not cases:
        raise SystemExit(f"No cases matched (set {a.set!r}" + (f", split {a.split}" if a.split else "")
                         + (f", agent {a.agent}" if a.agent else "") + "). Check `evals stats` for what exists.")
    spec = runner.load_reviewers().get(a.reviewer, {})
    if spec.get("needs_model"):
        if not bedrock.has_credentials():
            raise SystemExit(f"{a.reviewer} calls Bedrock: export AWS_BEARER_TOKEN_BEDROCK first "
                             "(or use blast-radius-rules for a free check).")
    agents = a.agents.split(",") if a.agents else []
    label = a.label or a.reviewer + (f"+{'+'.join(agents)}" if agents else "")
    out = runner.run(a.reviewer, cases, runs=a.runs, workers=a.workers, agents=agents,
                     out=Path(a.out) if a.out else None, timeout=a.timeout, label=label,
                     retry_errors=a.retry_errors, force=a.force)
    print(f"Predictions: {out}\nScore it: uv run evals score {out}")


def cmd_categorize(a) -> None:
    if a.export_sample:
        print(f"{categorize.export_sample(a.export_sample)} items -> {categorize.SAMPLE}. Set `correct_agent` to `ok` "
              "where the model is right or to the right agent where it's wrong, then `evals categorize --apply-sample`.")
        return
    if a.apply_sample:
        if not categorize.SAMPLE.exists():
            raise SystemExit(f"error: no sample at {categorize.SAMPLE}; run `evals categorize --export-sample 50` first")
        checked, right = categorize.apply_sample()
        print(f"Checked {checked}; the model was right on {right} ({right / checked:.0%})." if checked
              else "Nothing checked yet: fill `correct_agent` with `ok` (the model is right) or the right agent.")
        return
    n = categorize.sort_with_model(bedrock.client(), bedrock.default_model(a.model), a.source, a.limit)
    print(f"{n} expected issues sorted by model. Next: `evals categorize --export-sample 50` for a person to check.")


def cmd_calibrate(a) -> None:
    cases, _ = _load(a)
    targets = gate.load_targets(a.targets)
    points, unjudged = calibrate.labeled(cases, _preds(a.predictions), judge.load_verdicts(), a.agent)
    target = gate._target(targets.get("precision", {}), a.agent, 0.8)
    bound = float(targets.get("precision_lower_bound", 0.70))
    need = int(targets.get("min_findings", 30))
    floor, table = calibrate.calibrate(points, target, bound, need)
    print(f"# Calibration: {a.agent}\n\n{len(points)} judged findings, {unjudged} unjudged (run `evals judge` "
          f"first to include them). Target precision {target:.0%}, lower bound {bound:.0%}, at least {need} findings.\n")
    print("| Threshold | Kept | Correct | Precision | Lower bound |\n| --- | --- | --- | --- | --- |")
    for t, n, k, prec, lb in table:
        mark = " ←" if floor is not None and t == floor else ""
        print(f"| {t:.2f}{mark} | {n} | {k} | {prec:.0%} | {lb:.0%} |")
    if floor is None:
        print("\n**No threshold meets the target.** Keep the agent opt-in, or improve it and re-run.")
        sys.exit(1)
    print(f"\n**Floor: {floor:.2f}**")
    if a.manifest:
        calibrate.write_manifest(Path(a.manifest), floor)
        print(f"Wrote thresholds.min_confidence = {floor:.2f} to {a.manifest}; review the change in a PR.")


def cmd_gate(a) -> None:
    cases, _ = _load(a)
    text, ok = gate.check(cases, _preds(a.baseline), _preds(a.candidate),
                          judge.load_verdicts(), gate.load_targets(a.targets),
                          names=(Path(a.baseline).stem, Path(a.candidate).stem), max_lost=a.max_lost)
    print(text)
    if a.out:
        Path(a.out).write_text(text)
    sys.exit(0 if ok else 1)


def cmd_judge_audit(a) -> None:
    if a.action == "export":
        cases = {c.id: c for c in load_cases()}
        print(f"{judge.export_audit(a.n, cases=cases)} verdicts -> {judge.AUDIT_PATH}. Two people fill "
              "`verdict_a` and `verdict_b` (match / valid / invalid / unclear) without discussing, then "
              "`evals judge-audit report`.")
    else:
        if not judge.AUDIT_PATH.exists():
            raise SystemExit(f"error: no audit file at {judge.AUDIT_PATH}; run `evals judge-audit export` first")
        text, trusted = judge.audit_report()
        print(text)
        sys.exit(0 if trusted else 1)


def cmd_inject(a) -> None:
    made, notes = inject.inject(a.source, a.split, limit=a.limit, negatives=a.negatives, seed=a.seed)
    for n in notes:
        print(n)
    print(f"{len(made)} cases written to cases/tool/. Next: `evals validate` and `evals stats`.")


def cmd_trace(a) -> None:
    total, failed = 0, False
    for repo in a.repos:
        n, notes = trace.trace_repo(repo, a.since, limit=a.limit, min_remaining=a.min_remaining)
        total += n
        failed |= n == 0 and any("search failed" in note for note in notes)
        for note in notes:
            print(note)
    print(f"{total} traced cases written or updated in cases/traced/. Next: `evals prepare --source traced`.")
    if failed:
        sys.exit(1)


def cmd_plant(a) -> None:
    if a.menu:
        print(plant.menu())
        return
    made, notes = plant.plant(bedrock.client(), bedrock.default_model(a.model), a.agent, a.type, a.source,
                              a.split, limit=a.limit, seed=a.seed)
    for n in notes:
        print(n)
    print(f"{len(made)} planted cases written to cases/planted/.")


def cmd_validate(a) -> None:
    errors, warnings = validate.validate()
    for w in warnings[: a.max_warnings]:
        print(f"warning: {w}")
    if len(warnings) > a.max_warnings:
        print(f"... and {len(warnings) - a.max_warnings} more warnings")
    for e in errors:
        print(f"ERROR: {e}")
    print(f"{len(errors)} errors, {len(warnings)} warnings")
    sys.exit(1 if errors else 0)


def cmd_download(a) -> None:
    for name, path, size in importers.download(a.dataset):
        print(f"{name}: {path} ({size / 1e6:.1f} MB)")
    print("Next: `evals import all` (only needed if cases/ is missing these sources).")


def cmd_split(a) -> None:
    for repo in a.repos:
        repo = repo.removeprefix("https://github.com/").removesuffix(".git").strip("/")
        print(f"{split_for(repo, public=False):8} {repo}")
    print("(Our own mined, traced and tool cases from a repo all land in its split; public benchmarks never "
          "go to holdout.)")


def cmd_doctor(a) -> None:
    results = doctor.checks(live=a.live, model=a.model)
    for ok, what, fix in results:
        print(f"{'✅' if ok else '❌'} {what}" + ("" if ok or not fix else f"\n   → {fix}"))
    sys.exit(0 if all(ok for ok, _, _ in results) else 1)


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
    p.add_argument("--since", help="only PRs merged on or after this date (YYYY-MM-DD), e.g. 2026-07-01")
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
    p.add_argument("--model", help="Bedrock model ID for the judge (default: EVAL_JUDGE_MODEL or EVAL_MODEL)")
    p.add_argument("--limit", type=int, default=200)
    filters(p)
    p.set_defaults(func=cmd_judge)

    p = sub.add_parser("labels", help="export unjudged findings for people, or apply their verdicts")
    p.add_argument("action", choices=["export", "apply"])
    p.add_argument("predictions", nargs="?")
    p.add_argument("--force", action="store_true", help="export: overwrite a queue that has unapplied verdicts")
    filters(p)
    p.set_defaults(func=cmd_labels)

    p = sub.add_parser("prepare", help="fill SHAs and merge bases with gh; --fetch also downloads the commits")
    p.add_argument("--set", help="named set from eval-sets.yml (default: all cases)")
    p.add_argument("--limit", type=int)
    p.add_argument("--fetch", action="store_true", help="also fetch each case's commits into data/mirrors")
    filters(p)
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("run", help="run a reviewer from reviewers.yml on a case set")
    p.add_argument("--reviewer", required=True)
    p.add_argument("--set", default="smoke", help="named set from eval-sets.yml")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--limit", type=int)
    p.add_argument("--only", nargs="*", help="only these case ids")
    p.add_argument("--agents", help="comma list passed to the reviewer, e.g. security,tests (default: all)")
    p.add_argument("--timeout", type=int, default=900, help="seconds per review")
    p.add_argument("--retry-errors", action="store_true", help="redo runs that errored or timed out")
    p.add_argument("--label", help="name for this run (default: reviewer name)")
    p.add_argument("--out", help="predictions file (default: runs/<label>.jsonl; existing runs are skipped)")
    p.add_argument("--force", action="store_true", help="add to an --out file that holds another reviewer's runs")
    p.add_argument("--source", nargs="*")
    p.add_argument("--split", choices=["dev", "test", "holdout"])
    p.add_argument("--agent", help="only cases with expected issues for this agent (plus clean cases)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("categorize", help="re-sort keyword-sorted expected issues by model; spot-check a sample")
    p.add_argument("--model", help="Bedrock model ID (default: EVAL_MODEL)")
    p.add_argument("--source", nargs="*")
    p.add_argument("--limit", type=int)
    p.add_argument("--export-sample", type=int, metavar="N", help="write N model-sorted items for a person")
    p.add_argument("--apply-sample", action="store_true", help="apply the checked sample")
    p.set_defaults(func=cmd_categorize)

    p = sub.add_parser("calibrate", help="pick an agent's confidence floor from judged eval results")
    p.add_argument("predictions")
    p.add_argument("--agent", required=True)
    p.add_argument("--targets", help="targets file (default: targets.yml)")
    p.add_argument("--manifest", help="agent manifest.yaml to write thresholds.min_confidence into")
    p.add_argument("--source", nargs="*")
    p.add_argument("--split", choices=["dev", "test", "holdout"])
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser("gate", help="pass/fail a candidate against a baseline (exit 1 on fail)")
    p.add_argument("baseline")
    p.add_argument("candidate")
    p.add_argument("--targets", help="targets file (default: targets.yml)")
    p.add_argument("--max-lost", type=int, help="fail if the candidate loses more than N of the baseline's catches "
                   "(use 0 for small deterministic sets like smoke)")
    p.add_argument("--out")
    filters(p)
    p.set_defaults(func=cmd_gate)

    p = sub.add_parser("judge-audit", help="check the LLM judge against two people")
    p.add_argument("action", choices=["export", "report"])
    p.add_argument("-n", type=int, default=40, help="verdicts to sample (export)")
    p.set_defaults(func=cmd_judge_audit)

    p = sub.add_parser("inject-secrets", help="synthetic cases: fake secrets added to real PRs (+ hard negatives)")
    p.add_argument("--source", nargs="*", help="case sources to start from (default: mined)")
    p.add_argument("--split", choices=["dev", "test", "holdout"])
    p.add_argument("--limit", type=int, default=40, help="positive cases (one secret each)")
    p.add_argument("--negatives", type=int, default=10, help="hard-negative cases (placeholder credentials)")
    p.add_argument("--seed", type=int, default=0)
    p.set_defaults(func=cmd_inject)

    p = sub.add_parser("trace", help="traced cases: later bug fixes blamed back to the PR that caused them")
    p.add_argument("repos", nargs="+", help="owner/name ...")
    p.add_argument("--since", default="2026-01-01", help="fix PRs merged on or after this date")
    p.add_argument("--limit", type=int, default=30, help="fix PRs per repo")
    p.add_argument("--min-remaining", type=int, default=500, help="stop when fewer GitHub API calls are left")
    p.set_defaults(func=cmd_trace)

    p = sub.add_parser("plant", help="synthetic cases: a model plants one bug of a chosen type in a clean PR")
    p.add_argument("--agent", default="security")
    p.add_argument("--type", help="bug type (see --menu); default: rotate through the agent's types")
    p.add_argument("--menu", action="store_true", help="list bug types per agent")
    p.add_argument("--model", help="Bedrock model ID (default: EVAL_MODEL)")
    p.add_argument("--source", nargs="*", help="case sources to start from (default: mined)")
    p.add_argument("--split", choices=["dev", "test", "holdout"])
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--seed", type=int, default=0)
    p.set_defaults(func=cmd_plant)

    p = sub.add_parser("validate", help="check all case files (exit 1 on errors)")
    p.add_argument("--max-warnings", type=int, default=20)
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("download", help="download the public benchmark datasets into data/raw",
                       description="Downloads SWE-PRBench (about 50 MB, CC BY 4.0) and Qodo PR-Review-Bench (under 1 MB, MIT) "
                       "from Hugging Face into data/raw. Only needed to re-import public cases (`evals import`); the case "
                       "files in cases/ are already committed.")
    p.add_argument("--dataset", choices=["swe-prbench", "qodo", "all"], default="all")
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("split", help="which split a repo's own cases land in (dev, test or holdout)")
    p.add_argument("repos", nargs="+", help="owner/name ...")
    p.set_defaults(func=cmd_split)

    p = sub.add_parser("doctor", help="check this machine is ready to run evals")
    p.add_argument("--live", action="store_true", help="also make one tiny Bedrock call")
    p.add_argument("--model")
    p.set_defaults(func=cmd_doctor)

    a = ap.parse_args()
    if a.cmd == "labels" and a.action == "export" and not a.predictions:
        ap.error("labels export needs a predictions file")
    a.func(a)


if __name__ == "__main__":
    main()
