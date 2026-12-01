"""Historical one-off: snapshot a 2026-10-12 submission state as an observation.

SUPERSEDED. The state this script recorded as "platform ambiguity" was a
`SELF_CORRELATION=FAIL` on `GET /alphas/{id}/check`; the alpha record's own check
simply stays `PENDING` for an unsubmitted alpha. See
`scripts/README_submission_reconciliation_postmortem.md`.

Keep this only to reproduce that historical observation; it is not a diagnosis tool
and its conclusion is not evidence of platform ambiguity. Data entry point used by
all commands below: the repo's `knowledge_cli.py`, not this script.
"""
from __future__ import annotations

import json
import os
import uuid
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "scripts"
if str(SCRIPT) not in sys.path:
    sys.path.insert(0, str(SCRIPT))

import research_db  # noqa: E402
import brain_api  # noqa: E402


OBSERVATION_SCOPE = json.dumps({
    "region": "ALL",
    "universe": "TOP3000",
    "delay": 1,
    "submission_state": "CHECK_PENDING",
    "platform_alpha_status": "UNSUBMITTED",
    "platform_check_pattern": "all_IS_CHECKS_PASS_but_SELF_CORRELATION_PENDING",
}, sort_keys=True)


def candidate_snapshot(db: research_db.ResearchDB) -> dict:
    row = db.query(
        "SELECT s.id as sub_id, s.status, s.worker_id, s.message, s.attempt, "
        "c.id as candidate_id, c.expression, c.sharpe, c.fitness, c.turnover, "
        "c.signal_family, c.canonical_key, s.brain_alpha_id "
        "FROM submissions s JOIN candidates c ON c.id=s.candidate_id "
        "WHERE s.status='SUBMITTING'"
    )
    if not row:
        return {}
    r = row[0]
    return {k: r.get(k) for k in (
        "sub_id", "status", "worker_id", "message", "attempt",
        "candidate_id", "expression", "sharpe", "fitness", "turnover",
        "signal_family", "canonical_key", "brain_alpha_id",
    )}


def platform_pulse(client: brain_api.BrainClient, alpha_id: str, n: int = 4, pause: float = 15.0) -> dict:
    import time
    samples = []
    for _ in range(n):
        status = client.alpha_status(alpha_id)
        checks = client.submit_checks(alpha_id)
        samples.append({
            "alpha_status": status,
            "checks": [
                {"name": c.get("name"), "result": c.get("result"), "value": c.get("value")}
                for c in checks
            ],
        })
        time.sleep(pause)
    return {
        "samples": samples,
        "summary": summarize(samples),
    }


def summarize(samples: list[dict]) -> dict:
    statuses = [s["alpha_status"] for s in samples]
    corr_results = [
        cs["result"]
        for s in samples
        for cs in s["checks"]
        if str(cs.get("name", "")).upper() == "SELF_CORRELATION"
    ]
    is_passes = [
        (cs["name"], cs["result"])
        for s in samples
        for cs in s["checks"]
        if str(cs.get("result", "")).upper() == "PASS"
    ]
    stable = (
        len({str(x) for x in statuses}) == 1
        and len({str(x) for x in corr_results}) == 1
    )
    return {
        "statuses_seen": list(dict.fromkeys(statuses)),
        "self_correlation_results_seen": list(dict.fromkeys(corr_results)),
        "all_other_checks": list(dict.fromkeys(is_passes)),
        "stable_across_samples": stable,
        "n_samples": len(samples),
    }


def main(argv: list[str] | None = None) -> int:
    ev_group = os.environ.get("RESEARCH_EVIDENCE_GROUP") or uuid.uuid4().hex[:10]
    alpha_id = "KPrAkmx8"
    print(f"[observe] evidence_group={ev_group}  alpha={alpha_id}")

    with research_db.ResearchDB.open() as db:
        snapshot = candidate_snapshot(db)
        print("[observe] local SUBMITTING snapshot:", json.dumps(snapshot, sort_keys=True))

    client = brain_api.BrainClient()
    try:
        pulse = platform_pulse(client, alpha_id)
    finally:
        client.close()
    print("[observe] platform pulse:", json.dumps(pulse["summary"], sort_keys=True))

    subject_key = f"platform_ambiguity_{alpha_id}"

    # One observation per candidate/state, idempotent-ish by subject_key.
    existing = research_db.ResearchDB.open().__enter__().query(
        "SELECT id FROM observations WHERE subject_type='platform_state_at_submit' "
        "AND subject_key=?",
        (subject_key,),
    )
    if existing:
        print("[observe] observation already exists for", subject_key)
        return 0

    with research_db.ResearchDB.open() as db:
        db.observe(
            subject_type="platform_state_at_submit",
            subject_key=subject_key,
            claim="simulation_outcome",
            value=json.dumps({
                "local_gate_outcome": "PASS",
                "local_self_correlation_outcome": "PASS",
                "platform_submit_checks": pulse["summary"]["all_other_checks"],
                "platform_self_correlation_result": pulse["summary"]["self_correlation_results_seen"][0],
                "platform_alpha_status": pulse["summary"]["statuses_seen"][0],
                "local_state_now": snapshot.get("status"),
                "local_message_now": snapshot.get("message"),
                "stable_over_n_samples": pulse["summary"]["stable_across_samples"],
            }),
            scope=OBSERVATION_SCOPE,
            evidence_group=ev_group,
        )
        print("[observe] persisted observation for", subject_key)
    return 0


if __name__ == "__main__":
    import os
    sys.exit(main())
