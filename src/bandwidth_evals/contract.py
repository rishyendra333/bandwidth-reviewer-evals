"""The reviewer contract (docs/reviewer-contract.md): the one JSON file every reviewer writes in eval mode.

The production reviewer (`bwr review ... --out FILE`) writes it directly. Older reviewers get an adapter here:
`from_blast_radius_log` converts the blast-radius prototype's `--log` file.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .schema import PredictedFinding, Prediction

SCHEMA = "bwr.review/v1"
SCHEMA_RE = re.compile(r"^bwr\.review/v1(\.\d+)?$")  # v1 and its minor versions; v2 may change meanings
SEVERITIES = {"critical", "high", "medium", "low", "info"}


class ContractError(ValueError):
    """The output can't be read as bwr.review/v1 at all (wrong schema version, not an object)."""


def _coerce_finding(f: dict, where: str, warnings: list[str]) -> dict:
    """Make one finding fit the schema the same way every time, recording what had to change."""
    if not isinstance(f, dict):
        raise ContractError(f"{where} is not an object")
    f = dict(f)
    c = f.get("confidence")
    if c is not None:
        try:
            c = float(c)
        except (TypeError, ValueError):
            c = None
        if c is not None and 1 < c <= 100:
            warnings.append(f"{where}: confidence {f['confidence']!r} read as a percentage")
            c = c / 100
        elif c is not None and not 0 <= c <= 1:
            warnings.append(f"{where}: confidence {f['confidence']!r} out of range, dropped")
            c = None
        f["confidence"] = c
    if f.get("example") is not None and not isinstance(f["example"], str):
        f["example"] = json.dumps(f["example"])
        warnings.append(f"{where}: example wasn't a string")
    if f.get("severity") is not None:
        sev = str(f["severity"]).strip().lower()
        if sev not in SEVERITIES:
            warnings.append(f"{where}: unknown severity {f['severity']!r}")
        f["severity"] = sev
    if f.get("placement") not in (None, "inline", "summary"):
        warnings.append(f"{where}: unknown placement {f['placement']!r}, treated as summary")
        f["placement"] = "summary"
    for key in ("affected", "evidence"):
        if f.get(key) is not None and not isinstance(f[key], list):
            f[key] = [str(f[key])]
    return f


def normalize(data: object) -> tuple[dict, list[str]]:
    """Coerce a reviewer's raw JSON before validation. Returns (data, warnings).

    Small mistakes (a percentage confidence, an object as `example`, an odd severity or placement) are fixed
    and recorded, so one sloppy field never throws away a whole review. A different schema major version is
    refused: the fields may mean something else.
    """
    if not isinstance(data, dict):
        raise ContractError("output is not a JSON object")
    schema = str(data.get("schema") or SCHEMA)
    if not SCHEMA_RE.match(schema):
        raise ContractError(f"unsupported schema {schema!r} (expected {SCHEMA})")
    warnings: list[str] = []
    data = dict(data)
    data["findings"] = [_coerce_finding(f, f"findings[{i}]", warnings) for i, f in enumerate(data.get("findings") or [])]
    dropped = []
    for i, d in enumerate(data.get("dropped") or []):
        if isinstance(d, dict) and isinstance(d.get("finding"), dict):
            dropped.append({**d, "finding": _coerce_finding(d["finding"], f"dropped[{i}]", warnings)})
    data["dropped"] = dropped
    if data.get("status") not in (None, "ok", "partial", "error"):
        warnings.append(f"unknown status {data['status']!r}, treated as partial")
        data["status"] = "partial"
    return data, warnings


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)  # unknown fields are ignored, so the contract can grow


class ContractFinding(_Lenient):
    id: str | None = None
    agent: str = "general"
    rule: str | None = None
    severity: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    file: str | None = None
    line: int | None = None
    end_line: int | None = None
    symbol: str | None = None
    affected: list[str] = []
    title: str = ""
    body: str = ""
    example: str | None = None                # concrete failing example (behavior findings)
    suggestion: str | None = None
    evidence: list[str] = []
    deterministic: bool = False               # from a rule; the model may demote it, never drop it
    placement: Literal["inline", "summary"] = "inline"
    fingerprint: str | None = None


class AgentRun(_Lenient):
    name: str
    version: str | None = None
    status: str = "ok"                 # ok | skipped | timeout | error
    seconds: float | None = None
    cost_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None


