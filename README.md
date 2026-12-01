# WQ Alpha Research Skill — 4 Days, Zero Human Intervention, From Zero to WorldQuant BRAIN Gold Medal 


<p align="center"><img src="pic/20260626094115.png" width="600"></p>


A WorldQuant BRAIN alpha research skill with evidence-backed learning and autonomous candidate generation. It helps agents design WQ Alpha expressions, search fields, diagnose simulation failures, check IS metrics, manage self-correlation, and turn each BRAIN interaction into reusable research rules.

The core idea is simple: do not let alpha research stay as scattered one-off prompts. Use the skill to build alphas, test them, inspect failures, compare daily-return correlations, and preserve evidence in the local research store before any reviewed skill update.

The canonical learning flow is:

```text
research events → observations → evidence → evaluated rules → skill manager → SKILL.md
```

`research.db` is the durable operational source of truth. `SKILL.md` is reviewed, sanitized guidance—not an experiment log.

This repository is a reusable agent skill, not a credential bundle. Keep all account credentials, raw alpha IDs, PnL records, and private candidate expressions local.

## Why This Skill Exists

WQ Alpha mining is not only about writing more expressions. The bottleneck is usually the research loop:

- finding usable fields fast enough;
- avoiding repeated low-Sharpe templates;
- controlling turnover before submission;
- checking SELF_CORRELATION against existing ACTIVE alphas;
- preserving lessons from failed simulations instead of rediscovering them later.

This skill packages that loop into an agent-readable playbook plus scripts. It gives the agent local field context, practical expression templates, IS failure diagnostics, submission checks, and a self-evolution mechanism for turning new runs into better future behavior.

## Mining Effect

The current playbook is built around USA TOP3000 delay=1 and includes a local snapshot of 4,367 BRAIN data fields. It has already distilled several practical mining rules:

- Fundamental fields are usually the strongest starting point; `group_rank + ts_rank` with `SUBINDUSTRY` neutralization is the default baseline.
- Analyst expectation fields are useful but need more turnover control, usually via modest decay and industry/subindustry neutralization.
- Pure technical signals fail more often unless decay is high or they are mixed with slower fundamental signals.
- Fitness failures are often turnover problems in disguise; decay and signal mixing are the first levers to check.
- Self-correlation must be measured on daily PnL changes, not cumulative PnL curves.
- Changing windows, weights, or neutralization rarely creates truly low-correlation alphas by itself; low correlation usually needs a different data source or economic logic.

The goal is not to promise a fixed Sharpe or submission pass rate. The value is a faster, cleaner alpha mining loop: fewer invalid-field attempts, less repeated correlation failure, better default templates, and a growing memory of what worked or failed.

## Learning and Skill Updates

Research events are recorded in `research.db`, materialized as scoped observations, attached to independent evidence, and evaluated before a rule can become active. Use the knowledge CLI for this workflow:

```bash
./.venv/bin/python scripts/knowledge_cli.py recall "QUERY" --max-privacy SANITIZED
./.venv/bin/python scripts/knowledge_cli.py observe --subject-type signal_structure --subject-key STRUCTURE \
  --claim simulation_outcome --value '{"is_pass":true}' --scope '{"region":"USA"}' \
  --evidence-group CAMPAIGN_OR_LINEAGE
./.venv/bin/python scripts/knowledge_cli.py propose ...
./.venv/bin/python scripts/knowledge_cli.py evaluate RULE_ID
./.venv/bin/python scripts/knowledge_cli.py transition RULE_ID active --expected-version VERSION
```

`scripts/evolve_skill.py` remains a legacy preview/reporting utility. It is not the normal learning path; do not use `--apply` or `--raw` for autonomous updates. Reviewed sanitized rules may be rendered through `scripts/skill_manager.py` after evidence and privacy checks.

## Generator V3 (default)

The quality-conditioned V3 generator **is** the default: `python -m wq generate` plans a campaign
across explore/exploit/mutate/crossover, conditions the motif/recipe/mode budget on measured
point-in-time evidence, and tags its rows `catalog-generator-v3`. It searches over motifs, AST
structures, datasets and multi-field combinations instead of only field names. The template
generator described above is now the explicit control arm, selected with `--legacy-v2` (or
implicitly by a V2-only flag such as `--all-fields`, `--dataset`, `--template` or `--truncation`)
and tagged `catalog-generator-v2`.

