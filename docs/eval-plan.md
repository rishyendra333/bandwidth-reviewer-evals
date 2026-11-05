# Evals — Design

Nov 2, 2026 · Goes with `docs/review-agent-design.md` in the bandwidth-ai-reviewer repo. Results so far: [../results/](../results/)

How we measure whether each review agent is good, where the test cases come from, and the system that runs them.

## 1. What we're measuring

A review agent fails in two ways: it **misses** a real issue, or it **comments on something that isn't a problem**. The second is worse for adoption, because noise gets the bot muted. So every eval measures both:

| Metric | Question it answers |
| --- | --- |
| **Precision** | Of the comments posted, how many were right? |
| **Recall** | Of the real issues, how many did it catch? |
| **Clean-PR noise** | On PRs with nothing wrong, how often does it comment anyway? |
| **Actionability** | Does each comment have evidence and a fix someone can act on? |
| **Stability** | Does it give the same answer across 3 runs of the same PR? |
| **Cost and latency** | Tokens, dollars and seconds per review |

We measure at three levels, because a bad review can come from any of them:

1. **Knowledge layer:** is the code graph, tests map or conventions list correct? (section 5)
2. **Each agent on its own:** security, tests, conventions, blast radius, infra
3. **The whole review:** after merging, dedupe and the 10-comment cap, is the posted review good?

## 2. Where test cases come from

**Start with what's already public** (section 9), then build our own. Public benchmarks give us a working harness and outside numbers in week one. Our own cases are still needed, because public sets test general review, not our five specialist agents, and teams that tune against a public set start overfitting it.

An eval case is a real PR (base and head commit) plus the **expected findings** (what should be flagged, and where) and **must-not-flag items** (what should not). The hard part is getting the expected findings. There are five sources, from most realistic to most scalable.

### Source A: Mined human review comments (the best source for every agent)

Open-source repos with active code review already contain labeled data. A reviewer left a comment, and if the author's **next commit changed the commented lines**, the comment pointed at a real issue that got fixed.

