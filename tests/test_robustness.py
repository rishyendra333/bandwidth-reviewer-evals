"""Regression tests for what the three testers broke (Nov 4–5, 2026): runner failures, gate loopholes, validate
gaps, contract coercion, label/audit bookkeeping, and git-config-independent synthetic commits."""

import argparse
import fcntl
import json
import os
import shlex
import stat
import subprocess
import sys
import textwrap

import pytest
import yaml

from bandwidth_evals import categorize, cli, contract, gate, importers, judge, mine, runner, store, synth, validate
from bandwidth_evals.match import match_case
from bandwidth_evals.schema import Case, Expected, PredictedFinding, Prediction, SynthEdit, Synthetic

TARGETS = {"alpha": 0.05, "min_findings": 30, "min_expected": 20, "precision": {"default": 0.8},
           "precision_lower_bound": 0.7, "max_clean_noise": 0.1, "min_clean_runs": 10, "max_error_rate": 0.05,
           "max_inline_per_pr": 4}


def g(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def local_repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    g(r, "init", "-q", "-b", "main")
    g(r, "config", "user.email", "t@t")
    g(r, "config", "user.name", "t")
    (r / "a.py").write_text("x = 1\n")
    g(r, "add", "a.py")
    g(r, "commit", "-qm", "base")
    g(r, "checkout", "-qb", "feat")
    (r / "a.py").write_text("x = 2\n")
    g(r, "commit", "-qam", "change")
    return r


MOCK = textwrap.dedent('''
    import json, os, subprocess, sys, time
    out = sys.argv[sys.argv.index("--out") + 1]
    mode = os.environ.get("MOCK_MODE", "ok")
    finding = {"agent": "security", "file": "a.py", "line": 1, "title": "t", "severity": "high", "confidence": 0.9}
    doc = {"schema": "bwr.review/v1", "reviewer": "mock", "findings": [finding]}
    if mode == "nonutf8":
        sys.stdout.buffer.write(b"\\xff\\xfe not utf8\\n"); sys.stderr.buffer.write(b"\\xff boom\\n"); sys.exit(1)
    if mode == "badjson":
        open(out, "w").write("{not json")
    elif mode == "v2":
        open(out, "w").write(json.dumps({**doc, "schema": "bwr.review/v2"}))
    elif mode == "statuserror":
        open(out, "w").write(json.dumps({**doc, "status": "error", "agents": [{"name": "security", "status": "error"}]}))
    elif mode == "sloppy":
        doc["findings"] = [{**finding, "confidence": 86, "example": {"in": 1}, "severity": "HIGH", "placement": "file"}]
        open(out, "w").write(json.dumps(doc))
    elif mode == "env":
        doc["findings"] = [{**finding, "title": os.environ.get("GH_TOKEN", "") + "|" + os.environ.get("BWR_EVAL_RUN", "")}]
        open(out, "w").write(json.dumps(doc))
    elif mode == "hang":
        subprocess.Popen(["sleep", "31.4159"])
        time.sleep(60)
    else:
        open(out, "w").write(json.dumps(doc))
''')


@pytest.fixture
def mock_env(tmp_path, monkeypatch, local_repo):
    script = tmp_path / "mock.py"
    script.write_text(MOCK)
    spec = {"cmd": f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} --out {{out}}", "output": "contract"}
    reviewers = {"mock": spec, "mock-env": {**spec, "pass_env": ["GH_TOKEN"]}}
    monkeypatch.setattr(runner, "load_reviewers", lambda: reviewers)
    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path / "runs")
    case = Case(id="c1", source="fixture", label_quality="confirmed", repo=str(local_repo), base="main", head="feat",
                expected=[Expected(id="e1", agent="security", file="a.py", start_line=1)])
    return tmp_path, case, reviewers


def run_mode(env, monkeypatch, mode, reviewer="mock", **kw):
    tmp, case, _ = env
    monkeypatch.setenv("MOCK_MODE", mode)
    out = runner.run(reviewer, [case], workers=1, out=tmp / f"{mode}-{reviewer}.jsonl", **kw)
    return store.read_predictions(out)