```bash
# Plan a campaign across explore/exploit/mutate/crossover (no BRAIN calls, no queue writes)
./.venv/bin/python -m wq generate --campaign dry-plan --count 100 --strategy mixed --dry-plan

# The V2 control also has a no-queue dry plan
./.venv/bin/python -m wq generate --campaign v2-preview --legacy-v2 --count 40 --dry-plan

# Generate + queue a V3 campaign, or pin one motif for a targeted probe
./.venv/bin/python -m wq generate --campaign v3-1 --count 50 --strategy mixed --seed 7
./.venv/bin/python -m wq generate --campaign motif-1 --count 25 --motif normalized_difference

# Explicit two-parent crossover, then measure what a campaign actually covered
./.venv/bin/python -m wq crossover PARENT_A PARENT_B --campaign cross-1 --count 4
./.venv/bin/python -m wq diversity-report --campaign v3-1
```

Mutation and crossover slots require archive elites: on a cold archive those slots are planned
as exploration and say so in `reason`, so a lineage is never claimed for a child that no parent
produced. `diversity-report` separates exact, current-skeleton, grammar and semantic diversity
and prints `exp(Shannon entropy)` effective counts, so 20 motifs used once each cannot look like
20 motifs used evenly.

V3 is currently the **provisional operational default**. The promotion report compares pooled
historical versions (efficiency with Wilson intervals and reconstructed survivor diversity);
it is **not** a matched, equal-budget generation experiment. The report intentionally marks
unknown correlation, historical-generation causality, matched-arm evidence, and config replay as
blocking the final promotion gate. Selection-policy replay measures ranking against a shared
candidate corpus; it does not reconstruct historical candidate generation:

```bash
./.venv/bin/python scripts/promotion_gate.py --out promotion_gate.json
./.venv/bin/python scripts/policy_replay.py --compare --budget 20
```

## Contents

```text
wq-alpha-research/
├── SKILL.md
├── scripts/
│   ├── evolve_skill.py
│   ├── generator.py          # catalog coverage + failure-directed mutations
│   ├── expression_grammar.py # typed AST, motif registry, grammar/semantic skeletons
│   ├── generation_policy.py  # V3 campaign planner: modes, recipes, adaptive allocation
│   ├── diversity.py          # source profiles, novelty pre-screen, diversity report
│   ├── compatibility.py      # shared field/operator type rules
│   ├── archive.py             # quality-diversity archive + family allocation
│   ├── robustness.py          # search-aware advisory diagnostics (daily returns)
│   ├── field_intelligence.py  # scope-aware field/operator coverage
│   ├── finding_calibration.py # which advisory rules BRAIN actually refuses (measured)
│   ├── policy_replay.py       # offline benchmark of selection policies (no BRAIN calls)
│   ├── credential_crypto.py
│   ├── fetch_operators.py
│   ├── canonical.py         # expression/settings normalization + cache keys
│   ├── research_db.py       # local research.db: queue, dedup, simulation cache
│   ├── brain_api.py         # BRAIN HTTP client (Retry-After, session refresh)
│   ├── ranking.py           # candidate priority components
│   ├── sim_scheduler.py     # persistent 3-slot simulation dispatcher
│   ├── validate.py          # static pre-screening (fields, operators, settings)
│   ├── successive_halving.py # one variant at a time until a structure proves itself
│   ├── staged_search.py     # per-structure search budget (volume-gated funnel)
│   ├── correlation.py       # ACTIVE-book PnL cache + local daily-return correlation
│   ├── submission_worker.py # drains the submission queue, recovers uncertain submits
│   ├── reconcile_check_pending.py # gated, TTL-throttled CHECK_PENDING sweep
│   └── multi_sim.py         # multi-simulation capability check
├── legacy/
│   └── wq_brain/            # batch simulate / scrape / submit tooling
│       ├── wq_session.py
│       ├── batch_simulate.py
│       ├── scrape_submittable.py
│       └── submit_from_csv.py
└── references/
    ├── wq_usa_top3000_delay1_data_fields.csv
    ├── wq_usa_top3000_delay1_data_fields.json
    ├── wq_usa_top3000_delay1_data_fields_summary.json
    └── wq_operators.json    # 66 BRAIN operators (GET /operators snapshot)
```

## What It Helps With

- Search USA TOP3000 delay=1 BRAIN fields locally.
- Look up exact operator signatures locally (`references/wq_operators.json`, 66 ops).
- Build Alpha expressions from common WQ operator patterns.
- Diagnose low Sharpe, low Fitness, high Turnover, concentrated weights, and sub-universe failures.
- Compare candidate alphas against existing ACTIVE alphas using daily-return correlation.
- Automate simulation/submission workflows with explicit post-submit status checks.
- Evolve the skill from local alpha research notes without committing private records.

