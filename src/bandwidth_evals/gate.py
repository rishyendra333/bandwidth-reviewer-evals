"""Release gate (eval-plan.md section 6): may a candidate version replace the current one?

Fails (exit 1) when, on the same cases, the candidate
  - catches significantly fewer expected issues (paired McNemar, p < alpha), or
  - loses more catches than `max_lost_catches` allows (an absolute check for small, deterministic sets such
    as smoke, where a significance test can't fire: 5 lost catches out of 5 still gives p = 0.0625), or
  - is wrong significantly more often (paired sign test over cases, p < alpha), or
  - covers fewer cases or runs than the baseline, or errors on more than `max_error_rate` of its runs, or
  - misses a per-agent target in targets.yml: observed precision and its Wilson lower bound, recall floor,
    and noise on clean PRs. Targets are only enforced once there's enough data; below that the gate reports
    "not enough data" instead of guessing.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import yaml

from .schema import Case, Prediction
from .score import mcnemar_exact, score, wilson
from .store import ROOT

TARGETS_FILE = ROOT / "targets.yml"


def _target(table: dict, agent: str, default: float = 0.0) -> float:
    return float(table.get(agent, table.get("default", default)))


def check(cases: list[Case], base: list[Prediction], cand: list[Prediction], verdicts: dict,
          targets: dict | None = None, names: tuple[str, str] = ("baseline", "candidate"),
          max_lost: int | None = None) -> tuple[str, bool]:
    targets = targets or yaml.safe_load(TARGETS_FILE.read_text())
    if max_lost is None and targets.get("max_lost_catches") is not None:
        max_lost = int(targets["max_lost_catches"])
    alpha = float(targets.get("alpha", 0.05))
    selected = {c.id for c in cases}
    base_runs = Counter(p.case_id for p in base if p.case_id in selected)
    cand_runs = Counter(p.case_id for p in cand if p.case_id in selected)
    common = set(base_runs) & set(cand_runs)
    failures: list[str] = []
    lines = [f"# Gate: {names[1]} vs {names[0]}", ""]
    if not common:
        lines += [f"No cases in common ({len(base_runs)} in the baseline, {len(cand_runs)} in the candidate).", "",
                  "**FAIL: nothing to compare. Run the candidate on the baseline's set.**"]
        return "\n".join(lines) + "\n", False
    # Coverage: a candidate can't pass by skipping cases or runs the baseline has.
    missing = sorted(set(base_runs) - set(cand_runs))
    fewer = sorted(c for c in common if cand_runs[c] < base_runs[c])
    # Reliability: errored and timed-out runs aren't reviews. Too many and the comparison means nothing.
    cand_common = [p for p in cand if p.case_id in common]
    base_common = [p for p in base if p.case_id in common]
    base_errored = sum(1 for p in base_common if p.failed)
    errored = sum(1 for p in cand_common if p.failed)
    max_err = float(targets.get("max_error_rate", 0.05))
    err_rate = errored / len(cand_common)
    cases = [c for c in cases if c.id in common]
    tb, tc = score(cases, base, verdicts), score(cases, cand, verdicts)
    keys = {(c.id, e.id) for c in cases for e in c.expected}
    lost = len({k for k in keys if k in tb.caught_keys and k not in tc.caught_keys})
    gained = len({k for k in keys if k in tc.caught_keys and k not in tb.caught_keys})
    worse = sum(1 for c in cases if tc.case_wrong[c.id] > tb.case_wrong[c.id])
    better = sum(1 for c in cases if tc.case_wrong[c.id] < tb.case_wrong[c.id])
    lines += [f"{len(cases)} cases in common.", "", "| Check | Result | Status |", "| --- | --- | --- |"]
    bad = bool(missing or fewer)
    lines.append(f"| Coverage | missing {len(missing)} of the baseline's cases, fewer runs on {len(fewer)} | "
                 f"{'FAIL' if bad else 'ok'} |")
    if bad:
        failures.append(f"candidate covers less than the baseline (missing {len(missing)} cases, fewer runs on "
                        f"{len(fewer)})")
    if base_common and base_errored / len(base_common) > max_err:
        lines.append(f"| Baseline errors | {base_errored} of {len(base_common)} baseline runs errored | FAIL |")
        failures.append("the baseline itself has errors; re-run the baseline before comparing")
    bad = err_rate > max_err
    lines.append(f"| Errors | {errored} of {len(cand_common)} runs errored or timed out ({err_rate:.0%}; max "
                 f"{max_err:.0%}) | {'FAIL' if bad else 'ok'} |")
    if bad:
        failures.append(f"{errored} runs errored or timed out")

    p_catch = mcnemar_exact(lost, gained)
    bad = lost > gained and p_catch < alpha
    lines.append(f"| Catches | lost {lost}, gained {gained} (p = {p_catch:.3f}) | {'FAIL' if bad else 'ok'} |")
    if bad:
        failures.append("catches fewer issues")
    if max_lost is not None:
        bad = lost > max_lost
        lines.append(f"| Lost catches | {lost} (allowed {max_lost}) | {'FAIL' if bad else 'ok'} |")
        if bad:
            failures.append(f"lost {lost} catches the baseline had")
    p_wrong = mcnemar_exact(worse, better)
    bad = worse > better and p_wrong < alpha
    lines.append(f"| Wrong comments | worse on {worse} cases, better on {better} (p = {p_wrong:.3f}) | "
                 f"{'FAIL' if bad else 'ok'} |")
    if bad:
        failures.append("more wrong comments")

    min_findings, min_expected = int(targets.get("min_findings", 30)), int(targets.get("min_expected", 20))
    for agent in sorted(set(tc.expected) | {k[0] for k in tc.findings if isinstance(k, tuple)}):
        m, v, w = (tc.findings[(agent, k)] for k in ("matched", "valid", "wrong"))
        judged = m + v + w
        want_p = _target(targets.get("precision", {}), agent, 0.8)
        want_lb = float(targets.get("precision_lower_bound", 0.0))
        if judged >= min_findings:
            prec = (m + v) / judged
            lb = wilson(m + v, judged)[0]
            ok = prec >= want_p and lb >= want_lb
            lines.append(f"| {agent} precision | {m + v}/{judged} = {prec:.0%}, lower bound {lb:.0%} "
                         f"(target {want_p:.0%}, bound {want_lb:.0%}) | {'ok' if ok else 'FAIL'} |")
            if not ok:
                failures.append(f"{agent} precision below target")
        else:
            lines.append(f"| {agent} precision | {judged} judged findings (need {min_findings}) | not enough data |")
        want_r = _target(targets.get("recall_floor", {}), agent, 0.0)
        n = tc.expected[agent]
        if want_r and n >= min_expected:
            rec = tc.caught[agent] / n
            ok = rec >= want_r
            lines.append(f"| {agent} recall | {tc.caught[agent]}/{n} = {rec:.0%} (floor {want_r:.0%}) | "
                         f"{'ok' if ok else 'FAIL'} |")
            if not ok:
                failures.append(f"{agent} recall below floor")
    max_noise, min_clean = targets.get("max_clean_noise"), int(targets.get("min_clean_runs", 10))
    if max_noise is not None:
        if tc.clean_runs >= min_clean:
            noise = tc.clean_findings / tc.clean_runs
            ok = noise <= float(max_noise)
            lines.append(f"| Clean-PR noise | {tc.clean_findings} comments over {tc.clean_runs} clean runs = "
                         f"{noise:.2f} per PR (max {max_noise}) | {'ok' if ok else 'FAIL'} |")
            if not ok:
                failures.append("too much noise on clean PRs")
        else:
            lines.append(f"| Clean-PR noise | {tc.clean_runs} clean runs (need {min_clean}) | not enough data |")
    max_comments = targets.get("max_inline_per_pr")
    if max_comments is not None and tc.inline_per_run:
        mean = sum(tc.inline_per_run) / len(tc.inline_per_run)
        ok = mean <= float(max_comments)
        lines.append(f"| Inline comments per PR | mean {mean:.1f} (max {max_comments}) | {'ok' if ok else 'FAIL'} |")
        if not ok:
            failures.append("too many comments per PR")
    lines += ["", f"**{'FAIL: ' + '; '.join(failures) if failures else 'PASS'}**"]
    return "\n".join(lines) + "\n", not failures


def load_targets(path: str | None) -> dict:
    target = Path(path) if path else TARGETS_FILE
    if not target.exists():
        raise SystemExit(f"error: targets file {target} doesn't exist")
    try:
        data = yaml.safe_load(target.read_text())
    except yaml.YAMLError as e:
        raise SystemExit(f"error: {target} isn't valid YAML: {str(e).splitlines()[0]}") from None
    if not isinstance(data, dict):
        raise SystemExit(f"error: {target} should be a mapping of target names to values")
    return data
