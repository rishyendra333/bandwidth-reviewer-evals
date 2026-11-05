"""Data shapes shared by every importer, reviewer adapter and scorer.

A Case is one PR plus what a reviewer should and shouldn't flag on it. A Prediction is what one reviewer
run produced for one case. Both are plain YAML/JSON so cases can be edited by hand and reviewed in PRs.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Agent = Literal["security", "tests", "conventions", "blast-radius", "infra", "general"]
AGENTS: tuple[str, ...] = ("security", "tests", "conventions", "blast-radius", "infra", "general")

# Where a case's labels came from, most to least realistic (eval-design.md section 2).
Source = Literal[
    "fixture",      # planted PRs in our demo repos
    "swe-prbench",  # public: human review comments on merged PRs
    "qodo",         # public: real PRs with injected issues
    "mined",        # source A: our own mining of review comments that led to a fix
    "traced",       # source B: bug fix traced back to the PR that caused it
    "tool",         # source C: mutation, coverage, Infracost, injected secrets
    "planted",      # source D: model-planted bug in a clean PR
    "production",   # source E: promoted from live feedback
]
LabelQuality = Literal["confirmed", "tool", "weak"]  # human-checked | computed by a tool | unreviewed
Split = Literal["dev", "test", "holdout"]


class _Strict(BaseModel):
    """Case files are edited by hand: an unknown key is almost always a typo, so it's an error, not ignored."""

    model_config = ConfigDict(extra="forbid")


class Expected(_Strict):
    """One issue a reviewer should flag."""

    id: str                                   # unique within the case, e.g. "e1"
    agent: Agent = "general"
    file: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    symbol: str | None = None                 # blast radius: changed symbol, "app/pricing.py:segment_count"
    affected: list[str] = []                  # blast radius: callers, "app/bulk_send.py:send_bulk"
    rule: str | None = None                   # e.g. "blast-radius/arity-mismatch", "Package Manager Must Be Yarn v1"
    title: str = ""
    description: str = ""
    evidence_url: str | None = None           # the human comment, fix commit or advisory
    category_confidence: Literal["exact", "keyword", "model", "human"] = "exact"


class MustNotFlag(_Strict):
    file: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    symbol: str | None = None
    why: str = ""


class SynthEdit(_Strict):
    """Replace lines start_line..end_line (1-based, inclusive) of `path`; end_line < start_line inserts."""

    path: str
    start_line: int
    end_line: int
    text: str | None = None                   # literal replacement (planted code)
    generator: str | None = None              # or a spec regenerated at build time, e.g. "secret:aws:17"
    indent: str = ""                          # indent for generated lines (class fields)


class Synthetic(_Strict):
    """How a synthetic head commit is built from a real one (synth.py). `head` is the result."""

    parent: str                               # the real commit the edit is applied to
    edits: list[SynthEdit]
    message: str = "evals: synthetic change"


class Case(_Strict):
    id: str
    source: Source
    label_quality: LabelQuality
    split: Split = "dev"
    repo: str                                 # clone URL, or a local path for fixtures
    pr_url: str | None = None
    base: str | None = None                   # SHA or ref
    head: str | None = None
    merge_base: str | None = None             # filled by `evals prepare`; lets the runner fetch shallow commits
    language: str | None = None
    title: str = ""
    tags: list[str] = []
    clean: bool = False                       # True: nothing should be flagged inline
    max_inline: int | None = None
    expected: list[Expected] = []
    must_not_flag: list[MustNotFlag] = []
    synthetic: Synthetic | None = None        # set for injected and planted cases (tag `synthetic`)
    notes: str = ""

    def agents(self) -> set[str]:
        return {e.agent for e in self.expected}

    @property
    def is_synthetic(self) -> bool:
        return self.synthetic is not None or "synthetic" in self.tags


class PredictedFinding(BaseModel):
    agent: str = "general"
    rule: str | None = None
    file: str | None = None
    line: int | None = None
    end_line: int | None = None
    symbol: str | None = None
    affected: list[str] = []
    title: str = ""
    body: str = ""
    severity: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    inline: bool = True
    fingerprint: str | None = None


class Prediction(BaseModel):
    """One reviewer run on one case. Stored one per line in a predictions JSONL file."""

    case_id: str
    run: int = 0
    reviewer: str                             # e.g. "blast-radius@arm3"
    findings: list[PredictedFinding] = []
    dropped: list[PredictedFinding] = []      # findings the reviewer's own filters removed (contract `dropped`)
    agents: list[dict] = []                   # per-agent status, cost and tokens (contract `agents`)
    status: str = "ok"                        # ok | partial | error: <why> | timeout | rules only
    seconds: float | None = None
    cost: float | None = None
    warnings: list[str] = []                  # contract fields that had to be coerced (see contract.normalize)

    @property
    def failed(self) -> bool:
        """The reviewer didn't produce a usable review (crash, timeout, bad output)."""
        return self.status.startswith("error") or self.status == "timeout"