# --- runner ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode,expect", [("nonutf8", "error: exit 1"), ("badjson", "error: bad output"),
                                         ("v2", "unsupported schema"), ("statuserror", "error: reviewer reported")])
def test_every_reviewer_failure_is_a_row_not_a_crash(mock_env, monkeypatch, mode, expect):
    (pred,) = run_mode(mock_env, monkeypatch, mode)
    assert pred.failed and expect in pred.status and "\n" not in pred.status


def test_non_executable_reviewer_is_an_error_row(mock_env, monkeypatch):
    tmp, case, reviewers = mock_env
    exe = tmp / "noexec.sh"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(stat.S_IRUSR)
    reviewers["noexec"] = {"cmd": f"{shlex.quote(str(exe))} --out {{out}}"}
    (pred,) = store.read_predictions(runner.run("noexec", [case], workers=1, out=tmp / "x.jsonl"))
    assert pred.failed and "can't start reviewer" in pred.status


def test_sloppy_fields_are_coerced_and_recorded(mock_env, monkeypatch):
    (pred,) = run_mode(mock_env, monkeypatch, "sloppy")
    f = pred.findings[0]
    assert pred.status == "ok" and f.confidence == 0.86 and f.severity == "high" and not f.inline
    assert any("percentage" in w for w in pred.warnings) and any("placement" in w for w in pred.warnings)


def test_tokens_are_stripped_unless_passed_and_run_index_is_set(mock_env, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "tok")
    (stripped,) = run_mode(mock_env, monkeypatch, "env")
    assert stripped.findings[0].title == "|0"
    (kept,) = run_mode(mock_env, monkeypatch, "env", reviewer="mock-env")
    assert kept.findings[0].title == "tok|0"


def test_timeout_kills_the_whole_process_group_and_writes_a_log(mock_env, monkeypatch):
    (pred,) = run_mode(mock_env, monkeypatch, "hang", timeout=2)
    assert pred.status == "timeout"
    left = subprocess.run(["pgrep", "-f", "sleep 31.4159"], capture_output=True, text=True).stdout.strip()
    assert not left, f"orphaned processes: {left}"
    logs = list((mock_env[0] / "runs" / "_work").glob("hang-mock-*/*.log"))
    assert logs and "timed out" in logs[0].read_text()


