"""Read and write cases (YAML, one file per case) and predictions (JSONL)."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterable
from pathlib import Path

import yaml
from pydantic import ValidationError

from .schema import Case, Prediction

ROOT = Path(__file__).resolve().parents[2]
CASES_DIR = ROOT / "cases"
RAW_DIR = ROOT / "data" / "raw"
RUNS_DIR = ROOT / "runs"


def split_for(key: str, public: bool) -> str:
    """Deterministic split by repo, so one repo's PRs never land in both dev and test.

    Our own cases (mined, traced, tool-labeled) use public=False: about 20% of repos land in holdout and are
    never tuned on. Public benchmark cases (SWE-PRBench, Qodo) use public=True and never go to holdout,
    because vendors and models may already have tuned on them.
    """
    bucket = int(hashlib.sha256(key.encode()).hexdigest(), 16) % 100
    if bucket < 50:
        return "dev"
    if bucket < 80 or public:
        return "test"
    return "holdout"


def write_case(case: Case) -> Path:
    path = CASES_DIR / case.source / f"{case.id}.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = case.model_dump(mode="json", exclude_defaults=True)
    data = {"id": case.id, "source": case.source, "label_quality": case.label_quality, **data}
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110))
    return path


def load_cases(sources: Iterable[str] | None = None, split: str | None = None,
               agent: str | None = None) -> list[Case]:
    dirs = [CASES_DIR / s for s in sources] if sources else sorted(p for p in CASES_DIR.glob("*") if p.is_dir())
    cases = []
    for d in dirs:
        for p in sorted(d.glob("*.yml")):
            try:
                c = Case.model_validate(yaml.safe_load(p.read_text()))
            except (ValidationError, yaml.YAMLError, TypeError) as e:
                # One bad file shouldn't stop a run or a report; `evals validate` reports it as an error.
                print(f"warning: skipping {p.relative_to(CASES_DIR.parent)}: {str(e).splitlines()[0][:160]} "
                      "(run `evals validate`)", file=sys.stderr)
                continue
            if split and c.split != split:
                continue
            if agent and agent not in c.agents() and not c.clean:
                continue
            cases.append(c)
    return cases


class PredictionsError(ValueError):
    pass


def read_predictions(path: Path, repair: bool = False) -> list[Prediction]:
    """Read a predictions JSONL file.

    A torn last line (a run killed mid-write) is skipped with a warning; with `repair=True` the file is also
    rewritten without it. Any other bad line is an error, because silently dropping rows would skew scores.
    """
    if not path.exists():
        raise PredictionsError(f"{path}: no such predictions file (run `evals run` first)")
    lines = [ln for ln in path.read_text(errors="replace").splitlines() if ln.strip()]
    preds = []
    for i, line in enumerate(lines):
        try:
            preds.append(Prediction.model_validate_json(line))
        except ValidationError as e:
            if i == len(lines) - 1 and preds:  # only the last line, after good ones: a torn write
                print(f"warning: {path.name}: last line is incomplete (an interrupted run?); "
                      f"{'removed it' if repair else 'ignoring it'}", file=sys.stderr)
                if repair:
                    write_predictions(path, preds)
                break
            raise PredictionsError(f"{path}: line {i + 1} isn't a prediction: {str(e).splitlines()[0][:160]}") from None
    return preds


def dump_prediction(p: Prediction) -> str:
    row = p.model_dump(mode="json", exclude_defaults=True)
    row["run"], row["status"] = p.run, p.status   # always written, so jq and readers never see null
    return json.dumps(row)


def write_predictions(path: Path, preds: Iterable[Prediction]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for p in preds:
            f.write(dump_prediction(p) + "\n")


def append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")
