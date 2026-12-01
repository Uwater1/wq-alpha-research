"""Historical one-off: persist the 2026-10-12 submission snapshot as an observation.

SUPERSEDED. What this wrote up as "platform-side ambiguity" was a
`SELF_CORRELATION=FAIL` read from `GET /alphas/{id}/check`; the alpha record's
`SELF_CORRELATION` stays `PENDING` for any unsubmitted alpha and is not a verdict.
See `scripts/README_submission_reconciliation_postmortem.md`.

Only PUBLIC/SANITIZED content is written. No raw credential material or exact private
PnL series is included.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "scripts"
if str(SCRIPT) not in sys.path:
    sys.path.insert(0, str(SCRIPT))

import research_db  # noqa: E402
import brain_api  # noqa: E402

ALPHA_ID = "KPrAkmx8"
EVIDENCE_GROUP = os.environ.get("RESEARCH_EVIDENCE_GROUP") or "session-2026-10-12"

# Full alpha id is account-linked: keep it out of any printed output.
_MASKED = ALPHA_ID[:2] + "…"


def pulse(client: brain_api.BrainClient, n: int = 2, pause: float = 15.0) -> dict:
    samples = []
    for _ in range(n):
        status = client.alpha_status(ALPHA_ID)
        checks = client.submit_checks(ALPHA_ID)
        samples.append({
            "alpha_status": status,
            "checks": [
                {"name": c.get("name"), "result": c.get("result"), "value": c.get("value")}
                for c in checks
            ],
        })
        time.sleep(pause)
    is_passes = [
        {"name": cs["name"], "result": cs["result"]}
        for s in samples
        for cs in s["checks"]
        if str(cs.get("result", "")).upper() == "PASS"
        and str(cs.get("name", "")).upper() != "SELF_CORRELATION"
    ]
    corr = [
        cs["result"]
        for s in samples
        for cs in s["checks"]
        if str(cs.get("name", "")).upper() == "SELF_CORRELATION"
    ]
    return {
        "statuses_seen": list(dict.fromkeys([str(s["alpha_status"]) for s in samples])),
        "self_correlation_results_seen": list(dict.fromkeys([str(x) for x in corr])),
        "all_other_checks_pass": list(dict.fromkeys([(c["name"], c["result"]) for c in is_passes])),
        "n_samples": len(samples),
        "stable": (
            len({str(s["alpha_status"]) for s in samples}) == 1
            and len({str(x) for x in corr}) == 1
        ),
    }


def persist() -> int:
    ev_group = EVIDENCE_GROUP
    print(f"[persist] evidence_group={ev_group}  alpha={_MASKED}")

    with research_db.ResearchDB.open() as db:
        row = db.query(
            "SELECT id FROM knowledge_observations "
            "WHERE subject_type='platform_state_at_submit' AND subject_key=?",
            (f"platform_ambiguity_{ALPHA_ID}",),
        )
        if row:
            print(f"[persist] already exists: {row[0]['id']}")
            return 0

    client = brain_api.BrainClient()
    try:
        summary = pulse(client)
    finally:
        client.close()

    print(f"[persist] platform_summary={json.dumps(summary, sort_keys=True)}")

    with research_db.ResearchDB.open() as db:
        db.record_observation(
            subject_type="platform_state_at_submit",
            subject_key=f"platform_ambiguity_{ALPHA_ID}",
            claim="simulation_outcome",
            value={
                "local_state": "SUBMITTING",
                "local_message": "lease_expired: never POSTed",
                "local_self_correlation_gate_outcome": "PASS",
                "platform_alpha_status": summary["statuses_seen"][0],
                "platform_self_correlation_result": summary["self_correlation_results_seen"][0],
                "platform_all_other_checks_pass": summary["all_other_checks_pass"],
                "stable_over_samples": summary["stable"],
                "n_samples": summary["n_samples"],
            },
            scope={
                "region": "ALL",
                "universe": "TOP3000",
                "delay": 1,
                "submission_state": "CHECK_PENDING",
                "platform_alpha_status": "UNSUBMITTED",
                "platform_check_pattern": "all_IS_CHECKS_PASS_but_SELF_CORRELATION_PENDING",
            },
            evidence_group=ev_group,
            provenance={
                "local_submission_snapshot": {
                    "submission_id": 2238,
                    "attempt": 2,
                    "worker_id": "buffy-resubmit-2",
                    "message": "lease_expired: never POSTed",
                },
                "platform_pulse_window_seconds": 30,
                "n_platform_pulse_samples": summary["n_samples"],
                "sources_reviewed_at_write_time": [
                    "https://github.com/wh0amibjm/brainapi-go-sdk/blob/main/docs/protocol.md",
                    "https://github.com/wh0amibjm/brainapi-go-sdk",
                    "https://www.worldquant.com/brain/iqc-guidelines/",
                ],
            },
            privacy_class="PUBLIC",
        )
        print(f"[persist] wrote knowledge_observations for {_MASKED}")
    return 0


if __name__ == "__main__":
    import os
    sys.exit(persist())