def test_bad_arguments_resume_safety_and_lock(mock_env, monkeypatch):
    tmp, case, _ = mock_env
    with pytest.raises(SystemExit):
        runner.run("mock", [case], workers=0)
    out = tmp / "shared.jsonl"
    store.write_predictions(out, [Prediction(case_id="other", reviewer="someone-else")])
    with pytest.raises(SystemExit, match="already holds runs from someone-else"):
        runner.run("mock", [case], workers=1, out=out)
    lock = out.with_name(out.name + ".lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    with pytest.raises(SystemExit, match="Another `evals run`"):
        runner.run("mock", [case], workers=1, out=out, force=True)
    lock.close()


def test_work_dirs_follow_the_output_file(mock_env, monkeypatch):
    run_mode(mock_env, monkeypatch, "ok")
    dirs = list((mock_env[0] / "runs" / "_work").glob("ok-mock-*"))
    assert len(dirs) == 1 and dirs[0].is_dir()   # stem plus a hash of the full path: same-named outputs don't collide


# --- predictions files ----------------------------------------------------------------------------------

def test_torn_last_line_is_skipped_and_repaired(tmp_path, capsys):
    p = tmp_path / "p.jsonl"
    good = Prediction(case_id="c1", reviewer="x").model_dump_json()
    p.write_text(good + "\n" + good.replace("c1", "c2") + "\n" + '{"case_id": "c3", "revi')
    assert len(store.read_predictions(p)) == 2 and "incomplete" in capsys.readouterr().err
    store.read_predictions(p, repair=True)
    assert len(p.read_text().splitlines()) == 2
    p.write_text('{"broken"\n' + good + "\n")
    with pytest.raises(store.PredictionsError, match="line 1"):
        store.read_predictions(p)
    with pytest.raises(store.PredictionsError, match="no such"):
        store.read_predictions(tmp_path / "missing.jsonl")
    with pytest.raises(SystemExit):
        cli._preds(str(tmp_path / "missing.jsonl"))


def test_missing_targets_file_is_a_clean_error(tmp_path):
    with pytest.raises(SystemExit, match="doesn't exist"):
        gate.load_targets(str(tmp_path / "nope.yml"))


# --- gate -----------------------------------------------------------------------------------------------

def case(i, **kw):
    return Case(**{"id": f"c{i}", "source": "fixture", "label_quality": "confirmed", "repo": "r", **kw})


def pred(i, status="ok", findings=None):
    return Prediction(case_id=f"c{i}", reviewer="x", status=status, findings=findings or [])


def test_gate_fails_without_overlap_coverage_or_working_runs():
    cases = [case(i, expected=[Expected(id="e1", file="a.py", start_line=1)]) for i in range(3)]
    base = [pred(i) for i in range(3)]
    text, ok = gate.check(cases, base, [], {}, TARGETS)
    assert not ok and "No cases in common" in text
    text, ok = gate.check(cases, base, [pred(0)], {}, TARGETS)
    assert not ok and "covers less" in text
    text, ok = gate.check(cases, base, [pred(i, status="error: exit 1: crash") for i in range(3)], {}, TARGETS)
    assert not ok and "errored or timed out" in text
    text, ok = gate.check(cases, base, [pred(i, status="timeout") for i in range(3)], {}, TARGETS)
    assert not ok


def test_max_inline_zero_is_enforced():
    cases = [case(0, clean=True)]
    noisy = [pred(0, findings=[PredictedFinding(file="b.py", line=1)])]
    _, ok = gate.check(cases, [pred(0)], noisy, {}, {**TARGETS, "max_inline_per_pr": 0, "max_clean_noise": None})
    assert not ok


# --- matcher, contract ----------------------------------------------------------------------------------

def test_matcher_prefers_the_findings_own_agent():
    c = case(0, expected=[Expected(id="br", agent="blast-radius", file="a.py", start_line=226, end_line=232),
                          Expected(id="sec", agent="security", file="a.py", start_line=235, end_line=238)])
    assert match_case(c, [PredictedFinding(agent="security", file="a.py", line=233)]).matched == {0: "sec"}
    assert match_case(c, [PredictedFinding(agent="blast-radius", file="a.py", line=233)]).matched == {0: "br"}


def test_normalize_rejects_other_schema_versions_and_keeps_minor_ones():
    with pytest.raises(contract.ContractError):
        contract.normalize({"schema": "bwr.review/v2", "reviewer": "x"})
    data, _ = contract.normalize({"schema": "bwr.review/v1.3", "reviewer": "x", "findings": [{"confidence": 250}]})
    assert data["findings"][0]["confidence"] is None


# --- validate -------------------------------------------------------------------------------------------

AWS_EXAMPLE = "AKIA" + "IOSFODNN7" + "EXAMPLE"        # AWS's documented placeholder: allowed
ASIA_KEY = "AS" + "IA" + "QWERTYUIOPASDFGH"           # temporary-credential format  # gitleaks:allow
PAT = "github" + "_pat_" + "A" * 30                     # fine-grained GitHub token     # gitleaks:allow


@pytest.fixture
def vroot(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "CASES_DIR", tmp_path / "cases")
    return tmp_path


def put(root, source, data, name=None, raw=None):
    d = root / "cases" / source
    d.mkdir(parents=True, exist_ok=True)
    path = d / (name or f"{data['id']}.yml")
    path.write_text(raw if raw is not None else yaml.safe_dump(data, sort_keys=False))
    return path


def base_case(id_, **kw):
    return {"id": id_, "source": "fixture", "label_quality": "confirmed", "repo": "r", "clean": True, **kw}


def errors_for(root):
    return "\n".join(validate.validate()[0])


def test_validate_catches_credentials_in_any_form(vroot):
    put(vroot, "fixture", base_case("ok", notes=AWS_EXAMPLE))
    assert errors_for(vroot) == ""
    put(vroot, "fixture", base_case("asia", notes=ASIA_KEY))
    put(vroot, "fixture", base_case("pat", notes=PAT))
    put(vroot, "fixture", None, name="escaped.yml",
        raw='id: escaped\nsource: fixture\nlabel_quality: confirmed\nrepo: r\nclean: true\nnotes: "\\x41KIAQWERTYUIOPASDFGH"\n')
    (vroot / "labels").mkdir()
    (vroot / "labels" / "queue.yml").write_text(yaml.safe_dump([{"finding": "key " + ASIA_KEY}]))
    errs = errors_for(vroot)
    for name in ("asia.yml", "pat.yml", "escaped.yml", "labels/queue.yml"):
        assert name in errs, name


def test_validate_catches_structural_problems(vroot):
    put(vroot, "mined", {**base_case("mined-split"), "source": "mined", "label_quality": "weak",
                         "repo": "https://github.com/o/r.git", "split": "holdout"})
    put(vroot, "fixture", base_case("dup-a", notes="same"))
    put(vroot, "fixture", base_case("dup-b", notes="same"))
    put(vroot, "fixture", base_case("typo", splitt="dev"))
    put(vroot, "fixture", base_case("tagged", tags=["synthetic"]))
    put(vroot, "fixture", base_case("badgen", synthetic={"parent": "a" * 40, "edits": [
        {"path": "a.py", "start_line": 1, "end_line": 0, "generator": "secret:bogus:1"}]}, tags=["synthetic"]))
    put(vroot, "fixture", {**base_case("ranges", clean=False), "expected": [
        {"id": "e1", "file": "a.py", "start_line": 0}, {"id": "e2", "file": "../etc/passwd", "start_line": 5, "end_line": 2}]})
    put(vroot, "fixture", base_case("same-id", notes="one"), name="same-id.yml")
    put(vroot, "fixture", base_case("same-id", notes="two"), name="other-name.yml")
    put(vroot, "fixture", base_case("ext"), name="ext.yaml")
    errs = errors_for(vroot)
    for needle in ("hashes to", "identical cases", "splitt", "no recipe", "can't be built", "start_line 0",
                   "end_line 2 is before", "relative to the repo root", "same-id.yml", "must end in .yml"):
        assert needle in errs, needle


def test_load_cases_skips_a_broken_file_with_a_warning(vroot, capsys):
    put(vroot, "fixture", base_case("good"))
    put(vroot, "fixture", None, name="bad.yml", raw="id: [unclosed\n")
    assert [c.id for c in store.load_cases()] == ["good"]
    assert "skipping cases/fixture/bad.yml" in capsys.readouterr().err


# --- judge audit, labels, categorize, mine --------------------------------------------------------------

@pytest.fixture(autouse=True)
def isolated_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "VERDICTS_PATH", tmp_path / "labels" / "verdicts.jsonl")
    monkeypatch.setattr(judge, "QUEUE_PATH", tmp_path / "labels" / "queue.yml")
    monkeypatch.setattr(judge, "AUDIT_PATH", tmp_path / "labels" / "judge-audit.yml")