class Dropped(_Lenient):
    agent: str = "general"
    reason: str = ""                   # below_threshold | unverified_evidence | suppressed | merged | capped | ...
    finding: ContractFinding


class ReviewOutput(_Lenient):
    schema_: str = Field(default=SCHEMA, alias="schema")
    reviewer: str
    reviewer_version: str | None = None
    status: Literal["ok", "partial", "error"] = "ok"
    seconds: float | None = None
    cost_usd: float | None = None
    agents: list[AgentRun] = []
    findings: list[ContractFinding] = []
    dropped: list[Dropped] = []


def _predicted(f: ContractFinding) -> PredictedFinding:
    return PredictedFinding(
        agent=f.agent, rule=f.rule, file=f.file, line=f.line, end_line=f.end_line, symbol=f.symbol,
        affected=f.affected, title=f.title, body=f.body, severity=f.severity, confidence=f.confidence,
        inline=f.placement == "inline", fingerprint=f.fingerprint,
    )


def to_prediction(out: ReviewOutput, case_id: str, run: int, label: str,
                  warnings: list[str] | None = None) -> Prediction:
    failed = [a for a in out.agents if a.status not in ("ok", "skipped")]
    detail = ", ".join(f"{a.name} {a.status}" for a in failed)
    if out.status == "error":
        # The reviewer says nothing useful came out: an error row, so `--retry-errors` redoes it.
        status = f"error: reviewer reported status error{': ' + detail if detail else ''}"
    else:
        status = out.status if not failed else f"partial: {detail}"
    return Prediction(
        warnings=warnings or [],
        case_id=case_id, run=run, reviewer=label, findings=[_predicted(f) for f in out.findings],
        dropped=[_predicted(d.finding) for d in out.dropped], agents=[a.model_dump(exclude_none=True) for a in out.agents],
        status=status, seconds=out.seconds, cost=out.cost_usd,
    )


def _br_finding(f: dict, placement: str) -> ContractFinding:
    return ContractFinding(
        id=f.get("finding_id"), agent="blast-radius", rule=f.get("rule_id"), severity=f.get("severity"),
        confidence=f.get("confidence"), file=f.get("file"), line=f.get("line"), end_line=f.get("end_line"),
        symbol=f.get("symbol"), affected=f.get("affected") or [], title=f.get("title", ""), body=f.get("body", ""),
        suggestion=f.get("suggestion"), evidence=f.get("evidence") or [], placement=placement,
    )


def _br_key(f: dict) -> tuple:
    return (f.get("rule_id"), f.get("file"), f.get("line"), f.get("title"))


def from_blast_radius_log(log: dict, reviewer: str = "blast-radius") -> ReviewOutput:
    """The prototype's run log has posted.inline / posted.summary_only, rule findings and the agent's findings."""
    if not isinstance(log, dict) or not isinstance(log.get("posted", {}), dict):
        raise ContractError("not a blast-radius run log (no `posted` object)")
    posted = log.get("posted", {})
    inline, summary = posted.get("inline") or [], posted.get("summary_only") or []
    agent = log.get("agent") if isinstance(log.get("agent"), dict) else {}
    kept = {_br_key(f) for f in inline + summary}
    produced = list(log.get("rule_findings", [])) + list(agent.get("findings", []))
    dropped = [Dropped(agent="blast-radius", reason="filtered", finding=_br_finding(f, "inline"))
               for f in produced if _br_key(f) not in kept]
    agent_status = agent.get("status")
    run = AgentRun(
        name="blast-radius", version=log.get("version"),
        status="ok" if agent_status in (None, "ok", "forced") else "error",
        seconds=log.get("seconds"), cost_usd=agent.get("estimated_cost_usd", 0.0),
        input_tokens=agent.get("input_tokens"), output_tokens=agent.get("output_tokens"),
        error=None if agent_status in (None, "ok", "forced") else f"{agent_status}: {agent.get('detail') or ''}"[:300],
    )
    return ReviewOutput(
        reviewer=reviewer, reviewer_version=log.get("version"),
        status="ok" if run.status == "ok" else "partial", seconds=log.get("seconds"), cost_usd=run.cost_usd,
        agents=[run], findings=[_br_finding(f, "inline") for f in inline] + [_br_finding(f, "summary") for f in summary],
        dropped=dropped,
    )
