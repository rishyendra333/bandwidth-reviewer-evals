# Reviewer contract (`bwr.review/v1`)

Nov 4, 2026 · The interface between a reviewer and this eval harness. The production reviewer, the blast-radius prototype (through an adapter) and the built-in baselines all follow it. Pydantic model: [`src/bandwidth_evals/contract.py`](../src/bandwidth_evals/contract.py).

## Command

The production reviewer's eval mode:

```bash
bwr review --repo-path PATH --base SHA --head SHA --merge-base SHA \
  [--agents security,tests] [--config PATH] [--title TEXT] --out FILE
```

| Argument | Meaning |
| --- | --- |
| `--repo-path` | A local git repo containing the three commits. It may be a shallow, partial clone with nothing checked out |
| `--base`, `--head` | The PR's base and head commits |
| `--merge-base` | Use this as the merge base; don't compute it, because the clone has no shared history |
| `--agents` | Comma list of agents to run. Empty or missing means the default set from config |
| `--config` | A config file to use instead of `.github/bandwidth-reviewer.yml` at the merge base |
| `--title` | The PR title, given to agents as context |
| `--out` | Where to write the JSON below |

The eval runner calls it through [`reviewers.yml`](../reviewers.yml). Set `BWR_REVIEWER_CMD` to the command that starts it, for example `uv run --directory ../bandwidth-ai-reviewer bwr`.

## Rules

1. **Never post.** Eval mode has no GitHub token and makes no GitHub calls.
2. **Read code from git objects only** (`git ls-tree`, `git cat-file`, `git diff`). Never check out, build, install or run PR code.
3. **Exit 0 whenever a review was attempted,** even if some agents failed. Put failures in `status` and `agents[].status`. Exit nonzero only when the reviewer itself crashed.
4. **Unknown fields are ignored** on both sides, so either side can add fields without breaking the other. Removing or renaming a field needs `bwr.review/v2`.
5. **Findings are what would be posted,** after the reviewer's own filtering, deduplication and caps. `placement` says whether it goes inline on a diff line or in the summary.
6. **`dropped` lists findings the reviewer's own filters removed,** with the reason. It's optional, but it lets evals catch filters that throw away real issues.
7. **Summary findings aren't scored for catches or precision.** Only `placement: inline` findings count, because that's what the user sees on the diff. Summary findings are reported in the review-quality table.

## Replay mode (optional, recommended)

`--replay DIR` makes the reviewer read recorded model responses from `DIR` instead of calling Bedrock. A reviewer that supports it can run in the CI smoke tier with no key (`bwr-replay` in `reviewers.yml`). Record with the reviewer's own record flag during a live run.

## How the runner calls a reviewer

- **Working directory:** the eval repo root. Use `--directory` (as `reviewers.yml` does) if the reviewer needs its own.
- **Environment:**
  - `GITHUB_TOKEN` and `GH_TOKEN` are removed, unless the reviewer's entry lists them in `pass_env`.
  - `BWR_EVAL_RUN` is the run index (0, 1, 2…), so a reviewer can vary its seed per run.
  - AWS credentials pass through, for reviewers that call Bedrock.
- **Timeout:** the reviewer runs in its own process group. On timeout (`--timeout`, default 900 s), the whole group is killed, the run is recorded as `timeout`, and the log is kept. Ctrl-C and SIGTERM (for example a cancelled CI job) also kill every running reviewer. Only a SIGKILL of the runner itself can leave reviewers running; they then stop at their own end.
- **Log:** stdout and stderr go to `runs/_work/<out-file stem>-<hash>/<case>--<run>.log`; `evals run` prints the folder when it starts. The last stderr line becomes the error message if the reviewer exits nonzero.

## Required fields and coercion

- **Required:** `reviewer`. `schema` defaults to `bwr.review/v1` when missing; any other major version is rejected. `status` defaults to `ok`.
- **Findings:** every field is optional, but a finding needs `file` and `line` to be matched to an expected issue. `line` is an integer, 1-based, on the head side; `line`..`end_line` is inclusive; `file` is relative to the repo root.
- **A review missing `reviewer`, or with a field of the wrong type that can't be coerced (for example `line: "forty"`), is rejected as a whole** and recorded as an `error` row with the reason.
- **Small mistakes are coerced, and each fix is recorded as a warning on the row.** `evals score` shows how many:
  - a confidence between 1 and 100 is read as a percentage; anything else out of range is dropped
  - a non-string `example` is JSON-encoded
  - severity is lowercased, and unknown values are kept with a warning
  - an unknown `placement` becomes `summary`
  - a free-text `agents[].status` is kept
- **`status: error` is an error row,** so `evals run --retry-errors` re-runs it.

## Output

```json
{
  "schema": "bwr.review/v1",
  "reviewer": "bwr",
  "reviewer_version": "0.3.0",
  "status": "ok",
  "seconds": 41.2,
  "cost_usd": 0.031,
  "agents": [
    {"name": "security", "version": "1.0.0", "status": "ok", "seconds": 12.1, "cost_usd": 0.01,
     "input_tokens": 9000, "output_tokens": 800, "error": null}
  ],
  "findings": [
    {"id": "SEC-1", "agent": "security", "rule": "security/sql-interpolation", "severity": "high",
     "confidence": 0.86, "file": "app/db.py", "line": 40, "end_line": 42, "symbol": null, "affected": [],
     "title": "...", "body": "...", "suggestion": null, "evidence": ["app/db.py:40"],
     "placement": "inline", "fingerprint": "..."}
  ],
  "dropped": [
    {"agent": "tests", "reason": "below_threshold", "finding": {"file": "app/x.py", "line": 7, "title": "..."}}
  ]
}
```

| Field | Values |
| --- | --- |
| `status` | `ok`, `partial` (some agents failed), `error` (nothing useful was produced) |
| `agents[].status` | `ok`, `skipped` (didn't apply to this PR), `timeout`, `error` |
| `findings[].severity` | `critical`, `high`, `medium`, `low`. `info` is accepted from older reviewers (the prototype), but the production reviewer doesn't emit it |
| `findings[].placement` | `inline` (on a diff line) or `summary` |
| `findings[].affected` | For blast radius: the broken callers as `"path:line name"` |
| `findings[].example` | Optional. A concrete input and wrong result; required by the production reviewer for behavior findings |
| `findings[].deterministic` | Optional, default `false`. `true` when the finding came from a rule (a scanner hit, a removed-but-still-used symbol). The model may demote these to the summary, never drop them |
| `dropped[].reason` | The production findings pipeline's stage reasons: `schema_invalid`, `unverified_evidence`, `ignored`, `below_threshold`, `suppressed`, `merged`, `moved_to_summary`, `capped`, `payload_rejected`. Other reviewers may use free text |

## Adapters for reviewers that predate the contract

| Reviewer | Adapter |
| --- | --- |
| Blast-radius prototype | `contract.from_blast_radius_log`: reads its `--log` file (`posted.inline`, `posted.summary_only`, `agent`), and lists produced findings that weren't posted as `dropped` |
