# Runbook: running the benchmark

Nov 4, 2026 · Step by step, from a fresh machine to a scored, gated comparison. Run every command from this repo's root. Design: [docs/eval-plan.md](docs/eval-plan.md). Reviewer interface: [docs/reviewer-contract.md](docs/reviewer-contract.md).

## 0. Setup (once)

```bash
uv sync --group dev --extra judge
gh auth login                                   # for prepare, mine and trace
export AWS_BEARER_TOKEN_BEDROCK=<your key>      # type it in your terminal; never commit it
export EVAL_MODEL=openai.gpt-oss-120b-1:0       # baselines and categorize
export EVAL_JUDGE_MODEL=<a stronger, different model ID than the reviewer's>
uv run evals doctor --live
```

With a key set, `doctor --live` should show ✅ everywhere. Without a key, the Bedrock line is ❌ and `doctor` exits 1, which is expected: everything in the README's [Quickstart without a key](README.md#quickstart-without-a-key) still works.

The reviewer under test needs its own setup:
- **The product (all five agents):** run `uv sync && uv run bwr grammars` in `../bandwidth-ai-reviewer`. `bandwidth-ai-reviewer` and `blast-radius-demo` (the fixture branches) must both sit next to this repo; otherwise set `BWR_REVIEWER_CMD`, for example `export BWR_REVIEWER_CMD='uv run --directory ~/src/bandwidth-ai-reviewer bwr'`.

The datasets in `data/raw/` are only needed to re-import cases: `uv run evals download`.

## 1. Check the cases

```bash
uv run evals validate
uv run evals stats
```

All public and mined cases are already prepared (SHAs and merge bases filled in). After importing or mining new cases, run `uv run evals prepare`. It uses about 1–2 GitHub API calls per case and stops early near the hourly limit; run it again later to finish.

## 2. Fill the holdout (release set)

Release decisions use the `holdout` split: about 20% of the repos in our own mined, traced and tool-labeled cases, chosen by repo hash and never tuned on. Public benchmarks are never in it. `validate` warns until the holdout has about 50 expected issues per agent; today it has 198 cases, and tests, conventions and infra are still short.

A repo's split is fixed by a hash of its name, so only repos that hash into holdout can fill it. These do (checked with `evals split`), and most are already mined:

```bash
uv run evals split ansible/ansible calcom/cal.com discourse/discourse fastapi/fastapi getsentry/sentry \
  keycloak/keycloak prometheus/prometheus twilio/twilio-python vercel/next.js     # all print "holdout"

# Mine more PRs from them (recent PRs, so models are less likely to have seen them)
uv run evals mine vercel/next.js --limit 300 --since 2026-07-01
uv run evals mine getsentry/sentry --limit 300 --since 2026-07-01
uv run evals mine ansible/ansible --limit 300 --since 2026-07-01
uv run evals prepare
uv run evals stats          # the "holdout" line shows expected issues per agent
```

- **Choosing new repos:** run `uv run evals split OWNER/REPO` first. A repo that prints `dev` or `test` adds tuning cases, not holdout cases. Pick repos with permissive licenses, real human review comments and good tests, and spread them across Python, Go, TypeScript and Java.
- **API budget:** each PR costs about 3 GitHub API calls plus one per later commit, so 300 PRs take roughly 1,000–1,500 calls. The limit is 5,000 an hour, which allows about 3 repos an hour.
- **Expected yield:** about 1 case per 5 PRs (Sentry gave 11 cases from 60 PRs).
- **Holdout share:** only about 1 repo in 5 hashes into holdout, which is why the list above was picked with `evals split`. Mining other repos still helps dev and test.
- **Confirming cases:** mined cases are `weak` labels. Have a person confirm the holdout ones (set `label_quality: confirmed` in the case file) before a release decision rests on them.

Mined review comments rarely give security or blast-radius issues. Three builders fill those gaps in the same repos, so their cases land in the same splits:

