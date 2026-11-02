"""Read and write cases (YAML, one file per case) and predictions (JSONL)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

import yaml

from .schema import Case, Prediction

ROOT = Path(__file__).resolve().parents[2]
CASES_DIR = ROOT / "cases"
RAW_DIR = ROOT / "data" / "raw"
RUNS_DIR = ROOT / "runs"


def split_for(key: str, public: bool) -> str:
    """Deterministic split by repo, so one repo's PRs never land in both dev and test.

    Public cases (benchmarks and open-source repos) never go to holdout: models may have trained on them,
    and vendors may have tuned on public benchmarks. Holdout is for private (Bandwidth) repos.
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
            c = Case.model_validate(yaml.safe_load(p.read_text()))
            if split and c.split != split:
                continue
            if agent and agent not in c.agents() and not c.clean:
                continue
            cases.append(c)
    return cases


def read_predictions(path: Path) -> list[Prediction]:
    return [Prediction.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]


def write_predictions(path: Path, preds: Iterable[Prediction]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for p in preds:
            f.write(p.model_dump_json(exclude_defaults=True) + "\n")


def append_jsonl(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")
