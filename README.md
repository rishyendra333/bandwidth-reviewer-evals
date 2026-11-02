# Bandwidth Reviewer Evals

Eval harness for the Bandwidth AI code reviewer agents (security, tests, conventions, blast radius, infra). Design: [../bandwidth-code-reviewer/eval-design.md](../bandwidth-code-reviewer/eval-design.md).

## Setup

```bash
uv sync --group dev --extra judge
uv run evals --help
```

`gh auth login` is needed for mining. `AWS_BEARER_TOKEN_BEDROCK` is needed for the LLM judge and for live model runs of the reviewer.

## What's here

| Folder | Contents |
| --- | --- |
| `cases/<source>/` | One YAML file per case: a PR (repo, base, head), the issues that should be flagged (`expected`), and what shouldn't (`must_not_flag`). Edit by hand; review changes in PRs |
| `src/bandwidth_evals/` | Importers, miner, matcher, judge, scorer, CLI |
| `data/raw/` | Downloaded public datasets (not committed) |
| `runs/` | Prediction files and reports (not committed) |
| `labels/` | `verdicts.jsonl` (judge and human verdicts, committed) and `queue.yml` (findings waiting for people) |

**Cases today** (`uv run evals stats`):

| Source | Cases | Where the labels come from |
| --- | --- | --- |
| `fixture` | 13 | Planted blast-radius PRs in `../blast-radius-demo` |
| `swe-prbench` | 350 | Human reviewers' substantive comments on merged PRs |
| `qodo` | 100 | Real PRs with 580 injected issues (271 are rule violations, used for the conventions agent) |
| `mined` | 16 | Our miner: Sentry review comments whose lines a later commit changed (weak until confirmed) |

## Workflow

```bash
# 1. Get cases
uv run evals import all                     # public benchmarks + blast-radius fixtures
uv run evals mine getsentry/sentry --limit 300

# 2. Run a reviewer to get predictions (one JSON line per case and run)
uv run evals run-blast-radius --no-llm      # rules only; drop --no-llm and add --runs 3 with Bedrock

# 3. Score
uv run evals score runs/blast-radius.jsonl --source fixture   # one file per arm: diff-only, agent-no-graph, blast-radius

# 4. Settle findings the rule matcher couldn't
uv run evals judge runs/blast-radius.jsonl --model <bedrock-model-id>   # LLM judge
uv run evals labels export runs/blast-radius.jsonl                      # or people: fill labels/queue.yml
uv run evals labels apply

# 5. Compare two versions on the same cases (paired test)
uv run evals compare runs/old.jsonl runs/new.jsonl --split test
```

Filters on most commands: `--source`, `--split dev|test|holdout`, `--agent`.

## Adding an agent

Write its output as predictions JSONL, one line per case and run, matching `schema.Prediction`:

```json
{"case_id": "qodo-ghost-1", "run": 0, "reviewer": "security@0.1",
 "findings": [{"agent": "security", "file": "a.py", "line": 12, "title": "...", "body": "...", "inline": true}]}
```

Or add a function to `adapters.py` that runs the agent and returns `Prediction`s. Then use `score` and `compare` as above.

## How scoring works

- **Matching:** a finding matches an expected issue when it's in the same file within 3 lines. For blast-radius cases it must instead name the changed symbol and one affected caller. Findings on `must_not_flag` items, or inline on clean cases, are wrong. Everything else is **unjudged** until the judge or a person decides.
- **Precision, two ways:**
  - **grounded:** matched / all findings. Comparable across versions.
  - **augmented:** matched + judged-valid / judged findings. Credits real issues the labels missed.
- **Recall:** an issue counts as caught when more than half of the runs catch it.
- **Intervals and tests:** rates come with 95% Wilson intervals. `compare` uses a paired exact McNemar test.
- **Splits:** cases are split by repo. Public and open-source cases never go to `holdout`; that split is reserved for Bandwidth's private repos.

## Known limits

- Agent categories for SWE-PRBench, Qodo bug issues and mined comments come from keyword rules (`category_confidence: keyword`). Most land in `general`. Next step: sort them by model, and have a person spot-check.
- Qodo cases have no SHAs until `uv run evals import qodo --resolve-shas` (100 `gh` calls).
- The blast-radius prototype's report doesn't mark which findings were inline, so all its findings count as inline.
- The judge shows code only when the repo is available locally (fixtures, or a mirror in `data/mirrors/<repo>`).
- Mined cases are `weak` labels. Confirm them before using them for release decisions.

## Data licenses

- SWE-PRBench: CC BY 4.0, FoundryHQ-AI/foundry-ai (https://github.com/FoundryHQ-AI/swe-prbench). Attribution is required if derived cases are shared.
- Qodo PR-Review-Bench: MIT (https://huggingface.co/datasets/Qodo/PR-Review-Bench).
- Mined cases quote public GitHub review comments with links to their sources.
