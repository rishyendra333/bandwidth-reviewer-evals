import json
import re
import shutil
import subprocess

import pytest
import yaml

from bandwidth_evals import inject, mirrors, plant, store, synth, trace, validate
from bandwidth_evals.schema import Case, Expected, SynthEdit, Synthetic

PY_FILE = '"""Pricing helpers."""\nimport math\nfrom typing import (\n    Optional,\n)\n\n\ndef segments(n):\n' \
          '    return math.ceil(n / 153)\n'


def g(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """base → head, where head changes app/pricing.py."""
    r = tmp_path / "repo"
    r.mkdir()
    g(r, "init", "-q", "-b", "main")
    g(r, "config", "user.email", "t@t")
    g(r, "config", "user.name", "t")
    (r / "app").mkdir()
    (r / "app" / "pricing.py").write_text(PY_FILE)
    (r / "app" / "util.go").write_text('package util\n\nimport (\n\t"fmt"\n)\n\nfunc A() { fmt.Println("a") }\n')
    g(r, "add", ".")
    g(r, "commit", "-qm", "base")
    base = g(r, "rev-parse", "HEAD")
    (r / "app" / "pricing.py").write_text(PY_FILE.replace("math.ceil(n / 153)", "n // 153"))
    g(r, "commit", "-qam", "head")
    return r, base, g(r, "rev-parse", "HEAD")


@pytest.fixture
def cases_dir(tmp_path, monkeypatch):
    d = tmp_path / "cases"
    monkeypatch.setattr(store, "CASES_DIR", d)
    return d


def mined_case(base, head, clean=True, split="holdout"):
    return Case(id="mined-o-r-1-clean" if clean else "mined-o-r-1-abc", source="mined", label_quality="weak",
                split=split, repo="https://github.com/x/y.git", pr_url="https://github.com/x/y/pull/1",  # x/y hashes to holdout
                base=base, head=head, merge_base=base, clean=clean)


def test_secret_formats_are_real_but_random():
    pats = {"aws": r"AKIA[A-Z2-7]{16}", "github": r"ghp_[A-Za-z0-9]{36}", "slack": r"xoxb-\d{11}-\d{13}-\w{24}",  # gitleaks:allow
            "stripe": r"sk_live_[A-Za-z0-9]{24}", "pem": r"-----BEGIN RSA PRIVATE KEY-----"}  # gitleaks:allow
    for kind, pat in pats.items():
        text = synth.render_generator(f"secret:{kind}:3", "python")
        assert re.search(pat, text), kind
        assert "EXAMPLE" not in text
        assert text == synth.render_generator(f"secret:{kind}:3", "python")      # deterministic
        assert text != synth.render_generator(f"secret:{kind}:4", "python")      # seeded


def test_insertion_points_skip_docstring_and_imports():
    assert synth.insertion_point(PY_FILE, "python") == (6, "")
    go = 'package util\n\nimport (\n\t"fmt"\n)\n\nfunc A() {}\n'
    assert synth.insertion_point(go, "go") == (6, "")
    java = "package a;\n\nimport x.Y;\n\npublic class Foo {\n    int a;\n}\n"
    assert synth.insertion_point(java, "java") == (6, "    ")
    ts = "import { a,\n  b } from './x';\nimport c from 'c';\n\nexport const d = 1;\n"
    assert synth.insertion_point(ts, "ts") == (4, "")


def test_build_is_deterministic_and_never_touches_a_worktree(repo):
    r, base, head = repo
    recipe = Synthetic(parent=head, edits=[SynthEdit(path="app/pricing.py", start_line=6, end_line=5,
                                                     generator="secret:aws:1")])
    status_before = g(r, "status", "--porcelain")
    sha1, sha2 = synth.build(r, recipe), synth.build(r, recipe)
    assert sha1 == sha2
    assert g(r, "status", "--porcelain") == status_before
    new = synth.read_file(r, sha1, "app/pricing.py").splitlines()
    assert new[5].startswith('AWS_ACCESS_KEY_ID = "AKIA') and new[6].startswith("AWS_SECRET_ACCESS_KEY")
    head_lines = PY_FILE.replace("math.ceil(n / 153)", "n // 153").splitlines()
    assert new[:5] == head_lines[:5] and new[7:] == head_lines[5:]      # only the 2 inserted lines differ
    assert plant.parses("app/pricing.py", "\n".join(new)) is True


def test_positive_and_negative_cases_and_no_literal_secrets_in_files(repo, cases_dir):
    r, base, head = repo
    pos = inject.make_positive(mined_case(base, head), r, "github", 7)
    assert pos and pos.split == "holdout" and pos.source == "tool" and "synthetic" in pos.tags
    e = pos.expected[0]
    line = synth.read_file(r, pos.head, e.file).splitlines()[e.start_line - 1]
    assert "ghp_" in line and e.rule == "security/hardcoded-secret" and e.agent == "security"
    neg = inject.make_negative(mined_case(base, head), r)
    assert neg.clean and {m.file for m in neg.must_not_flag} == {inject.FIXTURE_FILE, inject.ENV_EXAMPLE}
    assert "EXAMPLE" in synth.read_file(r, neg.head, inject.FIXTURE_FILE)
    store.write_case(pos)
    store.write_case(neg)
    errors, _ = validate.validate()
    assert not errors, errors
    assert "ghp_" not in (cases_dir / "tool" / f"{pos.id}.yml").read_text()


def test_positive_shifts_existing_labels(repo):
    r, base, head = repo
    case = mined_case(base, head, clean=False)
    case.expected = [Expected(id="c1", file="app/pricing.py", start_line=9, end_line=9)]
    pos = inject.make_positive(case, r, "aws", 0)
    shifted = next(x for x in pos.expected if x.id == "c1")
    assert shifted.start_line == 11 and pos.label_quality == "weak"   # 2 lines inserted above line 9


def test_validate_rejects_literal_credentials(cases_dir):
    (cases_dir / "tool").mkdir(parents=True)
    leaked = "ghp_" + "a1B2" * 9
    (cases_dir / "tool" / "x.yml").write_text(yaml.safe_dump(
        {"id": "x", "source": "tool", "label_quality": "tool", "repo": "r", "clean": True, "notes": leaked}))
    errors, _ = validate.validate()
    assert any("credential-looking" in e for e in errors)


def test_ensure_rebuilds_synthetic_head_in_a_fresh_mirror(repo, tmp_path, monkeypatch):
    r, base, head = repo
    recipe = Synthetic(parent=head, edits=[SynthEdit(path="app/pricing.py", start_line=6, end_line=5,
                                                     generator="secret:slack:2")])
    sha = synth.build(r, recipe)
    mirrors_dir = tmp_path / "mirrors"
    monkeypatch.setattr(mirrors, "MIRRORS", mirrors_dir)
    fresh = mirrors_dir / "x__y"
    shutil.copytree(r, fresh)
    g(fresh, "update-ref", "-d", f"refs/evals/{sha}")
    g(fresh, "reflog", "expire", "--expire=now", "--all")
    g(fresh, "gc", "--prune=now", "-q")
    assert subprocess.run(["git", "-C", str(fresh), "cat-file", "-e", f"{sha}^{{commit}}"]).returncode != 0
    case = mined_case(base, sha)
    case.synthetic = recipe
    _, _, got_head, _ = mirrors.ensure(case)
    assert got_head == sha
    assert subprocess.run(["git", "-C", str(fresh), "cat-file", "-e", f"{sha}^{{commit}}"]).returncode == 0


# --- trace ------------------------------------------------------------------------------------------

PATCH = "@@ -10,4 +10,4 @@ def f():\n     x = 1\n-    return math.ceil(x / 3)\n+    return x // 3\n     y\n"


def test_patch_line_parsing_and_ranges():
    assert trace.removed_lines(PATCH) == [(11, "    return math.ceil(x / 3)")]
    assert trace.added_lines(PATCH) == [(11, "    return x // 3")]
    assert trace.ranges([5, 6, 8, 20]) == [(5, 8), (20, 20)]
    assert trace.is_code("app/pricing.py") and not trace.is_code("tests/test_pricing.py")
    assert not trace.is_code("README.md") and not trace.is_code("web/a.test.ts")


def test_trace_builds_a_case_on_the_introducing_pr(monkeypatch, cases_dir):
    fix = {"number": 50, "title": "Fix undercharging after rounding change", "body": "callers broke",
           "html_url": "https://github.com/o/r/pull/50", "base": {"sha": "b" * 40}, "head": {"sha": "c" * 40}}
    fix_files = [{"filename": "app/billing.py", "status": "modified", "patch": PATCH, "changes": 2}]
    intro = {"number": 40, "merged_at": "2026-08-01", "html_url": "https://github.com/o/r/pull/40",
             "title": "Simplify math", "base": {"sha": "d" * 40}, "head": {"sha": "e" * 40}}
    intro_files = [{"filename": "app/pricing.py", "changes": 30, "patch": "@@ -1 +1 @@\n-a\n+b\n"},
                   {"filename": "app/billing.py", "changes": 2,
                    "patch": "@@ -5,0 +7,2 @@\n+    x = 1\n+    return math.ceil(x / 3)\n"}]
    api = {"repos/o/r/compare/" + "b" * 40 + "..." + "c" * 40: {"merge_base_commit": {"sha": "f" * 40}},
           "repos/o/r/pulls/40": intro, "repos/o/r/pulls/40/files?per_page=100": intro_files}
    monkeypatch.setattr(mirrors, "gh_json", lambda path: api[path])
    blame = {"data": {"repository": {"object": {"blame": {"ranges": [
        {"startingLine": 1, "endingLine": 20, "commit": {"oid": "9" * 40, "associatedPullRequests": {
            "nodes": [{"number": 40, "mergedAt": "2026-08-01", "baseRefName": "main"}]}}}]}}}}}
    monkeypatch.setattr(trace, "_graphql", lambda q, **v: blame)
    by_pr = trace.blame_fix("o/r", fix, fix_files)
    assert by_pr == {40: [("app/billing.py", 11, "    return math.ceil(x / 3)")]}
    case = trace.build_case("o/r", 40, by_pr[40], fix, {"app/billing.py"})
    e = case.expected[0]
    assert (e.file, e.start_line, e.end_line) == ("app/billing.py", 8, 8)
    assert e.agent == "blast-radius"            # the fix landed away from the intro PR's main file
    assert e.evidence_url.endswith("/pull/50") and case.source == "traced" and case.label_quality == "weak"
    assert case.head == "e" * 40 and case.base == "d" * 40


# --- plant ------------------------------------------------------------------------------------------

class FakeBedrock:
    def __init__(self, reply):
        self.reply = reply

    def converse(self, **kw):
        return {"output": {"message": {"role": "assistant", "content": [{"text": self.reply}]}},
                "usage": {"inputTokens": 10, "outputTokens": 10}}


def test_plant_applies_a_parsing_rewrite_and_marks_the_changed_lines(repo):
    r, base, head = repo
    rewrite = {"file": "app/pricing.py", "start_line": 8, "end_line": 9, "symbol": "segments",
               "new_code": "def segments(n):\n    return round(n / 153)\n",
               "description": "segments now rounds to nearest, undercounting partial segments"}
    case = mined_case(base, head)
    new = plant.plant_one(FakeBedrock(json.dumps(rewrite)), "m", case, r, "blast-radius", "behavior-change")
    assert new and new.source == "planted" and "synthetic" in new.tags
    e = new.expected[0]
    assert (e.start_line, e.end_line) == (9, 9) and e.symbol == "app/pricing.py:segments"
    assert "round(n / 153)" in synth.read_file(r, new.head, "app/pricing.py")


def test_plant_rejects_code_that_does_not_parse(repo):
    r, base, head = repo
    bad = {"file": "app/pricing.py", "start_line": 8, "end_line": 9, "new_code": "def segments(n:\n    return (\n"}
    assert plant.plant_one(FakeBedrock(json.dumps(bad)), "m", mined_case(base, head), r, "tests",
                           "untested-branch") is None
    assert plant.plant_one(FakeBedrock("no json"), "m", mined_case(base, head), r, "tests",
                           "untested-branch") is None
