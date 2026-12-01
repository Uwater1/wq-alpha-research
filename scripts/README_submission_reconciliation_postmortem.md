# Submission reconciliation post-mortem (2026-10-12, corrected 2026-10-26)

> **Status: resolved.** The original note called this "platform ambiguity". It was not.
> BRAIN was returning a clear `SELF_CORRELATION=FAIL` on `GET /alphas/{id}/check` the whole
> time; the local client was reading the wrong endpoint. The alpha id and all
> account-linked values have been removed from this note.

## What the 2026-10-12 session saw

One submission row sat in `SUBMITTING` (attempt 2, message `lease_expired: never POSTed`)
while BRAIN reported:

- `alpha_status = UNSUBMITTED`
- every IS check `PASS` except `SELF_CORRELATION=PENDING` (on the **alpha record**)
- the local correlation gate had passed at the time

That pattern was stable across a multi-minute pulse, so the session concluded the platform
was exposing a state the local worker could not classify, and left the row unresolved.

## What was actually happening (2026-10-26)

Three facts, all reproducible:

1. **`GET /alphas/{id}/check` is where submission checks live.** For the stuck alpha it
   returned `SELF_CORRELATION FAIL 0.77` (limit 0.70). Across the whole pending backlog,
   every readable alpha failed at 0.72-0.96; none passed.
2. **The alpha record's `is.checks` is not a submission verdict.** On any `UNSUBMITTED`
   alpha, `SELF_CORRELATION` there stays `PENDING` forever. It is not evidence of an
   in-flight submission.
3. **`GET /alphas/{id}/submit` is not a status endpoint.** It answers `404` even for a
   confirmed `ACTIVE` alpha; the client had logged thousands of those 404s as if they
   were meaningful.

So `UNSUBMITTED` + all-other-checks-PASS + `SELF_CORRELATION` PENDING + `GET .../check`
FAIL was never ambiguous. It means: **the POST was accepted, BRAIN evaluated the alpha,
and refused it for self-correlation.** The alpha correctly stays `UNSUBMITTED`.

## Why the local code missed it

`BrainClient.submit_checks()` asked `GET /alphas/{id}/submit` first (404), then fell back
to the alpha record (permanently `PENDING`). Then `submission_worker` tested
`_checks_pending(checks)` **before** the "not submitted → READY" branch, so the `PENDING`
fallback always won and the row was rewritten as `CHECK_PENDING`. The terminal branch was
unreachable, the row was re-queried every reconcile window, and nothing surfaced the
refusal to the operator. A 201 from `POST /submit` was also treated as "accepted", so the
response body that carried a failed check was discarded.

## What was fixed

| Defect | Fix |
| --- | --- |
| Checks read from `GET /alphas/{id}/submit` (404) | `submit_checks()` reads `GET /alphas/{id}/check`, retries an empty body, and only then falls back to the alpha record; a failed read raises instead of guessing "pending" |
| `PENDING` shadowed the terminal branch | `classify_reconcile()` decides ACTIVE → refused → `SELF_CORRELATION FAIL` → submitted? → (after a POST grace) unsubmitted = safe to re-enqueue |
| Two copies of the classification logic | `reconcile_check_pending.py` calls the same `classify_reconcile()` |
| POST-body refusal thrown away | the 201 body is persisted; a failed check settles the row without polling |
| Local gate admitted 0.71-0.92 via a Sharpe shim | exception ratio defaults to `0`; the gate is on by default in the CLI (`--no-correlation-gate` is explicit) |
| Deterministic gate verdicts retried 5x | `_retryable()` now retries only missing/stale measurements, and messages say `held without a POST` |

Details live in `SKILL.md` §4 and §5, `README.md`, and the regression tests in
`tests/test_submission_recovery.py` and `tests/test_correlation.py`.

## Backlog outcome

Re-running the corrected reconciler over the 123 `CHECK_PENDING` rows, without POSTing
anything:

- **38** settled as `SELF_CORR_FAIL` — BRAIN had refused them, with platform correlation
  0.742-0.955.
- **83** were `UNSUBMITTED` with no submission on the platform at all; they were returned
  to `READY` rather than re-POSTed.
- **2** stayed `CHECK_PENDING` during the sweep because `GET /check` was rate-limited
  (`429`). The reconciler deliberately left them unresolved rather than guessing; a later
  run at 17:16 on 2026-10-26 read them again and moved both to `READY` — BRAIN had no
  submission for either. The backlog is now closed: zero `CHECK_PENDING`.

A controlled live re-submission of the least-correlated queued candidate confirmed the
path end to end after the fix: `POST` returned 201, `GET /check` reported
`SELF_CORRELATION FAIL` at t+7 s, and the row settled as `SELF_CORR_FAIL` with the platform
value, no retry and no `CHECK_PENDING` loop.

A further 188 rows previously marked `EXHAUSTED` with "max attempts (5) exhausted" were
found never to have been POSTed at all. They were relabeled as held by the local gate with
a `settled_history` event, so the attempt budget now reflects real submits.

## Invariants for the next session

1. Success is `alpha.status == ACTIVE`. A 201, an accepted request, or an absent 404 is not
   success.
2. `GET /alphas/{id}/check` is the verdict. The alpha record's `SELF_CORRELATION` is not.
3. `UNSUBMITTED` + a definite `FAIL` is terminal. Never re-POST it.
4. An unreadable check (rate limit, 5xx, expired session) is a **hold**, never a pass and
   never a re-enqueue.
5. A local correlation at or above 0.70 is a hold. BRAIN applies a hard 0.70 limit; there
   is no Sharpe exception on the platform.

## Privacy

This note is SANITIZED: it contains no raw alpha id, no exact expression, no PnL series,
and no submission history. Keep it that way. The scoped observations written by
`persist_platform_ambiguity_obs.py` / `observe_platform_ambiguity.py` are historical
artifacts of the superseded reading; they are not evidence of platform ambiguity.