## Quick Start

Read `SKILL.md` first. It contains the actual playbook and trigger instructions.

For local field lookup:

```python
import json
from pathlib import Path

fields = json.loads(
    Path("references/wq_usa_top3000_delay1_data_fields.json").read_text(encoding="utf-8")
)

keyword = "operating_income"
matches = [
    f for f in fields
    if keyword in f["id"].lower()
    or keyword in (f.get("description") or "").lower()
]
print(matches[:5])
```

## BRAIN Credentials & Agent Security Setup

Before running research scripts or launching AI agents, configure your WorldQuant BRAIN credentials using either method below:

### Option 1: Environment Variables
```bash
export WQ_BRAIN_USERNAME="your_username"
export WQ_BRAIN_PASSWORD="your_password"
```

### Option 2: Encrypted Local File (Recommended for AI Agents)
To prevent AI agents from accidentally viewing your plaintext password when inspecting files, use the zero-dependency encryption layer:

1. Create `credential.txt` at the repo root:
   ```json
   ["your_username", "your_password"]
   ```

2. Encrypt it before starting your agent session:
   ```bash
   ./.venv/bin/python scripts/credential_crypto.py --encrypt
   ```
   *This generates a git-ignored passphrase in `credential.key` (`0600` permissions) and converts `credential.txt` into encrypted ciphertext.*

3. Verify status without revealing secrets:
   ```bash
   ./.venv/bin/python scripts/credential_crypto.py --status
   ```

All tooling scripts (`wq_session.py`, `evolve_skill.py`, etc.) automatically decrypt credentials in memory. Both `credential.txt` and `credential.key` are ignored by git.

## Scripts

Preview legacy skill-evolution output only when auditing compatibility:

```bash
./.venv/bin/python scripts/evolve_skill.py
```

The canonical learning workflow writes observations, evidence, and rule lifecycle state to `research.db`; it does not append directly to `SKILL.md` or use `alpha_db.json` as its source of truth.

Refresh the operator reference (rarely needed — operators barely change):

```bash
./.venv/bin/python scripts/fetch_operators.py
```

Simulate, scrape, and submit a batch of expressions:

```bash
# 1. Simulate every expression in a CSV (results stream to data/results_<ts>.csv)
./.venv/bin/python legacy/wq_brain/batch_simulate.py legacy/wq_brain/data/input.csv --workers 3

# 2. Keep the alphas that pass every IS check
./.venv/bin/python legacy/wq_brain/scrape_submittable.py --min-sharpe 1.3

# 3. Submit sharpe-first and confirm the alpha reaches ACTIVE
./.venv/bin/python legacy/wq_brain/submit_from_csv.py legacy/wq_brain/data/scrape_<ts>.csv
```

Generate catalog-backed candidates without preparing a CSV:

```bash
./.venv/bin/python -m wq generate --campaign coverage-1 --count 50 --family all
./.venv/bin/python -m wq generate --campaign dataset-audit --all-fields --family all
./.venv/bin/python -m wq mutate CANDIDATE_ID --campaign repair-1 --count 4
```

The generator is deterministic for a fixed seed and records catalog version, campaign, scope, parentage, generation, mutation type, parameters, and reason; every expression still routes through static validation and the persistent queue. Rejected children keep the same provenance as queued ones, a descendant's generation is `max(parent generations) + 1`, and failure-directed repair dispatches on the diagnosed failure mode (turnover, Sharpe, Fitness, weight concentration, sub-universe, correlation) instead of perturbing numbers. `--all-fields` attempts every compatible MATRIX/VECTOR field in the supplied USA/TOP3000/delay=1 snapshot; it is a coverage probe, not evidence that every field is profitable.

Every decision is written to the permanent `research_trials` ledger, independently of candidate deduplication: the same canonical candidate generated in two campaigns is one candidate but two research trials, so a winner is always reported next to the search that produced it (including invalid, duplicate, simulation-failed and correlation-failed attempts). Campaign membership is derived from that ledger, not from `candidates.campaign_id`, so a cross-campaign duplicate appears in *every* campaign's robustness report, and multiple-testing separates `trial_count` (research decisions) from `independence_count` (distinct structures) so repeated decisions add search cost without inflating significance.