```bash
# Real bugs: merged fixes traced back to the PR that introduced the fixed lines (SZZ-lite, weak labels)
uv run evals trace prometheus/prometheus keycloak/keycloak getsentry/sentry --since 2026-05-01 --limit 30
uv run evals prepare --source traced

# Synthetic security cases: fake secrets (real formats, random values) added to real PRs, plus hard negatives
uv run evals inject-secrets --split holdout --limit 30 --negatives 10

# Synthetic cases planted by a model (needs Bedrock); `--menu` lists the bug types per agent
uv run evals plant --agent security --split holdout --limit 10
uv run evals plant --agent blast-radius --split holdout --limit 10
uv run evals validate && uv run evals stats
```

- **`trace`:**
  - **What it builds:** for each merged PR titled fix, revert, regression, broke or hotfix, it blames the lines the fix changed (GitHub GraphQL blame, so no local history is needed) and writes a case on the PR that introduced them, with the fix as evidence.
  - **Agent assignment:** the fix PR's text picks the agent, except that a fix landing away from the introducing PR's main file becomes `blast-radius`.
  - **Cost:** about 5–10 API calls per fix. It stops when fewer than `--min-remaining` calls are left this hour.
  - **Labels:** SZZ often blames the wrong commit, so confirm holdout cases by hand.
- **`inject-secrets` and `plant`:**
  - **How the commits are built:** each case is built as a synthetic commit on top of the real head, with git plumbing only (no working tree). The case stores a recipe, so any machine rebuilds the identical commit (`evals run` does this automatically).
  - **No secrets in case files:** secrets are stored as seeds (`secret:aws:17`), never as text, so case files stay safe to push. `validate` fails if a case file contains a credential-looking string.
- **Synthetic vs real:**
  - Synthetic cases are tagged `synthetic`.
  - `stats` counts them separately.
  - `score` reports them in their own section, never mixed into the headline numbers.

## 3. Sort expected issues to agents

Keyword sorting is rough; sort by model, then check a sample by hand.

```bash
uv run evals categorize                      # about 1 model call per 20 issues, cached
uv run evals categorize --export-sample 50   # writes labels/category-sample.yml
# a person fills `correct_agent` on every row: `ok` if the model was right, or the right agent's name;
# blank rows count as not checked yet
uv run evals categorize --apply-sample       # prints how often the model was right
```

If the model is right less than about 85% of the time, fix the definitions in `categorize.py` (`AGENT_DEFS`) and re-run with a cleared cache (`labels/categories.jsonl`).

## 4. Dry run: 10 cases, to check everything works and measure cost

```bash
uv run evals run --reviewer bwr --set dry-run --label dry-bwr
uv run evals score runs/dry-bwr.jsonl --out runs/dry-bwr.md
```

If `run` refused to start (for example, no key), there's no `runs/dry-bwr.jsonl` yet, and `score` says so.

The "Review quality" table shows cost per review. Multiply by the number of cases × runs × reviewers below to estimate the full run before you start it. For reference, blast radius on gpt-oss-120b cost about $0.002 per review on the fixtures. A Sonnet-class model costs roughly 10–20× more per token. Check the run status line: any `error` rows mean something is wrong with setup; their logs are in `runs/_work/<out-file stem>-<hash>/` (for example `runs/_work/dry-bwr-1a2b3c4d/`; `evals run` prints the folder when it starts).

## 5. The benchmark run: reviewer and both baselines, 3 runs each

For one agent (blast radius here; every agent runs the same way), on the regression set, which is the test split capped at 60 cases per source:

```bash
uv run evals run --reviewer bwr           --set regression --agent blast-radius --runs 3 --agents blast-radius --label br
uv run evals run --reviewer diff-only     --set regression --agent blast-radius --runs 3 --agents blast-radius --label diff-br
uv run evals run --reviewer grep-agent    --set regression --agent blast-radius --runs 3 --agents blast-radius --label grep-br
```

