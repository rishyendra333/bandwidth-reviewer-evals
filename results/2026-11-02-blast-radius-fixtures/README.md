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
| Diff-only | 0/10, **pending rerun** (see below) | – | 0 | $0.02 |

"Caught" means the break was found in at least 2 of 3 runs. Precision counts findings that matched a planted break, over all inline findings.

## What it means

1. **Blast radius works on the cases it was designed for.** It caught every planted break, made no comments on clean PRs, and cost about $0.002 per review. The one finding that didn't match was actually correct: it named the broken module (`app/billing.py`) instead of the function, and the matcher was too strict to count it.
2. **The code graph helped on 2 cases**: the removed API field (contract) and the Go rate-limiter behavior change. The agent without the graph missed both. It also produced 4 findings that didn't match any planted break, while blast radius produced 1.
3. **That isn't proof yet.** On the same 10 breaks, the graph won 2 and lost 0. The paired test gives p = 0.5, so this could be luck. A clear result needs a larger set, roughly 6 or more breaks that one arm catches and the other doesn't.
4. **These fixtures favor our design.** We planted them to test the graph, so they're the easiest possible cases for it. The real test is public PRs (SWE-PRBench, Qodo and mined Sentry PRs), which are already imported as cases.
5. **The diff-only result isn't trustworthy yet.** The model replied every time, but the harness was silently dropping findings with slightly wrong formatting. That was fixed in blast-radius-demo `49c41ae`, and the arm needs a rerun. A real result could still be low: these fixtures put the broken caller outside the diff, which a diff-only reviewer can't see.

## Next steps

1. Rerun diff-only: `uv run evals run-blast-radius --arms 1 --runs 3`.
2. Run blast radius on the public cases tagged blast-radius (the adapter for this isn't built yet).
3. Use the LLM judge for findings that don't match the answer key, and have two people check 10% of its verdicts.

## Files

The raw predictions are in this folder: `diff-only.jsonl`, `agent-no-graph.jsonl` and `blast-radius.jsonl`, one line per case and run. To re-score:

```bash
uv run evals score results/2026-11-02-blast-radius-fixtures/blast-radius.jsonl --source fixture
```
