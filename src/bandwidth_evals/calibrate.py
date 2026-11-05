"""Pick an agent's confidence floor from eval results (production spec 11.5).

Every judged finding is labeled correct (matched, or judged a valid new issue) or wrong (hit a must-not-flag
item, was inline on a clean case, or was judged invalid). Unjudged findings are left out and counted, so run
`evals judge` (or `labels apply`) first. The floor is the lowest confidence at which the findings at or above it
reach the precision target AND a Wilson lower bound of at least `precision_lower_bound`, with at least
`min_findings` of them.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from .judge import finding_key
from .match import match_case
from .schema import Case, Prediction
from .score import wilson


def labeled(cases: list[Case], preds: list[Prediction], verdicts: dict, agent: str) -> tuple[list[tuple[float, bool]], int]:
    """(confidence, correct) for each judged finding of `agent`, and the number of unjudged ones."""
    by_id = {c.id: c for c in cases}
    out, unjudged = [], 0
    for p in preds:
        case = by_id.get(p.case_id)
        if not case:
            continue
        cm = match_case(case, p.findings)
        ids = {e.id for e in case.expected}
        for i, f in enumerate(cm.findings):
            if f.agent != agent:
                continue
            conf = 1.0 if f.confidence is None else f.confidence
            if i in cm.matched:
                out.append((conf, True))
            elif i in cm.forbidden:
                out.append((conf, False))
            else:
                v = verdicts.get(finding_key(case.id, f), {})
                if v.get("verdict") == "match" and v.get("expected_id") in ids or v.get("verdict") == "valid":
                    out.append((conf, True))
                elif v.get("verdict") == "invalid":
                    out.append((conf, False))
                else:
                    unjudged += 1
    return out, unjudged


def calibrate(points: list[tuple[float, bool]], target: float, lower_bound: float,
              min_findings: int) -> tuple[float | None, list[tuple[float, int, int, float, float]]]:
    """Return (floor or None, table of (threshold, kept, correct, precision, lower bound))."""
    table = []
    floor = None
    for t in sorted({c for c, _ in points}):
        kept = [ok for c, ok in points if c >= t]
        k, n = sum(kept), len(kept)
        prec = k / n if n else 0.0
        lb = wilson(k, n)[0]
        table.append((t, n, k, prec, lb))
        if floor is None and n >= min_findings and prec >= target and lb >= lower_bound:
            floor = t
    return floor, table


def write_manifest(path: Path, floor: float) -> None:
    """Set thresholds.min_confidence in an agent manifest, keeping the rest of the file."""
    data = yaml.safe_load(path.read_text()) or {}
    data.setdefault("thresholds", {})["min_confidence"] = round(floor, 3)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
