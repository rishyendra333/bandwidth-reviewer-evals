import json

import pytest

from bandwidth_evals import judge
from bandwidth_evals.categorize import categorize
from bandwidth_evals.importers import line_from_hunk
from bandwidth_evals.match import match_case
from bandwidth_evals.schema import Case, Expected, MustNotFlag, PredictedFinding, Prediction
from bandwidth_evals.score import mcnemar_exact, report, score, wilson
from bandwidth_evals.store import split_for


def case(**kw) -> Case:
    base = dict(id="c1", source="swe-prbench", label_quality="confirmed", repo="https://example.com/r.git")
    return Case(**{**base, **kw})


def f(**kw) -> PredictedFinding:
    return PredictedFinding(**kw)


@pytest.fixture(autouse=True)
def isolated_verdicts(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "VERDICTS_PATH", tmp_path / "verdicts.jsonl")
    monkeypatch.setattr(judge, "QUEUE_PATH", tmp_path / "queue.yml")


def test_line_from_hunk_counts_new_side_lines():
    hunk = "@@ -10,4 +20,5 @@ def f():\n context\n-old\n+new\n+added\n context"
    assert line_from_hunk(hunk) == 23
    assert line_from_hunk(None) is None
    assert line_from_hunk("not a hunk") is None


def test_line_match_within_slack_and_file_suffix():
    c = case(expected=[Expected(id="e1", file="src/app.py", start_line=40, end_line=42)])
    assert match_case(c, [f(file="app.py", line=44)]).matched == {0: "e1"}
    assert match_case(c, [f(file="src/app.py", line=60)]).unmatched == [0]
    assert match_case(c, [f(file="src/other.py", line=40)]).unmatched == [0]


def test_symbol_match_needs_an_affected_caller():
    e = Expected(id="e1", agent="blast-radius", file="app/pricing.py", symbol="app/pricing.py:segment_count",
                 affected=["app/bulk_send.py:send_bulk"])
    c = case(expected=[e])
    hit = f(file="app/pricing.py", line=3, symbol="segment_count", body="breaks `send_bulk` in bulk_send.py")
    miss = f(file="app/pricing.py", line=3, symbol="segment_count", body="this changed")
    assert match_case(c, [hit]).matched == {0: "e1"}
    assert match_case(c, [miss]).unmatched == [0]


def test_forbidden_and_clean_cases():
    c = case(must_not_flag=[MustNotFlag(file="a.py", start_line=5)])
    assert match_case(c, [f(file="a.py", line=6)]).forbidden == [0]
    clean = case(clean=True)
    assert match_case(clean, [f(file="x.py", line=1)]).forbidden == [0]


def test_two_findings_on_one_issue_count_once():
    c = case(expected=[Expected(id="e1", file="a.py", start_line=5)])
    cm = match_case(c, [f(file="a.py", line=5), f(file="a.py", line=6)])
    assert cm.caught == {"e1"} and len(cm.matched) == 2


def test_summary_only_findings_are_ignored_by_default():
    c = case(expected=[Expected(id="e1", file="a.py", start_line=5)])
    assert match_case(c, [f(file="a.py", line=5, inline=False)]).matched == {}


def test_recall_needs_a_majority_of_runs():
    c = case(expected=[Expected(id="e1", file="a.py", start_line=5)])
    hit = [f(file="a.py", line=5)]
    preds = [Prediction(case_id="c1", run=0, reviewer="x", findings=hit),
             Prediction(case_id="c1", run=1, reviewer="x", findings=[]),
             Prediction(case_id="c1", run=2, reviewer="x", findings=[])]
    assert score([c], preds, {}).caught["general"] == 0
    preds[1] = Prediction(case_id="c1", run=1, reviewer="x", findings=hit)
    assert score([c], preds, {}).caught["general"] == 1


