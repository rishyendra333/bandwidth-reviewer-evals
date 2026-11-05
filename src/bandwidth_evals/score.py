"""Metrics and reports (eval-design.md 4.3).

Precision is reported two ways, following ReviewBench:
  grounded   matched / all findings. Unjudged findings count as not correct, so it's a lower bound and
             comparable across versions.
  augmented  (matched + valid new) / judged findings. Credits real issues the labels missed.
Recall counts an expected issue as caught when more than half of the runs catch it.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .judge import finding_key
from .match import match_case
from .schema import Case, Prediction


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (max(0.0, (c - r) / d), min(1.0, (c + r) / d))


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value from the discordant counts b and c."""
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(0, min(b, c) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


@dataclass
class Tally:
    findings: Counter = field(default_factory=Counter)   # per finding agent: matched/valid/wrong/unjudged
    expected: Counter = field(default_factory=Counter)   # per expected agent: total
    caught: Counter = field(default_factory=Counter)     # per expected agent: caught
    clean_runs: int = 0
    clean_findings: int = 0
    by_source: dict = field(default_factory=lambda: defaultdict(Counter))
    missed: list = field(default_factory=list)            # (case_id, expected)
    caught_keys: set = field(default_factory=set)        # (case_id, expected_id)
    case_wrong: Counter = field(default_factory=Counter)  # case_id -> wrong findings across runs
    cases_scored: int = 0
    runs: int = 0
    cost: float = 0.0
    inline_per_run: list = field(default_factory=list)   # inline findings per case-run (comments per PR)
    duplicates: int = 0                                   # extra findings on an issue already caught in that run
    matched_findings: int = 0
    severity: Counter = field(default_factory=Counter)
    seconds: list = field(default_factory=list)
    costs: list = field(default_factory=list)
    run_status: Counter = field(default_factory=Counter)  # ok / partial / error / timeout
    agent_errors: Counter = field(default_factory=Counter)
    contract_warnings: list = field(default_factory=list)  # (case_id, warning), from contract coercion
    dropped_true_positives: int = 0                       # issues the reviewer found, then its own filters removed
    errored_runs: int = 0                                 # crashed / timed out / bad output: counted as misses,
                                                          # left out of noise and comments-per-PR


def score(cases: list[Case], preds: list[Prediction], verdicts: dict[str, dict]) -> Tally:
    by_case: dict[str, list[Prediction]] = defaultdict(list)
    for p in preds:
        by_case[p.case_id].append(p)
    t = Tally()
    for case in cases:
        runs = by_case.get(case.id)
        if not runs:
            continue
        t.cases_scored += 1
        t.runs = max(t.runs, len(runs))
        hits: Counter = Counter()
        for p in runs:
            t.cost += p.cost or 0
            t.costs.append(p.cost or 0.0)
            if p.seconds is not None:
                t.seconds.append(p.seconds)
            t.run_status[p.status.split(":")[0]] += 1
            t.contract_warnings += [(p.case_id, w) for w in p.warnings]
            for a in p.agents:
                if a.get("status") not in (None, "ok", "skipped"):
                    t.agent_errors[a.get("name", "?")] += 1
            if p.failed:
                t.errored_runs += 1  # no review happened: it catches nothing, but it isn't a quiet clean PR either
                continue
            cm = match_case(case, p.findings)
            caught = set(cm.caught)
            t.inline_per_run.append(len(cm.findings))
            t.matched_findings += len(cm.matched)
            t.duplicates += len(cm.matched) - len(set(cm.matched.values()))
            t.severity.update(f.severity or "unset" for f in cm.findings)
            if p.dropped:
                t.dropped_true_positives += len(match_case(case, p.dropped, inline_only=False).caught - caught)
            for i, f in enumerate(cm.findings):
                agent = f.agent
                if i in cm.matched:
                    kind = "matched"
                elif i in cm.forbidden:
                    kind = "wrong"
                else:
                    v = verdicts.get(finding_key(case.id, f), {})
                    if v.get("verdict") == "match" and v.get("expected_id") in {e.id for e in case.expected}:
                        kind = "matched"
                        caught.add(v["expected_id"])
                    else:
                        kind = {"valid": "valid", "invalid": "wrong"}.get(v.get("verdict"), "unjudged")
                t.findings[(agent, kind)] += 1
                t.by_source[case.source][kind] += 1
                if kind == "wrong":
                    t.case_wrong[case.id] += 1
            hits.update(caught)
            if case.clean:
                t.clean_runs += 1
                t.clean_findings += len(cm.findings)
        need = len(runs) // 2 + 1
        for e in case.expected:
            t.expected[e.agent] += 1
            if hits[e.id] >= need:
                t.caught[e.agent] += 1
                t.caught_keys.add((case.id, e.id))
            else:
                t.missed.append((case.id, e))
    return t


def _pct(k: int, n: int) -> str:
    if n == 0:
        return "–"
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {k / n:.0%} ({lo:.0%}–{hi:.0%})"


def report(t: Tally, title: str) -> str:
    agents = sorted({a for a in t.expected} | {k[0] for k in t.findings if isinstance(k, tuple)})
    out = [f"# {title}", "",
           f"{t.cases_scored} cases scored, up to {t.runs} run(s) each. Cost ${t.cost:.2f}. "
           "Intervals are 95% Wilson; small sets give wide intervals.", "",
           "| Agent | Recall (expected caught) | Grounded precision | Augmented precision | Findings: matched / valid / wrong / unjudged |",
           "| --- | --- | --- | --- | --- |"]
    tot = Counter()
    for a in agents:
        m, v, w, u = (t.findings[(a, k)] for k in ("matched", "valid", "wrong", "unjudged"))
        tot.update(matched=m, valid=v, wrong=w, unjudged=u, exp=t.expected[a], caught=t.caught[a])
        out.append(f"| {a} | {_pct(t.caught[a], t.expected[a])} | {_pct(m, m + v + w + u)} | "
                   f"{_pct(m + v, m + v + w)} | {m} / {v} / {w} / {u} |")
    out.append(f"| **all** | {_pct(tot['caught'], tot['exp'])} | "
               f"{_pct(tot['matched'], tot['matched'] + tot['valid'] + tot['wrong'] + tot['unjudged'])} | "
               f"{_pct(tot['matched'] + tot['valid'], tot['matched'] + tot['valid'] + tot['wrong'])} | "
               f"{tot['matched']} / {tot['valid']} / {tot['wrong']} / {tot['unjudged']} |")
    if t.clean_runs:
        out += ["", f"**Clean-PR noise:** {t.clean_findings} inline findings over {t.clean_runs} clean case-runs "
                    f"({t.clean_findings / t.clean_runs:.2f} per PR)."]
    out += ["", "## By source", "", "| Source | matched | valid | wrong | unjudged |", "| --- | --- | --- | --- | --- |"]
    for s, c in sorted(t.by_source.items()):
        out.append(f"| {s} | {c['matched']} | {c['valid']} | {c['wrong']} | {c['unjudged']} |")
    if tot["unjudged"]:
        out += ["", f"{tot['unjudged']} findings are unjudged. Run `evals judge` or `evals labels export`, "
                    "then score again; augmented precision only counts judged findings."]
    out += review_quality(t)
    if t.missed:
        out += ["", "## Missed (first 30)", ""]
        for case_id, e in t.missed[:30]:
            where = e.symbol or (f"{e.file}:{e.start_line}" if e.start_line else e.file or "")
            out.append(f"- `{case_id}` [{e.agent}] {where}: {(e.title or e.description)[:100]}")
    return "\n".join(out) + "\n"


def quantile(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def review_quality(t: Tally) -> list[str]:
    """What a PR author would experience: how many comments, how repetitive, how slow, how costly."""
    runs = len(t.inline_per_run)
    if not runs:
        status = ", ".join(f"{k} {v}" for k, v in t.run_status.most_common()) or "no runs"
        return ["", "## Review quality", "", "| Measure | Value |", "| --- | --- |", f"| Run status | {status} |",
                "", f"**No reviews completed.** {t.errored_runs} runs errored or timed out; check the logs in "
                "`runs/_work/` and re-run with `--retry-errors`."]
    mean = sum(t.inline_per_run) / runs
    dup = f"{t.duplicates}/{t.matched_findings} = {t.duplicates / t.matched_findings:.0%}" if t.matched_findings else "–"
    sev = ", ".join(f"{k} {v}" for k, v in sorted(t.severity.items(), key=lambda kv: -kv[1])) or "–"
    status = ", ".join(f"{k} {v}" for k, v in t.run_status.most_common())
    lines = ["", "## Review quality", "",
             "| Measure | Value |", "| --- | --- |",
             f"| Inline comments per PR | mean {mean:.1f}, p90 {quantile(t.inline_per_run, 0.9):.0f} |",
             f"| Duplicate comments (same issue twice in one review) | {dup} |",
             f"| Comments by severity | {sev} |",
             f"| Time per review | p50 {quantile(t.seconds, 0.5):.0f}s, p95 {quantile(t.seconds, 0.95):.0f}s |",
             f"| Cost per review | mean ${(sum(t.costs) / runs):.4f}, p95 ${quantile(t.costs, 0.95):.4f} |",
             f"| Run status | {status} |"]
    if t.agent_errors:
        lines.append(f"| Agent errors | {', '.join(f'{k} {v}' for k, v in t.agent_errors.most_common())} |")
    if t.contract_warnings:
        first = t.contract_warnings[0]
        lines.append(f"| Contract fields the runner had to fix | {len(t.contract_warnings)} (first: {first[0]}: {first[1][:80]}) |")
    if t.dropped_true_positives:
        lines.append(f"| Real issues removed by the reviewer's own filters | {t.dropped_true_positives} |")
    return lines


def compare(a: Tally, b: Tally, keys: set[tuple[str, str]], name_a: str, name_b: str) -> str:
    """Paired comparison on the same expected items and the same cases."""
    only_a = len({k for k in keys if k in a.caught_keys and k not in b.caught_keys})
    only_b = len({k for k in keys if k in b.caught_keys and k not in a.caught_keys})
    cases = set(a.case_wrong) | set(b.case_wrong)
    fewer_wrong_b = sum(1 for c in cases if b.case_wrong[c] < a.case_wrong[c])
    fewer_wrong_a = sum(1 for c in cases if a.case_wrong[c] < b.case_wrong[c])
    return "\n".join([
        f"# {name_a} vs {name_b}", "",
        f"Expected issues compared: {len(keys)}",
        f"- caught only by {name_a}: {only_a}",
        f"- caught only by {name_b}: {only_b}",
        f"- McNemar exact p = {mcnemar_exact(only_a, only_b):.3f}",
        "",
        f"Cases with fewer wrong findings: {name_a} {fewer_wrong_a}, {name_b} {fewer_wrong_b} "
        f"(sign test p = {mcnemar_exact(fewer_wrong_a, fewer_wrong_b):.3f})",
        "",
        "p < 0.05 means the difference is unlikely to be chance. Otherwise the versions are not distinguishable "
        "on this set.",
    ]) + "\n"
