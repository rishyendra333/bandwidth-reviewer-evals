# Handoff checklist

How to move the eval pipeline (and the repos it depends on) from the student team to Bandwidth. Work through it top to bottom. The production spec's handoff plan is in `bandwidth-ai-reviewer/docs/production-spec.md` section 13 and `docs/production-plan.md` day 7.

## 1. Before transferring

- [ ] **Everything committed and pushed** in all three repos: `bandwidth-reviewer-evals`, `bandwidth-ai-reviewer` and `blast-radius-demo`. Check `git status` in each.
- [ ] **CI green on `main`:** `bandwidth-reviewer-evals` → Actions → **evals** (tests, validate, smoke).
- [ ] **No credentials anywhere:**
  - `uv run evals validate` exits 0. It scans `cases/`, `labels/`, `results/` and `baselines/`.
  - `gitleaks git` reports nothing in every repo. The pattern and fake-secret generator lines carry `gitleaks:allow` markers.
  - Without gitleaks: `git log -p --all -- . ':!src/bandwidth_evals/validate.py' ':!src/bandwidth_evals/synth.py' ':!tests/test_synthetic.py' ':!HANDOFF.md' | grep -nE 'AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{36}|github_pat_|-----BEGIN [A-Z ]*PRIVATE KEY-----'` prints nothing. The excluded files hold only the detection patterns and the generator.
- [ ] **A named owning team at Bandwidth.** Without one, this is a demo, not a transfer (plan, day 7).

## 2. Transfer the repos

1. In each repo, go to Settings → General → Danger Zone → **Transfer ownership**, and transfer it to Bandwidth's GitHub org. Keep the eval repo **private**: its cases quote code from public repos, and after handoff it will hold Bandwidth feedback.
2. GitHub redirects old URLs after a transfer, but update every hard-coded owner anyway:

| File | Line(s) | What to change |
| --- | --- | --- |
| `bandwidth-reviewer-evals/.github/workflows/evals.yml` | header and both checkout steps per job | `rishyendra333/bandwidth-ai-reviewer` and `rishyendra333/blast-radius-demo` → `<bandwidth-org>/…` |
| `bandwidth-ai-reviewer/.github/workflows/ci.yml`, `blast-radius-demo/.github/workflows/ai-review.yml` | checkout steps | The other repo's owner |
| `bandwidth-reviewer-evals/README.md` | folder-layout block | The `git clone` URLs |
| `bandwidth-ai-reviewer/docs/eval-design.md` | 5–7 | Links to `rishyendra333/bandwidth-reviewer-evals` |
| `bandwidth-ai-reviewer/docs/production-spec.md` | header (line 3), sections 7.4 and 11 | Links to the eval repo and its results |
| `bandwidth-ai-reviewer/docs/production-plan.md` | header (line 3) | Link to the eval repo |
| `bandwidth-ai-reviewer/docs/acceptance-rubric.md` | setup block | The `git clone` loop |
| `bandwidth-ai-reviewer/docs/production-spec-review.md` | "History" note | A local restore-point path that names the old owner (informational only) |

To find any that are left: `grep -rn rishyendra333 . --exclude-dir=.git --exclude-dir=cases --exclude-dir=data --exclude-dir=.venv`.

## 3. Set the secrets (Settings → Secrets and variables → Actions)

| Secret | Used by | What it is |
| --- | --- | --- |
| `REVIEWER_REPO_TOKEN` | The smoke job and manual runs (they check out `bandwidth-ai-reviewer` and `blast-radius-demo`) | A fine-grained token with **read-only Contents** access to those two repos only. Without it, the smoke step is skipped (a note, not a failure) |
| `AWS_BEARER_TOKEN_BEDROCK` | Manual runs that call a model (Actions → evals → Run workflow) | A Bedrock API key from Bandwidth's AWS account, ideally short-lived, in the approved Region. Never commit it or paste it into a file |

No other secrets are needed. The workflow never passes a GitHub token to reviewers.

## 4. First run on the new owner's machine

```bash
mkdir bandwidth-reviewer && cd bandwidth-reviewer         # any parent folder
git clone https://github.com/<bandwidth-org>/bandwidth-reviewer-evals
git clone https://github.com/<bandwidth-org>/bandwidth-ai-reviewer   # these two must sit next to the eval repo
git clone https://github.com/<bandwidth-org>/blast-radius-demo
cd bandwidth-reviewer-evals
uv sync --group dev --extra judge
(cd ../bandwidth-ai-reviewer/agents/blast-radius && make setup)
uv run evals download          # data/raw/: the public datasets (SWE-PRBench, Qodo)
uv run evals validate && uv run evals stats
uv run evals run --reviewer blast-radius-rules --set smoke --out runs/smoke.jsonl
uv run evals gate baselines/smoke-blast-radius-rules.jsonl runs/smoke.jsonl --source fixture --max-lost 0
```

**The layout:**
- The eval repo expects `bandwidth-ai-reviewer/` and `blast-radius-demo/` in sibling folders. If the agent lives elsewhere, set `BLAST_RADIUS_DIR` to its `agents/blast-radius` folder.
- When the production reviewer exists, set `BWR_REVIEWER_CMD` (see `reviewers.yml`).

**What isn't in git, and how to get it back:**

| Folder | How it's recreated |
| --- | --- |
| `data/raw/` | `uv run evals download` |
| `data/mirrors/` | Fetched on demand by `evals run` and `evals prepare` |
| `runs/` | Written by each run |
| `labels/queue.yml` | Written by `evals labels export` |

## 5. Ownership after handoff

| Item | Owner |
| --- | --- |
| The eval repo, cases, targets and CI | Bandwidth's owning team (named in step 1) |
| Each agent's eval set and targets | That agent's owner (listed in the agent's manifest) |
| Weekly triage of production feedback into cases | The owning team (production spec 11.4) |
| Release decisions on the holdout | The owning team, after the code freeze (production spec 11.6) |
| Rotating `AWS_BEARER_TOKEN_BEDROCK` and `REVIEWER_REPO_TOKEN` | The owning team |

Questions about the student-built parts go to the walkthrough recordings (plan, day 6) and `RUNBOOK.md`.