Track candidate state locally so an identical simulation is never paid for twice:

```bash
# Normalize + dedup + cache-check candidates from a CSV (no BRAIN calls yet)
./.venv/bin/python scripts/research_db.py queue legacy/wq_brain/data/input.csv

# Queue, cache-hit and submission counters as JSON
./.venv/bin/python scripts/research_db.py status
```

`research.db` is created at the repo root (override with `WQ_RESEARCH_DB`), is ignored
by git, and holds only research state: candidates, simulation cache, submissions,
ACTIVE-alpha bookkeeping and an event log. `batch_simulate.py` uses it by default, so
re-running a batch reuses completed results instead of re-simulating them; pass
`--no-db` for the legacy CSV-only behavior.

Drain a queue with the persistent dispatcher instead of a one-shot batch:

```bash
./.venv/bin/python scripts/sim_scheduler.py --dry-run         # see the priority order
./.venv/bin/python scripts/sim_scheduler.py --max-runtime 30  # keep 3 slots busy for 30 minutes
```

The scheduler refills a freed slot immediately, polls running simulations without
blocking submissions, honours `Retry-After`, re-authenticates when the session
 expires, adopts simulations a killed process left behind, and writes every state
transition to `research.db`. Multi-simulation is not offered by the BRAIN API today
(`scripts/multi_sim.py --status`); the scheduler therefore runs REGULAR simulations
with three concurrent slots, which is the platform limit.

The gates decide what the capacity is spent on:

```bash
./.venv/bin/python scripts/research_db.py queue data/input.csv  # static validation + dedup
./.venv/bin/python scripts/successive_halving.py --status       # deferred variants
./.venv/bin/python scripts/staged_search.py --status            # per-structure budgets
./.venv/bin/python scripts/correlation.py status                # ACTIVE book + cached PnL
./.venv/bin/python scripts/submission_worker.py --dry-run       # submission order
./.venv/bin/python scripts/submission_worker.py --max-submissions 1
```

The local correlation gate is on by default in `submission_worker.py`; `--no-correlation-gate`
is an explicit opt-out. A candidate at or above 0.70 is held without a POST, because BRAIN's
limit is a hard 0.70 with no Sharpe exception: every candidate the old local shim admitted
at 0.71-0.92 was accepted by the POST and then refused with `SELF_CORRELATION=FAIL`.

Provably-broken candidates (typo'd field, unknown operator, wrong arity, impossible
settings, malformed structure) and known deterministic type incompatibilities
(`group_rank(x, x)`, `vec_avg(x)` on a MATRIX field, a bare VECTOR outside
`vec_avg`/`vec_sum`) never reach BRAIN; parameter grids hold one slot until a
representative variant shows the structure is worth expanding; and a candidate that passes the IS gate enters a submission
queue that is drained independently, one leased row at a time. The worker compares aligned
daily returns against the locally cached ACTIVE book and holds anything too redundant
(`--no-correlation-gate` opts out), while an uncertain POST is reconciled against BRAIN
instead of being blindly retried.

The health of a submission is read from `GET /alphas/{id}/check`, which is where BRAIN
publishes `SELF_CORRELATION` and the other submission checks. The alpha record's own
`SELF_CORRELATION` stays `PENDING` on any unsubmitted alpha, and `GET /alphas/{id}/submit`
404s even for an ACTIVE alpha, so neither is a verdict. A definite `FAIL` is terminal (the
alpha simply stays `UNSUBMITTED`); an unreadable check -- rate limit, 5xx, expired session --
is a hold, never a pass and never a re-enqueue.

Reconciliation is throttled and cached: a `CHECK_PENDING` row is queried at most once per
`--reconcile-ttl` (default 300 s), every `submit_checks` fetch is persisted to
`research.db.submission_checks`, and a conclusive cached snapshot settles the row without
re-asking BRAIN. A refusal carried in the POST response body settles the row immediately,
without polling. The standalone sweep shares the same guards:

```bash
./.venv/bin/python scripts/reconcile_check_pending.py --max-concurrent 1 --reconcile-ttl 300
```

`--max-concurrent` admits that many concurrent reconcile runs through a DB-backed gate; a
run that finds the gate full exits without calling BRAIN.

P2/P3/P4 services are available without changing live scheduler behavior:

