# Blast radius: first model eval on the fixtures

Nov 2, 2026 · Model `openai.gpt-oss-120b-1:0` on Bedrock · 13 planted fixture PRs (10 with a break, 3 clean) · 3 runs per case · Plan: [../../docs/eval-plan.md](../../docs/eval-plan.md)

## What we compared

Three versions of the reviewer, run on the same PRs with the same model:

| Arm | What the model gets |
| --- | --- |
| **Diff-only** | The diff, in one model call (like a basic AI reviewer) |
| **Agent, no graph** | Tools to read files, grep and see the diff, but no code graph |
| **Blast radius** | The full design: code graph, impact packet, rule checks and tools |

## Results

| Arm | Breaks caught | Precision | Comments on clean PRs | Cost, 39 runs |
| --- | --- | --- | --- | --- |
| **Blast radius** | **10/10** (95% CI 72–100%) | 41/42 = 98% | 0 | $0.07 |
| Agent, no graph | 8/10 (49–94%) | 29/33 = 88% | 0 | $0.09 |
| Diff-only | 0/10 (0–28%) | 1/67 = 1% | 13 over 9 clean runs (1.4 per PR) | $0.02 |

"Caught" means the break was found in at least 2 of 3 runs. Precision counts findings that matched a planted break, over all inline findings.

## What it means

1. **Blast radius works on the cases it was designed for.** It caught every planted break, made no comments on clean PRs, and cost about $0.002 per review. The one finding that didn't match was actually correct: it named the broken module (`app/billing.py`) instead of the function, and the matcher was too strict to count it.
2. **The code graph helped on 2 cases**: the removed API field (contract) and the Go rate-limiter behavior change. The agent without the graph missed both. It also produced 4 findings that didn't match any planted break, while blast radius produced 1.
3. **That isn't proof yet.** On the same 10 breaks, the graph won 2 and lost 0. The paired test gives p = 0.5, so this could be luck. A clear result needs a larger set, roughly 6 or more breaks that one arm catches and the other doesn't.
4. **These fixtures favor our design.** We planted them to test the graph, so they're the easiest possible cases for it. The real test is public PRs (SWE-PRBench, Qodo and mined Sentry PRs), which are already imported as cases.
5. **A reviewer that only sees the diff knows something changed but can't find who it breaks.** It caught 0 of 10 breaks (the rounding issue was named once, in 1 of 3 runs). It made 67 comments:
   - **Invented files.** When it named a broken caller, it often made up a file. `app/orders.py`, `app/reporting.py`, `web/src/utils.ts`, `src/models/Message.ts` and `web/src/components/PriceDisplay.ts` don't exist in the repo.
   - **False alarms.** It warned "signature changed, breaking existing callers" on the clean refactor, where every caller was updated: 1.4 comments per clean PR.
   - **Breakdown:** 16 comments are known wrong. Most of the 50 unjudged ones cite invented files, so the judge would mark nearly all of them invalid.

   An earlier run showed 0 findings because the harness dropped loosely formatted findings; that was fixed in blast-radius-demo `49c41ae` before this run.

**In short:** diff only → knows something changed, guesses who breaks, and invents files. Tools → finds most real callers (8/10). Tools plus the graph → finds all of them (10/10) with no noise. This is the case for giving every agent real code knowledge, with the caveat in point 4.

## What was run

| | |
| --- | --- |
| Reviewer | blast-radius prototype (`blast-radius-demo/.github/bandwidth-reviewer`). Agent-no-graph and blast-radius arms: the code at `57cdfbb`. Diff-only arm: re-run at `49c41ae`, which fixed only the diff-only parsing |
| Eval harness | `bandwidth-reviewer-evals` at `21570da` for the runs; re-scored at `1f2f102` (interval display fix only, same numbers) |
| Model | `openai.gpt-oss-120b-1:0` on Bedrock |
| Set | the 13 fixtures (`--source fixture`), 3 runs per case |

## Next steps

These results come from the planted fixtures only. The pipeline now runs any reviewer on real PRs (`evals run`), so the open steps are:

1. Run blast radius with a model on the `regression` set (public PRs), with the two baselines: [RUNBOOK.md](../../RUNBOOK.md) step 5.
2. Judge the unmatched findings (`evals judge`), and have two people audit 10% of the verdicts (`evals judge-audit`): RUNBOOK step 6.
3. Run the `release` set (the holdout) once, on frozen code, for the release decision.

## Files

The raw predictions are in this folder: `diff-only.jsonl`, `agent-no-graph.jsonl` and `blast-radius.jsonl`, one line per case and run. To re-score without writing into this folder:

```bash
uv run evals score results/2026-11-02-blast-radius-fixtures/blast-radius.jsonl --source fixture --out runs/fixtures-blast-radius.md
```
