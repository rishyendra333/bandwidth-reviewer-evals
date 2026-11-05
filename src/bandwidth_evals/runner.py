"""Run a reviewer on a set of cases and write predictions (eval-plan.md section 4.1).

Each (case, run) is one subprocess: the reviewer command from reviewers.yml, pointed at a local mirror of the
case's repo. Runs go in parallel, are resumable (pairs already in the output file are skipped), and never
crash the batch: a failed or timed-out run is recorded as a Prediction with an error status.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import yaml

from . import contract, mirrors
from .schema import Case, Prediction
from .store import ROOT, RUNS_DIR, dump_prediction, load_cases, read_predictions, write_predictions

REVIEWERS_FILE = ROOT / "reviewers.yml"
SETS_FILE = ROOT / "eval-sets.yml"
ENV_VAR = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


def load_reviewers() -> dict[str, dict]:
    return yaml.safe_load(REVIEWERS_FILE.read_text())


def load_sets() -> dict[str, dict]:
    return yaml.safe_load(SETS_FILE.read_text())


def expand_env(text: str, env: dict | None = None) -> str:
    env = os.environ if env is None else env
    return ENV_VAR.sub(lambda m: env.get(m.group(1)) or (m.group(2) or ""), text)


def render(template: str, values: dict[str, str], env: dict | None = None) -> list[str]:
    """Split the command first, then fill placeholders per argument, so values never need shell quoting."""
    argv = []
    for token in shlex.split(expand_env(template, env)):
        for k, v in values.items():
            token = token.replace("{" + k + "}", v)
        argv.append(os.path.expanduser(token))
    return argv


def select(set_name: str, agent: str | None = None, sources: list[str] | None = None,
           limit: int | None = None, split: str | None = None) -> list[Case]:
    spec = load_sets().get(set_name)
    if spec is None:
        raise SystemExit(f"Unknown set {set_name!r}; sets: {', '.join(load_sets())}")
    cases = load_cases(sources or spec.get("sources"), agent=agent)
    if spec.get("splits"):
        cases = [c for c in cases if c.split in spec["splits"]]
    if split:
        cases = [c for c in cases if c.split == split]
    cap = spec.get("per_source_cap")
    if cap:
        rng_key = str(spec.get("seed", 0))
        by_source: dict[str, list[Case]] = {}
        for c in sorted(cases, key=lambda c: hashlib.sha256((rng_key + c.id).encode()).hexdigest()):
            by_source.setdefault(c.source, []).append(c)
        cases = [c for group in by_source.values() for c in group[:cap]]
    cases.sort(key=lambda c: c.id)
    return cases[:limit] if limit else cases


def _parse(output: str, path: Path, label: str) -> tuple[contract.ReviewOutput, list[str]]:
    data = json.loads(path.read_text(errors="replace"))
    if output == "blast-radius-log":
        return contract.from_blast_radius_log(data, reviewer=label), []
    data, warnings = contract.normalize(data)
    return contract.ReviewOutput.model_validate(data), warnings


def _first_line(text: str, limit: int = 300) -> str:
    return " ".join(str(text).split())[:limit]  # one line, so statuses stay readable in reports


# Reviewers run as process groups, so a timeout or Ctrl-C can stop the reviewer and anything it started
# (`uv run` starts the real reviewer as a grandchild).
_active: set[subprocess.Popen] = set()
_active_lock = threading.Lock()
STRIPPED_ENV = ("GITHUB_TOKEN", "GH_TOKEN")  # reviewers in eval mode must never post (contract rule 1)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def reviewer_env(spec: dict, run: int) -> dict[str, str]:
    keep = set(spec.get("pass_env") or [])
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV or k in keep}
    return {**env, "PYTHONUNBUFFERED": "1", "BWR_EVAL_RUN": str(run)}


def run_one(case: Case, run: int, name: str, spec: dict, label: str, agents: str, workdir: Path,
            timeout: int) -> Prediction:
    """One review. Never raises: any failure comes back as a Prediction with an error status."""
    started = time.monotonic()

    def err(status: str) -> Prediction:
        return Prediction(case_id=case.id, run=run, reviewer=label, status=_first_line(status),
                          seconds=time.monotonic() - started)

    try:
        repo, base, head, mb = mirrors.ensure(case)
    except Exception as e:  # noqa: BLE001  (fetch errors, broken synthetic recipes, timeouts)
        return err(f"error: prepare: {e}")
    out = workdir / f"{case.id}--{run}.json"
    log = workdir / f"{case.id}--{run}.log"
    out.unlink(missing_ok=True)
    argv = render(spec["cmd"], {"repo": str(repo), "base": base, "head": head, "merge_base": mb, "out": str(out),
                                "agents": agents, "title": case.title or case.id})
    try:
        proc = subprocess.Popen(argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=reviewer_env(spec, run), start_new_session=True)
    except OSError as e:  # missing or non-executable reviewer
        return err(f"error: can't start reviewer: {e}")
    with _active_lock:
        _active.add(proc)
    timed_out = False
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill(proc)
            stdout, stderr = proc.communicate()
    finally:
        with _active_lock:
            _active.discard(proc)
    so, se = stdout.decode(errors="replace"), stderr.decode(errors="replace")
    log.write_text(f"$ {shlex.join(argv)}\n\n--- stdout\n{so}\n--- stderr\n{se}"
                   + (f"\n--- timed out after {timeout}s; process group killed\n" if timed_out else ""))
    if timed_out:
        return Prediction(case_id=case.id, run=run, reviewer=label, status="timeout",
                          seconds=time.monotonic() - started)
    if proc.returncode != 0 or not out.exists():
        last = (se.strip().splitlines() or so.strip().splitlines() or ["no output"])[-1]
        return err(f"error: exit {proc.returncode}: {last}")
    try:
        review, warnings = _parse(spec.get("output", "contract"), out, label)
        pred = contract.to_prediction(review, case.id, run, label, warnings)
    except Exception as e:  # noqa: BLE001  (bad JSON, wrong schema, invalid fields)
        return err(f"error: bad output: {e}")
    if pred.seconds is None:
        pred.seconds = time.monotonic() - started
    return pred


def failed(p: Prediction) -> bool:
    return p.failed


def run(reviewer: str, cases: list[Case], runs: int = 1, workers: int = 4, agents: list[str] | None = None,
        out: Path | None = None, timeout: int = 900, label: str | None = None, retry_errors: bool = False,
        force: bool = False) -> Path:
    if workers < 1 or runs < 1:
        raise SystemExit("--workers and --runs must be at least 1")
    reviewers = load_reviewers()
    if reviewer not in reviewers:
        raise SystemExit(f"Unknown reviewer {reviewer!r}; reviewers: {', '.join(reviewers)}")
    spec = reviewers[reviewer]
    label = label or reviewer
    out = out or RUNS_DIR / f"{label}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    lock_file = out.with_name(out.name + ".lock").open("w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"Another `evals run` is writing to {out}; wait for it or use a different --out.") from None
    try:
        existing = read_predictions(out, repair=True) if out.exists() else []
        others = sorted({p.reviewer for p in existing} - {label})
        if others and not force:
            raise SystemExit(f"{out} already holds runs from {', '.join(others)}, not {label}. Use a different "
                             "--out, or --force to add to it anyway.")
        if retry_errors and any(p.failed for p in existing):
            existing = [p for p in existing if not p.failed]
            write_predictions(out, existing)  # drop failed runs so they're redone, not double-counted
        done = {(p.case_id, p.run) for p in existing}
        jobs = [(c, r) for c in cases for r in range(runs) if (c.id, r) not in done]
        # One work dir per output file (two runs whose --out files share a name must not share logs).
        workdir = RUNS_DIR / "_work" / f"{out.stem}-{hashlib.sha1(str(out.resolve()).encode()).hexdigest()[:8]}"
        workdir.mkdir(parents=True, exist_ok=True)
        print(f"{reviewer}: {len(jobs)} runs to do ({len(done)} already in {out.name}), {workers} workers; "
              f"logs in {workdir.relative_to(ROOT) if workdir.is_relative_to(ROOT) else workdir}")
        random.Random(0).shuffle(jobs)  # spread repos across workers
        lock_path = out.with_name(out.name + ".lock")
        previous = signal.signal(signal.SIGTERM, _terminate)  # a CI cancel stops reviewers like Ctrl-C does
        try:
            _run_jobs(jobs, reviewer, spec, label, ",".join(agents or []), workdir, timeout, workers, out, lock_path)
        finally:
            signal.signal(signal.SIGTERM, previous)
    finally:
        lock_file.close()
        out.with_name(out.name + ".lock").unlink(missing_ok=True)
    return out


def _terminate(signum, frame) -> None:
    raise KeyboardInterrupt


def _run_jobs(jobs, reviewer, spec, label, agents, workdir, timeout, workers, out: Path, lock_path: Path) -> None:
    n = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {pool.submit(run_one, c, r, reviewer, spec, label, agents, workdir, timeout): (c, r) for c, r in jobs}
    try:
        for fut in as_completed(futures):
            pred = fut.result()
            with out.open("a") as f:
                f.write(dump_prediction(pred) + "\n")
            n += 1
            secs = f"{pred.seconds:.0f}s" if pred.seconds else "-"
            print(f"[{n}/{len(jobs)}] {pred.case_id} run {pred.run}: {pred.status[:80]}, "
                  f"{len(pred.findings)} findings, {secs}", flush=True)
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        with _active_lock:
            for proc in list(_active):
                _kill(proc)
        print(f"\nInterrupted: {n} of {len(jobs)} runs saved to {out.name}. Run the same command again to "
              "continue where it stopped.", file=sys.stderr, flush=True)
        lock_path.unlink(missing_ok=True)
        os._exit(130)  # don't wait for worker threads; the killed reviewers' rows are discarded
    pool.shutdown(wait=True)
