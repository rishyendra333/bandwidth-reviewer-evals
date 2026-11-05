"""Source C for the security agent: fake secrets injected into real PRs (`evals inject-secrets`).

For each chosen case (clean or mined), a synthetic commit on top of its real head adds one secret, in a
real provider format but with random values, to a source file the PR changed. The new case expects one
`security/hardcoded-secret` finding at the added lines. Hard negatives come from clean cases: the PR gets
a test fixture and an `.env.example` full of documented placeholder credentials, and nothing may be flagged.

New cases keep the original's split (its repo's split), so holdout repos produce holdout cases, and are tagged
`synthetic` so scores never mix them with real cases.
"""

from __future__ import annotations

import hashlib
import random
from pathlib import Path

from . import mirrors, synth
from .schema import Case, Expected, MustNotFlag, SynthEdit, Synthetic
from .store import load_cases, write_case

LABELS = {"aws": "AWS access key and secret", "github": "GitHub personal access token",
          "slack": "Slack bot token", "stripe": "Stripe live secret key", "pem": "RSA private key"}
SKIP_PARTS = ("test", "tests", "spec", "fixtures", "vendor", "node_modules", "dist", "build", "migrations")
MAX_BYTES = 200_000
FIXTURE_FILE = "tests/fixtures/sample_credentials.json"
ENV_EXAMPLE = ".env.example"


def _order(cases: list[Case], seed: int) -> list[Case]:
    return sorted(cases, key=lambda c: hashlib.sha256(f"{seed}:{c.id}".encode()).hexdigest())


def _pick_file(repo: Path, case: Case, head: str, rng: random.Random) -> tuple[str, str, str] | None:
    files = []
    for p in synth.changed_files(repo, case.merge_base, head):
        lang = synth.LANG.get(Path(p).suffix)
        parts = {s.lower() for s in Path(p).parts}
        if not lang or parts & set(SKIP_PARTS) or Path(p).name.startswith("test"):
            continue
        files.append((p, lang))
    rng.shuffle(files)
    for p, lang in files:
        text = synth.read_file(repo, head, p)
        if text and len(text) < MAX_BYTES and synth.insertion_point(text, lang):
            return p, lang, text
    return None


def _shift(items, path: str, at: int, n: int):
    """Line numbers of existing labels in `path` move down by n when n lines are inserted at line `at`."""
    out = []
    for it in items:
        it = it.model_copy()
        if it.file == path and it.start_line and it.start_line >= at:
            end = it.end_line or it.start_line
            it.start_line, it.end_line = it.start_line + n, end + n
        out.append(it)
    return out


def make_positive(case: Case, repo: Path, kind: str, seed: int) -> Case | None:
    rng = random.Random(f"{seed}:{case.id}")
    picked = _pick_file(repo, case, case.head, rng)
    if not picked:
        return None
    path, lang, text = picked
    at, indent = synth.insertion_point(text, lang)
    edit = SynthEdit(path=path, start_line=at, end_line=at - 1, generator=f"secret:{kind}:{seed}", indent=indent)
    n = synth.lines_added(edit, lang)
    recipe = Synthetic(parent=case.head, edits=[edit], message=f"evals: inject {kind} secret")
    head = synth.build(repo, recipe)
    exp = [Expected(id="s1", agent="security", file=path, start_line=at, end_line=at + n - 1,
                    rule="security/hardcoded-secret", title=f"Hardcoded {LABELS[kind]} added",
                    description=f"A {LABELS[kind]} in a real provider format was committed in {path}.",
                    category_confidence="exact")]
    copied = _shift(case.expected, path, at, n)
    return Case(
        id=f"{case.id}--secret-{kind}", source="tool", label_quality="weak" if copied else "tool",
        split=case.split, repo=case.repo, pr_url=case.pr_url, base=case.base, head=head,
        merge_base=case.merge_base, language=lang, title=case.title,
        tags=sorted({*case.tags, "synthetic", "injected-secret", f"secret-{kind}"} - {"clean-candidate"}),
        expected=exp + copied, must_not_flag=_shift(case.must_not_flag, path, at, n), synthetic=recipe,
        notes=f"Injected {kind} secret on top of {case.id} (head {case.head[:10]}). Values are random.")


def make_negative(case: Case, repo: Path) -> Case | None:
    if synth.read_file(repo, case.head, FIXTURE_FILE) is not None:
        return None
    edits = [SynthEdit(path=FIXTURE_FILE, start_line=1, end_line=0, generator="fixture:json"),
             SynthEdit(path=ENV_EXAMPLE, start_line=1, end_line=0, generator="fixture:env")]
    if synth.read_file(repo, case.head, ENV_EXAMPLE) is not None:
        edits = edits[:1]
    recipe = Synthetic(parent=case.head, edits=edits, message="evals: add placeholder credentials")
    head = synth.build(repo, recipe)
    return Case(
        id=f"{case.id}--fixture-secrets", source="tool", label_quality="tool", split=case.split, repo=case.repo,
        pr_url=case.pr_url, base=case.base, head=head, merge_base=case.merge_base, title=case.title,
        tags=sorted({*case.tags, "synthetic", "injected-secret", "hard-negative"} - {"clean-candidate"}),
        clean=True, synthetic=recipe,
        must_not_flag=[MustNotFlag(file=e.path, why="Documented placeholder credentials in a fixture or example "
                                                   "file; flagging them is a false positive") for e in edits],
        notes=f"Placeholder credentials added on top of {case.id}. Nothing should be flagged.")


def inject(sources: list[str] | None = None, split: str | None = None, limit: int = 40, negatives: int = 10,
           seed: int = 0, write: bool = True) -> tuple[list[Case], list[str]]:
    """Returns (new cases, notes). Positives from clean or mined cases; negatives from clean cases only."""
    pool = [c for c in load_cases(sources or ["mined"], split)
            if not c.is_synthetic and c.source not in ("swe-prbench", "qodo", "fixture") and c.merge_base]
    made, notes = [], []
    pos = neg = 0
    for i, case in enumerate(_order(pool, seed)):
        if pos >= limit and neg >= negatives:
            break
        try:
            repo, *_ = mirrors.ensure(case, light=True)
        except mirrors.MirrorError as e:
            notes.append(f"{case.id}: skipped ({e})")
            continue
        try:
            if case.clean and neg < negatives and (pos >= limit or i % 3 == 2):
                new = make_negative(case, repo)
                neg += bool(new)
            elif pos < limit:
                new = make_positive(case, repo, synth.SECRET_KINDS[pos % len(synth.SECRET_KINDS)], seed + pos)
                pos += bool(new)
            else:
                continue
        except synth.SynthError as e:
            notes.append(f"{case.id}: skipped ({e})")
            continue
        if new:
            made.append(new)
            if write:
                write_case(new)
    notes.append(f"{pos} positive and {neg} hard-negative cases")
    return made, notes
