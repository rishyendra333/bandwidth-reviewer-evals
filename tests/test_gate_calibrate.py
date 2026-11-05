from bandwidth_evals import calibrate, gate
from bandwidth_evals.schema import Case, Expected, PredictedFinding, Prediction

TARGETS = {"alpha": 0.05, "min_findings": 30, "min_expected": 20, "precision": {"default": 0.8},
           "precision_lower_bound": 0.70, "max_clean_noise": 0.1, "min_clean_runs": 10}


def case(i: int, **kw) -> Case:
    return Case(**{"id": f"c{i}", "source": "fixture", "label_quality": "confirmed", "repo": "r", **kw})


def hit(i: int) -> Prediction:
    return Prediction(case_id=f"c{i}", reviewer="x", findings=[PredictedFinding(agent="security", file="a.py", line=5)])


def miss(i: int) -> Prediction:
    return Prediction(case_id=f"c{i}", reviewer="x", findings=[])


def test_max_lost_blocks_a_reviewer_that_catches_nothing():
    cases = [case(i, expected=[Expected(id="e1", agent="security", file="a.py", start_line=5)]) for i in range(5)]
    base, cand = [hit(i) for i in range(5)], [miss(i) for i in range(5)]
    _, ok = gate.check(cases, base, cand, {}, TARGETS)
    assert ok  # 5 lost catches out of 5 isn't significant (p = 0.0625): exactly why max_lost exists
    text, ok = gate.check(cases, base, cand, {}, TARGETS, max_lost=0)
    assert not ok and "lost 5 catches" in text


def test_precision_needs_the_lower_bound_too():
    def run(correct: int) -> bool:
        cases = [case(i, expected=[Expected(id="e1", agent="security", file="a.py", start_line=5)])
                 for i in range(correct)]
        cases += [case(i, must_not_flag=[], clean=True) for i in range(correct, 30)]
        preds = [hit(i) for i in range(30)]
        targets = {**TARGETS, "max_clean_noise": None}
        return gate.check(cases, preds, preds, {}, targets)[1]
    assert run(26)        # 26/30 = 87%, lower bound 70%
    assert not run(24)    # 24/30 = 80% meets the target, but the lower bound is 63%


def test_clean_pr_noise_is_enforced_once_there_is_enough_data():
    cases = [case(i, clean=True) for i in range(10)]
    noisy = [Prediction(case_id=f"c{i}", reviewer="x", findings=[PredictedFinding(file="b.py", line=1)])
             for i in range(10)]
    text, ok = gate.check(cases, [miss(i) for i in range(10)], noisy, {}, TARGETS)
    assert not ok and "noise on clean PRs" in text
    _, ok = gate.check(cases[:5], [miss(i) for i in range(5)], noisy[:5], {}, TARGETS)
    assert ok  # only 5 clean runs: "not enough data", not a failure


def test_calibrate_picks_the_lowest_threshold_that_meets_the_target():
    points = [(0.9, True)] * 28 + [(0.9, False)] * 2 + [(0.5, False)] * 10
    floor, table = calibrate.calibrate(points, target=0.8, lower_bound=0.7, min_findings=30)
    assert floor == 0.9
    assert table[0][0] == 0.5 and table[0][1] == 40   # at 0.5 everything is kept: 28/40, too low
    floor, _ = calibrate.calibrate(points[:10], target=0.8, lower_bound=0.7, min_findings=30)
    assert floor is None                               # too few findings to decide


def test_calibrate_labels_matched_wrong_and_judged(tmp_path):
    c = case(1, expected=[Expected(id="e1", agent="security", file="a.py", start_line=5)])
    clean = case(2, clean=True)
    preds = [Prediction(case_id="c1", reviewer="x", findings=[
                 PredictedFinding(agent="security", file="a.py", line=5, confidence=0.9),
                 PredictedFinding(agent="security", file="z.py", line=1, confidence=0.4, title="new")]),
             Prediction(case_id="c2", reviewer="x", findings=[
                 PredictedFinding(agent="security", file="b.py", line=1, confidence=0.6)])]
    points, unjudged = calibrate.labeled([c, clean], preds, {}, "security")
    assert sorted(points) == [(0.6, False), (0.9, True)] and unjudged == 1
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text("name: security\nthresholds: {min_confidence: 0.5}\nmax_inline: 4\n")
    calibrate.write_manifest(manifest, 0.85)
    assert "min_confidence: 0.85" in manifest.read_text() and "max_inline: 4" in manifest.read_text()
