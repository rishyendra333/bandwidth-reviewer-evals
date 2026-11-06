"""Step 1 of scoring: rule-based matching of a run's findings to a case's labels (eval-design.md 4.2).

Each finding ends up as exactly one of:
  matched    names an expected issue (true positive)
  forbidden  hits a must-not-flag item, or is inline on a clean case (false positive)
  unmatched  neither; the judge or a person decides whether it's a valid new issue or wrong
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .schema import Case, Expected, MustNotFlag, PredictedFinding

LINE_SLACK = 3


def _norm(path: str | None) -> str:
    return (path or "").strip().lstrip("./")


def same_file(a: str | None, b: str | None) -> bool:
    a, b = _norm(a), _norm(b)
    return bool(a and b) and (a == b or a.endswith("/" + b) or b.endswith("/" + a))


def lines_overlap(f: PredictedFinding, start: int | None, end: int | None) -> bool:
    if start is None or f.line is None:
        return True  # one side has no line: file-level match only
    f_end = f.end_line or f.line
    end = end or start
    return f.line - LINE_SLACK <= end and start - LINE_SLACK <= f_end


def _name(ref: str) -> str:
    """'app/bulk_send.py:send_bulk' or 'app/bulk_send.py:22 send_bulk' -> 'send_bulk'."""
    return ref.split(":")[-1].split()[-1] if ref else ""


def _mentions(f: PredictedFinding, name: str) -> bool:
    if not name:
        return False
    text = " ".join([f.symbol or "", f.title, f.body, " ".join(f.affected)])
    return name in text


def matches(f: PredictedFinding, e: Expected) -> bool:
    if e.symbol:
        # Blast radius: the finding must name the changed symbol (or sit on its file) and one affected caller.
        if not (_mentions(f, _name(e.symbol)) or (e.file and same_file(f.file, e.file))):
            return False
        return not e.affected or any(_mentions(f, _name(a)) for a in e.affected)
    return same_file(f.file, e.file) and lines_overlap(f, e.start_line, e.end_line)


def forbidden(f: PredictedFinding, m: MustNotFlag) -> bool:
    if m.symbol and f.symbol:
        return _name(m.symbol) == _name(f.symbol)
    if m.symbol:
        return _mentions(f, _name(m.symbol)) and (not m.file or same_file(f.file, m.file))
    return same_file(f.file, m.file) and lines_overlap(f, m.start_line, m.end_line)


@dataclass
class CaseMatch:
    case: Case
    findings: list[PredictedFinding]
    matched: dict[int, str] = field(default_factory=dict)    # finding index -> expected id
    forbidden: list[int] = field(default_factory=list)
    unmatched: list[int] = field(default_factory=list)

    @property
    def caught(self) -> set[str]:
        return set(self.matched.values())


def match_case(case: Case, findings: list[PredictedFinding], inline_only: bool = True) -> CaseMatch:
    pool = [f for f in findings if f.inline or not inline_only]
    cm = CaseMatch(case, pool)
    taken: set[str] = set()
    for i, f in enumerate(pool):
        # Prefer an expected item of the finding's own agent, then one not yet caught, so a security finding
        # near a blast-radius issue counts for the security issue, and two findings on one issue count once.
        hits = [e for e in case.expected if matches(f, e)]
        if f.agent and f.agent != "general":
            own = [e for e in hits if e.agent == f.agent]
            # Other agents' issues only as a fallback, and never on confirmed cases: there the agent label is
            # known, so one agent's finding can't earn credit for another agent's issue.
            hits = own if own or case.label_quality == "confirmed" else hits
        hit = next((e for e in hits if e.id not in taken), hits[0] if hits else None)
        if hit:
            cm.matched[i] = hit.id
            taken.add(hit.id)
        elif case.clean or any(forbidden(f, m) for m in case.must_not_flag):
            cm.forbidden.append(i)
        else:
            cm.unmatched.append(i)
    return cm