1. Pick repos with heavy human review, good tests and permissive licenses (Python, TypeScript, Go and Java service repos, matching Bandwidth's languages). Prefer recently merged PRs (`evals mine --since`).
2. Pull every PR's review comments through the GitHub API, skipping bots.
3. Keep comments where a later commit in the same PR touched the commented lines. That's a **confirmed issue**.
4. A small model sorts each comment into a category: security, missing test, convention, broken caller, performance or cost, or other. A person checks a sample of the sorting.
5. Each kept comment becomes an expected finding on that PR, for the agent that owns its category. The PR is reviewed at the commit **before** the fix.

**Why it's good:** these are real issues, found by real reviewers, on real code, and the answer key comes free from history.

**Its weakness:** reviewers don't comment on everything. If the agent flags something nobody commented on, that isn't automatically wrong. Those findings go to a person to label (section 4.4).

### Source B: Bug-fix tracing (security and blast radius)

Start from a commit that **fixed** something and trace back to the PR that **caused** it. The SZZ method does this: use `git blame` on the lines the fix changed to find the commit that last touched them.

- **Security:** public advisories (GitHub Security Advisories and OSV) link vulnerabilities to their fix commits. Trace each one back to the PR that introduced the vulnerability. The expected finding is the vulnerable line.
- **Blast radius:** find commits whose message says "fix caller", "revert", "broke" or "regression" within a few days of an earlier PR. Trace back to that PR. The expected finding is the caller it broke.
- **Infra and performance:** commits that say "N+1", "add pagination", "add timeout" or "reduce cost". Trace back to the PR that added the problem.

A person confirms each traced case. SZZ is often wrong about which commit caused a bug, so this check isn't optional.

### Source C: Automatic answer keys from tools (scale)

Some agents have a tool that computes the right answer:

| Agent | Tool answer |
| --- | --- |
| **Tests** | Run the repo's CI coverage on the PR head (in our sandbox). New branches with zero coverage are the ground-truth gaps |
| **Blast radius** | **Mutation:** change one function on purpose (flip rounding, return `None`, swap units, remove a field), run the repo's tests, and the tests that fail mark the broken callers |
| **Infra (cost)** | Infracost on base vs head Terraform gives the exact cost change |
| **Security (secrets)** | Insert realistic fake secrets (correct formats for AWS keys, GitHub tokens, Stripe keys) into real diffs. Also insert look-alikes that should **not** be flagged: test fixtures, placeholders, public keys |

These give thousands of cases cheaply. They're less realistic than real bugs, so they're used for tuning and comparing versions, not for the final release decision.

### Source D: Planted bugs (targeted coverage)

Take a clean, merged PR and have a model rewrite part of it to plant one bug of a chosen type: SQL built from user input, an endpoint without the auth decorator, a new `if` branch with no test, a call inside a loop. Then:

- check it by construction: the planted line is the expected finding
- reject planted bugs that don't compile, or that a person finds unrealistic in a spot check
- tag every case `synthetic` and report its results separately

This fills gaps in the other sources, for example a language or a vulnerability type with few real examples.

### Source E: Production feedback (grows forever)

Once the bot runs on real PRs:

- a 👎 or `@bandwidth-reviewer dismiss` becomes a candidate **must-not-flag** case
- a 👍, or a comment whose lines the author then changed, becomes a candidate **must-flag** case
- issues humans caught that the bot missed (from reviewers' own comments on the same PR) become candidate **missed** cases

A person triages the candidates weekly and promotes the confirmed ones into the eval set. This is how the eval set comes to look like Bandwidth's real PRs over time.

### Clean PRs (needed for every agent)

Randomly sampled merged PRs with no review comments in that agent's category and no fix or revert in the following 30 days. Any comment the agent makes on these is suspect. A person labels them before they count as false positives, because "nobody complained" doesn't prove the PR was clean.

### Source summary

| Agent | Main real source | Main scale source | Clean PRs |
| --- | --- | --- | --- |
| Security | Advisories traced to the PR that caused them (B), mined comments (A) | Injected secrets and planted vulnerabilities (C, D) | PRs with no security follow-up |
| Tests | Comments asking for a test, followed by a test being added (A) | CI coverage on PR heads (C) | PRs with full branch coverage |
| Conventions | The team's own later review comments (A, history replay) | None needed; history is large | PRs that got no style comments |
| Blast radius | "Fix caller" and revert tracing (B) | Mutations with test results (C) | Merged PRs with no fix within 30 days |
| Infra | Perf-fix tracing (B), mined comments (A) | Infracost on real Terraform PRs (C), planted patterns (D) | Infra PRs with no cost or perf comment |

## 3. Case format

Every case is one YAML file in an evals repo we own (`bandwidth-reviewer-evals`):

```yaml
id: br-0142
agent: blast-radius
repo: github.com/example/payments-service
base_sha: 4f2a…
head_sha: 9c1e…
source: B                  # A mined comment | B traced fix | C tool | D planted | E production
label_quality: confirmed   # confirmed (human) | tool | weak (unreviewed history)
split: test                # dev | test | holdout
tags: [python, behavior-change, multi-hop]
expected:
  - file: app/pricing.py
    lines: [40, 44]
    rule: blast-radius/behavior
    symbol: segment_count
    affected: app/bulk_send.py:22
    why: "Rounds down now; send_bulk undercharges messages over 160 chars"
    evidence: https://github.com/example/payments-service/commit/…   # the later fix
must_not_flag:
  - file: app/pricing.py
    lines: [12, 12]
    why: "Renamed local variable, no effect"
```

**Repo snapshots:** each case's commits are fetched once into a local, shallow git copy in `data/mirrors/<owner>__<name>` (not committed, rebuilt on demand by `evals run`). Runs then work offline, aren't affected by force-pushes upstream, and give the same input every time. Synthetic cases store a recipe, and their commits are rebuilt locally from it.

## 4. The eval system

```text
 Sources A–E ──► Case builders (scripts) ──► Human check ──► Evals repo (YAML cases) + local repo mirrors (data/mirrors)
                                                                  │
                                       Eval runner (same code as production, "post" swapped for "save")
                                       runs N cases × 3 repeats in parallel on Fargate
                                                                  │
                                                Matcher: findings ↔ expected / must-not-flag
                                                      │                         │
                                             matched ▼                         ▼ unmatched
                                          Scorer (metrics,               Labeling queue (blind,
                                          intervals, paired tests)       2 people) ──► labels saved
                                                      │                    back into the case
                                                      ▼
                                       Report + dashboard per agent and version
                                       CI gate: pass/fail on prompt or model changes
```

### 4.1 Runner

- **Runs the real production code path:** Prepare, knowledge layer, agent, aggregate. Only the last step changes: findings go to a JSON file instead of GitHub. If evals ran different code, they'd measure the wrong thing.
- **Inputs:** a set of cases, an agent version (prompt, model, tools), and a repeat count.
- **Parallel:** cases run in parallel on Fargate, so a few hundred cases take about 30 minutes.
- **Saves everything per case:** findings, the full model conversation, tokens, cost and time.
- **Record and replay:** model responses can be saved and replayed. The fast CI tier uses replays, so it's free and identical on every run. Live runs are used whenever the prompt or model changes.

### 4.2 Matcher and judge

**Step 1, a rule-based match.** A finding **matches** an expected item when all of these hold:
- same file
- overlapping lines (within ±3), or the same symbol
- same rule category

Blast radius also requires the affected caller to be named.

**Step 2, an LLM judge** (the approach GitHub's ReviewBench, Martian and SWE-PRBench use). For anything step 1 can't decide, a strong model with a **written rubric** decides:
- Does the finding describe the same issue as the expected item?
- For unmatched findings: is it **true, relevant and non-trivial**?

We check the judge against people. Two people label a random 10% of its decisions, and we report how often they agree. We trust the judge only while agreement stays above 90%. The judge never sees which agent version produced a finding.

Results:
- **matched expected item:** true positive
- **matched a must-not-flag item:** false positive
- **expected item with no matching finding:** miss
- **unmatched finding judged valid:** counts toward **augmented** precision, and the finding is added to the case as a new expected item

We report two numbers, following ReviewBench:
- **grounded:** scored only against labels written before the run (comparable across versions)
- **augmented:** also credits valid findings the labels missed (closer to real usefulness)

**Step 3, outcome check** (borrowed from c-CRAB, for blast radius and tests). For cases with an executable test that fails on the buggy PR, a coding agent revises the PR using **only our review comments**. If the hidden test now passes, the comment was specific and correct enough to fix the bug. This measures "did the comment actually lead to the fix", which is what users care about, with no human or judge in the loop.

### 4.3 Scorer

- **Per agent, per version:** precision, recall, clean-PR noise, cost, latency and stability.
- **Breakdowns by tag:** language, change type, source (real vs synthetic). Synthetic and real are never mixed into one headline number.
- **Raw counts with 95% intervals** (for example "precision 41/48, 0.85, interval 0.73–0.93"). Small sets give wide intervals, and the report says so.
- **Comparing two versions** uses the same cases for both and counts the cases where one wins and the other loses (a paired test). That catches real changes that overall averages hide.

### 4.4 Labeling queue

People label what the judge can't settle, plus the 10% audit sample that checks the judge.

- Each finding is shown to two people **without saying which version produced it**, so labels aren't biased toward the new prompt.
- Each person marks it **correct**, **wrong** or **unclear**, with a one-line reason. Disagreements are discussed, and the outcome is recorded.
- Labels are **written back into the case** as a new expected or must-not-flag item. **The set gets better every time it runs**, and the same finding is never labeled twice.
- The tool can start simple: a script that opens a GitHub issue per finding with the code snippet, labeled by reaction. Upgrade to a small web page later.

### 4.5 Splits (so we don't fool ourselves)

| Split | Share | Used for |
| --- | --- | --- |
| **dev** | ~50% | Reading failures, tuning prompts and rules |
| **test** | ~30% | Checking each change; never read case by case while tuning |
| **holdout** | ~20% | Only for release decisions, a few times total |

- **Split by repo, not by case.** Otherwise prompts get tuned to one repo's quirks and score well on its other PRs.
- **Conventions use a time split:** learn from PRs before a date, test on PRs after it.
- **Watch for memorization:** models may have seen famous public bug fixes during training. Prefer PRs merged after the model's training data (`evals mine --since 2026-07-01`) and synthetic cases. Report results on these separately.

## 5. Evaluating the knowledge layer

When an agent is wrong, the cause is often bad context, not a bad prompt. Each knowledge piece gets its own check:

| Knowledge | How we check it |
| --- | --- |
| Code graph (callers) | On sample repos, compare our tree-sitter callers against a compiler-accurate source (SCIP indexers or a language server). Report missing and wrong edges |
| Tests map | Run the tests with coverage once per sample repo. A test "reaches" a function if coverage says so. Compare with our map |
| Conventions learner | The team rates each learned rule as real or not. Also: do the learned rules predict later review comments? |
| Repo profile (auth pattern) | A person writes down the real auth setup for 10 repos; compare |
| Context packet | For each missed issue, did the packet contain the code needed to catch it? If not, it's a context bug, not a model bug |

The last check also tells us where to spend effort: on better context, or on better prompts.

**Context ablation** (borrowed from SWE-PRBench, which runs the same PRs with diff only, diff + files, and full context). Run each agent on the same cases with three context levels:
1. diff only
2. diff + changed files
3. our full packet + tools

The gap between levels 1 and 3 shows how much the code knowledge layer actually earns. If it's small for an agent, that agent doesn't need the expensive context.

## 6. When evals run

| Tier | Cases | Model calls | When | Time |
| --- | --- | --- | --- | --- |
| **Smoke** | Planted fixture PRs. Today: the 13 blast-radius fixtures with the rules-only reviewer; each agent adds its own fixtures and recorded replies | None (rules-only) or replayed | Every push to main and every PR | < 2 min |
| **Regression** | ~300 dev + test cases for the changed agent | Live | Every PR that changes a prompt, model, tool or knowledge builder | ~30 min |
| **Full** | All cases, including synthetic, 3 repeats | Live | Nightly or weekly | Hours |
| **Release** | Holdout set, 3 repeats | Live | Before a new version goes live | ~1 hour |
| **Live audit** | 25 random posted comments per agent per month | None | Monthly | People's time |

**The CI gate:** a change ships only if, on the test split, the changed agent doesn't catch fewer issues or post more false positives than the current version (by the paired comparison), and it stays above its precision target.

**On small sets,** a significance test can't fire: losing 5 catches out of 5 still gives p = 0.0625. So the smoke gate also runs with `--max-lost 0`, failing on any lost catch. The gate also fails when the candidate errored on more than `max_error_rate` of its runs, covered fewer cases than the baseline, or shared no cases with it.

## 7. Things to watch

- **Recall is unknowable on real PRs.** We only know about issues someone found. Recall numbers come from sources B and C, where the full answer is known, and are labeled as such.
- **Mined comments are biased** toward what humans notice. An agent that catches things humans miss looks worse on source A. That's why unmatched findings go to labeling instead of counting as wrong.
- **Severity and wording matter too.** A correct finding with a vague comment still gets ignored. A small sample of comments per release is rated for clarity and fix quality.
- **Cost is a metric, not an afterthought.** A version that gains 2 points of precision at 3x the cost needs a reason.
- **These evals double as training data.** Sources B and C have checkable answers, so they can later be used as rewards for RL fine-tuning of the judge steps, scored against real PRs the model never trained on.

## 8. Getting started (first 3 weeks)

1. **Week 1:**
   - Write the case format and the runner (it's the production pipeline with "save" instead of "post").
   - Turn the existing demo-repo planted PRs into ~30 smoke fixtures.
   - Add the smoke tier to CI.
   - Import **SWE-PRBench** and **Qodo PR-Review-Bench** (section 9) into our case format, and run the generic reviewer on them to get a first outside baseline.
2. **Week 2:**
   - Pick 3–4 open-source repos with heavy review in Bandwidth's languages.
   - Write the comment miner (source A).
   - Build ~20 confirmed cases and ~20 clean PRs per agent.
3. **Week 3:**
   - Add the mutation generator for blast radius and the coverage-based cases for tests (source C).
   - Build the labeling script.
   - Run the first full comparison: diff-only prompt vs each specialist agent.
4. **After that:** grow toward 150 confirmed and 150 clean cases per agent, mining enough repos that the holdout reaches about 50 issues per agent. Turn on production feedback (source E) once the pilot starts.

## 9. Public benchmarks and datasets we can use

Checked Nov 2, 2026. Verify each license before importing, and keep every public set out of our holdout split, since vendors and models may have tuned on them.

### Whole-review benchmarks (general review, real PRs)

| Benchmark | What it is | How we use it |
| --- | --- | --- |
| [SWE-PRBench](https://github.com/FoundryHQ-AI/swe-prbench) | 350 PRs; ground truth is human reviewers' comments; runs diff-only, diff + files, and full context. Harness MIT, data CC BY 4.0 on Hugging Face | First import. Its three context levels match our ablation (section 5). Comments get sorted to our agents by category |
| [Qodo PR-Review-Bench](https://huggingface.co/datasets/Qodo/PR-Review-Bench) | 100 real merged PRs with 580 injected issues (bugs and best-practice violations), 7 languages | Injected issues give full recall ground truth, like our source D. Good for precision and recall per category |
| [GitHub ReviewBench](https://github.blog/ai-and-ml/github-copilot/reviewbench-an-open-benchmark-for-ai-code-review/) | 219 PRs from 187 repos, 19 languages; golden findings from humans, follow-up commits, static analysis and LLMs, checked by a rubric judge (96.6% agreement with senior engineers); grounded vs augmented metrics; self-serve runner | Copy its judge rubric and grounded/augmented scoring. Run our full reviewer on it once it's stable, as an outside number |
| [c-CRAB](https://arxiv.org/html/2603.23448v2) | 184 Python PRs where each human comment became an executable test; scores whether review comments let a coding agent pass the tests | Copy the outcome check (section 4.2, step 3). Its data is a ready set for blast radius and tests |
| [SWR-Bench](https://arxiv.org/html/2509.01494v2) and [CodeFuse-CR-Bench / SWE-CARE](https://arxiv.org/html/2509.14856v3) | 1,000 verified PRs (SWR); 601 Python PRs across 9 problem domains (CodeFuse) | Extra general cases if we need more |
| Martian Code Review Bench, [Greptile's benchmark](https://greptile.com/benchmarks) | 50 PRs with traced real bugs from Sentry, Cal.com, Grafana, Keycloak and Discourse (Martian built on the same set; MIT) | Those 5 repos are good candidates for our own comment mining (source A): active review, multiple languages |
| [KyleSau/reviewbench](https://github.com/KyleSau/reviewbench) | Small seeded-bug PR set with precision/recall scoring, LLM judge and a CI gate | Reference implementation for our runner and CI gate |

### Per-agent datasets

| Agent | Dataset | Use |
| --- | --- | --- |
| Security (secrets) | [SecretBench](https://par.nsf.gov/servlets/purl/10505638): 97,479 labeled candidate secrets (15,084 real) from 818 repos, 49 languages | Real vs fake secret judgment: exactly our "is this a test fixture?" question |
| Security (vulns) | [CVEfixes](https://zenodo.org/records/6972306): 7,798 vulnerability-fixing commits linked to CVEs; plus GitHub Security Advisories and OSV | Source B: trace each fix back to the PR that introduced the bug. Filter to our 4 rule types |
| Blast radius | [BUMP](https://github.com/chains-project/bump): 571 reproducible breaking dependency updates in Java, in Docker | Cases where an upstream API change breaks callers, with builds to prove it. Java only, and images need about 250 GB |
| Blast radius, tests | Bug datasets with tests (Defects4J for Java, BugsInPy for Python) and SWE-bench | **Reverse the fix:** apply a known bug fix in reverse as a "PR". The fix's failing tests mark exactly what breaks. Cheap, real bugs with executable ground truth, though the diffs look less natural than real PRs |
| Conventions | CodeReviewer (Microsoft, about 10k test samples, Apache 2.0) and CuRev (a cleaned version) | Only for testing the learner's comment classifier. Conventions are team-specific, so history replay on the target repo stays the real eval |
| Infra | Nothing good found | Build our own: Infracost on public Terraform repos' PRs, plus planted performance patterns |

Tools: [PySZZ](https://github.com/grosa1/pyszz) for tracing fixes back to the commits that caused them (source B), and mutation tools (mutmut for Python, Stryker for JS/TS, PIT for Java) for generating mutations (source C).

### Is our approach the best one?

The overall shape matches what these benchmarks converged on in 2026: real PRs, human comments as ground truth, injected issues for recall, and precision plus recall instead of one score. Four things they do better, now adopted above:

1. **Don't start from zero.** Import public sets in week one; build our own after.
2. **A calibrated LLM judge** with a published rubric, checked against people on a sample, instead of people labeling everything. That's what makes thousands of cases affordable.
3. **Grounded vs augmented scoring**, so findings the labels missed count without making versions incomparable.
4. **Outcome checks with executable tests** (c-CRAB): did the comment lead to a correct fix?

**What stays ours:** per-agent sets, the knowledge-layer checks, and a holdout built from our own mined, traced and tool-labeled cases (about 20% of those repos, never tuned on). Public sets measure general review and get overfit; the holdout is what release decisions rest on.
