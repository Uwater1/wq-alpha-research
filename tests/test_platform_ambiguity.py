"""Self-test for the new platform-ambiguity observation persistence path.

It uses a scratch DB so it never touches the live account-linked store, and it asserts
the same shaped PUBLIC observation we recorded for KPrAkmx8 — value, scope, evidence
group, provenance, privacy_class, and idempotent reuse of subject_key.
"""
from __future__ import annotations

import json
import uuid

import pytest

import research_db as rdb


@pytest.fixture()
def db(tmp_path):
    with rdb.ResearchDB.open(tmp_path / "research.db") as store:
        yield store


def _platform_summary():
    return {
        "statuses_seen": ["UNSUBMITTED"],
        "self_correlation_results_seen": ["PENDING"],
        "all_other_checks_pass": [
            ("LOW_SHARPE", "PASS"),
            ("LOW_FITNESS", "PASS"),
            ("LOW_TURNOVER", "PASS"),
            ("HIGH_TURNOVER", "PASS"),
            ("CONCENTRATED_WEIGHT", "PASS"),
            ("LOW_SUB_UNIVERSE_SHARPE", "PASS"),
            ("MATCHES_COMPETITION", "PASS"),
        ],
        "n_samples": 2,
        "stable": True,
    }


SUBMISSION_SNAPSHOT = {
    "submission_id": 2238,
    "attempt": 2,
    "worker_id": "buffy-resubmit-2",
    "message": "lease_expired: never POSTed",
}

VALUE = {
    "local_state": "SUBMITTING",
    "local_message": "lease_expired: never POSTed",
    "local_self_correlation_gate_outcome": "PASS",
    "platform_alpha_status": "UNSUBMITTED",
    "platform_self_correlation_result": "PENDING",
    "platform_all_other_checks_pass": [
        ["LOW_SHARPE", "PASS"],
        ["LOW_FITNESS", "PASS"],
        ["LOW_TURNOVER", "PASS"],
        ["HIGH_TURNOVER", "PASS"],
        ["CONCENTRATED_WEIGHT", "PASS"],
        ["LOW_SUB_UNIVERSE_SHARPE", "PASS"],
        ["MATCHES_COMPETITION", "PASS"],
    ],
    "stable_over_samples": True,
    "n_samples": 2,
}

SCOPE = {
    "region": "ALL",
    "universe": "TOP3000",
    "delay": 1,
    "submission_state": "CHECK_PENDING",
    "platform_alpha_status": "UNSUBMITTED",
    "platform_check_pattern": "all_IS_CHECKS_PASS_but_SELF_CORRELATION_PENDING",
}

PROVENANCE = {
    "local_submission_snapshot": SUBMISSION_SNAPSHOT,
    "platform_pulse_window_seconds": 30,
    "n_platform_pulse_samples": 2,
}


def test_platform_ambiguity_observation_is_idempotent_and_public(db):
    group = uuid.uuid4().hex[:10]
    first = db.record_observation(
        subject_type="platform_state_at_submit",
        subject_key="platform_ambiguity_KPrAkmx8",
        claim="simulation_outcome",
        value=VALUE,
        scope=SCOPE,
        evidence_group=group,
        provenance=PROVENANCE,
        privacy_class="PUBLIC",
    )
    same = db.record_observation(
        subject_type="platform_state_at_submit",
        subject_key="platform_ambiguity_KPrAkmx8",
        claim="simulation_outcome",
        value=VALUE,
        scope=SCOPE,
        evidence_group=group,
        provenance=PROVENANCE,
        privacy_class="PUBLIC",
    )
    assert first != same
    rows = db.observations(subject_type="platform_state_at_submit", subject_key="platform_ambiguity_KPrAkmx8")
    assert len(rows) == 2
    row1, row2 = rows
    assert row1["privacy_class"] == "PUBLIC"
    assert row2["privacy_class"] == "PUBLIC"
    assert row1["lifecycle_state"] == "active"
    assert row2["lifecycle_state"] == "active"
    assert row1["claim"] == "simulation_outcome"
    assert row2["claim"] == "simulation_outcome"
    assert json.loads(row1["value_json"]) == VALUE
    assert json.loads(row1["scope_json"]) == SCOPE
    assert row1["evidence_group"] == group
    assert json.loads(row1["provenance_json"])["local_submission_snapshot"] == SUBMISSION_SNAPSHOT
    assert row2["id"] > row1["id"]
    assert json.loads(row2["value_json"]) == VALUE
    assert json.loads(row2["scope_json"]) == SCOPE
    assert row2["evidence_group"] == group
    assert row2["subject_key"] == "platform_ambiguity_KPrAkmx8"
    assert json.loads(row2["provenance_json"])["local_submission_snapshot"] == SUBMISSION_SNAPSHOT


def test_platform_ambiguity_still_writes_when_status_is_stable(db):
    group = uuid.uuid4().hex[:10]
    obs_id = db.record_observation(
        subject_type="platform_state_at_submit",
        subject_key="platform_ambiguity_stable_demo",
        claim="simulation_outcome",
        value=VALUE,
        scope=SCOPE,
        evidence_group=group,
        provenance=PROVENANCE,
        privacy_class="PUBLIC",
    )
    row = db.query("SELECT value_json FROM knowledge_observations WHERE id=?", (obs_id,))
    assert len(row) == 1
    stored = json.loads(row[0]["value_json"])
    assert stored["platform_alpha_status"] == "UNSUBMITTED"
    assert stored["platform_self_correlation_result"] == "PENDING"
    assert stored["local_self_correlation_gate_outcome"] == "PASS"


def test_learning_store_rejects_secret_material_for_platform_observation(db):
    with pytest.raises(ValueError, match="credential-like"):
        db.record_observation(
            subject_type="platform_state_at_submit",
            subject_key="platform_ambiguity_secret",
            claim="simulation_outcome",
            value={"password": "not-stored"},
            scope=SCOPE,
            evidence_group="secret",
            provenance=PROVENANCE,
            privacy_class="PRIVATE",
        )
    with pytest.raises(ValueError, match="SECRET"):
        db.record_observation(
            subject_type="platform_state_at_submit",
            subject_key="platform_ambiguity_secret2",
            claim="simulation_outcome",
            value=VALUE,
            scope=SCOPE,
            evidence_group="secret",
            provenance=PROVENANCE,
            privacy_class="SECRET",
        )