- **Flags:** `--agent` picks the cases, meaning ones with expected blast-radius issues plus clean PRs. `--agents` tells the reviewer (or baseline) what to focus on.
- **Interrupted runs:** runs are resumable. Re-run the same command and finished case/run pairs are skipped.
- **The full product:** use `--reviewer bwr` and leave out `--agent` and `--agents` to review with every agent at once.

## 6. Judge the findings the matcher couldn't place

```bash
uv run evals judge runs/br.jsonl
uv run evals judge runs/diff-br.jsonl
uv run evals judge runs/grep-br.jsonl
uv run evals judge-audit export -n 40        # writes labels/judge-audit.yml
# two people fill verdict_a and verdict_b (match / valid / invalid / unclear) separately, without discussing
uv run evals judge-audit report              # exit 1 if agreement is under 90%
```

If the judge isn't trusted, report only grounded precision, and fix the rubric in `judge.py` before relying on augmented numbers.

## 7. Score, compare, gate

```bash
uv run evals score runs/br.jsonl --agent blast-radius
uv run evals compare runs/grep-br.jsonl runs/br.jsonl --agent blast-radius     # does the graph beat grep?
uv run evals compare runs/diff-br.jsonl runs/br.jsonl --agent blast-radius
uv run evals gate runs/grep-br.jsonl runs/br.jsonl --agent blast-radius        # targets.yml
```

**Release decision:** run step 5 for the current and candidate versions on `--set release` (the holdout), then `evals gate current.jsonl candidate.jsonl`. Use the release set only for decisions, a few times in total; tuning against it makes it worthless.

## 8. Save the results

```bash
mkdir -p results/$(date +%F)-blast-radius-regression
cp runs/br.jsonl runs/diff-br.jsonl runs/grep-br.jsonl results/$(date +%F)-blast-radius-regression/
```

Write a short README there: the model, the reviewer version (git commit), the set, the scores and what they mean (see `results/2026-11-02-blast-radius-fixtures/` for an example). Commit `labels/verdicts.jsonl` too, so the judge's work is reused next time.

**Before committing anything under `results/` or `labels/`, run `uv run evals validate`.** A reviewer that quotes an injected (synthetic) secret puts a real-format key into its predictions and into the judge's stored finding text. `validate` scans `cases/`, `labels/`, `results/` and `baselines/` for credential-looking strings and fails if it finds one. Never commit those files; drop the synthetic cases from what you save instead (for example `--source mined traced`).

## In CI

`.github/workflows/evals.yml` runs the tests, `validate` (including the credential scan), and the smoke set on pushes to main and on every PR. The smoke set runs the product rules-only with every agent, gated against `baselines/smoke-bwr-rules.jsonl` with `--max-lost 0`. The gate also fails when runs error, when cases are missing, or when no cases are in common, so a broken reviewer can't turn CI green. **Actions → evals → Run workflow** runs any reviewer on any set with a model and uploads the predictions and report as an artifact.

It needs these repo secrets:
- `REVIEWER_REPO_TOKEN`: read access to bandwidth-ai-reviewer and blast-radius-demo
- `AWS_BEARER_TOKEN_BEDROCK`

## When something goes wrong

| Symptom | Cause and fix |
| --- | --- |
| ``error: prepare: <case-id>: missing base/head/merge_base; run `evals prepare` first`` | Run `uv run evals prepare` |
| `error: prepare: ... not available after fetch` | The commit was deleted upstream (force-pushed PR). Drop the case or re-mine it |
| `error: exit 1: ...` | The reviewer crashed. Read `runs/_work/<out-file stem>-<hash>/<case>--<run>.log`, fix it, then re-run with `--retry-errors` |
| `timeout` | Check the reviewer isn't stuck, then re-run with `--retry-errors` (and a larger `--timeout` if needed). Without that flag, failed runs stay recorded as failures |
| Many `unjudged` findings | Expected on real PRs: run step 6 |
| `gh api ... rate limit` | Wait for the hourly reset (`gh api rate_limit`) and re-run; everything is cached or resumable |