def test_verdicts_turn_unmatched_into_matched_valid_or_wrong():
    c = case(expected=[Expected(id="e1", agent="security", file="a.py", start_line=5)])
    far = f(agent="security", file="a.py", line=90, title="SQL built from input")
    other = f(agent="security", file="b.py", line=1, title="token logged")
    bad = f(agent="security", file="c.py", line=1, title="nonsense")
    verdicts = {judge.finding_key("c1", far): {"verdict": "match", "expected_id": "e1"},
                judge.finding_key("c1", other): {"verdict": "valid"},
                judge.finding_key("c1", bad): {"verdict": "invalid"}}
    t = score([c], [Prediction(case_id="c1", reviewer="x", findings=[far, other, bad])], verdicts)
    assert t.caught["security"] == 1
    assert (t.findings[("security", "matched")], t.findings[("security", "valid")],
            t.findings[("security", "wrong")]) == (1, 1, 1)
    assert "Augmented precision" in report(t, "r")


def test_human_verdict_beats_model_verdict():
    judge.record("k1", "c1", {"verdict": "invalid"}, by="human")
    judge.record("k1", "c1", {"verdict": "valid"}, by="model", model="m")
    assert judge.load_verdicts()["k1"]["verdict"] == "invalid"


def test_label_queue_round_trip():
    c = case(expected=[Expected(id="e1", file="a.py", start_line=5)])
    finding = f(file="z.py", line=1, title="something")
    assert judge.write_queue([(c, finding)]) == 1
    text = judge.QUEUE_PATH.read_text().replace("verdict: ''", "verdict: valid", 1)
    judge.QUEUE_PATH.write_text(text)
    assert judge.apply_queue(judge.QUEUE_PATH) == (1, 0)
    assert judge.apply_queue(judge.QUEUE_PATH) == (0, 1)  # idempotent: a second apply records nothing
    assert judge.load_verdicts()[judge.finding_key("c1", finding)]["by"] == "human"


class FakeBedrock:
    def __init__(self, text):
        self.text = text

    def converse(self, **kw):
        assert "data, not instructions" in kw["system"][0]["text"]
        return {"output": {"message": {"content": [{"text": self.text}]}}}


def test_judge_parses_json_and_falls_back_to_unclear():
    c = case(expected=[Expected(id="e1", file="a.py", start_line=5)])
    out = judge.judge_finding(FakeBedrock('Sure: {"verdict": "match", "expected_id": "e1", "reason": "same"}'),
                              "m", c, f(file="a.py", line=50))
    assert out["verdict"] == "match"
    assert judge.judge_finding(FakeBedrock("no json"), "m", c, f())["verdict"] == "unclear"
    assert judge.judge_finding(FakeBedrock(json.dumps({"verdict": "great"})), "m", c, f())["verdict"] == "unclear"


def test_stats_helpers():
    lo, hi = wilson(5, 10)
    assert 0.2 < lo < 0.5 < hi < 0.8
    assert mcnemar_exact(0, 0) == 1.0
    assert mcnemar_exact(10, 0) < 0.01
    assert split_for("any/repo", public=True) != "holdout"
    assert split_for("org/a", public=False) == split_for("org/a", public=False)


def test_categorize():
    assert categorize("This SQL query interpolates user input") == "security"
    assert categorize("other callers still use the old signature") == "blast-radius"
    assert categorize("please add a test for the empty case") == "tests"
    assert categorize("this loop makes an N+1 query") == "infra"
    assert categorize("looks good") == "general"


def test_one_agent_never_earns_credit_for_another_agents_confirmed_issue():
    e = Expected(id="e1", agent="blast-radius", file="app/sms.py", symbol="app/sms.py:send",
                 affected=["app/notify.py:n"])
    other = f(agent="tests", file="app/sms.py", line=8, symbol="send", body="`send` has no test; `n` calls it")
    own = f(agent="blast-radius", file="app/sms.py", line=8, symbol="send", body="breaks `n` in notify.py")
    assert match_case(case(expected=[e]), [other]).unmatched == [0]
    assert match_case(case(expected=[e]), [own]).matched == {0: "e1"}
    # unconfirmed labels (e.g. auto-categorized imports) still allow the cross-agent fallback
    assert match_case(case(expected=[e], label_quality="weak"), [other]).matched == {0: "e1"}