```bash
./.venv/bin/python scripts/archive.py --rebuild
./.venv/bin/python scripts/archive.py --parents 10 --seed 7
./.venv/bin/python scripts/archive.py --allocate 20 --families analyst4 fundamental2 news12 pv1 --max-family-share 0.5
./.venv/bin/python scripts/robustness.py --campaign CAMPAIGN_ID --no-persist
./.venv/bin/python scripts/field_intelligence.py --refresh
```

`archive.py --allocate` always spends exactly the requested budget: when the budget is
smaller than the family count only a bounded subset is seated, no family may exceed
`--max-family-share` of the budget, and under-tested families hold the exploration
reserve. Parent selection rotates across families and niches, so generation does not
collapse onto whichever family currently holds the best alpha. `robustness.py` converts
cached **cumulative** PnL into daily returns before computing any Sharpe-like statistic,
reports year-by-year/rolling/subperiod Sharpe plus rolling mean and cumulative return,
drawdown, turnover and correlation dispersion, and states explicitly when PnL data is
missing. Subperiod Fitness cannot be reconstructed from cached PnL (it needs per-period
turnover), so it is reported as `{"fitness": null, "fitness_status":
"unavailable_from_cached_pnl"}` instead of being invented. `field_intelligence.py`
keys coverage by field + catalog version + scope, and derives each pipeline stage from
real evidence (validation events, terminal simulation rows, submission rows) rather than
from the candidate's current status.

A change to the selection policy can now show evidence before it spends capacity. Both
halves of P5 stay offline:

```bash
./.venv/bin/python scripts/finding_calibration.py --refresh --funnel  # rates + per-code replay verdicts
./.venv/bin/python scripts/finding_calibration.py --report
./.venv/bin/python scripts/finding_calibration.py --approve [--code CODE] [--force]
./.venv/bin/python scripts/finding_calibration.py --clear

./.venv/bin/python scripts/policy_replay.py --list
./.venv/bin/python scripts/policy_replay.py --compare --budget 20
./.venv/bin/python scripts/policy_replay.py --run calibrated_skip --budget 20 --json
```

`finding_calibration.py` answers "is this local rule actually worth enforcing?" with two
independent measurements. The **rejection rate** re-screens every candidate that reached
BRAIN and scores each finding code against the real outcome, where only a platform
**refusal** (`ERROR`) counts — an IS-gate failure means BRAIN accepted and evaluated the
request, and a candidate the local gate itself blocked never reached the platform, so neither
is evidence about the rule. The **funnel verdict** asks the better question: would declining
the candidates this code flags have produced a better funnel? It replays the whole corpus with
the flagged work declined and requires the same passes for less capacity — losing a pass is a
regression however accurate the rule is, and a rule that declines everything proves nothing.

On the local corpus the two views disagree, which is the point of having both. A rule can fire
on a batch of candidates that BRAIN hardly ever refuses — so the rate view calls it
inconclusive — while none of that flagged work ever passed, so the funnel view still reaches
the same passes for fewer simulations. The rate view would then have skipped a rule the funnel
supports; conversely a rule that flags *passing* work is refused by the funnel however
accurately it predicts refusals. The counts move with the corpus, so `--refresh --funnel`
reproduces them rather than quoting them here.

Measuring changes nothing. `--approve` enforces only the codes whose own replay supports them
(a code can be proposed by name with `--code`), `--force` records an explicit override, and
`--clear` reverses enforcement. Only the persisted map is read by `queue_candidate`.

`policy_replay.py` scores selection policies (`fifo`, `ranking`, `staged_search`, `surrogate`,
`coverage`, `calibrated_rank`, `calibrated_skip`) on the funnel each would have produced —
simulations to first IS_PASS, passes per simulation, top-k recall against a perfect oracle,
wasted variants, family/dataset/niche diversity, and robustness-adjusted quality. The
point-in-time contract is the whole point: a policy sees only pre-simulation facts, and an
outcome is visible only when it settled **strictly before** the decision's clock, where the
clock is the monotonic `events.id` rather than a timestamp (second-granularity stamps tie
constantly, which would make every decision a free cache hit). Comparison runs are appended
to `policy_replay_runs`.

No single leak remains, because each was closed at its source:

- **outcomes are exposed stage by stage.** A candidate's result is several facts, each with
  its own event clock — the simulation result, the correlation check (`self_corr`), and the
  move beyond the IS gate (correlation pass, submission verdict, ACTIVE). A policy at clock T
  sees only the stages that had settled by T, so an IS pass that later failed correlation
  reads as an IS pass at the moment it passed.
