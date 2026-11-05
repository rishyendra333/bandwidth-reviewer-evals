import copy
import json
import shlex
import subprocess
import sys

import pytest
import yaml

from bandwidth_evals import baselines, categorize, contract, gate, judge, mirrors, runner, store, validate
from bandwidth_evals.schema import Case, Expected, PredictedFinding, Prediction


@pytest.fixture
def git_repo(tmp_path):
    """A tiny repo: base has pricing.py + caller; head changes rounding."""
    r = tmp_path / "repo"
    r.mkdir()

    def g(*a):
        return subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (r / "pricing.py").write_text("import math\n\ndef segments(n):\n    return math.ceil(n / 153)\n")
    (r / "billing.py").write_text("from pricing import segments\n\ndef cost(n):\n    return segments(n) * 2\n")
    g("add", ".")
    g("commit", "-qm", "base")
    base = g("rev-parse", "HEAD")
    (r / "pricing.py").write_text("import math\n\ndef segments(n):\n    return n // 153\n")
    g("commit", "-qam", "head")
    return r, base, g("rev-parse", "HEAD")


@pytest.fixture
def cases_dir(tmp_path, monkeypatch):
    d = tmp_path / "cases"
    monkeypatch.setattr(store, "CASES_DIR", d)
    return d


class FakeBedrock:
    """Returns scripted replies in order; records requests."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def converse(self, **kw):
        self.calls.append(copy.deepcopy(kw))
        msg = self.replies.pop(0)
        if isinstance(msg, str):
            msg = {"role": "assistant", "content": [{"text": msg}]}
        return {"output": {"message": msg}, "usage": {"inputTokens": 1000, "outputTokens": 100},
                "stopReason": "end_turn"}


def tool_use(name, inp, uid="t1"):
    return {"role": "assistant", "content": [{"toolUse": {"toolUseId": uid, "name": name, "input": inp}}]}


# --- contract -------------------------------------------------------------------------------------------

def test_contract_to_prediction_keeps_placement_dropped_and_agent_status():
    out = contract.ReviewOutput.model_validate({
        "schema": "bwr.review/v1", "reviewer": "bwr", "status": "ok", "cost_usd": 0.02, "seconds": 3, "extra": 1,
        "agents": [{"name": "security", "status": "ok"}, {"name": "tests", "status": "timeout"}],
        "findings": [{"agent": "security", "file": "a.py", "line": 3, "placement": "inline", "new_field": True},
                     {"agent": "tests", "file": "b.py", "line": 9, "placement": "summary"}],
        "dropped": [{"agent": "security", "reason": "below_threshold", "finding": {"file": "c.py", "line": 1}}],
    })
    p = contract.to_prediction(out, "c1", 2, "bwr@0.3")
    assert [f.inline for f in p.findings] == [True, False]
    assert p.dropped[0].file == "c.py" and p.cost == 0.02 and p.run == 2
    assert p.status.startswith("partial") and "tests timeout" in p.status


def test_blast_radius_log_adapter_marks_summary_and_dropped():
    f = {"rule_id": "blast-radius/behavior", "file": "a.py", "line": 4, "title": "t", "body": "b", "severity": "high",
         "confidence": 0.9, "symbol": "segments", "affected": ["billing.py:4 cost"]}
    log = {"version": "0.1.0", "seconds": 7.5, "rule_findings": [],
           "agent": {"status": "ok", "estimated_cost_usd": 0.01, "input_tokens": 5, "output_tokens": 2,
                     "findings": [f, {**f, "line": 99, "title": "filtered out"}]},
           "posted": {"inline": [f], "summary_only": [{**f, "line": 50, "title": "s"}]}}
    out = contract.from_blast_radius_log(log)
    assert [x.placement for x in out.findings] == ["inline", "summary"]
    assert [d.finding.title for d in out.dropped] == ["filtered out"]
    assert out.cost_usd == 0.01 and out.status == "ok"
    failed = contract.from_blast_radius_log({**log, "agent": {**log["agent"], "status": "error", "detail": "x"}})
    assert failed.status == "partial" and failed.agents[0].error.startswith("error")


# --- runner ---------------------------------------------------------------------------------------------

def test_render_fills_placeholders_per_argument_and_expands_env():
    argv = runner.render("${TOOL:-bwr} review --title {title} --out {out}", {"title": "a b 'c'", "out": "/x y"},
                         env={})
    assert argv == ["bwr", "review", "--title", "a b 'c'", "--out", "/x y"]
    assert runner.render("${TOOL:-bwr} x", {}, env={"TOOL": "uv run bwr"})[:1] == ["uv"]


def _writer(tmp_path, payload: dict) -> str:
    script = tmp_path / "write.py"
    script.write_text(f"import sys, json\nopen(sys.argv[1], 'w').write(json.dumps({payload!r}))\n")
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {{out}}"


def test_run_one_records_errors_instead_of_crashing(git_repo, tmp_path, monkeypatch):
    r, base, head = git_repo
    case = Case(id="c1", source="fixture", label_quality="confirmed", repo=str(r), base=base, head=head)
    monkeypatch.setattr(mirrors, "local_path", lambda c: r)
    crash = tmp_path / "crash.py"
    crash.write_text("import sys\nprint('boom', file=sys.stderr)\nsys.exit(3)\n")
    p = runner.run_one(case, 0, "bad", {"cmd": f"{shlex.quote(sys.executable)} {shlex.quote(str(crash))}"}, "bad", "", tmp_path, timeout=30)
    assert p.status.startswith("error: exit 3") and "boom" in p.status
    good = {"cmd": _writer(tmp_path, {"reviewer": "x", "findings": [{"file": "pricing.py", "line": 4}]})}
    p = runner.run_one(case, 1, "good", good, "good", "", tmp_path, timeout=30)
    assert p.status == "ok" and p.findings[0].file == "pricing.py"


def test_run_is_resumable(git_repo, tmp_path, monkeypatch):
    r, base, head = git_repo
    case = Case(id="c1", source="fixture", label_quality="confirmed", repo=str(r), base=base, head=head)
    monkeypatch.setattr(mirrors, "local_path", lambda c: r)
    monkeypatch.setattr(runner, "load_reviewers", lambda: {"x": {"cmd": _writer(tmp_path, {"reviewer": "x"})}})
    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path)
    out = tmp_path / "x.jsonl"
    runner.run("x", [case], runs=2, workers=2, out=out)
    runner.run("x", [case], runs=3, workers=2, out=out)
    assert sorted(json.loads(line).get("run", 0) for line in out.read_text().splitlines()) == [0, 1, 2]


# --- mirrors --------------------------------------------------------------------------------------------

def test_ensure_local_repo_resolves_shas_and_merge_base(git_repo):
    r, base, head = git_repo
    case = Case(id="c", source="fixture", label_quality="confirmed", repo=str(r), base="main~1", head="main")
    path, b, h, mb = mirrors.ensure(case)
    assert (path, b, h, mb) == (r, base, head, base)


def test_ensure_refuses_unprepared_github_case():
    case = Case(id="c", source="qodo", label_quality="tool", repo="https://github.com/o/r.git", head="refs/pull/1/head")
    with pytest.raises(mirrors.MirrorError, match="prepare"):
        mirrors.ensure(case)


def test_prepare_fills_shas_and_merge_base(cases_dir, monkeypatch):
    calls = []

    def fake(path):
        calls.append(path)
        if "/pulls/" in path:
            return {"base": {"sha": "b" * 40}, "head": {"sha": "h" * 40}}
        return {"merge_base_commit": {"sha": "m" * 40}}
    monkeypatch.setattr(mirrors, "gh_json", fake)
    case = Case(id="qodo-x-1", source="qodo", label_quality="tool", repo="https://github.com/o/r.git",
                pr_url="https://github.com/o/r/pull/1", head="refs/pull/1/head")
    assert mirrors.prepare(case) == "shas, merge_base"
    saved = yaml.safe_load((cases_dir / "qodo" / "qodo-x-1.yml").read_text())
    assert (saved["base"], saved["head"], saved["merge_base"]) == ("b" * 40, "h" * 40, "m" * 40)
    assert mirrors.prepare(case) == "" and len(calls) == 2


# --- baselines ------------------------------------------------------------------------------------------

def test_repo_reads_git_objects(git_repo):
    r, base, head = git_repo
    repo = baselines.Repo(str(r), head, base)
    assert "n // 153" in repo.read("pricing.py")
    assert "billing.py:1:from pricing import segments" in repo.grep("segments")
    assert repo.list_dir("") == "billing.py\npricing.py"
    assert "-    return math.ceil" in repo.diff()
    assert repo.read("missing.py").startswith("error")


def test_diff_only_is_lenient(git_repo):
    r, base, head = git_repo
    reply = json.dumps({"findings": [{"file": "pricing.py", "line": "4", "severity": "High", "confidence": "x",
                                      "title": "floors", "affected": [{"f": "billing.py"}]}, "junk"]})
    findings, usage = baselines.diff_only(FakeBedrock([f"Here: {reply}"]), "m", baselines.Repo(str(r), head, base),
                                          focus="blast-radius")
    assert len(findings) == 1 and findings[0].line == 4 and findings[0].severity == "high" and findings[0].confidence == 0.7
    assert findings[0].agent == "blast-radius" and usage["inputTokens"] == 1000


def test_grep_agent_runs_tools_then_submits(git_repo):
    r, base, head = git_repo
    fake = FakeBedrock([
        tool_use("grep", {"pattern": "segments\\("}, "a"),
        tool_use("submit_findings", {"findings": [{"file": "pricing.py", "line": 4, "title": "breaks cost",
                                                   "affected": ["billing.py:4 cost"]}]}, "b"),
    ])
    findings, _ = baselines.grep_agent(fake, "m", baselines.Repo(str(r), head, base))
    assert findings[0].affected == ["billing.py:4 cost"]
    sent = fake.calls[1]["messages"][-1]["content"][0]["toolResult"]
    assert sent["toolUseId"] == "a" and "billing.py:4" in sent["content"][0]["text"]


def test_grep_agent_forces_a_finish(git_repo):
    r, base, head = git_repo
    fake = FakeBedrock([tool_use("list_dir", {}, f"t{i}") for i in range(3)] + [tool_use("list_dir", {}, "x")])
    findings, _ = baselines.grep_agent(fake, "m", baselines.Repo(str(r), head, base), max_turns=3)
    assert findings == []
    assert any("submit_findings now" in str(c["messages"][-1]) for c in fake.calls)


def test_baselines_main_writes_contract(git_repo, tmp_path):
    r, base, head = git_repo
    out = tmp_path / "o.json"
    baselines.main(["diff-only", "--repo-path", str(r), "--base", base, "--head", head, "--merge-base", base,
                    "--out", str(out), "--model", "openai.gpt-oss-120b-1:0"],
                   client=FakeBedrock(['{"findings": [{"file": "pricing.py", "line": 4, "title": "t"}]}']))
    data = contract.ReviewOutput.model_validate_json(out.read_text())
    assert data.schema_ == "bwr.review/v1" and len(data.findings) == 1 and data.cost_usd > 0


# --- categorize -----------------------------------------------------------------------------------------

def test_sort_with_model_writes_back_and_caches(cases_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(categorize, "CACHE", tmp_path / "cat.jsonl")
    monkeypatch.setattr(categorize, "SAMPLE", tmp_path / "sample.yml")
    store.write_case(Case(id="swe-prbench-x", source="swe-prbench", label_quality="confirmed", repo="r", expected=[
        Expected(id="c1", description="this breaks the callers in billing", category_confidence="keyword"),
        Expected(id="c2", description="exact rule", agent="conventions", category_confidence="exact")]))
    fake = FakeBedrock(['{"labels": [{"id": "0", "agent": "blast-radius"}]}'])
    assert categorize.sort_with_model(fake, "m") == 1
    c = store.load_cases()[0]
    assert (c.expected[0].agent, c.expected[0].category_confidence) == ("blast-radius", "model")
    assert c.expected[1].category_confidence == "exact"
    assert categorize.export_sample(5) == 1
    rows = yaml.safe_load(categorize.SAMPLE.read_text())
    rows[0]["correct_agent"] = "general"
    categorize.SAMPLE.write_text(yaml.safe_dump(rows))
    assert categorize.apply_sample(categorize.SAMPLE) == (1, 0)
    assert store.load_cases()[0].expected[0].agent == "general"


# --- gate, judge audit, validate ------------------------------------------------------------------------

def _preds(caught: list[bool], wrong: int = 0, label: str = "x") -> list[Prediction]:
    out = []
    for i, hit in enumerate(caught):
        findings = [PredictedFinding(file=f"f{i}.py", line=1)] if hit else []
        findings += [PredictedFinding(file=f"f{i}.py", line=500)] * (wrong if i == 0 else 0)
        out.append(Prediction(case_id=f"c{i}", reviewer=label, findings=findings))
    return out


def _gate_cases(n: int) -> list[Case]:
    from bandwidth_evals.schema import MustNotFlag
    return [Case(id=f"c{i}", source="swe-prbench", label_quality="confirmed", repo="r",
                 expected=[Expected(id="e", file=f"f{i}.py", start_line=1)],
                 must_not_flag=[MustNotFlag(file=f"f{i}.py", start_line=500)]) for i in range(n)]


def test_gate_fails_a_significant_drop_and_passes_a_tie():
    cases = _gate_cases(10)
    targets = {"min_findings": 1000, "precision": {}, "recall_floor": {}}
    _, ok = gate.check(cases, _preds([True] * 10), _preds([True] * 10), {}, targets)
    assert ok
    text, ok = gate.check(cases, _preds([True] * 10), _preds([False] * 10), {}, targets)
    assert not ok and "catches fewer" in text


def test_gate_enforces_precision_targets_with_enough_data():
    cases = _gate_cases(10)
    targets = {"min_findings": 5, "precision": {"default": 0.95}}
    text, ok = gate.check(cases, _preds([True] * 10), _preds([True] * 10, wrong=3), {}, targets)
    assert not ok and "precision below target" in text


def test_judge_audit_trusts_only_with_agreement(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "VERDICTS_PATH", tmp_path / "v.jsonl")
    monkeypatch.setattr(judge, "AUDIT_PATH", tmp_path / "audit.yml")
    for i in range(25):
        judge.record(f"k{i}", "c", {"verdict": "valid", "finding": "x"}, by="model", model="m")
    assert judge.export_audit(25) == 25
    rows = yaml.safe_load(judge.AUDIT_PATH.read_text())
    assert "valid" not in json.dumps(rows)  # blind: people don't see the model's verdict
    for r in rows:
        r["verdict_a"] = r["verdict_b"] = "valid"
    rows[0]["verdict_a"] = rows[0]["verdict_b"] = "invalid"
    judge.AUDIT_PATH.write_text(yaml.safe_dump(rows))
    text, trusted = judge.audit_report()
    assert trusted and "24/25" in text
    assert judge.load_verdicts()[rows[0]["key"]]["by"] == "human"


def test_validate_flags_bad_cases(cases_dir):
    store.write_case(Case(id="ok", source="fixture", label_quality="confirmed", repo="r", clean=True))
    store.write_case(Case(id="pub", source="swe-prbench", label_quality="confirmed", repo="r", split="holdout",
                          expected=[Expected(id="e"), Expected(id="e")]))
    (cases_dir / "qodo").mkdir()
    (cases_dir / "qodo" / "broken.yml").write_text("id: broken\nsource: nope\n")
    errors, warnings = validate.validate()
    text = "\n".join(errors)
    assert "duplicate expected ids" in text and "holdout" in text and "broken.yml" in text
    assert any("prepare" in w for w in warnings)


def test_retry_errors_redoes_only_failed_runs(git_repo, tmp_path, monkeypatch):
    r, base, head = git_repo
    case = Case(id="c1", source="fixture", label_quality="confirmed", repo=str(r), base=base, head=head)
    monkeypatch.setattr(mirrors, "local_path", lambda c: r)
    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path)
    out = tmp_path / "x.jsonl"
    store.write_predictions(out, [Prediction(case_id="c1", run=0, reviewer="x", status="timeout"),
                                  Prediction(case_id="c1", run=1, reviewer="x")])
    monkeypatch.setattr(runner, "load_reviewers", lambda: {"x": {"cmd": _writer(tmp_path, {"reviewer": "x"})}})
    runner.run("x", [case], runs=2, out=out, retry_errors=True)
    rows = store.read_predictions(out)
    assert sorted((p.run, p.status) for p in rows) == [(0, "ok"), (1, "ok")]