def test_audited_match_keeps_its_expected_id():
    judge.record("k1", "c1", {"verdict": "match", "expected_id": "e1"}, by="model", model="m")
    judge.AUDIT_PATH.write_text(yaml.safe_dump([{"key": "k1", "case_id": "c1", "verdict_a": "match",
                                                 "verdict_b": "match", "expected_id": ""}]))
    judge.audit_report()
    v = judge.load_verdicts()["k1"]
    assert v["by"] == "human" and v["expected_id"] == "e1"


def test_unapplied_queue_rows_are_detected():
    judge.QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    judge.QUEUE_PATH.write_text(yaml.safe_dump([{"key": "k1", "case_id": "c1", "verdict": "valid", "expected_id": ""},
                                                {"key": "k2", "case_id": "c1", "verdict": ""}]))
    assert judge.unapplied_rows() == 1
    judge.apply_queue()
    assert judge.unapplied_rows() == 0


def test_blank_sample_rows_are_not_checked(vroot, monkeypatch):
    monkeypatch.setattr(categorize, "SAMPLE", vroot / "sample.yml")
    put(vroot, "fixture", {**base_case("s", clean=False), "expected": [
        {"id": f"e{i}", "agent": "tests", "file": "a.py", "category_confidence": "model"} for i in range(3)]})
    categorize.SAMPLE.write_text(yaml.safe_dump([
        {"case_id": "s", "expected_id": "e0", "model_agent": "tests", "correct_agent": ""},
        {"case_id": "s", "expected_id": "e1", "model_agent": "tests", "correct_agent": "ok"},
        {"case_id": "s", "expected_id": "e2", "model_agent": "tests", "correct_agent": "security"}]))
    assert categorize.apply_sample(categorize.SAMPLE) == (2, 1)
    by_id = {e.id: e for e in store.load_cases()[0].expected}
    assert by_id["e0"].category_confidence == "model"
    assert by_id["e2"].agent == "security" and by_id["e2"].category_confidence == "human"


