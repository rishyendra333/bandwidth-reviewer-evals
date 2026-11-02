"""Turn a reviewer's output into Predictions.

Every agent plugs in the same way: produce one Prediction per case and run. Today that's the blast-radius
prototype, whose own harness writes eval/eval-report.json. A new agent can either add a function here or
write predictions JSONL itself (see schema.Prediction).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .schema import PredictedFinding, Prediction

ARM_NAMES = {1: "diff-only", 2: "agent-no-graph", 3: "blast-radius"}


def from_blast_radius_report(report: Path) -> list[Prediction]:
    """Convert the prototype's eval-report.json. Its findings list mixes inline and summary-only findings."""
    preds = []
    for row in json.loads(report.read_text()):
        for i, run in enumerate(row["runs"]):
            findings = [PredictedFinding(
                agent="blast-radius", rule=f.get("rule_id"), file=f.get("file"), line=f.get("line"),
                end_line=f.get("end_line"), symbol=f.get("symbol"), affected=f.get("affected", []),
                title=f.get("title", ""), body=f.get("body", ""), severity=f.get("severity"),
                confidence=f.get("confidence"),
            ) for f in run["findings"]]
            preds.append(Prediction(
                case_id=f"fixture-{row['case']}", run=i, reviewer=f"blast-radius@{ARM_NAMES.get(row['arm'], row['arm'])}",
                findings=findings, status=run.get("status", "ok"), seconds=run.get("seconds"), cost=run.get("cost"),
            ))
    return preds


def run_blast_radius(reviewer_root: Path, arms: str = "3", runs: int = 1, llm: bool = True) -> list[Prediction]:
    cmd = ["uv", "run", "python", "-m", "blast_radius", "eval", "--set", "fixtures", "--arms", arms,
           "--runs", str(runs), "--yes"]
    if not llm:
        cmd.append("--no-llm")
    subprocess.run(cmd, cwd=reviewer_root, check=True)
    return from_blast_radius_report(reviewer_root / "eval" / "eval-report.json")