- **the round's own picks are opaque.** The decision's history records its earlier choices as
  attempts, but withholds each result until it settled before the current clock, so a later
  pick in the same generation wave cannot read an earlier pick's outcome.
- **ranking components are point-in-time.** `priority`/`expected_quality`/`novelty_score`/
  `failure_risk` are resolved from the `ranked` events that existed before the clock rather
  than from the candidate's current row, so a later re-rank cannot reach back in time.
- **the surrogate is trained as of the decision clock.** The `surrogate` baseline builds a
  model from results already settled at that clock and never consults the persisted live
  model; below the sample floor it degrades to FIFO.
- **campaign membership is the `research_trials` ledger**, not `candidates.campaign_id`, so a
  cross-campaign duplicate is replayed for every campaign that decided on it.

Decisions follow generation waves and the round's information is frozen; `leakage_check`
re-verifies every one of these invariants afterwards and reports `passed`/`failed` with the
failing step, so a reintroduced leak cannot go unnoticed. The specific per-policy numbers
move with the corpus; reproduce them locally with `--compare`.

The supplied field snapshot covers 4,367 fields across 14 dataset families (including analyst, fundamental, news, option, price/volume, social-media, model, and universe data); the operator snapshot contains 66 operators. The generator uses metadata-compatible templates and deliberately skips GROUP/UNIVERSE/SYMBOL fields when a regular alpha expression cannot consume them directly.

The generator design follows constrained symbolic search and provenance principles discussed in [AlphaAgent (arXiv:2502.16789)](https://arxiv.org/abs/2502.16789), [Human-AI Interactive Alpha Mining / Alpha-GPT (arXiv:2308.00016)](https://arxiv.org/abs/2308.00016), and recent MCTS formulaic-factor mining work ([arXiv:2505.11122](https://arxiv.org/abs/2505.11122)): metadata narrows proposals, the service remains deterministic and auditable, and validation is outside any optional agent or LLM.

The generator, the static validator, the research queue and the persisted
`operator_compatibility` table all read their type rules from `scripts/compatibility.py`,
so a combination cannot be "impossible" for one caller and acceptable for another. The
known deterministic type findings — a non-GROUP `group` argument, a bare VECTOR field
outside `vec_avg`/`vec_sum`, a MATRIX field passed to a vector operator — are **rejected
at the queue boundary**: `ResearchDB.queue_candidate()` screens with strict type policy by
default, so they are filed as local rejects and create no simulation row. The reusable
`validate()` itself stays **advisory by default** (findings lower priority and are recorded
in structural features), and `type_policy="strict"` promotes them to local errors on demand;
a caller that deliberately wants to queue flagged work passes `type_policy="advisory"`.
Uncertain or out-of-scope findings stay advisory everywhere, because BRAIN remains the final
judge of what it accepts.

The scripts require `requests` and `numpy`. `alpha_db.json` is retained only for legacy compatibility and is intentionally ignored by git, as are the CSV/log/JSON outputs under `legacy/wq_brain/data/` and the submission record `batch_submit_results.json`.

## Safety Notes

The following files are intentionally ignored:

- `credential.txt` (encrypted ciphertext)
- `credential.key` (random secret key)
- `alpha_db.json`
- `batch_submit_results.json`
- `research.db` (+ `-wal`/`-shm`) — local candidate queue and simulation cache
- `legacy/wq_brain/credentials.json` (legacy credential format)
- `legacy/wq_brain/data/` (account-linked CSV/log/JSON outputs)
- `.env`
- Python caches and virtual environments

If you want to publish research lessons from local runs, summarize them into general rules before adding them to `SKILL.md`. Do not publish raw alpha IDs, PnL series, account-linked submission statuses, or private candidate expressions.

## Get in Touch

Join the QuantML factor-research WeChat group, or scan the personal QR code to add me as a friend.

| WeChat Group: QuantML Factor Research | Add Me as Friend |
| :---: | :---: |
| <img src="pic/20260624124943.jpg" width="300" alt="QuantML Factor Research Group QR"> | <img src="pic/20260624125220.jpg" width="300" alt="Add Friend QR"> |


## License & Attribution

This project is licensed under the [Creative Commons Attribution-NonCommercial 4.0 International License (CC BY-NC 4.0)](https://creativecommons.org/licenses/by-nc/4.0/).

You are free to use, modify, and share the code and content for non-commercial purposes, provided that you clearly cite the source and provide attribution to the original author.

If you use this work in your research, project, or publication, please include a link or reference back to this repository.