def test_remining_keeps_prepared_and_confirmed_data(vroot, monkeypatch):
    monkeypatch.setattr(mine, "CASES_DIR", vroot / "cases")
    old = Case(id="mined-o-r-1-abc", source="mined", label_quality="confirmed", repo="https://github.com/o/r.git",
               base="b" * 40, head="c" * 40, merge_base="d" * 40, notes="checked by a person",
               expected=[Expected(id="c1", agent="security", file="a.py", category_confidence="human")])
    store.write_case(old)
    new = Case(id=old.id, source="mined", label_quality="weak", repo=old.repo, base=old.base, head=old.head,
               notes="default", expected=[Expected(id="c1", agent="general", file="a.py"),
                                          Expected(id="c2", agent="tests", file="b.py")])
    merged = mine.merge_existing(new)
    assert merged.merge_base == "d" * 40 and merged.label_quality == "confirmed" and merged.notes == "checked by a person"
    assert [(e.id, e.agent) for e in merged.expected] == [("c1", "security"), ("c2", "tests")]


# --- synth, commands ------------------------------------------------------------------------------------

def test_synthetic_shas_ignore_the_users_git_config(local_repo, tmp_path, monkeypatch):
    head = g(local_repo, "rev-parse", "feat")
    recipe = Synthetic(parent=head, edits=[SynthEdit(path="a.py", start_line=2, end_line=1, generator="secret:github:4")])
    plain = synth.build(local_repo, recipe)
    hostile = tmp_path / "gitconfig"
    hostile.write_text("[i18n]\n\tcommitEncoding = ISO-8859-1\n[commit]\n\tgpgsign = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(hostile))
    assert synth.build(local_repo, recipe) == plain


def test_download_and_split_commands(tmp_path, monkeypatch, capsys):
    import huggingface_hub

    def fake_snapshot(repo_id, repo_type, local_dir):
        os.makedirs(local_dir, exist_ok=True)
        with open(os.path.join(local_dir, "data.jsonl"), "w") as f:
            f.write("x" * 2000)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot)
    monkeypatch.setattr(importers, "RAW_DIR", tmp_path / "raw")
    got = importers.download("all")
    assert [n for n, _, _ in got] == ["swe-prbench", "qodo"] and all(size == 2000 for _, _, size in got)
    cli.cmd_split(argparse.Namespace(repos=["https://github.com/x/y.git", "o/r"]))
    out = capsys.readouterr().out
    assert "holdout  x/y" in out and "dev      o/r" in out


def test_importer_helpers():
    assert importers._line(0) == 1 and importers._line(None) is None and importers._line(7) == 7
    assert json.loads(contract.normalize({"reviewer": "x", "findings": [{"example": [1, 2]}]})[0]["findings"][0]["example"]) == [1, 2]
