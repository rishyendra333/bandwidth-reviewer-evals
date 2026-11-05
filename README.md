# Bandwidth Reviewer Evals

Eval harness for the Bandwidth AI code reviewer agents (security, tests, conventions, blast radius, infra).

- **Try it without a key:** [Quickstart](#quickstart-without-a-key) below
- **Run the benchmark (with a key):** [RUNBOOK.md](RUNBOOK.md)
- **Plan:** [docs/eval-plan.md](docs/eval-plan.md)
- **Reviewer contract:** [docs/reviewer-contract.md](docs/reviewer-contract.md), the JSON every reviewer writes
- **Results:** [results/](results/)
- **Handing the repo over:** [HANDOFF.md](HANDOFF.md)

## Folder layout

The eval repo expects two repos **next to it**, in sibling folders:

```text
COMP 523/                      (any parent folder)
  bandwidth-reviewer-evals/    this repo
  bandwidth-ai-reviewer/       git clone https://github.com/rishyendra333/bandwidth-ai-reviewer   (the product; agents/)
  blast-radius-demo/           git clone https://github.com/rishyendra333/blast-radius-demo       (fixture branches)
```

- The 13 fixture cases point at `../blast-radius-demo`, and `reviewers.yml` runs the blast-radius agent from `../bandwidth-ai-reviewer/agents/blast-radius`.
- If you keep the agent somewhere else, set `BLAST_RADIUS_DIR` to its `agents/blast-radius` folder, for example `export BLAST_RADIUS_DIR=~/src/bandwidth-ai-reviewer/agents/blast-radius`.
- The production reviewer is found through `BWR_REVIEWER_CMD` (see [reviewers.yml](reviewers.yml)).

## Quickstart without a key

Everything in this section is free and needs no AWS or Bedrock credentials. It uses the blast-radius prototype in rules-only mode (no model calls).

```bash
# 1. Install (needs uv and git; gh for anything that calls GitHub)
uv sync --group dev --extra judge
(cd ../bandwidth-ai-reviewer/agents/blast-radius && make setup)

# 2. Check this machine
uv run evals doctor
```

Without a key, `doctor` prints one ❌ line and exits 1. That's expected. The output looks roughly like this:

```text
✅ git 2.51.1
✅ GitHub CLI logged in
❌ Bedrock credentials in the environment (needed for model runs, judge, categorize)
   → export AWS_BEARER_TOKEN_BEDROCK=<your Bedrock API key>
✅ reviewer bwr / bwr-replay / bwr-rules: ../bandwidth-ai-reviewer found
✅ reviewer blast-radius / blast-radius-no-graph / blast-radius-rules: ../bandwidth-ai-reviewer/agents/blast-radius found
✅ disk: 43 GB free
```

```bash
# 3. Get the public datasets (only needed to re-import or rebuild cases; the case files are already committed)
uv run evals download                  # fills data/raw/ (about 50 MB); --dataset swe-prbench|qodo|all

# 4. Check and count the cases
uv run evals validate                  # 0 errors expected; also scans cases/, labels/, results/, baselines/ for credentials
uv run evals stats

# 5. Run the rules-only reviewer on the 13 fixtures, score it, and gate it against the saved baseline
uv run evals run --reviewer blast-radius-rules --set smoke --out runs/smoke.jsonl
uv run evals score runs/smoke.jsonl --source fixture --out runs/smoke.md
uv run evals gate baselines/smoke-blast-radius-rules.jsonl runs/smoke.jsonl --source fixture --max-lost 0
```

Expected:
- `run` reports 13 runs, all `ok`, in a few seconds.
- `score` shows blast-radius recall 5/10 and 5/5 precision. The other 5 breaks need a model.
- `gate` prints **PASS** and exits 0.

This is the same check CI runs on every push.

**Without a key, these work too:**
- `pytest` (all model-calling code is tested with fake clients)
- `evals compare`
- `evals labels export|apply`
- `evals judge-audit`
- `evals split`
- `evals mine` and `evals trace` (both need `gh auth login`)
- `evals inject-secrets`
- the prototype's `make run FIXTURE=rounding BEDROCK=fake`, which replays a recorded transcript

**Commands that refuse without a key,** each with a one-line message:
- `diff-only`, `grep-agent` and `bwr` runs
- `judge`
- `categorize`
- `plant`

## Setup with a key

```bash
export AWS_BEARER_TOKEN_BEDROCK=<your key>      # type it in your terminal; never commit it
export EVAL_MODEL=openai.gpt-oss-120b-1:0       # baselines, categorize
export EVAL_JUDGE_MODEL=<a stronger, different model than the reviewer's>
uv run evals doctor --live
```

`gh auth login` is needed for `prepare`, `mine` and `trace`. [RUNBOOK.md](RUNBOOK.md) walks through the full benchmark.

## What's here

| Path | Contents |
| --- | --- |
| `cases/<source>/` | One YAML file per case: a PR (repo, base, head, merge base), the issues that should be flagged (`expected`), and what shouldn't (`must_not_flag`). Edit by hand; review changes in PRs |
| `reviewers.yml` | The reviewers `evals run` can call: the production reviewer (`bwr`), the blast-radius prototype in three modes, and two baselines |
| `eval-sets.yml` | Named case sets: `smoke`, `dry-run`, `regression`, `full`, `release` |
| `targets.yml` | What `evals gate` enforces |
| `baselines/` | Saved predictions that the CI smoke gate compares against |
| `src/bandwidth_evals/` | Importers, miner, mirrors, runner, baselines, matcher, judge, scorer, gate, CLI |
| `data/raw/`, `data/mirrors/` | Downloaded datasets (`evals download`) and shallow repo copies that `evals run` fetches on demand. Not committed |
| `runs/` | Prediction files, reports and per-run logs. Not committed |
| `labels/` | Judge and human verdicts, the category cache, and the files people fill in (`queue.yml` is a working file and isn't committed) |
| `.github/workflows/evals.yml` | CI: tests, validation and smoke on pushes to main and on PRs; manual runs with a model |

**Cases today** (`uv run evals stats`):

| Source | Cases | Where the labels come from | Splits |
| --- | --- | --- | --- |
| `fixture` | 13 | Planted blast-radius PRs in `../blast-radius-demo` | dev |
| `swe-prbench` | 346 | Human reviewers' substantive comments on merged PRs | dev, test |
| `qodo` | 100 | Real PRs with 580 injected issues (271 are rule violations, used for the conventions agent) | dev, test |
| `mined` | 84 | Our miner: review comments whose lines a later commit changed, from 8 repos (Sentry, Prometheus, Keycloak, FastAPI, twilio-python, Discourse, Ansible, Cal.com); weak until confirmed | holdout |
| `traced` | 74 | `evals trace`: merged fixes (Prometheus, Keycloak, FastAPI) blamed back to the PR that introduced the fixed lines; weak, and agents are keyword-sorted until `evals categorize` runs | holdout |
| `tool` | 40 | `evals inject-secrets`: 30 PRs with a fake secret added (synthetic) and 10 with placeholder credentials that must not be flagged | holdout |
| `planted` | 0 | `evals plant`: model-planted bugs (needs Bedrock; none built yet) | — |

Synthetic cases (tag `synthetic`) are counted and scored separately from real ones.

All non-fixture cases are prepared: their SHAs and merge bases are filled in, so `evals run` can fetch them.

**Why every mined repo is in holdout:**
- About 20% of all repos hash into `holdout` (`evals split OWNER/REPO` shows a repo's split).
- The 8 mined repos were picked *because* they hash into holdout, to fill the release set.
- Mining a repo that hashes to `dev` or `test` adds tuning cases instead.

## Commands

| Command | What it does |
| --- | --- |
| `evals download [--dataset swe-prbench\|qodo\|all]` | Download the public datasets into `data/raw/` |
| `evals import all` | Import SWE-PRBench, Qodo and the blast-radius fixtures from `data/raw/` |
| `evals split OWNER/REPO ...` | Print which split (`dev`, `test`, `holdout`) a repo's cases land in, before mining it |
| `evals mine OWNER/REPO --limit 300 --since 2026-07-01` | Mine review comments that a later commit fixed |
| `evals trace OWNER/REPO ... --since 2026-05-01 --limit 30` | Trace merged bug fixes back to the PR that introduced the fixed lines (SZZ-lite, weak labels) |
| `evals inject-secrets --split holdout --limit 30 --negatives 10` | Synthetic security cases: fake secrets in real provider formats added to real PRs, plus placeholder-credential hard negatives |
| `evals plant --agent security --limit 10` (`--menu` lists bug types) | Synthetic cases: a model plants one bug of a chosen type in a clean PR (needs Bedrock) |
| `evals prepare [--fetch]` | Fill SHAs and merge bases with `gh` (and optionally fetch commits) |
| `evals categorize [--export-sample N \| --apply-sample]` | Re-sort keyword-sorted issues to agents by model; check a sample by hand |
| `evals run --reviewer NAME --set NAME [--split S] --runs 3` | Run a reviewer on a set; parallel and resumable. Each reviewer call gets `BWR_EVAL_RUN` (the run index). GitHub tokens are removed from its environment unless the reviewer's `reviewers.yml` entry lists them under `pass_env` |
| `evals run-blast-radius [--arms 1,2,3] [--runs 3] [--no-llm]` | Older shortcut: runs the prototype's own eval harness on its fixtures and converts the result. `evals run --reviewer blast-radius…` is the general path |
| `evals score FILE [--out FILE.md]` | Recall, grounded and augmented precision, clean-PR noise, comments per PR, duplicates, latency, cost. Without `--out`, it writes the `.md` next to the input |
| `evals compare A B` | Paired comparison of two versions |
| `evals gate BASELINE CANDIDATE [--max-lost N]` | Pass or fail against `targets.yml` (exit 1 on fail). Fails when the two files share no cases, when the candidate covers fewer cases or errors on more than `max_error_rate` of its runs, and when it loses more than N of the baseline's catches |
| `evals calibrate FILE --agent NAME [--manifest PATH]` | Pick an agent's confidence floor from judged results |
| `evals judge FILE` / `evals labels export\|apply` | Settle unmatched findings with the LLM judge or with people |
| `evals judge-audit export\|report` | Check the judge against two people; trusted only at 90% agreement |
| `evals validate` / `evals stats` / `evals doctor` | Check case files (and scan for credentials), count cases, check this machine |

Most commands take filters: `--source`, `--split dev|test|holdout` and `--agent`.

## Adding a reviewer or an agent

A reviewer is any command that writes the [contract](docs/reviewer-contract.md) JSON. Add an entry to `reviewers.yml` with its command template, then run it with `evals run --reviewer <name>`. Agents inside the production reviewer are selected with `--agents security,tests`.

## How scoring works

- **Matching:** a finding matches an expected issue when it's in the same file within 3 lines. For blast-radius cases it must instead name the changed symbol and one affected caller. Findings on `must_not_flag` items, or inline on clean cases, are wrong. Everything else is **unjudged** until the judge or a person decides.
- **Precision, two ways:**
  - **grounded:** matched / all findings. Comparable across versions.
  - **augmented:** matched + judged-valid / judged findings. Credits real issues the labels missed.
- **Recall:** an issue counts as caught when more than half of the runs catch it.
- **Review quality:** inline comments per PR, duplicate comments on one issue, severity mix, time and cost per review, agent errors, and real issues the reviewer's own filters dropped.
- **Intervals and tests:** rates come with 95% Wilson intervals. `compare` and `gate` use paired exact tests.
- **Small sets:** on the 13-case smoke set a significance test can't fire (5 lost catches out of 5 still gives p = 0.0625), so CI also passes `--max-lost 0`.
- **Splits:** cases are split by repo hash. About 20% of all repos hash into `holdout`, the release set, which is never tuned on. Only our own sources (mined, traced, tool-labeled) can be in it; public benchmark cases (SWE-PRBench, Qodo) never are. `validate` warns while the holdout has fewer than 50 expected issues per agent.

## Known limits

- Agent categories for SWE-PRBench, Qodo bug issues and mined comments start as keyword rules (`category_confidence: keyword`); run `evals categorize` to sort them by model.
- The judge shows code only when the case's repo is available locally (fixtures, or a mirror in `data/mirrors/`).
- Mined and traced cases are `weak` labels. Confirm them before relying on release results.
- Never commit predictions or label files that quote an injected secret. `evals validate` scans `labels/`, `results/` and `baselines/` for credential-looking strings; run it before committing anything there.

## Data licenses

- SWE-PRBench: CC BY 4.0, FoundryHQ-AI/foundry-ai (https://github.com/FoundryHQ-AI/swe-prbench). Attribution is required if derived cases are shared.
- Qodo PR-Review-Bench: MIT (https://huggingface.co/datasets/Qodo/PR-Review-Bench).
- Mined cases quote public GitHub review comments with links to their sources.
