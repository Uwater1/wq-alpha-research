"""Local research state store: ``research.db`` + simulation cache.

One SQLite file is the single source of truth for the pipeline:

    candidates        lifecycle + priority + metrics of one canonical research idea
    research_trials   permanent per-campaign ledger of every research decision
    simulations       reusable simulation cache, one row per canonical request
    submissions       submission queue state, leased like simulations
    submission_checks latest observed result per alpha/check (submit_checks cache)
    active_alphas     ACTIVE portfolio snapshot + correlation bookkeeping
    coordination_gates DB-backed semaphore slots for run-level gates
    events            append-only audit trail of every state transition

State machine:

    GENERATED -> VALIDATED -> QUEUED -> SIMULATING -> SIMULATED -> IS_PASS
    -> CORR_PASS -> SUBMISSION_READY -> SUBMITTING -> ACTIVE / REJECTED / RETRY

Submission rows have their own recovery contract:

    READY -POST-> SUBMITTING -ACTIVE-> ACTIVE | -chec-> CHECK_PENDING | -fail-> RETRY
    RETRY backs off and is claimable again until its attempt budget is spent (EXHAUSTED).
    An expired SUBMITTING lease returns to READY when the POST never left the process and
    to CHECK_PENDING when it did, so a retry always consults BRAIN before re-POSTing.
    A CHECK_PENDING row is claimed via `claim_reconcile` before BRAIN is queried, so
    overlapping runs cannot duplicate the same call and a still-PENDING row is re-checked
    at most once per reconcile TTL. Every `submit_checks` fetch is upserted into
    `submission_checks` for reuse by a later session.

``candidates`` and ``simulations`` are 1:1 on ``canonical_key`` by design:
``candidates`` answers "what should we work on and why", ``simulations`` answers
"has BRAIN already computed this exact request". A cache hit therefore replays
metrics without ever calling BRAIN.

Dedup policy before simulating:

    cached DONE            -> action "cache_hit"       (reuse, no BRAIN call)
    QUEUED / RUNNING       -> action "in_flight"       (another process owns it)
    REJECTED / ACTIVE      -> action "skipped_final"   (do not re-spend capacity)
    RETRY                  -> action "requeued"        (attempt again)
    otherwise              -> action "queued"

Everything is written inside short ``BEGIN IMMEDIATE`` transactions, so any
process can stop or restart without losing finished work and without two workers
claiming the same row. WAL mode keeps readers (``status``) from blocking writers.

Usage:
    from research_db import ResearchDB

    db = ResearchDB.open()                     # <repo root>/research.db
    outcome = db.queue_candidate("rank(close)", {"region": "USA"})
    claimed = db.claim_simulation(worker_id="batch-1", lease_seconds=1800)

CLI:
    ./.venv/bin/python scripts/research_db.py init
    ./.venv/bin/python scripts/research_db.py status
    ./.venv/bin/python scripts/research_db.py queue legacy/wq_brain/data/input.csv
    ./.venv/bin/python scripts/research_db.py cache --expression "rank(close)"
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import canonical  # noqa: E402  (scripts/ is on sys.path above)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = REPO_ROOT / "research.db"
DB_ENV_VAR = "WQ_RESEARCH_DB"

#: meta key holding the monotonic version of the local ACTIVE snapshot.
META_ACTIVE_SET_VERSION = "active_set_version"
#: meta key marking the one-time ledger backfill of candidates that predate research_trials.
META_TRIALS_BACKFILLED = "research_trials_backfilled"
#: meta key holding an *approved* per-finding severity policy (finding code -> severity).
#: Absent means every advisory finding stays a warning. Written only by an explicit
#: approval step (scripts/finding_calibration.py --approve), never automatically.
META_VALIDATION_SEVERITY_POLICY = "validation_severity_policy"

SCHEMA_VERSION = 10

# Columns added after the first release; `_ensure_columns` upgrades an existing file in
# place so a long-running research.db never has to be rebuilt by hand.
ADDED_COLUMNS: dict[str, tuple[str, ...]] = {
    "candidates": (
        "structural_json TEXT",
        "gate_reason TEXT",
        "campaign_id TEXT",
        "parent_ids_json TEXT",
        "mutation_parameters_json TEXT",
        "generator_version TEXT",
        "generation_reason TEXT",
        # local self-correlation bookkeeping (see scripts/correlation.py).
        "max_corr_alpha_id TEXT",
        "corr_checked_at TEXT",
        "active_set_version INTEGER",
        "corr_status TEXT",
        # Generator V3 provenance (P10). "candidates answers what should we work on and why",
        # so the queryable parts of the V3 plan live here; the full recipe/source profile is JSON.
        "generator_strategy TEXT",
        "generation_mode TEXT",
        "motif_id TEXT",
        "recipe_id TEXT",
        "recipe_index INTEGER",
        "grammar_skeleton_hash TEXT",
        "semantic_skeleton_hash TEXT",
        "source_profile_json TEXT",
        "generator_policy_version TEXT",
        "grammar_version TEXT",
    ),
    # The permanent ledger carries the full V3 decision record, including the screening
    # decision and its skip reason, so a proposal is auditable even when it never queued.
    "research_trials": (
        "generator_strategy TEXT",
        "generation_mode TEXT",
        "motif_id TEXT",
        "recipe_json TEXT",
        "recipe_index INTEGER",
        "grammar_skeleton_hash TEXT",
        "semantic_skeleton_hash TEXT",
        "source_profile_json TEXT",
        "decision TEXT",
        "skip_reason TEXT",
        "generator_policy_version TEXT",
        "grammar_version TEXT",
    ),
    # `post_attempted_at` is the write-ahead marker that separates "never POSTed"
    # from "POST outcome unknown" after a crash; `last_error` keeps the last reconcile note.
    # `last_reconciled_at` throttles repeat BRAIN queries for a row that is still PENDING.
    "submissions": ("post_attempted_at TEXT", "last_error TEXT", "last_reconciled_at TEXT"),
    "events": (
        "operation TEXT",
        "candidate_id INTEGER",
        "simulation_id TEXT",
        "submission_id INTEGER",
        "http_status INTEGER",
        "error_category TEXT",
        "retry_count INTEGER NOT NULL DEFAULT 0",
        "latency_ms REAL",
        "rate_limit_seconds REAL",
        "result_class TEXT",
    ),
}

#: Indexes that reference ADDED_COLUMNS, so they are created only after an existing database has
#: been upgraded in place (``_init_schema`` runs this list after ``_ensure_columns``).
V3_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_candidates_grammar ON candidates(grammar_skeleton_hash)",
    "CREATE INDEX IF NOT EXISTS idx_candidates_motif ON candidates(motif_id)",
    "CREATE INDEX IF NOT EXISTS idx_research_trials_motif ON research_trials(motif_id)",
)

# IS gates from SKILL.md Section 5, used only when BRAIN's own IS checks are absent.
IS_THRESHOLDS = {"sharpe": 1.25, "fitness": 1.1, "turnover_min": 0.01, "turnover_max": 0.20}

CANDIDATE_STATUSES: tuple[str, ...] = (
    "GENERATED",
    "VALIDATED",
    "QUEUED",
    "SIMULATING",
    "SIMULATED",
    "IS_PASS",
    "CORR_PASS",
    "SUBMISSION_READY",
    "SUBMITTING",
    "ACTIVE",
    "RETRY",
    "REJECTED",
)

#: Candidate statuses that mean the request passed local validation (and may have gone further).
VALIDATED_OR_BEYOND_STATUSES = frozenset({
    "VALIDATED", "QUEUED", "SIMULATING", "SIMULATED", "IS_PASS", "CORR_PASS",
    "SUBMISSION_READY", "SUBMITTING", "ACTIVE",
})
#: Candidate statuses that mean BRAIN actually computed the request.
SIMULATED_OR_BEYOND_STATUSES = frozenset({
    "SIMULATED", "IS_PASS", "CORR_PASS", "SUBMISSION_READY", "SUBMITTING", "ACTIVE",
})

# Allowed one-step transitions. Multi-step moves (SIMULATING -> IS_PASS through
# SIMULATED, for example) are resolved by RESEARCH_DB.transition_path().
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "GENERATED": frozenset({"VALIDATED", "REJECTED"}),
    "VALIDATED": frozenset({"QUEUED", "REJECTED"}),
    "QUEUED": frozenset({"SIMULATING", "SIMULATED", "RETRY", "REJECTED"}),
    # SIMULATING -> QUEUED covers a lease that was taken but never submitted (429/timeout).
    "SIMULATING": frozenset({"SIMULATED", "RETRY", "REJECTED", "QUEUED"}),
    "SIMULATED": frozenset({"IS_PASS", "REJECTED"}),
    "IS_PASS": frozenset({"CORR_PASS", "REJECTED"}),
    "CORR_PASS": frozenset({"SUBMISSION_READY", "REJECTED"}),
    "SUBMISSION_READY": frozenset({"SUBMITTING", "RETRY", "REJECTED"}),
    "SUBMITTING": frozenset({"ACTIVE", "REJECTED", "RETRY"}),
    "RETRY": frozenset({"QUEUED", "SUBMISSION_READY", "REJECTED"}),
    "ACTIVE": frozenset(),
    "REJECTED": frozenset(),
}

SIMULATION_STATUSES: tuple[str, ...] = ("QUEUED", "RUNNING", "DONE", "ERROR")

SUBMISSION_STATUSES: tuple[str, ...] = (
    "READY",
    "SUBMITTING",
    "CHECK_PENDING",
    "ACTIVE",
    "SELF_CORR_FAIL",
    "PLATFORM_REJECTED",
    "RETRY",
    "EXHAUSTED",
)

# Terminal submission states: an expired lease on these is not "recoverable work".
FINAL_SUBMISSION_STATUSES = frozenset({"ACTIVE", "SELF_CORR_FAIL", "PLATFORM_REJECTED", "EXHAUSTED"})

# Retry policy for the submission queue. Attempt N waits base * 2**(N-1) seconds
# (capped); once the attempt budget is spent the row becomes EXHAUSTED instead of looping.
DEFAULT_SUBMISSION_MAX_ATTEMPTS = 5
SUBMISSION_BACKOFF_BASE_SECONDS = 30.0
SUBMISSION_BACKOFF_MAX_SECONDS = 3600.0

# Reconciliation policy for CHECK_PENDING rows. A row BRAIN still reports PENDING is
# queried at most once per TTL; re-asking every run is what turns a slow check into a 429
# storm for the next batch. A TTL of 0 disables the throttle for a deliberate sweep.
DEFAULT_RECONCILE_TTL_SECONDS = 300.0
# A run-level gate slot is reclaimed after this long even if the process died without
# releasing it, so a crashed reconcile run cannot wedge the gate forever.
DEFAULT_GATE_LEASE_SECONDS = 900.0

# Knowledge and tracked-skill privacy/lifecycle vocabulary. Privacy is ordered from
# publishable to most sensitive; PUBLIC/SANITIZED are the only classes allowed into
# tracked skill text by the skill manager.
PRIVACY_CLASSES = frozenset({"PUBLIC", "SANITIZED", "PRIVATE", "SECRET"})
PRIVACY_RANK = {"PUBLIC": 0, "SANITIZED": 1, "PRIVATE": 2, "SECRET": 3}
KNOWLEDGE_RULE_STATES = frozenset({"proposed", "active", "weakened", "retired", "rejected", "pinned"})
KNOWLEDGE_OBSERVATION_STATES = frozenset({"active", "superseded", "retracted"})

# These markers are deliberately conservative. The store must refuse credentials even
# when a caller labels them PRIVATE: learning is not a secret vault.
_SECRET_MARKER_RE = re.compile(
    r"(?i)(wq[_-]?brain[_-]?(?:username|password)|credential\.(?:txt|key)|password\s*=|secret\s*=|authorization\s*:)"
)

# A terminal submission row never moves again (except by explicit operator enqueue, which
# opens a fresh row); every other transition is allowed. This is the explicit READY/RETRY
# rule the pipeline used to leave to manual re-enqueue.
def submission_transition_allowed(current: str, target: str) -> bool:
    if current not in SUBMISSION_STATUSES or target not in SUBMISSION_STATUSES:
        return False
    if current in FINAL_SUBMISSION_STATUSES:
        return target == current
    return True


def submission_retry_delay(attempt: int, *, base: float = SUBMISSION_BACKOFF_BASE_SECONDS,
                           maximum: float = SUBMISSION_BACKOFF_MAX_SECONDS) -> float:
    """Exponential backoff for submission retries; ``attempt`` is 1-based."""
    return min(base * (2 ** max(int(attempt) - 1, 0)), maximum)

# Maps a submission verdict onto the candidate lifecycle. ``EXHAUSTED`` parks the
# candidate back at SUBMISSION_READY so a spent retry budget is visible and recoverable
# (re-enqueue it, or leave it) instead of requiring a manual research.db edit.
SUBMISSION_TO_CANDIDATE_STATUS: dict[str, str] = {
    "ACTIVE": "ACTIVE",
    "SELF_CORR_FAIL": "REJECTED",
    "PLATFORM_REJECTED": "REJECTED",
    "RETRY": "RETRY",
    "READY": "SUBMISSION_READY",
    "CHECK_PENDING": "SUBMITTING",
    "EXHAUSTED": "SUBMISSION_READY",
}

# CSV columns that describe simulation settings (mirrors batch_simulate.build_settings).
SETTINGS_COLUMNS: tuple[str, ...] = (
    "instrumentType",
    "region",
    "universe",
    "delay",
    "decay",
    "neutralization",
    "truncation",
    "pasteurization",
    "unitHandling",
    "nanHandling",
    "language",
)

#: Scope-aware field coverage. The primary key deliberately includes ``scope_hash`` so
#: USA/TOP3000/delay=1 evidence can never be pooled with another region/universe/delay.
#: Kept as a module constant because the migration in `_migrate_field_coverage` has to
#: rebuild a pre-scope table with exactly this definition.
FIELD_COVERAGE_DDL = """
    CREATE TABLE IF NOT EXISTS field_coverage (
        field_id       TEXT NOT NULL,
        dataset        TEXT NOT NULL,
        category       TEXT,
        field_type     TEXT,
        catalog_version TEXT NOT NULL,
        scope_hash     TEXT NOT NULL,
        scope_json     TEXT NOT NULL,
        cataloged      INTEGER NOT NULL DEFAULT 1,
        validated      INTEGER NOT NULL DEFAULT 0,
        simulated      INTEGER NOT NULL DEFAULT 0,
        is_pass        INTEGER NOT NULL DEFAULT 0,
        corr_pass      INTEGER NOT NULL DEFAULT 0,
        submitted      INTEGER NOT NULL DEFAULT 0,
        active         INTEGER NOT NULL DEFAULT 0,
        rejected       INTEGER NOT NULL DEFAULT 0,
        attempts       INTEGER NOT NULL DEFAULT 0,
        median_sharpe  REAL,
        median_fitness REAL,
        median_turnover REAL,
        failure_reasons_json TEXT NOT NULL,
        last_tested_at TEXT,
        PRIMARY KEY(field_id, catalog_version, scope_hash)
    )
    """

SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS candidates (
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        canonical_key         TEXT NOT NULL UNIQUE,
        expression            TEXT NOT NULL,
        normalized_expression TEXT NOT NULL,
        expression_hash       TEXT NOT NULL,
        settings_hash         TEXT NOT NULL,
        settings_json         TEXT NOT NULL,
        skeleton_hash         TEXT,
        status                TEXT NOT NULL,
        priority              REAL NOT NULL DEFAULT 0,
        expected_quality      REAL,
        novelty_score         REAL,
        failure_risk          REAL,
        structural_json       TEXT,
        gate_reason           TEXT,
        signal_family         TEXT,
        source                TEXT,
        parent_id             INTEGER REFERENCES candidates(id),
        generation            INTEGER NOT NULL DEFAULT 0,
        mutation_type         TEXT,
        campaign_id           TEXT,
        parent_ids_json       TEXT,
        mutation_parameters_json TEXT,
        generator_version     TEXT,
        generation_reason     TEXT,
        generator_strategy    TEXT,
        generation_mode       TEXT,
        motif_id              TEXT,
        recipe_id             TEXT,
        recipe_index          INTEGER,
        grammar_skeleton_hash TEXT,
        semantic_skeleton_hash TEXT,
        source_profile_json   TEXT,
        generator_policy_version TEXT,
        grammar_version       TEXT,
        near_duplicate_of     INTEGER REFERENCES candidates(id),
        brain_alpha_id        TEXT,
        simulation_id         TEXT,
        sharpe                REAL,
        fitness               REAL,
        turnover              REAL,
        drawdown              REAL,
        self_corr             REAL,
        is_pass               INTEGER,
        failure_reason        TEXT,
        attempt_count         INTEGER NOT NULL DEFAULT 0,
        next_attempt_at       TEXT,
        worker_id             TEXT,
        lease_until           TEXT,
        created_at            TEXT NOT NULL,
        updated_at            TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_candidates_queue ON candidates(status, priority DESC, id)",
    "CREATE INDEX IF NOT EXISTS idx_candidates_skeleton ON candidates(skeleton_hash)",
    "CREATE INDEX IF NOT EXISTS idx_candidates_brain_alpha ON candidates(brain_alpha_id)",
    # NOTE: the V3 indexes on candidates(grammar_skeleton_hash/motif_id) and
    # research_trials(motif_id) are created in _init_schema *after* _ensure_columns, because an
    # existing research.db predates those columns and CREATE INDEX would fail on it.
    """
    CREATE TABLE IF NOT EXISTS simulations (
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        canonical_key         TEXT NOT NULL UNIQUE,
        candidate_id          INTEGER REFERENCES candidates(id),
        expression            TEXT NOT NULL,
        normalized_expression TEXT NOT NULL,
        settings_json         TEXT NOT NULL,
        status                TEXT NOT NULL,
        brain_alpha_id        TEXT,
        simulation_id         TEXT,
        sharpe                REAL,
        fitness               REAL,
        turnover              REAL,
        drawdown              REAL,
        is_pass               INTEGER,
        checks_json           TEXT,
        error                 TEXT,
        attempts              INTEGER NOT NULL DEFAULT 0,
        worker_id             TEXT,
        created_at            TEXT NOT NULL,
        updated_at            TEXT NOT NULL,
        completed_at          TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_simulations_status ON simulations(status)",
    """
    CREATE TABLE IF NOT EXISTS submissions (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        candidate_id     INTEGER NOT NULL REFERENCES candidates(id),
        brain_alpha_id   TEXT,
        status           TEXT NOT NULL,
        priority         REAL NOT NULL DEFAULT 0,
        attempt          INTEGER NOT NULL DEFAULT 0,
        max_corr         REAL,
        max_corr_alpha_id TEXT,
        worker_id        TEXT,
        lease_until      TEXT,
        next_attempt_at  TEXT,
        message          TEXT,
        post_attempted_at TEXT,
        last_error       TEXT,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_submissions_queue ON submissions(status, priority DESC, id)",
    # Latest observed result per (alpha, check). Upserted on every `submit_checks` fetch so
    # a later session can settle or skip a row from cached evidence instead of re-querying
    # BRAIN for the same alpha.
    """
    CREATE TABLE IF NOT EXISTS submission_checks (
        brain_alpha_id TEXT NOT NULL,
        name           TEXT NOT NULL,
        submission_id  INTEGER,
        candidate_id   INTEGER,
        result         TEXT,
        value          REAL,
        limit_value    REAL,
        payload_json   TEXT NOT NULL,
        fetched_at     TEXT NOT NULL,
        PRIMARY KEY(brain_alpha_id, name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_submission_checks_submission ON submission_checks(submission_id)",
    """
    CREATE TABLE IF NOT EXISTS coordination_gates (
        gate_name   TEXT NOT NULL,
        owner       TEXT NOT NULL,
        acquired_at TEXT NOT NULL,
        expires_at  TEXT NOT NULL,
        PRIMARY KEY(gate_name, owner)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS active_alphas (
        brain_alpha_id  TEXT PRIMARY KEY,
        canonical_key   TEXT,
        expression_hash TEXT,
        settings_hash   TEXT,
        sharpe          REAL,
        fitness         REAL,
        turnover        REAL,
        corr_checked_at TEXT,
        pnl_ref         TEXT,
        first_seen_at   TEXT NOT NULL,
        last_seen_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS active_pnl (
        brain_alpha_id TEXT PRIMARY KEY,
        dates_json     TEXT NOT NULL,
        values_json    TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    # Per-structure search budget + lineage evidence for the staged funnel.
    """
    CREATE TABLE IF NOT EXISTS structure_budget (
        skeleton_hash TEXT PRIMARY KEY,
        family        TEXT,
        attempts      INTEGER NOT NULL DEFAULT 0,
        passes        INTEGER NOT NULL DEFAULT 0,
        variants      INTEGER NOT NULL DEFAULT 0,
        budget        INTEGER NOT NULL DEFAULT 0,
        status        TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at          TEXT NOT NULL,
        entity              TEXT NOT NULL,
        entity_id           TEXT,
        event               TEXT NOT NULL,
        from_status         TEXT,
        to_status           TEXT,
        operation           TEXT,
        candidate_id        INTEGER,
        simulation_id       TEXT,
        submission_id       INTEGER,
        http_status         INTEGER,
        error_category      TEXT,
        retry_count         INTEGER NOT NULL DEFAULT 0,
        latency_ms          REAL,
        rate_limit_seconds  REAL,
        result_class        TEXT,
        payload_json        TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity, entity_id)",
    """
    CREATE TABLE IF NOT EXISTS knowledge_observations (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        subject_type       TEXT NOT NULL,
        subject_key        TEXT NOT NULL,
        claim              TEXT NOT NULL,
        value_json         TEXT NOT NULL,
        scope_json         TEXT NOT NULL,
        evidence_group     TEXT NOT NULL,
        provenance_json    TEXT NOT NULL,
        source_event_id    INTEGER,
        candidate_id       INTEGER,
        simulation_id      TEXT,
        submission_id      INTEGER,
        privacy_class      TEXT NOT NULL,
        lifecycle_state    TEXT NOT NULL,
        created_at         TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_knowledge_observations_subject ON knowledge_observations(subject_type, subject_key)",
    "CREATE INDEX IF NOT EXISTS idx_knowledge_observations_claim ON knowledge_observations(claim, privacy_class)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_observations_event ON knowledge_observations(source_event_id) WHERE source_event_id IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS knowledge_rules (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_key            TEXT NOT NULL UNIQUE,
        title               TEXT NOT NULL,
        body                TEXT NOT NULL,
        scope_json          TEXT NOT NULL,
        state               TEXT NOT NULL,
        support_count       INTEGER NOT NULL DEFAULT 0,
        contradiction_count INTEGER NOT NULL DEFAULT 0,
        provenance_json     TEXT NOT NULL,
        evaluation_json     TEXT,
        privacy_class       TEXT NOT NULL,
        owner               TEXT NOT NULL DEFAULT 'agent',
        pinned              INTEGER NOT NULL DEFAULT 0,
        version             INTEGER NOT NULL DEFAULT 1,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_knowledge_rules_state ON knowledge_rules(state, updated_at)",
    """
    CREATE TABLE IF NOT EXISTS knowledge_rule_evidence (
        rule_id           INTEGER NOT NULL REFERENCES knowledge_rules(id) ON DELETE CASCADE,
        observation_id    INTEGER NOT NULL REFERENCES knowledge_observations(id) ON DELETE CASCADE,
        polarity          TEXT NOT NULL,
        independence_group TEXT NOT NULL,
        created_at        TEXT NOT NULL,
        PRIMARY KEY(rule_id, observation_id, polarity)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS knowledge_aggregates (
        aggregate_key TEXT PRIMARY KEY,
        subject_type  TEXT NOT NULL,
        subject_key   TEXT NOT NULL,
        scope_json    TEXT NOT NULL,
        metrics_json  TEXT NOT NULL,
        sample_count  INTEGER NOT NULL DEFAULT 0,
        privacy_class TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_mutations (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        operation      TEXT NOT NULL,
        actor          TEXT NOT NULL,
        expected_sha   TEXT,
        before_sha     TEXT NOT NULL,
        after_sha      TEXT NOT NULL,
        backup_sha     TEXT NOT NULL,
        backup_path    TEXT NOT NULL,
        rule_id        INTEGER,
        privacy_class  TEXT NOT NULL,
        version        INTEGER NOT NULL,
        result         TEXT NOT NULL,
        created_at     TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_skill_mutations_created ON skill_mutations(created_at)",
    """
    CREATE TABLE IF NOT EXISTS archive_cells (
        cell_key       TEXT PRIMARY KEY,
        dimensions_json TEXT NOT NULL,
        elite_candidate_id INTEGER REFERENCES candidates(id),
        elite_score     REAL NOT NULL,
        member_count    INTEGER NOT NULL DEFAULT 0,
        updated_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_archive_elite ON archive_cells(elite_score DESC)",
    """
    CREATE TABLE IF NOT EXISTS research_trials (
        id                        INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id               TEXT,
        candidate_id              INTEGER REFERENCES candidates(id),
        creation_order            INTEGER NOT NULL DEFAULT 0,
        parent_ids_json           TEXT,
        generation                INTEGER NOT NULL DEFAULT 0,
        mutation_type             TEXT,
        mutation_parameters_json  TEXT,
        generator_version         TEXT,
        reason                    TEXT,
        validation_result         TEXT,
        signal_family             TEXT,
        is_duplicate              INTEGER NOT NULL DEFAULT 0,
        scope_json                TEXT,
        field_catalog_version     TEXT,
        operator_catalog_version  TEXT,
        provenance_json           TEXT,
        generator_strategy        TEXT,
        generation_mode           TEXT,
        motif_id                  TEXT,
        recipe_json               TEXT,
        recipe_index               INTEGER,
        grammar_skeleton_hash     TEXT,
        semantic_skeleton_hash    TEXT,
        source_profile_json       TEXT,
        decision                  TEXT,
        skip_reason               TEXT,
        generator_policy_version  TEXT,
        grammar_version           TEXT,
        created_at                TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_research_trials_campaign ON research_trials(campaign_id, creation_order, id)",
    "CREATE INDEX IF NOT EXISTS idx_research_trials_candidate ON research_trials(candidate_id)",
    # Adaptive motif/mutation allocation evidence (P9). Populated by refresh_generation_stats.
    """
    CREATE TABLE IF NOT EXISTS motif_stats (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        scope_hash         TEXT NOT NULL,
        generator_version  TEXT NOT NULL,
        generation_mode    TEXT NOT NULL,
        motif_id           TEXT NOT NULL,
        mutation_operation TEXT NOT NULL DEFAULT '',
        mutation_type      TEXT NOT NULL DEFAULT '',
        source_family      TEXT NOT NULL DEFAULT '',
        target_family      TEXT NOT NULL DEFAULT '',
        attempts           INTEGER NOT NULL DEFAULT 0,
        validated          INTEGER NOT NULL DEFAULT 0,
        simulated          INTEGER NOT NULL DEFAULT 0,
        is_pass            INTEGER NOT NULL DEFAULT 0,
        corr_pass          INTEGER NOT NULL DEFAULT 0,
        active             INTEGER NOT NULL DEFAULT 0,
        updated_at         TEXT NOT NULL,
        UNIQUE(scope_hash, generator_version, generation_mode, motif_id, mutation_operation, mutation_type, source_family, target_family)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_motif_stats_key ON motif_stats(scope_hash, generator_version, motif_id)",
    """
    CREATE TABLE IF NOT EXISTS generation_operator_stats (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        scope_hash         TEXT NOT NULL,
        generator_version  TEXT NOT NULL,
        generation_mode    TEXT NOT NULL,
        motif_id           TEXT NOT NULL DEFAULT '',
        mutation_operation TEXT NOT NULL,
        mutation_type      TEXT NOT NULL DEFAULT '',
        source_family      TEXT NOT NULL DEFAULT '',
        target_family      TEXT NOT NULL DEFAULT '',
        attempts           INTEGER NOT NULL DEFAULT 0,
        validated          INTEGER NOT NULL DEFAULT 0,
        simulated          INTEGER NOT NULL DEFAULT 0,
        is_pass            INTEGER NOT NULL DEFAULT 0,
        corr_pass          INTEGER NOT NULL DEFAULT 0,
        active             INTEGER NOT NULL DEFAULT 0,
        updated_at         TEXT NOT NULL,
        UNIQUE(scope_hash, generator_version, generation_mode, motif_id, mutation_operation, mutation_type, source_family, target_family)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_generation_operator_stats_key ON generation_operator_stats(scope_hash, generator_version)",
    """
    CREATE TABLE IF NOT EXISTS family_allocations (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        allocation_key TEXT NOT NULL,
        family         TEXT NOT NULL,
        budget         INTEGER NOT NULL,
        exploration    INTEGER NOT NULL DEFAULT 0,
        reward_version TEXT NOT NULL,
        alpha          REAL NOT NULL,
        beta           REAL NOT NULL,
        seed           INTEGER NOT NULL,
        created_at     TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_family_allocations_key ON family_allocations(allocation_key, id)",
    """
    CREATE TABLE IF NOT EXISTS robustness_reports (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id    TEXT,
        candidate_id   INTEGER,
        report_type    TEXT NOT NULL,
        metrics_json   TEXT NOT NULL,
        trial_count    INTEGER NOT NULL,
        independence_count INTEGER NOT NULL,
        created_at     TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_robustness_campaign ON robustness_reports(campaign_id, created_at)",
    # Measured evidence for the advisory screening rules, and offline policy benchmarks.
    """
    CREATE TABLE IF NOT EXISTS finding_calibrations (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        calibration_version TEXT NOT NULL,
        as_of               TEXT,
        scope_json          TEXT,
        observations        INTEGER NOT NULL DEFAULT 0,
        rejected            INTEGER NOT NULL DEFAULT 0,
        policy_json         TEXT NOT NULL,
        report_json         TEXT NOT NULL,
        created_at          TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_finding_calibrations_created ON finding_calibrations(created_at)",
    """
    CREATE TABLE IF NOT EXISTS policy_replay_runs (
        id                     INTEGER PRIMARY KEY AUTOINCREMENT,
        comparison_id          TEXT,
        policy_name            TEXT NOT NULL,
        policy_version         TEXT NOT NULL,
        parameters_json        TEXT NOT NULL,
        training_cutoff        TEXT,
        evaluation_window_json TEXT,
        corpus_size            INTEGER NOT NULL,
        simulation_budget      INTEGER NOT NULL,
        seed                   INTEGER NOT NULL,
        is_baseline            INTEGER NOT NULL DEFAULT 0,
        metrics_json           TEXT NOT NULL,
        created_at             TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_policy_replay_comparison ON policy_replay_runs(comparison_id, id)",
    FIELD_COVERAGE_DDL,
    """
    CREATE TABLE IF NOT EXISTS operator_compatibility (
        operator_name  TEXT NOT NULL,
        catalog_version TEXT NOT NULL,
        input_type      TEXT,
        output_type     TEXT,
        requires_group INTEGER NOT NULL DEFAULT 0,
        requires_vector INTEGER NOT NULL DEFAULT 0,
        min_args       INTEGER,
        max_args       INTEGER,
        source_json     TEXT NOT NULL,
        PRIMARY KEY(operator_name, catalog_version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_operator_compatibility_name ON operator_compatibility(operator_name)",
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def now_iso() -> str:
    """UTC timestamp; fixed width so lease comparisons can use string ordering."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def plus_seconds_iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def is_expired(timestamp: str | None, reference: str | None = None) -> bool:
    """True when a lease/deadline timestamp is missing or in the past."""
    if not timestamp:
        return True
    return timestamp <= (reference or now_iso())


def _structural_payload(report: Any) -> str | None:
    """Structural features + validation warnings for the row."""
    if report is None:
        return None
    return json.dumps(report.as_dict(), sort_keys=True, default=str)


def _scopes_compatible(rule_scope: Mapping[str, Any], obs_scope: Mapping[str, Any]) -> bool:
    """Every scope dimension present on both sides must agree.

    A generic (missing) dimension is allowed; an explicit conflict (e.g. rule
    USA/TOP3000 vs observation CHN) rejects the attachment so one universe
    cannot silently support another's rule.
    """
    for key, rule_value in rule_scope.items():
        if key in obs_scope and obs_scope[key] is not None and rule_value is not None:
            if str(obs_scope[key]) != str(rule_value):
                return False
    return True


REPLAYABLE_CANDIDATE_FIELDS = frozenset({
    "status", "is_pass", "sharpe", "fitness", "turnover", "self_corr",
    "signal_family", "generation", "attempt_count", "expected_quality",
    "novelty_score", "failure_risk", "mutation_type",
})
REPLAY_CONDITION_OPS = frozenset({
    "eq", "ne", "lt", "lte", "gt", "gte", "in", "not_in", "abs_lt", "abs_lte",
})


def _replay_condition_matches(row: Mapping[str, Any], condition: Mapping[str, Any]) -> bool:
    """Evaluate one declarative candidate-filter condition for historical replay."""
    field = str(condition.get("field") or "")
    op = str(condition.get("op") or "")
    if field not in REPLAYABLE_CANDIDATE_FIELDS:
        raise ValueError(f"unsupported replay field: {field}")
    if op not in REPLAY_CONDITION_OPS:
        raise ValueError(f"unsupported replay operator: {op}")
    actual = row.get(field)
    expected = condition.get("value")
    if op in {"in", "not_in"}:
        if not isinstance(expected, (list, tuple, set)):
            raise ValueError(f"replay operator {op} requires a list value")
        matched = actual in expected
        return matched if op == "in" else not matched
    if op in {"eq", "ne"}:
        matched = actual == expected
        return matched if op == "eq" else not matched
    if actual is None or expected is None:
        return False
    try:
        left = float(actual)
        right = float(expected)
    except (TypeError, ValueError):
        return False
    if op == "lt":
        return left < right
    if op == "lte":
        return left <= right
    if op == "gt":
        return left > right
    if op == "gte":
        return left >= right
    if op == "abs_lt":
        return abs(left) < right
    if op == "abs_lte":
        return abs(left) <= right
    return False


def _replay_metrics(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compact quality/waste/diversity/turnover/correlation metrics for replay."""
    items = list(rows)
    count = len(items)
    passes = sum(1 for row in items if bool(row.get("is_pass")))
    families = {str(row.get("signal_family")) for row in items if row.get("signal_family")}

    def mean_of(field: str, *, absolute: bool = False) -> float | None:
        values: list[float] = []
        for row in items:
            value = row.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(abs(float(value)) if absolute else float(value))
        return round(sum(values) / len(values), 6) if values else None

    pass_rate = passes / count if count else 0.0
    return {
        "count": count,
        "passes": passes,
        "pass_rate": round(pass_rate, 6),
        "wasted_rate": round(1.0 - pass_rate, 6) if count else None,
        "distinct_families": len(families),
        "diversity_ratio": round(len(families) / count, 6) if count else 0.0,
        "mean_sharpe": mean_of("sharpe"),
        "mean_fitness": mean_of("fitness"),
        "mean_turnover": mean_of("turnover"),
        "mean_abs_corr": mean_of("self_corr", absolute=True),
    }


def settings_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Build canonical settings from a CSV row (blank/absent cells fall back to defaults)."""
    return canonical.normalize_settings({column: row[column] for column in SETTINGS_COLUMNS if column in row})


def candidate_settings(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalized settings of a stored candidate, read from ``settings_json``.

    A candidate row carries no per-setting columns, so `settings_from_row` would silently
    return defaults and give a non-default request the wrong canonical identity.
    """
    raw = row.get("settings_json")
    if not raw:
        return canonical.normalize_settings(None)
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return canonical.normalize_settings(None)
    return canonical.normalize_settings(parsed if isinstance(parsed, Mapping) else None)


def transition_path(current: str, target: str, max_depth: int = 3) -> list[str] | None:
    """Shortest allowed status path from current to target (excluding current), or None."""
    if current == target:
        return []
    frontier: list[tuple[str, list[str]]] = [(current, [])]
    seen = {current}
    for _ in range(max_depth):
        next_frontier: list[tuple[str, list[str]]] = []
        for status, path in frontier:
            for candidate in sorted(ALLOWED_TRANSITIONS.get(status, frozenset())):
                if candidate == target:
                    return path + [candidate]
                if candidate not in seen:
                    seen.add(candidate)
                    next_frontier.append((candidate, path + [candidate]))
        frontier = next_frontier
        if not frontier:
            break
    return None


def is_gate(
    metrics: Mapping[str, Any],
    checks: Iterable[Mapping[str, Any]] | None = None,
    thresholds: Mapping[str, float] | None = None,
) -> tuple[bool, str]:
    """IS gate: BRAIN's own check results when available, otherwise local thresholds.

    ``turnover`` is a fraction (0.05 = 5%), matching BRAIN's IS payload.
    """
    limits = {**IS_THRESHOLDS, **(thresholds or {})}
    check_list = [c for c in (checks or []) if isinstance(c, Mapping)]
    failed = [str(c.get("name")) for c in check_list if str(c.get("result", "")).upper() == "FAIL"]
    if failed:
        return False, "IS check failed: " + ",".join(sorted(failed))
    if check_list:
        return True, ""

    sharpe = metrics.get("sharpe")
    fitness = metrics.get("fitness")
    turnover = metrics.get("turnover")
    reasons: list[str] = []
    if not isinstance(sharpe, (int, float)) or sharpe < limits["sharpe"]:
        reasons.append(f"sharpe<{limits['sharpe']}")
    if not isinstance(fitness, (int, float)) or fitness < limits["fitness"]:
        reasons.append(f"fitness<{limits['fitness']}")
    if not isinstance(turnover, (int, float)):
        reasons.append("turnover missing")
    elif not (limits["turnover_min"] <= turnover <= limits["turnover_max"]):
        reasons.append(f"turnover outside {limits['turnover_min']}-{limits['turnover_max']}")
    return (not reasons), "; ".join(reasons)


@dataclass
class QueueOutcome:
    """Result of asking the store whether a candidate still needs BRAIN capacity."""

    action: str  # cache_hit | in_flight | skipped_final | rejected_invalid | queued | requeued
    canonical_key: str
    candidate_id: int | None = None
    status: str | None = None
    cached: dict[str, Any] | None = None
    issues: list[str] = field(default_factory=list)

    @property
    def needs_simulation(self) -> bool:
        return self.action in ("queued", "requeued")


@dataclass
class StatusReport:
    """Aggregated counters for the observability CLI (Priority 3)."""

    candidates: dict[str, int] = field(default_factory=dict)
    simulations: dict[str, int] = field(default_factory=dict)
    submissions: dict[str, int] = field(default_factory=dict)
    cache_hits: int = 0
    active_alphas: int = 0
    events: int = 0
    generated_per_hour: float = 0.0
    validated_per_hour: float = 0.0
    simulated_per_hour: float = 0.0
    cache_hit_rate: float = 0.0
    simulation_success_rate: float = 0.0
    is_pass_rate: float = 0.0
    correlation_pass_rate: float = 0.0
    submission_success_rate: float = 0.0
    active_alphas_per_week: float = 0.0
    simulations_per_is_pass: float | None = None
    simulations_per_active_alpha: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "candidates": self.candidates,
            "simulations": self.simulations,
            "submissions": self.submissions,
            "cache_hits": self.cache_hits,
            "active_alphas": self.active_alphas,
            "events": self.events,
            "generated_per_hour": self.generated_per_hour,
            "validated_per_hour": self.validated_per_hour,
            "simulated_per_hour": self.simulated_per_hour,
            "cache_hit_rate": self.cache_hit_rate,
            "simulation_success_rate": self.simulation_success_rate,
            "is_pass_rate": self.is_pass_rate,
            "correlation_pass_rate": self.correlation_pass_rate,
            "submission_success_rate": self.submission_success_rate,
            "active_alphas_per_week": self.active_alphas_per_week,
            "simulations_per_is_pass": self.simulations_per_is_pass,
            "simulations_per_active_alpha": self.simulations_per_active_alpha,
        }


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class ResearchDB:
    """Thin, explicit SQLite wrapper — one connection per process."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH, *, timeout: float = 30.0) -> None:
        self.path = Path(path)
        self._conn = sqlite3.connect(str(self.path), timeout=timeout, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def open(cls, path: str | Path | None = None) -> "ResearchDB":
        """Open (creating if needed) the store; ``WQ_RESEARCH_DB`` overrides the default."""
        return cls(resolve_db_path(path))

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "ResearchDB":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _init_schema(self) -> None:
        with self._tx() as conn:
            self._migrate_generation_stats(conn)
            for statement in SCHEMA:
                conn.execute(statement)
            self._ensure_columns(conn)
            # Generator V3 provenance indexes (P10). They reference ADDED_COLUMNS, so they can
            # only be created once an older candidates/research_trials table has been upgraded.
            for statement in V3_INDEXES:
                conn.execute(statement)
            # Scope is part of the coverage identity; upgrade a pre-scope table before any
            # index references the new column.
            self._migrate_field_coverage(conn)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_field_coverage_dataset "
                "ON field_coverage(dataset, catalog_version, scope_hash)"
            )
            self._backfill_trials(conn)
            # This index references columns added by ADDED_COLUMNS; create it only after
            # upgrading an older events table in place.
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_operation ON events(operation, created_at)")
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_rules_fts USING fts5("
                    "rule_id UNINDEXED, rule_key, title, body, scope, state, privacy_class)"
                )
                conn.execute(
                    "INSERT INTO knowledge_rules_fts(rule_id, rule_key, title, body, scope, state, privacy_class) "
                    "SELECT r.id, r.rule_key, r.title, r.body, r.scope_json, r.state, r.privacy_class "
                    "FROM knowledge_rules r WHERE NOT EXISTS "
                    "(SELECT 1 FROM knowledge_rules_fts f WHERE f.rule_id=r.id)"
                )
                fts5 = "available"
            except sqlite3.OperationalError:
                # SQLite builds without FTS5 still get the structured/LIKE fallback; the
                # capability is explicit so an agent can report degraded retrieval.
                fts5 = "unavailable"
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('knowledge_fts5', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (fts5,),
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def _ensure_columns(self, conn: sqlite3.Connection) -> None:
        """Add columns a newer schema expects, so an existing research.db keeps working."""
        for table, definitions in ADDED_COLUMNS.items():
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not existing:
                continue
            for definition in definitions:
                column = definition.split()[0]
                if column not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")

    def _migrate_generation_stats(self, conn: sqlite3.Connection) -> None:
        """Rebuild the derived generation-stats aggregates for the corrected P9.2 key.

        The old key conflated the concrete edit with the broad repair class and wrote the
        child family on both sides. These tables are derived entirely from
        ``research_trials`` and recomputed in full by ``refresh_generation_stats``, so an
        existing file drops the stale aggregates and rebuilds them from the ledger on the
        next refresh. The ledger itself is never rewritten.
        """
        for table in ("motif_stats", "generation_operator_stats"):
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if existing and "mutation_type" not in existing:
                conn.execute(f"DROP TABLE {table}")

    def _migrate_field_coverage(self, conn: sqlite3.Connection) -> None:
        """Rebuild a pre-scope ``field_coverage`` table so scope is part of its identity.

        The old primary key was ``(field_id, catalog_version)``; SQLite cannot alter a
        primary key, so the rows are copied across with a normalized scope hash. Rows
        written before this migration were USA/TOP3000/delay=1 by construction.
        """
        info = conn.execute("PRAGMA table_info(field_coverage)").fetchall()
        if not info:
            return
        primary_key = {row["name"] for row in info if row["pk"]}
        if "scope_hash" in primary_key:
            return
        conn.execute("ALTER TABLE field_coverage RENAME TO field_coverage_legacy")
        conn.execute(FIELD_COVERAGE_DDL)
        legacy_columns = {row["name"] for row in conn.execute("PRAGMA table_info(field_coverage_legacy)")}
        scope_json = "scope_json" if "scope_json" in legacy_columns else "'{}'"
        # Pre-scope rows were hard-coded USA/TOP3000/delay=1, so they migrate into that
        # scope instead of being discarded.
        conn.execute(
            f"""
            INSERT OR REPLACE INTO field_coverage(
                field_id, dataset, category, field_type, catalog_version, scope_hash, scope_json,
                cataloged, validated, simulated, is_pass, corr_pass, submitted, active, rejected,
                attempts, median_sharpe, median_fitness, median_turnover, failure_reasons_json, last_tested_at)
            SELECT field_id, dataset, category, field_type, catalog_version, ?, {scope_json},
                cataloged, validated, simulated, is_pass, corr_pass, submitted, active, rejected,
                attempts, median_sharpe, median_fitness, median_turnover, failure_reasons_json, last_tested_at
            FROM field_coverage_legacy
            """,
            (canonical.scope_hash(),),
        )
        conn.execute("DROP TABLE field_coverage_legacy")
        # The renamed table keeps its indexes; recreate the one this schema defines.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_field_coverage_dataset "
            "ON field_coverage(dataset, catalog_version, scope_hash)"
        )

    def _backfill_trials(self, conn: sqlite3.Connection) -> int:
        """One-time ledger backfill for candidates created before the trial ledger existed.

        Without this, an existing research.db would report zero trials next to its real
        candidate history and robustness accounting would silently lose every past attempt.
        A backfilled row is marked as such; canonical duplicates that predate the ledger
        cannot be reconstructed, but no surviving candidate is dropped.
        """
        existing = conn.execute(
            "SELECT value FROM meta WHERE key=?", (META_TRIALS_BACKFILLED,)
        ).fetchone()
        if existing is not None:
            return 0
        rows = conn.execute("SELECT * FROM candidates ORDER BY id").fetchall()
        written = 0
        for row in rows:
            try:
                settings = json.loads(str(row["settings_json"] or "{}"))
            except ValueError:
                settings = {}
            parent_ids: list[int] = []
            try:
                parsed = json.loads(str(row["parent_ids_json"] or "[]"))
                parent_ids = [int(value) for value in parsed]
            except (TypeError, ValueError):
                parent_ids = []
            try:
                parameters = json.loads(str(row["mutation_parameters_json"] or "{}"))
            except ValueError:
                parameters = {}
            status = str(row["status"] or "")
            # Only a static screening refusal is a validation reject. A candidate that was
            # rejected after simulating is an IS/correlation failure, and labelling it as a
            # validation reject would misreport the campaign funnel.
            static_reject = status == "REJECTED" and str(row["failure_reason"] or "").startswith("validation:")
            self._record_trial(
                conn,
                candidate_id=int(row["id"]),
                validation_result="rejected_invalid" if static_reject else "backfilled",
                is_duplicate=False,
                timestamp=str(row["created_at"] or now_iso()),
                campaign_id=row["campaign_id"],
                parent_ids=parent_ids,
                generation=int(row["generation"] or 0),
                mutation_type=row["mutation_type"],
                mutation_parameters=parameters if isinstance(parameters, Mapping) else {},
                generator_version=row["generator_version"],
                reason=row["generation_reason"],
                signal_family=row["signal_family"],
                scope=canonical.scope_from_settings(settings if isinstance(settings, Mapping) else {}),
                provenance={"backfilled": True},
            )
            written += 1
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (META_TRIALS_BACKFILLED, "1"),
        )
        return written

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """IMMEDIATE transaction: serializes writers across processes (WAL readers stay open)."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # -- events ------------------------------------------------------------

    def log_event(
        self,
        entity: str,
        entity_id: Any,
        event: str,
        *,
        from_status: str | None = None,
        to_status: str | None = None,
        operation: str | None = None,
        candidate_id: int | None = None,
        simulation_id: str | None = None,
        submission_id: int | None = None,
        http_status: int | None = None,
        error_category: str | None = None,
        retry_count: int = 0,
        latency_ms: float | None = None,
        rate_limit_seconds: float | None = None,
        result_class: str | None = None,
        payload: Mapping[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """Append to the audit trail; safe to call inside an open transaction.

        The optional transport fields make events useful for both debugging and throughput
        accounting while preserving the original entity/status API used by older callers.
        """
        sql = (
            "INSERT INTO events(created_at, entity, entity_id, event, from_status, to_status, operation, "
            "candidate_id, simulation_id, submission_id, http_status, error_category, retry_count, latency_ms, "
            "rate_limit_seconds, result_class, payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        params = (
            now_iso(),
            entity,
            None if entity_id is None else str(entity_id),
            event,
            from_status,
            to_status,
            operation,
            candidate_id,
            simulation_id,
            submission_id,
            http_status,
            error_category,
            int(retry_count or 0),
            latency_ms,
            rate_limit_seconds,
            result_class,
            json.dumps(payload, sort_keys=True, default=str) if payload else None,
        )
        if conn is not None:
            conn.execute(sql, params)
        else:
            with self._tx() as owned:
                owned.execute(sql, params)

    # -- candidates --------------------------------------------------------

    def queue_candidate(
        self,
        expression: str,
        settings: Mapping[str, Any] | None = None,
        *,
        source: str = "",
        signal_family: str | None = None,
        priority: float = 0.0,
        parent_id: int | None = None,
        generation: int | None = None,
        mutation_type: str | None = None,
        campaign_id: str | None = None,
        parent_ids: Sequence[int] | None = None,
        mutation_parameters: Mapping[str, Any] | None = None,
        generator_version: str | None = None,
        reason: str | None = None,
        field_catalog_version: str | None = None,
        operator_catalog_version: str | None = None,
        provenance: Mapping[str, Any] | None = None,
        record_trial: bool = True,
        severity_policy: Mapping[str, str] | None = None,
        type_policy: str | None = None,
        requeue: bool = False,
        validate: bool = True,
        # -- Generator V3 provenance (P10). All optional so V2 callers are unchanged. --
        generator_strategy: str | None = None,
        generation_mode: str | None = None,
        motif_id: str | None = None,
        recipe_id: str | None = None,
        recipe_index: int | None = None,
        recipe: Mapping[str, Any] | None = None,
        grammar_skeleton_hash: str | None = None,
        semantic_skeleton_hash: str | None = None,
        source_profile: Mapping[str, Any] | None = None,
        generator_policy_version: str | None = None,
        grammar_version: str | None = None,
        decision: str | None = None,
        skip_reason: str | None = None,
    ) -> QueueOutcome:
        """Register a candidate and decide whether it still needs BRAIN capacity.

        The candidate is screened locally first: a request BRAIN would reject is filed as
        REJECTED with the reason instead of spending a simulation slot. Warnings are stored
        as structural features and only cost priority.

        The queue is the *safety boundary*, so it enforces known deterministic field/operator
        type incompatibilities (the ``TYPE_*`` findings from ``compatibility.py``) as local
        errors by default: ``group_rank(x, x)``, ``vec_avg(x)`` on a MATRIX field and a bare
        VECTOR outside ``vec_avg``/``vec_sum`` are refused before any simulation row exists.
        The reusable ``validate()`` keeps its advisory default for standalone callers, and a
        caller can pass ``type_policy="advisory"`` to queue deliberately-flagged work (for
        example to model what BRAIN does with it). Uncertain/out-of-scope findings stay
        advisory either way, because the local catalog cannot prove those.

        Every call also appends one row to the permanent ``research_trials`` ledger, even
        when the canonical candidate already exists: candidate identity is the canonical
        expression, but a repeated decision to evaluate it is still a distinct research
        trial. ``generation`` is derived from the parents when the caller does not state it,
        so a grandchild is never filed as generation 1.
        """
        normalized_expression = canonical.normalize_expression(expression)
        normalized_settings = canonical.normalize_settings(settings)
        key = canonical.canonical_key(normalized_expression, normalized_settings)
        settings_json = json.dumps(normalized_settings, sort_keys=True)
        timestamp = now_iso()
        parent_ids_tuple = tuple(
            int(value) for value in (parent_ids if parent_ids is not None else ([parent_id] if parent_id is not None else []))
        )
        resolved_generation = self.next_generation(parent_ids_tuple) if generation is None else int(generation)
        # Keys here must match both ``_record_trial`` and ``_insert_candidate`` signatures;
        # ``recipe_id`` is candidate-only and is derived inside ``_insert_candidate``.
        v3: dict[str, Any] = {
            "generator_strategy": generator_strategy,
            "generation_mode": generation_mode,
            "motif_id": motif_id,
            "recipe_index": recipe_index,
            "recipe": recipe,
            "grammar_skeleton_hash": grammar_skeleton_hash,
            "semantic_skeleton_hash": semantic_skeleton_hash,
            "source_profile": source_profile,
            "generator_policy_version": generator_policy_version,
            "grammar_version": grammar_version,
        }
        trial: dict[str, Any] = {
            "campaign_id": campaign_id,
            "parent_ids": parent_ids_tuple,
            "generation": resolved_generation,
            "mutation_type": mutation_type,
            "mutation_parameters": mutation_parameters,
            "generator_version": generator_version,
            "reason": reason,
            "signal_family": signal_family,
            "scope": canonical.scope_from_settings(normalized_settings),
            "field_catalog_version": field_catalog_version,
            "operator_catalog_version": operator_catalog_version,
            "provenance": provenance,
            "record_trial": record_trial,
            "decision": decision,
            "skip_reason": skip_reason,
            **v3,
        }
        insert_v3: dict[str, Any] = {
            "generator_strategy": generator_strategy,
            "generation_mode": generation_mode,
            "motif_id": motif_id,
            "recipe_id": recipe_id,
            "recipe_index": recipe_index,
            "grammar_skeleton_hash": grammar_skeleton_hash,
            "semantic_skeleton_hash": semantic_skeleton_hash,
            "source_profile": source_profile,
            "generator_policy_version": generator_policy_version,
            "grammar_version": grammar_version,
        }
        report = None
        if validate:
            import validate as validator  # local import: keeps the store import-light

            # Known deterministic type incompatibilities are rejected at this boundary; the
            # validator itself stays advisory for its other callers. An approved (measured)
            # severity policy can still override a specific code, and everything that is not
            # a deterministic type finding stays advisory and only lowers priority.
            policy = self.load_severity_policy() if severity_policy is None else dict(severity_policy)
            resolved_type_policy = validator.TYPE_POLICY_STRICT if type_policy is None else type_policy
            report = validator.validate(
                normalized_expression, normalized_settings,
                type_policy=resolved_type_policy, severity_policy=policy,
            )
            if not report.ok:
                return self._reject_invalid(
                    key, expression, normalized_expression, normalized_settings, settings_json, report, source,
                    trial=trial,
                )

        with self._tx() as conn:
            simulation = conn.execute("SELECT * FROM simulations WHERE canonical_key=?", (key,)).fetchone()
            candidate = conn.execute("SELECT * FROM candidates WHERE canonical_key=?", (key,)).fetchone()

            if simulation is not None and simulation["status"] == "DONE":
                is_new = candidate is None
                candidate_id = candidate["id"] if candidate else self._insert_candidate(
                    conn,
                    key,
                    expression,
                    normalized_expression,
                    normalized_settings,
                    settings_json,
                    timestamp,
                    source=source,
                    signal_family=signal_family,
                    priority=priority,
                    parent_id=parent_id,
                    generation=resolved_generation,
                    mutation_type=mutation_type,
                    campaign_id=campaign_id,
                    parent_ids=parent_ids_tuple,
                    mutation_parameters=mutation_parameters,
                    generator_version=generator_version,
                    reason=reason,
                    status="SIMULATED",
                    structural_json=_structural_payload(report),
                    **insert_v3,
                )
                if is_new:
                    self.log_event(
                        "candidate", candidate_id,
                        "validation_passed" if validate else "validation_skipped",
                        to_status="SIMULATED",
                        payload={"canonical_key": key, "source": source}, conn=conn,
                    )
                self.log_event(
                    "candidate", candidate_id, "cache_hit", to_status=candidate["status"] if candidate else "SIMULATED",
                    payload={"canonical_key": key}, conn=conn,
                )
                self._record_trial(
                    conn, candidate_id=candidate_id, validation_result="cache_hit",
                    is_duplicate=not is_new, timestamp=timestamp, **trial,
                )
                return QueueOutcome("cache_hit", key, candidate_id, candidate["status"] if candidate else "SIMULATED",
                                    cached=self._cached_result(simulation))

            if simulation is not None and simulation["status"] in ("QUEUED", "RUNNING"):
                stale = simulation["status"] == "RUNNING" and is_expired(candidate["lease_until"] if candidate else None)
                self._record_trial(
                    conn, candidate_id=candidate["id"] if candidate else None,
                    validation_result="requeued" if stale else "in_flight",
                    is_duplicate=True, timestamp=timestamp, **trial,
                )
                if stale:
                    return self._requeue(conn, candidate, simulation, timestamp, reason="stale_lease")
                return QueueOutcome("in_flight", key, candidate["id"] if candidate else None,
                                    candidate["status"] if candidate else simulation["status"])

            if candidate is not None and candidate["status"] in ("REJECTED", "ACTIVE", "SUBMITTING"):
                self._record_trial(
                    conn, candidate_id=candidate["id"], validation_result="skipped_final",
                    is_duplicate=True, timestamp=timestamp, **trial,
                )
                return QueueOutcome("skipped_final", key, candidate["id"], candidate["status"])

            if candidate is not None and candidate["status"] == "RETRY" and not requeue \
                    and not is_expired(candidate["next_attempt_at"], timestamp):
                self._record_trial(
                    conn, candidate_id=candidate["id"], validation_result="in_flight",
                    is_duplicate=True, timestamp=timestamp, **trial,
                )
                return QueueOutcome("in_flight", key, candidate["id"], candidate["status"])

            already_known = candidate is not None
            if candidate is None:
                candidate_id = self._insert_candidate(
                    conn,
                    key,
                    expression,
                    normalized_expression,
                    normalized_settings,
                    settings_json,
                    timestamp,
                    source=source,
                    signal_family=signal_family,
                    priority=priority,
                    parent_id=parent_id,
                    generation=resolved_generation,
                    mutation_type=mutation_type,
                    campaign_id=campaign_id,
                    parent_ids=parent_ids_tuple,
                    mutation_parameters=mutation_parameters,
                    generator_version=generator_version,
                    reason=reason,
                    status="QUEUED",
                    structural_json=_structural_payload(report),
                    **insert_v3,
                )
                from_status = None
                # Dedicated idempotent validation signal: exactly one per candidate
                # lifecycle. Calls that explicitly bypass validation are tracked
                # separately so validated_per_hour counts only checks that ran.
                self.log_event(
                    "candidate", candidate_id,
                    "validation_passed" if validate else "validation_skipped",
                    to_status="QUEUED",
                    payload={"canonical_key": key, "source": source}, conn=conn,
                )
            else:
                candidate_id = candidate["id"]
                from_status = candidate["status"]
                self._set_status(conn, candidate, "QUEUED", timestamp)
                if priority:
                    conn.execute("UPDATE candidates SET priority=? WHERE id=?", (priority, candidate_id))

            self._upsert_simulation(
                conn, key, candidate_id, expression, normalized_expression, settings_json, "QUEUED", timestamp
            )
            self.log_event(
                "candidate", candidate_id, "queued", from_status=from_status, to_status="QUEUED",
                payload={"source": source, "canonical_key": key}, conn=conn,
            )
            # One cache-decision event per lookup: hits are logged as cache_hit
            # above, misses as cache_miss here, so the hit rate is
            # hits / (hits + misses) in identical units.
            self.log_event(
                "candidate", candidate_id, "cache_miss", to_status="QUEUED",
                payload={"canonical_key": key}, conn=conn,
            )
            action = "requeued" if from_status == "RETRY" or requeue else "queued"
            self._record_trial(
                conn, candidate_id=candidate_id, validation_result=action,
                is_duplicate=already_known, timestamp=timestamp, **trial,
            )
            return QueueOutcome(action, key, candidate_id, "QUEUED")

    def _insert_candidate(
        self,
        conn: sqlite3.Connection,
        key: str,
        expression: str,
        normalized_expression: str,
        normalized_settings: Mapping[str, Any],
        settings_json: str,
        timestamp: str,
        *,
        source: str,
        signal_family: str | None,
        priority: float,
        parent_id: int | None,
        generation: int,
        mutation_type: str | None,
        campaign_id: str | None = None,
        parent_ids: Sequence[int] | None = None,
        mutation_parameters: Mapping[str, Any] | None = None,
        generator_version: str | None = None,
        reason: str | None = None,
        status: str,
        structural_json: str | None = None,
        generator_strategy: str | None = None,
        generation_mode: str | None = None,
        motif_id: str | None = None,
        recipe_id: str | None = None,
        recipe_index: int | None = None,
        grammar_skeleton_hash: str | None = None,
        semantic_skeleton_hash: str | None = None,
        source_profile: Mapping[str, Any] | None = None,
        generator_policy_version: str | None = None,
        grammar_version: str | None = None,
    ) -> int:
        skeleton_hash = canonical.skeleton_hash(normalized_expression)
        duplicate = conn.execute(
            "SELECT id FROM candidates WHERE skeleton_hash=? AND canonical_key<>? ORDER BY id LIMIT 1",
            (skeleton_hash, key),
        ).fetchone()
        cursor = conn.execute(
            """
            INSERT INTO candidates(
                canonical_key, expression, normalized_expression, expression_hash, settings_hash,
                settings_json, skeleton_hash, status, priority, signal_family, source, parent_id,
                generation, mutation_type, campaign_id, parent_ids_json, mutation_parameters_json,
                generator_version, generation_reason, near_duplicate_of, structural_json, created_at, updated_at,
                generator_strategy, generation_mode, motif_id, recipe_id, recipe_index,
                grammar_skeleton_hash, semantic_skeleton_hash, source_profile_json,
                generator_policy_version, grammar_version
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                key, expression, normalized_expression, canonical.expression_hash(normalized_expression),
                canonical.settings_hash(normalized_settings), settings_json, skeleton_hash, status, priority,
                signal_family,                source, parent_id, generation, mutation_type, campaign_id,
                json.dumps(list(parent_ids or ([parent_id] if parent_id else [])), sort_keys=True),
                json.dumps(dict(mutation_parameters or {}), sort_keys=True, default=str),
                generator_version, reason, duplicate["id"] if duplicate else None,
                structural_json, timestamp, timestamp,
                generator_strategy, generation_mode, motif_id,
                recipe_id if recipe_id is not None else (motif_id and f"{motif_id}:{recipe_index}") or None,
                None if recipe_index is None else int(recipe_index),
                grammar_skeleton_hash, semantic_skeleton_hash,
                json.dumps(dict(source_profile), sort_keys=True, default=str) if source_profile else None,
                generator_policy_version, grammar_version,
            ),
        )
        candidate_id = int(cursor.lastrowid)
        if duplicate is not None:
            self.log_event(
                "candidate", candidate_id, "near_duplicate", to_status=status,
                payload={"near_duplicate_of": duplicate["id"]}, conn=conn,
            )
        return candidate_id

    def _reject_invalid(
        self,
        key: str,
        expression: str,
        normalized_expression: str,
        normalized_settings: Mapping[str, Any],
        settings_json: str,
        report: Any,
        source: str,
        *,
        trial: Mapping[str, Any] | None = None,
    ) -> QueueOutcome:
        """File a statically invalid request so the generator can learn from it, never simulate it.

        A generated child that fails local validation keeps exactly the same provenance a
        queued child would get: campaign, parents, generation, mutation type and parameters,
        generator version, family and reason. Losing that metadata used to break lineage and
        campaign accounting for every rejected mutation.
        """
        timestamp = now_iso()
        reason = "validation: " + "; ".join(report.errors)[:500]
        context = dict(trial or {})
        record_trial = bool(context.pop("record_trial", True))
        parent_ids = tuple(context.get("parent_ids") or ())
        generation = int(context.get("generation") or 0)
        mutation_type = context.get("mutation_type")
        mutation_parameters = context.get("mutation_parameters") or {}
        generator_version = context.get("generator_version")
        reason_text = context.get("reason")
        campaign_id = context.get("campaign_id")
        signal_family = context.get("signal_family")
        v3_context = {
            "generation_mode": context.get("generation_mode"),
            "motif_id": context.get("motif_id"),
            "recipe": context.get("recipe"),
            "recipe_index": context.get("recipe_index"),
            "grammar_skeleton_hash": context.get("grammar_skeleton_hash"),
            "semantic_skeleton_hash": context.get("semantic_skeleton_hash"),
            "source_profile": context.get("source_profile"),
            "generator_strategy": context.get("generator_strategy"),
            "generator_policy_version": context.get("generator_policy_version"),
            "grammar_version": context.get("grammar_version"),
            "decision": context.get("decision"),
            "skip_reason": context.get("skip_reason"),
        }
        with self._tx() as conn:
            existing = conn.execute("SELECT * FROM candidates WHERE canonical_key=?", (key,)).fetchone()
            if existing is not None:
                candidate_id = int(existing["id"])
                # Existing rows keep their identity: provenance is filled in only where it
                # is missing, and the generation only ever moves forward.
                conn.execute(
                    """
                    UPDATE candidates SET
                        failure_reason=?, structural_json=?, updated_at=?,
                        signal_family=COALESCE(signal_family, ?),
                        campaign_id=COALESCE(campaign_id, ?),
                        parent_id=COALESCE(parent_id, ?),
                        parent_ids_json=CASE WHEN parent_ids_json IS NULL OR parent_ids_json='[]'
                                             THEN ? ELSE parent_ids_json END,
                        mutation_type=COALESCE(mutation_type, ?),
                        mutation_parameters_json=CASE WHEN mutation_parameters_json IS NULL OR mutation_parameters_json='{}'
                                                      THEN ? ELSE mutation_parameters_json END,
                        generator_version=COALESCE(generator_version, ?),
                        generation_reason=COALESCE(generation_reason, ?),
                        generation=MAX(generation, ?)
                    WHERE id=?
                    """,
                    (
                        reason, _structural_payload(report), timestamp, signal_family, campaign_id,
                        parent_ids[0] if parent_ids else None, json.dumps(list(parent_ids)), mutation_type,
                        json.dumps(dict(mutation_parameters), sort_keys=True, default=str), generator_version,
                        reason_text, generation, candidate_id,
                    ),
                )
                is_duplicate = True
            else:
                candidate_id = self._insert_candidate(
                    conn,
                    key,
                    expression,
                    normalized_expression,
                    normalized_settings,
                    settings_json,
                    timestamp,
                    source=source,
                    signal_family=signal_family,
                    priority=0.0,
                    parent_id=parent_ids[0] if parent_ids else None,
                    generation=generation,
                    mutation_type=mutation_type,
                    campaign_id=campaign_id,
                    parent_ids=parent_ids,
                    mutation_parameters=mutation_parameters,
                    generator_version=generator_version,
                    reason=reason_text,
                    status="REJECTED",
                    structural_json=_structural_payload(report),
                    generator_strategy=v3_context["generator_strategy"],
                    generation_mode=v3_context["generation_mode"],
                    motif_id=v3_context["motif_id"],
                    recipe_id=(v3_context["motif_id"] and v3_context["recipe_index"] is not None
                               and f"{v3_context['motif_id']}:{v3_context['recipe_index']}") or None,
                    recipe_index=v3_context["recipe_index"],
                    grammar_skeleton_hash=v3_context["grammar_skeleton_hash"],
                    semantic_skeleton_hash=v3_context["semantic_skeleton_hash"],
                    source_profile=v3_context["source_profile"],
                    generator_policy_version=v3_context["generator_policy_version"],
                    grammar_version=v3_context["grammar_version"],
                )
                conn.execute("UPDATE candidates SET failure_reason=? WHERE id=?", (reason, candidate_id))
                is_duplicate = False
            self.log_event("candidate", candidate_id, "validation_failed", to_status="REJECTED",
                           payload={"errors": report.errors}, conn=conn)
            if record_trial:
                self._record_trial(
                    conn, candidate_id=candidate_id, validation_result="rejected_invalid",
                    is_duplicate=is_duplicate, timestamp=timestamp,
                    campaign_id=campaign_id, parent_ids=parent_ids, generation=generation,
                    mutation_type=mutation_type, mutation_parameters=mutation_parameters,
                    generator_version=generator_version, reason=reason_text, signal_family=signal_family,
                    scope=context.get("scope"), field_catalog_version=context.get("field_catalog_version"),
                    operator_catalog_version=context.get("operator_catalog_version"),
                    provenance=context.get("provenance"), **v3_context,
                )
        return QueueOutcome("rejected_invalid", key, candidate_id, "REJECTED", issues=list(report.errors))

    # -- research trial ledger ---------------------------------------------

    def next_generation(self, parent_ids: Sequence[int]) -> int:
        """``max(parent generations) + 1``, or 0 when the proposal is a root."""
        parents = [int(value) for value in parent_ids]
        if not parents:
            return 0
        placeholders = ",".join("?" for _ in parents)
        row = self._conn.execute(
            f"SELECT MAX(generation) AS generation FROM candidates WHERE id IN ({placeholders})",
            tuple(parents),
        ).fetchone()
        parent_generation = row["generation"] if row else None
        return 0 if parent_generation is None else int(parent_generation) + 1

    def _next_trial_order(self, conn: sqlite3.Connection, campaign_id: str | None) -> int:
        """Monotonic per-campaign decision counter; survives process restarts."""
        if campaign_id is None:
            row = conn.execute(
                "SELECT COALESCE(MAX(creation_order), 0) AS n FROM research_trials WHERE campaign_id IS NULL"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COALESCE(MAX(creation_order), 0) AS n FROM research_trials WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()
        return int(row["n"]) + 1

    def _record_trial(
        self,
        conn: sqlite3.Connection,
        *,
        candidate_id: int | None,
        validation_result: str,
        is_duplicate: bool,
        timestamp: str,
        campaign_id: str | None = None,
        parent_ids: Sequence[int] = (),
        generation: int = 0,
        mutation_type: str | None = None,
        mutation_parameters: Mapping[str, Any] | None = None,
        generator_version: str | None = None,
        reason: str | None = None,
        signal_family: str | None = None,
        scope: Mapping[str, Any] | None = None,
        field_catalog_version: str | None = None,
        operator_catalog_version: str | None = None,
        provenance: Mapping[str, Any] | None = None,
        record_trial: bool = True,
        # -- Generator V3 provenance (P10); optional for V2 callers. --
        generator_strategy: str | None = None,
        generation_mode: str | None = None,
        motif_id: str | None = None,
        recipe: Mapping[str, Any] | None = None,
        recipe_index: int | None = None,
        grammar_skeleton_hash: str | None = None,
        semantic_skeleton_hash: str | None = None,
        source_profile: Mapping[str, Any] | None = None,
        decision: str | None = None,
        skip_reason: str | None = None,
        generator_policy_version: str | None = None,
        grammar_version: str | None = None,
    ) -> int | None:
        """Append one research decision to the permanent ledger.

        Called inside the caller's transaction so a trial can never be recorded for a
        candidate write that rolled back.
        """
        if not record_trial:
            return None
        order = self._next_trial_order(conn, campaign_id)
        cursor = conn.execute(
            """
            INSERT INTO research_trials(
                campaign_id, candidate_id, creation_order, parent_ids_json, generation,
                mutation_type, mutation_parameters_json, generator_version, reason,
                validation_result, signal_family, is_duplicate, scope_json,
                field_catalog_version, operator_catalog_version, provenance_json, created_at,
                generator_strategy, generation_mode, motif_id, recipe_json, recipe_index,
                grammar_skeleton_hash, semantic_skeleton_hash, source_profile_json, decision,
                skip_reason, generator_policy_version, grammar_version
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                campaign_id, candidate_id, order,
                json.dumps([int(value) for value in parent_ids]), int(generation),
                mutation_type,
                json.dumps(dict(mutation_parameters or {}), sort_keys=True, default=str) if mutation_parameters else None,
                generator_version, reason, validation_result, signal_family, int(bool(is_duplicate)),
                json.dumps(dict(scope), sort_keys=True) if scope else None,
                field_catalog_version, operator_catalog_version,
                json.dumps(dict(provenance), sort_keys=True, default=str) if provenance else None,
                timestamp,
                generator_strategy, generation_mode, motif_id,
                json.dumps(dict(recipe), sort_keys=True, default=str) if recipe else None,
                None if recipe_index is None else int(recipe_index),
                grammar_skeleton_hash, semantic_skeleton_hash,
                json.dumps(dict(source_profile), sort_keys=True, default=str) if source_profile else None,
                decision, skip_reason, generator_policy_version, grammar_version,
            ),
        )
        return int(cursor.lastrowid)

    def trial_count(self, campaign_id: str | None = None) -> int:
        """Number of recorded research decisions (optionally for one campaign)."""
        if campaign_id is None:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM research_trials").fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM research_trials WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
        return int(row["n"])

    def trials(self, campaign_id: str | None = None, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Ledger rows joined with the candidate state they produced.

        The join is what turns "invalid trial", "simulation fail", "correlation fail" and
        "ACTIVE" into countable outcomes without duplicating lifecycle state in the ledger.
        """
        where = "WHERE t.campaign_id=?" if campaign_id is not None else ""
        params: list[Any] = [campaign_id] if campaign_id is not None else []
        sql = (
            "SELECT t.id, t.campaign_id, t.candidate_id, t.creation_order, t.parent_ids_json,"
            " t.generation, t.mutation_type, t.mutation_parameters_json, t.generator_version, t.reason,"
            " t.validation_result, t.signal_family, t.is_duplicate, t.scope_json, t.field_catalog_version,"
            " t.operator_catalog_version, t.provenance_json, t.created_at,"
            " t.generation_mode, t.motif_id, t.recipe_json, t.recipe_index, t.grammar_skeleton_hash,"
            " t.semantic_skeleton_hash, t.source_profile_json, t.decision, t.skip_reason,"
            " t.generator_policy_version, t.grammar_version,"
            " c.status AS candidate_status, c.gate_reason, c.failure_reason, c.brain_alpha_id,"
            " c.sharpe, c.fitness, c.turnover, c.self_corr, c.is_pass, c.skeleton_hash,"
            " (SELECT s.status FROM submissions s WHERE s.candidate_id=t.candidate_id"
            "  ORDER BY s.id DESC LIMIT 1) AS submission_status"
            " FROM research_trials t LEFT JOIN candidates c ON c.id=t.candidate_id"
            f" {where} ORDER BY t.id"
        )
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return [dict(row) for row in self._conn.execute(sql, params)]

    def _source_families(self, rows: Sequence[Mapping[str, Any]]) -> list[str]:
        """Source family per trial row: the first parent's family ("" for roots) (P9.2)."""
        first_parents: list[int | None] = []
        wanted: set[int] = set()
        for row in rows:
            try:
                parents = json.loads(str(row["parent_ids_json"] or "[]"))
            except ValueError:
                parents = []
            parent_id = int(parents[0]) if parents else None
            first_parents.append(parent_id)
            if parent_id is not None:
                wanted.add(parent_id)
        family_by_id: dict[int, str] = {}
        if wanted:
            placeholders = ",".join("?" for _ in wanted)
            for prow in self.query(
                f"SELECT id, signal_family FROM candidates WHERE id IN ({placeholders})",
                tuple(sorted(wanted)),
            ):
                family_by_id[int(prow["id"])] = str(prow["signal_family"] or "")
        return [family_by_id.get(parent_id, "") if parent_id is not None else "" for parent_id in first_parents]

    def refresh_generation_stats(self, *, generator_version: str | None = None) -> dict[str, int]:
        """Aggregate the trial ledger into bounded motif/mutation outcome counters (P9).

        Derived from ``research_trials`` joined with candidates, so an attempt is counted as
        soon as the decision is recorded and its outcome is read from the candidate it produced.
        Rows are upserted, never rewritten in place with older values. The dimensions are
        kept separate (P9.2): ``mutation_operation`` is the concrete structural edit from
        ``mutation_parameters['operation']`` (alias-normalized), ``mutation_type`` is the
        broad repair class, ``source_family`` is the parent's family and ``target_family``
        is the child-derived family.

        ``simulated`` counts *spent capacity*, so it is read from the linked simulation row
        rather than the candidate status alone: a candidate refused by the IS gate is quickly
        moved to ``REJECTED``, and counting only SIMULATED-or-beyond statuses dropped every
        refused simulation out of the denominator. That inflated each learned pass rate
        (``is_pass / simulated``) toward 100% — exactly the cells the adaptive allocation and
        the P21 quality prior consume.
        """
        passing = {"IS_PASS", "CORR_PASS", "SUBMISSION_READY", "SUBMITTING", "ACTIVE"}
        corr_passing = {"CORR_PASS", "SUBMISSION_READY", "SUBMITTING", "ACTIVE"}
        rows = self.query(
            "SELECT t.scope_json, t.generator_version, t.generation_mode, t.motif_id,"
            " t.mutation_type, t.mutation_parameters_json, t.parent_ids_json, t.signal_family,"
            " t.decision, t.validation_result, c.status AS candidate_status,"
            " (SELECT COUNT(*) FROM simulations s WHERE s.candidate_id=t.candidate_id"
            "  AND s.status='DONE') AS completed_simulations"
            " FROM research_trials t LEFT JOIN candidates c ON c.id=t.candidate_id"
            " WHERE t.generation_mode IS NOT NULL OR t.motif_id IS NOT NULL"
        )
        source_families = self._source_families(rows)
        buckets: dict[tuple, dict[str, int]] = {}
        for index, row in enumerate(rows):
            try:
                scope = json.loads(str(row["scope_json"] or "{}"))
            except ValueError:
                scope = {}
            try:
                parameters = json.loads(str(row["mutation_parameters_json"] or "{}"))
            except ValueError:
                parameters = {}
            operation = ""
            if isinstance(parameters, Mapping):
                operation = canonical.normalize_mutation_operation(parameters.get("operation"))
            scope_key = canonical.scope_hash(scope if isinstance(scope, Mapping) else {})
            version = str(row["generator_version"] or "unknown")
            if generator_version and version != generator_version:
                continue
            status = str(row["candidate_status"] or "")
            base = (
                scope_key, version,
                str(row["generation_mode"] or "none"),
                str(row["motif_id"] or "none"),
                operation,
                str(row["mutation_type"] or ""),
                source_families[index],
                str(row["signal_family"] or ""),
            )
            counters = buckets.setdefault(base, {"attempts": 0, "validated": 0, "simulated": 0,
                                                 "is_pass": 0, "corr_pass": 0, "active": 0})
            counters["attempts"] += 1
            # A SKIP_REDUNDANT rediscovery points at an existing candidate, so joining that
            # candidate's status would let a repeated skipped lookalike inherit its
            # simulated/IS_PASS/CORR_PASS/ACTIVE evidence. It is a generator attempt but it
            # produced no new simulation, so it contributes zero outcome evidence (P9.2/P15).
            if (str(row["decision"] or "") == "SKIP_REDUNDANT"
                    or str(row["validation_result"] or "") == "skipped_redundant"):
                continue
            # BRAIN computed the request if the candidate reached SIMULATED-or-beyond *or* a
            # finished simulation row exists. The second disjunct is what keeps a
            # gate-refused (hence REJECTED) simulation in the denominator.
            simulated = (
                status in SIMULATED_OR_BEYOND_STATUSES
                or int(row["completed_simulations"] or 0) > 0
            )
            if status in VALIDATED_OR_BEYOND_STATUSES or simulated:
                counters["validated"] += 1
            if simulated:
                counters["simulated"] += 1
            if status in passing:
                counters["is_pass"] += 1
            if status in corr_passing:
                counters["corr_pass"] += 1
            if status == "ACTIVE":
                counters["active"] += 1
        now = now_iso()
        with self._tx() as conn:
            for key, counters in sorted(buckets.items()):
                scope_key, version, mode, motif, operation, mutation_type, source_family, target_family = key
                values = (
                    scope_key, version, mode, motif, operation, mutation_type,
                    source_family, target_family,
                    counters["attempts"], counters["validated"], counters["simulated"],
                    counters["is_pass"], counters["corr_pass"], counters["active"], now,
                )
                for table in ("motif_stats", "generation_operator_stats"):
                    conn.execute(
                        f"""INSERT INTO {table}(
                               scope_hash, generator_version, generation_mode, motif_id,
                               mutation_operation, mutation_type, source_family, target_family,
                               attempts, validated, simulated, is_pass, corr_pass, active, updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(scope_hash, generator_version, generation_mode, motif_id,
                                       mutation_operation, mutation_type, source_family, target_family)
                           DO UPDATE SET attempts=excluded.attempts, validated=excluded.validated,
                               simulated=excluded.simulated, is_pass=excluded.is_pass,
                               corr_pass=excluded.corr_pass, active=excluded.active,
                               updated_at=excluded.updated_at""",
                        values,
                    )
        return {"rows": len(buckets), "attempts": sum(c["attempts"] for c in buckets.values())}

    def generation_stats(
        self,
        *,
        generator_version: str | None = None,
        scope_hash: str | None = None,
        table: str = "motif_stats",
    ) -> list[dict[str, Any]]:
        """Read the bounded motif/mutation outcome counters back out (P9)."""
        if table not in {"motif_stats", "generation_operator_stats"}:
            raise ValueError(f"unknown generation stats table {table!r}")
        where: list[str] = []
        params: list[Any] = []
        if generator_version:
            where.append("generator_version=?")
            params.append(generator_version)
        if scope_hash:
            where.append("scope_hash=?")
            params.append(scope_hash)
        sql = f"SELECT * FROM {table}"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [dict(row) for row in self.query(sql, params)]

    def record_generation_decision(
        self,
        expression: str,
        settings: Mapping[str, Any] | None = None,
        *,
        campaign_id: str | None = None,
        decision: str = "SKIP_REDUNDANT",
        skip_reason: str | None = None,
        signal_family: str | None = None,
        generator_version: str | None = None,
        provenance: Mapping[str, Any] | None = None,
        generator_strategy: str | None = None,
        generation_mode: str | None = None,
        motif_id: str | None = None,
        recipe: Mapping[str, Any] | None = None,
        recipe_index: int | None = None,
        grammar_skeleton_hash: str | None = None,
        semantic_skeleton_hash: str | None = None,
        source_profile: Mapping[str, Any] | None = None,
        generator_policy_version: str | None = None,
        grammar_version: str | None = None,
        parent_ids: Sequence[int] = (),
        generation: int = 0,
        mutation_type: str | None = None,
        mutation_parameters: Mapping[str, Any] | None = None,
    ) -> int | None:
        """Record a proposal the novelty pre-screen refused, without spending a slot.

        The decision still lands in the permanent ``research_trials`` ledger (linked to the
        existing candidate when one already exists), so "the generator deliberately skipped
        this" is as auditable as anything it queued. No candidate and no simulation row is
        created: a rejected-by-our-own-screen idea must not consume BRAIN capacity. The full
        lineage — parents, generation, mutation type and parameters — is preserved exactly
        like a queued child's (P10), so a skipped mutation or crossover stays reviewable.
        """
        normalized_expression = canonical.normalize_expression(expression)
        normalized_settings = canonical.normalize_settings(settings)
        key = canonical.canonical_key(normalized_expression, normalized_settings)
        timestamp = now_iso()
        with self._tx() as conn:
            existing = conn.execute("SELECT id, signal_family FROM candidates WHERE canonical_key=?", (key,)).fetchone()
            candidate_id = int(existing["id"]) if existing is not None else None
            resolved_family = signal_family or (existing["signal_family"] if existing is not None else None)
            return self._record_trial(
                conn,
                candidate_id=candidate_id,
                validation_result="skipped_redundant",
                is_duplicate=candidate_id is not None,
                timestamp=timestamp,
                campaign_id=campaign_id,
                parent_ids=[int(value) for value in parent_ids],
                generation=generation,
                mutation_type=mutation_type,
                mutation_parameters=dict(mutation_parameters) if mutation_parameters else None,
                reason=skip_reason,
                signal_family=resolved_family,
                scope=canonical.scope_from_settings(normalized_settings),
                generator_version=generator_version,
                provenance=provenance,
                generator_strategy=generator_strategy,
                generation_mode=generation_mode,
                motif_id=motif_id,
                recipe=recipe,
                recipe_index=recipe_index,
                grammar_skeleton_hash=grammar_skeleton_hash,
                semantic_skeleton_hash=semantic_skeleton_hash,
                source_profile=source_profile,
                decision=decision,
                skip_reason=skip_reason,
                generator_policy_version=generator_policy_version,
                grammar_version=grammar_version,
            )

    def motif_outcomes(self, *, generator_version: str | None = None) -> dict[str, tuple[int, int]]:
        """``motif_id -> (attempts, is_pass)`` from the persisted counters (empty when unbuilt)."""
        outcomes: dict[str, tuple[int, int]] = {}
        for row in self.generation_stats(generator_version=generator_version):
            motif = str(row["motif_id"])
            attempts, passed = outcomes.get(motif, (0, 0))
            outcomes[motif] = (attempts + int(row["attempts"]), passed + int(row["is_pass"]))
        return outcomes

    def mutation_operation_outcomes(self, *, generator_version: str | None = None) -> dict[str, tuple[int, int]]:
        """``mutation_operation -> (attempts, is_pass)`` from the persisted counters (P9.2).

        The concrete structural edit, kept separate from the broad repair class so the
        adaptive mutation allocation learns which *edit* pays, not which diagnosis fired.
        """
        outcomes: dict[str, tuple[int, int]] = {}
        for row in self.generation_stats(generator_version=generator_version, table="generation_operator_stats"):
            operation = canonical.normalize_mutation_operation(row["mutation_operation"])
            if not operation:
                continue
            attempts, passed = outcomes.get(operation, (0, 0))
            outcomes[operation] = (attempts + int(row["attempts"]), passed + int(row["is_pass"]))
        return outcomes

    # -- screening severity policy, calibration, and policy replay ---------

    def load_severity_policy(self) -> dict[str, str]:
        """Approved per-finding severity overrides (empty when nothing is approved)."""
        raw = self.get_meta(META_VALIDATION_SEVERITY_POLICY)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(parsed, Mapping):
            return {}
        return {str(code): str(severity) for code, severity in parsed.items()}

    def save_severity_policy(self, policy: Mapping[str, str]) -> dict[str, str]:
        cleaned = {str(code): str(severity) for code, severity in dict(policy).items()}
        self.set_meta(META_VALIDATION_SEVERITY_POLICY, json.dumps(cleaned, sort_keys=True))
        return cleaned

    def clear_severity_policy(self) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM meta WHERE key=?", (META_VALIDATION_SEVERITY_POLICY,))

    def record_finding_calibration(self, report: Mapping[str, Any]) -> int:
        """Persist a calibration report so a promoted rule has durable evidence behind it."""
        observations_block = report.get("observations") or {}
        with self._tx() as conn:
            cursor = conn.execute(
                """INSERT INTO finding_calibrations(
                       calibration_version, as_of, scope_json, observations, rejected,
                       policy_json, report_json, created_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (
                    str(report.get("calibration_version") or "unknown"),
                    report.get("as_of"),
                    json.dumps(report.get("scope"), sort_keys=True) if report.get("scope") else None,
                    int(observations_block.get("total") or 0),
                    int(observations_block.get("rejected") or 0),
                    json.dumps(report.get("recommended_policy") or {}, sort_keys=True),
                    json.dumps(report, sort_keys=True, default=str),
                    now_iso(),
                ),
            )
        return int(cursor.lastrowid)

    def latest_finding_calibration(self) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM finding_calibrations ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        try:
            report = json.loads(row["report_json"])
        except ValueError:
            return None
        return {**report, "calibration_id": int(row["id"])}

    def record_policy_replay(
        self,
        *,
        policy_name: str,
        policy_version: str,
        parameters: Mapping[str, Any] | None,
        training_cutoff: str | None,
        evaluation_window: Mapping[str, Any] | None,
        corpus_size: int,
        simulation_budget: int,
        seed: int,
        metrics: Mapping[str, Any],
        comparison_id: str | None = None,
        is_baseline: bool = False,
        created_at: str | None = None,
    ) -> int:
        """Append one policy-replay result (P5.4 policy versioning)."""
        with self._tx() as conn:
            cursor = conn.execute(
                """INSERT INTO policy_replay_runs(
                       comparison_id, policy_name, policy_version, parameters_json, training_cutoff,
                       evaluation_window_json, corpus_size, simulation_budget, seed, is_baseline,
                       metrics_json, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    comparison_id, str(policy_name), str(policy_version),
                    json.dumps(dict(parameters or {}), sort_keys=True, default=str),
                    training_cutoff,
                    json.dumps(dict(evaluation_window), sort_keys=True) if evaluation_window else None,
                    int(corpus_size), int(simulation_budget), int(seed), int(bool(is_baseline)),
                    json.dumps(dict(metrics), sort_keys=True, default=str),
                    created_at or now_iso(),
                ),
            )
        return int(cursor.lastrowid)

    def policy_replay_runs(self, comparison_id: str | None = None, *, limit: int | None = None) -> list[dict[str, Any]]:
        where = "WHERE comparison_id=?" if comparison_id is not None else ""
        params: list[Any] = [comparison_id] if comparison_id is not None else []
        sql = f"SELECT * FROM policy_replay_runs {where} ORDER BY id"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        result: list[dict[str, Any]] = []
        for row in self._conn.execute(sql, params):
            payload = dict(row)
            for key in ("parameters_json", "evaluation_window_json", "metrics_json"):
                try:
                    payload[key.removesuffix("_json")] = json.loads(payload[key]) if payload[key] else None
                except ValueError:
                    payload[key.removesuffix("_json")] = None
            result.append(payload)
        return result

    def get_candidate(self, candidate_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        return dict(row) if row else None

    def find_candidate(self, expression: str, settings: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        key = canonical.canonical_key(expression, settings)
        row = self._conn.execute("SELECT * FROM candidates WHERE canonical_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def set_status(
        self,
        candidate_id: int,
        status: str,
        *,
        reason: str | None = None,
        force: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> str:
        """Move a candidate to ``status`` along an allowed path; returns the previous status."""
        if status not in CANDIDATE_STATUSES:
            raise ValueError(f"unknown status: {status}")
        owned = conn is None
        conn = conn or self._conn
        if owned:
            self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            if row is None:
                raise KeyError(f"candidate {candidate_id} not found")
            previous = row["status"]
            self._set_status(conn, row, status, now_iso(), reason=reason, force=force)
            if owned:
                conn.execute("COMMIT")
        except BaseException:
            if owned:
                conn.execute("ROLLBACK")
            raise
        return previous

    def _set_status(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        status: str,
        timestamp: str,
        *,
        reason: str | None = None,
        force: bool = False,
    ) -> None:
        """Internal transition; validates the state machine unless ``force`` is set."""
        if not force and transition_path(row["status"], status) is None:
            raise ValueError(f"illegal transition {row['status']} -> {status} for candidate {row['id']}")
        updates: list[str] = ["status=?", "updated_at=?"]
        params: list[Any] = [status, timestamp]
        if reason is not None:
            updates.append("failure_reason=?")
            params.append(reason)
        if status in ("ACTIVE", "REJECTED"):
            updates.extend(["worker_id=NULL", "lease_until=NULL"])
        params.append(row["id"])
        conn.execute(f"UPDATE candidates SET {', '.join(updates)} WHERE id=?", params)
        self.log_event(
            "candidate", row["id"], "status", from_status=row["status"], to_status=status,
            payload={"reason": reason} if reason else None, conn=conn,
        )

    def _requeue(
        self,
        conn: sqlite3.Connection,
        candidate: sqlite3.Row | None,
        simulation: sqlite3.Row | None,
        timestamp: str,
        *,
        reason: str,
    ) -> QueueOutcome:
        if candidate is None:
            return QueueOutcome("in_flight", simulation["canonical_key"] if simulation else "", None, None)
        self._set_status(conn, candidate, "QUEUED", timestamp, reason=None)
        conn.execute("UPDATE candidates SET worker_id=NULL, lease_until=NULL WHERE id=?", (candidate["id"],))
        if simulation is not None:
            conn.execute(
                "UPDATE simulations SET status='QUEUED', worker_id=NULL, updated_at=? WHERE canonical_key=?",
                (timestamp, candidate["canonical_key"]),
            )
        self.log_event(
            "candidate", candidate["id"], "lease_recovered", from_status=candidate["status"], to_status="QUEUED",
            payload={"reason": reason}, conn=conn,
        )
        return QueueOutcome("requeued", candidate["canonical_key"], candidate["id"], "QUEUED")

    # -- simulation cache and results --------------------------------------

    def cache_lookup(self, expression: str, settings: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        """Cached metrics for an exact completed request, or None."""
        key = canonical.canonical_key(expression, settings)
        row = self._conn.execute(
            "SELECT * FROM simulations WHERE canonical_key=? AND status='DONE'", (key,)
        ).fetchone()
        return self._cached_result(row) if row else None

    @staticmethod
    def _cached_result(simulation: sqlite3.Row) -> dict[str, Any]:
        payload = dict(simulation)
        payload["checks"] = json.loads(payload["checks_json"]) if payload.get("checks_json") else []
        return payload

    def _upsert_simulation(
        self,
        conn: sqlite3.Connection,
        key: str,
        candidate_id: int | None,
        expression: str,
        normalized_expression: str,
        settings_json: str,
        status: str,
        timestamp: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO simulations(
                canonical_key, candidate_id, expression, normalized_expression, settings_json,
                status, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(canonical_key) DO UPDATE SET
                candidate_id=COALESCE(excluded.candidate_id, simulations.candidate_id),
                status=excluded.status,
                updated_at=excluded.updated_at
            """,
            (key, candidate_id, expression, normalized_expression, settings_json, status, timestamp, timestamp),
        )

    def claim_simulation(
        self, worker_id: str, lease_seconds: float = 1800.0, candidate_id: int | None = None
    ) -> dict[str, Any] | None:
        """Atomically lease a QUEUED candidate (a specific one, else highest priority)."""
        timestamp = now_iso()
        with self._tx() as conn:
            if candidate_id is None:
                row = conn.execute(
                    """
                    SELECT * FROM candidates
                    WHERE status='QUEUED' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                    ORDER BY priority DESC, id ASC LIMIT 1
                    """,
                    (timestamp,),
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
                if row is not None and (
                    row["status"] != "QUEUED"
                    or (row["next_attempt_at"] is not None and row["next_attempt_at"] > timestamp)
                ):
                    row = None
            if row is None:
                return None
            attempt = int(row["attempt_count"]) + 1
            cursor = conn.execute(
                """
                UPDATE candidates SET status='SIMULATING', worker_id=?, lease_until=?, attempt_count=?,
                       next_attempt_at=NULL, updated_at=?
                WHERE id=? AND status='QUEUED'
                """,
                (worker_id, plus_seconds_iso(lease_seconds), attempt, timestamp, row["id"]),
            )
            if cursor.rowcount != 1:  # lost the race to another worker
                return None
            conn.execute(
                "UPDATE simulations SET status='RUNNING', attempts=?, worker_id=?, updated_at=? WHERE canonical_key=?",
                (attempt, worker_id, timestamp, row["canonical_key"]),
            )
            self.log_event(
                "candidate", row["id"], "simulation_claimed", from_status="QUEUED", to_status="SIMULATING",
                payload={"worker_id": worker_id, "attempt": attempt}, conn=conn,
            )
            return self.get_candidate(int(row["id"]))

    def mark_simulation_started(
        self,
        candidate_id: int,
        simulation_id: str,
        *,
        worker_id: str | None = None,
        lease_seconds: float | None = None,
    ) -> None:
        """Remember the BRAIN simulation id so a restarted worker can keep polling it."""
        timestamp = now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            if row is None:
                raise KeyError(f"candidate {candidate_id} not found")
            updates = ["simulation_id=?", "updated_at=?"]
            params: list[Any] = [simulation_id, timestamp]
            if worker_id is not None:
                updates.append("worker_id=?")
                params.append(worker_id)
            if lease_seconds is not None:
                updates.append("lease_until=?")
                params.append(plus_seconds_iso(lease_seconds))
            params.append(candidate_id)
            conn.execute(f"UPDATE candidates SET {', '.join(updates)} WHERE id=?", params)
            conn.execute(
                "UPDATE simulations SET simulation_id=?, status='RUNNING', worker_id=COALESCE(?, worker_id), updated_at=? "
                "WHERE canonical_key=?",
                (simulation_id, worker_id, timestamp, row["canonical_key"]),
            )
            self.log_event("candidate", candidate_id, "simulation_started", to_status="SIMULATING",
                           payload={"simulation_id": simulation_id}, conn=conn)

    def release_claim(self, candidate_id: int, reason: str = "released") -> None:
        """Give a claimed-but-not-submitted candidate back to the queue (429, interrupt)."""
        timestamp = now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            if row is None or row["status"] != "SIMULATING":
                return
            conn.execute(
                "UPDATE candidates SET worker_id=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                (timestamp, candidate_id),
            )
            self._set_status(conn, row, "QUEUED", timestamp)
            conn.execute(
                "UPDATE simulations SET status='QUEUED', worker_id=NULL, updated_at=? WHERE canonical_key=?",
                (timestamp, row["canonical_key"]),
            )
            self.log_event("candidate", candidate_id, "claim_released", from_status="SIMULATING",
                           to_status="QUEUED", payload={"reason": reason}, conn=conn)

    def requeue_due_retries(self, max_attempts: int = 3) -> list[int]:
        """Move RETRY candidates whose backoff window elapsed back to QUEUED.

        Turns a transient BRAIN failure into work the scheduler picks up again, while
        a candidate that keeps failing stops consuming slots (retry policy).
        """
        timestamp = now_iso()
        requeued: list[int] = []
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT c.* FROM candidates c JOIN simulations s ON s.canonical_key = c.canonical_key
                WHERE c.status='RETRY' AND (c.next_attempt_at IS NULL OR c.next_attempt_at <= ?)
                      AND s.status <> 'DONE' AND c.attempt_count < ?
                ORDER BY c.id
                """,
                (timestamp, max_attempts),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE candidates SET worker_id=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                    (timestamp, row["id"]),
                )
                self._set_status(conn, row, "QUEUED", timestamp)
                conn.execute(
                    "UPDATE simulations SET status='QUEUED', updated_at=? WHERE canonical_key=?",
                    (timestamp, row["canonical_key"]),
                )
                requeued.append(int(row["id"]))
        return requeued

    def list_queued(self, limit: int | None = None, *, due_only: bool = False) -> list[dict[str, Any]]:
        """Candidates waiting for a simulation slot, priority-first.

        ``due_only`` excludes candidates the successive-halving gate deferred:
        they stay QUEUED but are not claimable until their base signal reports or the
        deferral horizon passes.
        """
        sql = "SELECT * FROM candidates WHERE status='QUEUED'"
        if due_only:
            sql += " AND (next_attempt_at IS NULL OR next_attempt_at <= ?)"
        sql += " ORDER BY priority DESC, id ASC"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        params: tuple[Any, ...] = (now_iso(),) if due_only else ()
        return [dict(row) for row in self._conn.execute(sql, params)]

    def defer_candidate(self, candidate_id: int, reason: str, until: str | None) -> None:
        """Hold a candidate back without leaving the QUEUED lifecycle."""
        with self._tx() as conn:
            conn.execute(
                "UPDATE candidates SET next_attempt_at=?, gate_reason=?, updated_at=? WHERE id=? AND status='QUEUED'",
                (until, reason, now_iso(), candidate_id),
            )
            self.log_event("candidate", candidate_id, "deferred", payload={"reason": reason, "until": until}, conn=conn)

    def promote_deferred(self, candidate_ids: Iterable[int], reason: str = "base_signal_passed") -> int:
        """Release deferred candidates so the scheduler can claim them again."""
        ids = [int(candidate_id) for candidate_id in candidate_ids]
        if not ids:
            return 0
        timestamp = now_iso()
        promoted = 0
        with self._tx() as conn:
            for candidate_id in ids:
                cursor = conn.execute(
                    "UPDATE candidates SET next_attempt_at=NULL, gate_reason=NULL, updated_at=? "
                    "WHERE id=? AND status='QUEUED' AND gate_reason IS NOT NULL",
                    (timestamp, candidate_id),
                )
                if cursor.rowcount:
                    promoted += 1
                    self.log_event("candidate", candidate_id, "promoted", to_status="QUEUED",
                                   payload={"reason": reason}, conn=conn)
        return promoted

    def record_structure_budget(self, entries: Iterable[Mapping[str, Any]]) -> int:
        """Persist per-structure search budget and lineage evidence.

        This is the funnel's memory: how many simulations a structure spent, how many
        passed, how many variants it was allowed, and whether it is expanding or stopped.
        """
        timestamp = now_iso()
        rows = list(entries)
        with self._tx() as conn:
            for entry in rows:
                conn.execute(
                    """
                    INSERT INTO structure_budget(skeleton_hash, family, attempts, passes, variants, budget,
                           status, updated_at)
                    VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(skeleton_hash) DO UPDATE SET
                        family=excluded.family, attempts=excluded.attempts, passes=excluded.passes,
                        variants=excluded.variants, budget=excluded.budget, status=excluded.status,
                        updated_at=excluded.updated_at
                    """,
                    (
                        str(entry.get("skeleton") or ""),
                        entry.get("family"),
                        int(entry.get("attempts") or 0),
                        int(entry.get("passes") or 0),
                        int(entry.get("variants") or 0),
                        int(entry.get("budget") or 0),
                        str(entry.get("status") or "unproven"),
                        timestamp,
                    ),
                )
        return len(rows)

    def structure_budgets(self) -> list[dict[str, Any]]:
        """Stored per-structure budget/lineage rows, most-attempted first."""
        return [dict(row) for row in self._conn.execute(
            "SELECT * FROM structure_budget ORDER BY attempts DESC, skeleton_hash"
        )]

    def skeleton_outcomes(self) -> dict[str, dict[str, int]]:
        """Per-skeleton evidence: attempted simulations and passing members."""
        rows = self._conn.execute(
            """
            SELECT COALESCE(skeleton_hash, '') AS skeleton,
                   SUM(CASE WHEN attempt_count > 0 THEN 1 ELSE 0 END) AS attempted,
                   SUM(CASE WHEN status IN ('IS_PASS','CORR_PASS','SUBMISSION_READY','SUBMITTING','ACTIVE')
                            THEN 1 ELSE 0 END) AS passed,
                   COUNT(*) AS total
            FROM candidates GROUP BY skeleton
            """
        )
        return {
            str(row["skeleton"]): {
                "attempted": int(row["attempted"] or 0),
                "passed": int(row["passed"] or 0),
                "total": int(row["total"] or 0),
            }
            for row in rows
        }

    def running_simulations(self) -> list[dict[str, Any]]:
        """Leased simulations, with the BRAIN handle needed to resume polling them."""
        rows = self._conn.execute(
            """
            SELECT c.id, c.canonical_key, c.expression, c.normalized_expression, c.simulation_id,
                   c.worker_id, c.lease_until, c.attempt_count, c.settings_json, c.priority
            FROM candidates c JOIN simulations s ON s.canonical_key = c.canonical_key
            WHERE c.status='SIMULATING' AND s.simulation_id IS NOT NULL
            ORDER BY c.id
            """
        )
        return [dict(row) for row in rows]

    def record_ranking(
        self,
        candidate_id: int,
        components: Mapping[str, float],
        priority: float,
        reasons: Mapping[str, Any] | None = None,
    ) -> None:
        """Persist the ranking components, not only the final score."""
        timestamp = now_iso()
        with self._tx() as conn:
            conn.execute(
                "UPDATE candidates SET priority=?, expected_quality=?, novelty_score=?, failure_risk=?, updated_at=? "
                "WHERE id=?",
                (
                    priority,
                    components.get("expected_quality"),
                    components.get("novelty"),
                    components.get("failure_risk"),
                    timestamp,
                    candidate_id,
                ),
            )
            self.log_event("candidate", candidate_id, "ranked", payload={**components, "priority": priority,
                                                                          "reasons": reasons or {}}, conn=conn)

    def record_simulation_result(
        self,
        *,
        candidate_id: int | None = None,
        canonical_key: str | None = None,
        status: str = "DONE",
        metrics: Mapping[str, Any] | None = None,
        checks: Iterable[Mapping[str, Any]] | None = None,
        brain_alpha_id: str | None = None,
        simulation_id: str | None = None,
        error: str | None = None,
        retry_delay_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        """Persist one finished simulation; DONE results are cached and IS-gated.

        Called the moment a result lands so an interrupt cannot lose it.
        """
        if status not in SIMULATION_STATUSES:
            raise ValueError(f"unknown simulation status: {status}")
        metrics = dict(metrics or {})
        check_list = [c for c in (checks or []) if isinstance(c, Mapping)]
        timestamp = now_iso()
        if candidate_id is None and canonical_key is None:
            raise ValueError("record_simulation_result needs candidate_id or canonical_key")

        with self._tx() as conn:
            row = None
            if candidate_id is not None:
                row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            if row is None and canonical_key is not None:
                row = conn.execute("SELECT * FROM candidates WHERE canonical_key=?", (canonical_key,)).fetchone()
            if row is None:
                raise KeyError(f"candidate not found (id={candidate_id}, key={canonical_key})")
            key = row["canonical_key"]

            passed, reason = (False, error or "simulation error")
            if status == "DONE":
                passed, reason = is_gate(metrics, check_list)

            conn.execute(
                """
                UPDATE simulations SET status=?, brain_alpha_id=?, simulation_id=?, sharpe=?, fitness=?,
                       turnover=?, drawdown=?, is_pass=?, checks_json=?, error=?, updated_at=?,
                       completed_at=CASE WHEN ?='DONE' THEN ? ELSE completed_at END
                WHERE canonical_key=?
                """,
                (
                    status, brain_alpha_id, simulation_id, metrics.get("sharpe"), metrics.get("fitness"),
                    metrics.get("turnover"), metrics.get("drawdown"), int(passed) if status == "DONE" else None,
                    json.dumps(check_list) if check_list else None, error, timestamp, status, timestamp, key,
                ),
            )
            if status == "DONE":
                conn.execute(
                    """
                    UPDATE candidates SET brain_alpha_id=?, simulation_id=?, sharpe=?, fitness=?, turnover=?,
                           drawdown=?, is_pass=?, attempt_count=?, worker_id=NULL, lease_until=NULL,
                           next_attempt_at=NULL, updated_at=? WHERE id=?
                    """,
                    (
                        brain_alpha_id, simulation_id, metrics.get("sharpe"), metrics.get("fitness"),
                        metrics.get("turnover"), metrics.get("drawdown"), int(passed),
                        max(int(row["attempt_count"]), 1), timestamp, row["id"],
                    ),
                )
                target = "IS_PASS" if passed else "REJECTED"
                if transition_path(row["status"], target) is not None:
                    self._set_status(conn, row, target, timestamp, reason=reason or None)
                else:
                    # A replayed/late result must never drag a candidate backwards
                    # (SUBMISSION_READY or ACTIVE already passed the IS gate).
                    self.log_event("candidate", row["id"], "result_status_ignored",
                                   from_status=row["status"], to_status=target, conn=conn)
            else:
                conn.execute(
                    """
                    UPDATE candidates SET failure_reason=?, worker_id=NULL, lease_until=NULL,
                           next_attempt_at=?, updated_at=? WHERE id=?
                    """,
                    (error, plus_seconds_iso(retry_delay_seconds) if retry_delay_seconds else None, timestamp, row["id"]),
                )
                self._set_status(conn, row, "RETRY", timestamp, reason=error)

            self.log_event(
                "simulation", row["id"], "result", from_status="RUNNING", to_status=status,
                payload={
                    "is_pass": bool(passed) if status == "DONE" else None,
                    "reason": reason or None,
                    "sharpe": metrics.get("sharpe"),
                    "fitness": metrics.get("fitness"),
                    "turnover": metrics.get("turnover"),
                    "brain_alpha_id": brain_alpha_id,
                },
                conn=conn,
            )

        candidate = self.get_candidate(int(row["id"]))
        if status == "DONE" and passed:
            # A candidate that clears the IS gate joins the submission queue.
            self.auto_enqueue_submission(int(row["id"]), candidate)
        return candidate

    def recover_expired_leases(self, lease_seconds: float | None = None) -> dict[str, int]:
        """Reclaim work left behind by a killed process.

        An expired SIMULATING lease becomes RETRY. An expired SUBMITTING lease is different:
        if the POST had already left the process (`post_attempted_at` set) the row becomes
        CHECK_PENDING, i.e. it must be reconciled against BRAIN before any retry; only a
        lease that never reached the POST returns to READY for a normal retry.
        """
        reference = now_iso()
        recovered = {"simulations": 0, "submissions": 0}
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM candidates WHERE status='SIMULATING' AND (lease_until IS NULL OR lease_until <= ?)",
                (reference,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE candidates SET next_attempt_at=?, worker_id=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                    (reference if lease_seconds is None else plus_seconds_iso(lease_seconds), reference, row["id"]),
                )
                self._set_status(conn, row, "RETRY", reference, reason="lease_expired")
                conn.execute(
                    "UPDATE simulations SET status='ERROR', error='lease_expired', updated_at=? WHERE canonical_key=?",
                    (reference, row["canonical_key"]),
                )
                recovered["simulations"] += 1

            submissions = conn.execute(
                "SELECT * FROM submissions WHERE status='SUBMITTING' AND (lease_until IS NULL OR lease_until <= ?)",
                (reference,),
            ).fetchall()
            for submission in submissions:
                attempted = bool(submission["post_attempted_at"])
                target = "CHECK_PENDING" if attempted else "READY"
                message = (
                    "lease_expired: POST outcome unknown, reconcile against BRAIN"
                    if attempted else "lease_expired: never POSTed"
                )
                conn.execute(
                    "UPDATE submissions SET status=?, worker_id=NULL, lease_until=NULL, message=?, "
                    "next_attempt_at=NULL, last_error=?, updated_at=? WHERE id=?",
                    (target, message, message, reference, submission["id"]),
                )
                self.log_event(
                    "submission", submission["id"], "lease_expired", from_status="SUBMITTING", to_status=target,
                    payload={"reason": message}, conn=conn,
                )
                self._apply_candidate_submission_status(conn, int(submission["candidate_id"]), target, reference, message)
                recovered["submissions"] += 1
        return recovered

    def auto_enqueue_submission(self, candidate_id: int, candidate: Mapping[str, Any] | None = None) -> int | None:
        """Move a passing candidate into the submission queue, or record why not."""
        candidate = candidate or self.get_candidate(candidate_id)
        if candidate is None:
            return None
        allowed, reasons = submission_gate(candidate, active_keys=self.active_keys())
        if not allowed:
            self.log_event("candidate", candidate_id, "submission_gate_failed", payload={"reasons": reasons})
            return None
        priority = float(candidate.get("priority") or 0.0)
        try:
            import ranking  # local import keeps the store free of scoring dependencies

            priority = ranking.submission_priority(candidate, ranking.build_context(self)).priority
        except Exception:  # scoring must never block a queue entry
            pass
        return self.enqueue_submission(candidate_id, priority=priority)

    def active_keys(self) -> set[str]:
        """canonical_keys and alpha ids already ACTIVE, so they are never re-submitted."""
        keys: set[str] = set()
        for row in self._conn.execute("SELECT brain_alpha_id, canonical_key FROM active_alphas"):
            if row["brain_alpha_id"]:
                keys.add(str(row["brain_alpha_id"]))
            if row["canonical_key"]:
                keys.add(str(row["canonical_key"]))
        for row in self._conn.execute("SELECT brain_alpha_id, canonical_key FROM candidates WHERE status='ACTIVE'"):
            if row["brain_alpha_id"]:
                keys.add(str(row["brain_alpha_id"]))
            keys.add(str(row["canonical_key"]))
        return keys

    # -- submissions (build on these primitives) ---------------------------

    def enqueue_submission(self, candidate_id: int, *, priority: float | None = None) -> int:
        """Queue a candidate for submission; reuses the open row instead of duplicating it."""
        timestamp = now_iso()
        with self._tx() as conn:
            candidate = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            if candidate is None:
                raise KeyError(f"candidate {candidate_id} not found")
            if candidate["status"] != "SUBMISSION_READY":
                self._set_status(conn, candidate, "SUBMISSION_READY", timestamp)
            # Default submission priority reflects settled quality, while an explicit
            # priority remains authoritative for callers such as the ranked worker.
            if priority is None:
                quality_priority = float(candidate["priority"] or 0.0)
                if isinstance(candidate["sharpe"], (int, float)) and isinstance(candidate["fitness"], (int, float)):
                    quality_priority = max(quality_priority, float(candidate["sharpe"]) + float(candidate["fitness"]))
            else:
                quality_priority = float(priority)
            if priority is None:
                # An explicit manual enqueue/requeue means "work on this next";
                # automatic enqueue always supplies its ranked priority explicitly.
                queued_max = conn.execute(
                    "SELECT MAX(priority) AS value FROM submissions WHERE status IN ('READY','RETRY')"
                ).fetchone()["value"]
                if queued_max is not None:
                    quality_priority = max(quality_priority, float(queued_max) + 1e-6)
            # One open submission row per candidate: a terminal row is history, any
            # other row is reused so RETRY/CHECK_PENDING work is never duplicated.
            terminal = sorted(FINAL_SUBMISSION_STATUSES)
            placeholders = ",".join("?" for _ in terminal)
            open_row = conn.execute(
                f"SELECT id FROM submissions WHERE candidate_id=? AND status NOT IN ({placeholders}) "
                "ORDER BY id DESC LIMIT 1",
                (candidate_id, *terminal),
            ).fetchone()
            if open_row is not None:
                conn.execute(
                    "UPDATE submissions SET status='READY', next_attempt_at=NULL, worker_id=NULL, lease_until=NULL, "
                    "last_reconciled_at=NULL, priority=?, updated_at=? WHERE id=?",
                    (quality_priority, timestamp, open_row["id"]),
                )
                self.log_event("submission", open_row["id"], "requeued", to_status="READY",
                               payload={"candidate_id": candidate_id}, conn=conn)
                return int(open_row["id"])
            # Submission IDs are an independent domain: allocate explicitly above
            # both current ID spaces so diagnostics cannot confuse row identities.
            candidate_max = int(conn.execute("SELECT COALESCE(MAX(id), 0) AS value FROM candidates").fetchone()["value"] or 0)
            submission_max = int(conn.execute("SELECT COALESCE(MAX(id), 0) AS value FROM submissions").fetchone()["value"] or 0)
            submission_id = max(candidate_max, submission_max) + 1
            cursor = conn.execute(
                """
                INSERT INTO submissions(id, candidate_id, brain_alpha_id, status, priority, created_at, updated_at)
                VALUES(?,?,?, 'READY', ?, ?, ?)
                """,
                (submission_id, candidate_id, candidate["brain_alpha_id"], quality_priority, timestamp, timestamp),
            )
            submission_id = int(cursor.lastrowid)
            self.log_event("submission", submission_id, "ready", to_status="READY",
                           payload={"candidate_id": candidate_id}, conn=conn)
            return submission_id

    def claim_submission(
        self,
        worker_id: str,
        lease_seconds: float = 1800.0,
        *,
        max_attempts: int = DEFAULT_SUBMISSION_MAX_ATTEMPTS,
        ready_only: bool = False,
    ) -> dict[str, Any] | None:
        """Lease the highest-priority claimable submission (the anti-duplicate lock).

        READY rows and RETRY rows whose backoff window elapsed are both claimable: a
        transient failure must retry automatically instead of waiting for manual enqueue.
        ``ready_only`` restores the old behaviour for callers that only want fresh work.
        """
        timestamp = now_iso()
        statuses = ("READY",) if ready_only else ("READY", "RETRY")
        placeholders = ",".join("?" for _ in statuses)
        with self._tx() as conn:
            row = conn.execute(
                f"""
                SELECT s.*, c.canonical_key, c.brain_alpha_id AS candidate_alpha_id
                FROM submissions s JOIN candidates c ON c.id = s.candidate_id
                WHERE s.status IN ({placeholders})
                      AND (s.next_attempt_at IS NULL OR s.next_attempt_at <= ?)
                      AND s.attempt < ?
                ORDER BY s.priority DESC, s.id ASC LIMIT 1
                """,
                (*statuses, timestamp, int(max_attempts)),
            ).fetchone()
            if row is None:
                return None
            cursor = conn.execute(
                "UPDATE submissions SET status='SUBMITTING', worker_id=?, lease_until=?, attempt=attempt+1, "
                "next_attempt_at=NULL, updated_at=? WHERE id=? AND status=?",
                (worker_id, plus_seconds_iso(lease_seconds), timestamp, row["id"], row["status"]),
            )
            if cursor.rowcount != 1:
                return None
            self.log_event(
                "submission", row["id"], "claimed", from_status=row["status"], to_status="SUBMITTING",
                payload={"worker_id": worker_id, "attempt": int(row["attempt"]) + 1}, conn=conn,
            )
            return dict(conn.execute("SELECT * FROM submissions WHERE id=?", (row["id"],)).fetchone())

    def finish_submission(
        self,
        submission_id: int,
        status: str,
        *,
        message: str | None = None,
        max_corr: float | None = None,
        max_corr_alpha_id: str | None = None,
        brain_alpha_id: str | None = None,
        max_attempts: int | None = None,
        retry_delay: float | None = None,
    ) -> None:
        """Record a submission outcome and mirror it onto the candidate.

        ``RETRY`` gets an explicit backoff window derived from the attempt count and turns
        into ``EXHAUSTED`` once the budget is spent, so transient failures retry on their
        own and hopeless ones stop consuming the queue. Terminal rows never move again.
        """
        if status not in SUBMISSION_STATUSES:
            raise ValueError(f"unknown submission status: {status}")
        timestamp = now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
            if row is None:
                raise KeyError(f"submission {submission_id} not found")
            if not submission_transition_allowed(str(row["status"]), status):
                raise ValueError(
                    f"illegal submission transition {row['status']} -> {status} for submission {submission_id}"
                )

            attempt = max(int(row["attempt"] or 0), 1)
            if status == "RETRY":
                limit = DEFAULT_SUBMISSION_MAX_ATTEMPTS if max_attempts is None else int(max_attempts)
                if attempt >= limit:
                    suffix = f"max submission attempts ({limit}) exhausted"
                    message = f"{message} | {suffix}" if message else suffix
                    status = "EXHAUSTED"
            next_attempt = None
            if status == "RETRY":
                next_attempt = plus_seconds_iso(
                    submission_retry_delay(attempt) if retry_delay is None else retry_delay
                )
            if status == "CHECK_PENDING":
                self._mark_submission_posted(conn, submission_id, timestamp)
            conn.execute(
                """
                UPDATE submissions SET status=?, message=?, max_corr=COALESCE(?, max_corr),
                       max_corr_alpha_id=COALESCE(?, max_corr_alpha_id), brain_alpha_id=COALESCE(?, brain_alpha_id),
                       next_attempt_at=?, worker_id=NULL, lease_until=NULL, updated_at=? WHERE id=?
                """,
                (status, message, max_corr, max_corr_alpha_id, brain_alpha_id, next_attempt, timestamp, submission_id),
            )
            if status != "CHECK_PENDING":
                # The pending streak is over, so its reconcile stamp must not throttle a
                # later cycle (reconcile -> READY -> re-POST lands back in CHECK_PENDING).
                conn.execute("UPDATE submissions SET last_reconciled_at=NULL WHERE id=?", (submission_id,))
            self.log_event("submission", submission_id, "result", from_status=row["status"], to_status=status,
                           payload={"message": message, "max_corr": max_corr, "attempt": attempt}, conn=conn)

            self._apply_candidate_submission_status(conn, int(row["candidate_id"]), status, timestamp, message)
            if status == "ACTIVE":
                candidate = conn.execute("SELECT * FROM candidates WHERE id=?", (row["candidate_id"],)).fetchone()
                alpha_id = brain_alpha_id or (candidate["brain_alpha_id"] if candidate is not None else None)
                if alpha_id and candidate is not None:
                    # Identity comes from the stored candidate row, never a reconstruction from
                    # defaults: non-default settings must keep their canonical key.
                    self._upsert_active_from_candidate(conn, str(alpha_id), candidate)

    def _apply_candidate_submission_status(
        self,
        conn: sqlite3.Connection,
        candidate_id: int,
        submission_status: str,
        timestamp: str,
        reason: str | None,
    ) -> None:
        """Mirror a submission verdict on its candidate using the explicit mapping table."""
        candidate = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
        if candidate is None:
            return
        target = SUBMISSION_TO_CANDIDATE_STATUS.get(submission_status)
        if target is None or candidate["status"] == target:
            return
        if transition_path(candidate["status"], target) is None:
            return
        self._set_status(conn, candidate, target, timestamp, reason=reason)

    def mark_submission_posted(self, submission_id: int) -> None:
        """Write-ahead marker recorded immediately before POST /alphas/{id}/submit.

        It is what lets recovery tell "crashed before the request" (safe to retry) from
        "crashed after the request" (POST outcome unknown, reconcile against BRAIN).
        """
        timestamp = now_iso()
        with self._tx() as conn:
            self._mark_submission_posted(conn, submission_id, timestamp)
            self.log_event("submission", submission_id, "post_attempted", to_status="SUBMITTING", conn=conn)

    def _mark_submission_posted(self, conn: sqlite3.Connection, submission_id: int, timestamp: str) -> None:
        # Always the *latest* POST: the reconcile POST-grace window is measured from the
        # last request that may have reached BRAIN. Keeping the first attempt's timestamp
        # would let a retry's reconcile trust an expired grace and re-enqueue immediately.
        conn.execute(
            "UPDATE submissions SET post_attempted_at=?, updated_at=? WHERE id=?",
            (timestamp, timestamp, submission_id),
        )

    # -- submission check cache -------------------------------------------

    def record_submission_checks(
        self,
        brain_alpha_id: str,
        checks: Iterable[Mapping[str, Any]],
        *,
        submission_id: int | None = None,
        candidate_id: int | None = None,
    ) -> int:
        """Upsert the latest observed result of every submission check for an alpha.

        Called after each ``BrainClient.submit_checks`` fetch. Upsert rather than append:
        the table answers "what does BRAIN currently say about this alpha", and a check
        result is fixed per alpha (PENDING flips to PASS/FAIL exactly once). The raw check
        payload is kept so a later session does not have to re-query BRAIN to replay it.
        """
        timestamp = now_iso()
        written = 0
        with self._tx() as conn:
            for check in checks:
                if not isinstance(check, Mapping):
                    continue
                name = str(check.get("name") or "").strip()
                if not name:
                    continue
                value = check.get("value")
                limit = check.get("limit")
                conn.execute(
                    """
                    INSERT INTO submission_checks(
                        brain_alpha_id, name, submission_id, candidate_id, result, value,
                        limit_value, payload_json, fetched_at)
                    VALUES(?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(brain_alpha_id, name) DO UPDATE SET
                        submission_id=excluded.submission_id,
                        candidate_id=excluded.candidate_id,
                        result=excluded.result,
                        value=excluded.value,
                        limit_value=excluded.limit_value,
                        payload_json=excluded.payload_json,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        str(brain_alpha_id), name, submission_id, candidate_id,
                        str(check.get("result")) if check.get("result") is not None else None,
                        float(value) if isinstance(value, (int, float)) else None,
                        float(limit) if isinstance(limit, (int, float)) else None,
                        json.dumps(dict(check), sort_keys=True, default=str),
                        timestamp,
                    ),
                )
                written += 1
        return written

    def latest_submission_checks(self, brain_alpha_id: str) -> list[dict[str, Any]]:
        """Last observed snapshot of an alpha's submission checks (empty when never fetched).

        Rows are shaped like BRAIN's own check payloads, so the same verdict helpers work
        on cached and freshly fetched checks.
        """
        rows = self._conn.execute(
            "SELECT name, result, value, limit_value, payload_json FROM submission_checks "
            "WHERE brain_alpha_id=? ORDER BY name",
            (str(brain_alpha_id),),
        ).fetchall()
        checks: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"] or "{}"))
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload.setdefault("name", str(row["name"]))
            payload.setdefault("result", row["result"])
            if row["value"] is not None:
                payload.setdefault("value", row["value"])
            checks.append(payload)
        return checks

    def claim_reconcile(
        self,
        submission_id: int,
        *,
        ttl_seconds: float = DEFAULT_RECONCILE_TTL_SECONDS,
        owner: str | None = None,
    ) -> bool:
        """Atomically claim a CHECK_PENDING row for one reconciliation query.

        The claim stamps ``last_reconciled_at`` *before* BRAIN is called, so two overlapping
        runs cannot both ask about the same alpha, and a row BRAIN still reports PENDING is
        not re-queried until the TTL elapses (``ttl_seconds=0`` disables the throttle). A
        failed query keeps the stamp: waiting out the TTL is the intended back-pressure, so
        transient errors never turn into a retry storm.
        """
        timestamp = now_iso()
        cutoff = plus_seconds_iso(-max(float(ttl_seconds), 0.0))
        with self._tx() as conn:
            row = conn.execute(
                "SELECT status, last_reconciled_at FROM submissions WHERE id=?", (submission_id,)
            ).fetchone()
            if row is None or str(row["status"]) != "CHECK_PENDING":
                return False
            last = row["last_reconciled_at"]
            if ttl_seconds and last and str(last) > cutoff:
                return False
            cursor = conn.execute(
                "UPDATE submissions SET last_reconciled_at=?, updated_at=? "
                "WHERE id=? AND status='CHECK_PENDING' "
                "AND (last_reconciled_at IS NULL OR last_reconciled_at <= ?)",
                (timestamp, timestamp, submission_id, cutoff),
            )
            if cursor.rowcount != 1:
                return False
            self.log_event(
                "submission", submission_id, "reconcile_claimed",
                payload={"owner": owner, "ttl_seconds": ttl_seconds}, conn=conn,
            )
            return True

    def expire_exhausted_submissions(self, max_attempts: int = DEFAULT_SUBMISSION_MAX_ATTEMPTS) -> int:
        """Retire RETRY rows that already spent their attempt budget.

        A safety net for rows written before the retry policy existed; new rows become
        EXHAUSTED inside `finish_submission`.
        """
        timestamp = now_iso()
        expired = 0
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM submissions WHERE status='RETRY' AND attempt >= ?", (int(max_attempts),)
            ).fetchall()
            for row in rows:
                message = f"max submission attempts ({int(max_attempts)}) exhausted"
                conn.execute(
                    "UPDATE submissions SET status='EXHAUSTED', message=?, next_attempt_at=NULL, "
                    "worker_id=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                    (message, timestamp, row["id"]),
                )
                self.log_event("submission", row["id"], "exhausted", from_status="RETRY", to_status="EXHAUSTED",
                               payload={"attempt": row["attempt"], "message": message}, conn=conn)
                expired += 1
        return expired

    # -- ACTIVE portfolio snapshot -----------------------------------------

    def upsert_active_alpha(
        self,
        brain_alpha_id: str,
        *,
        expression: str | None = None,
        settings: Mapping[str, Any] | None = None,
        sharpe: float | None = None,
        fitness: float | None = None,
        turnover: float | None = None,
        pnl_ref: str | None = None,
        canonical_key: str | None = None,
        expression_hash: str | None = None,
        settings_hash: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """Track an ACTIVE alpha so correlation re-checks know when the set changed.

        Callers holding a stored candidate row should pass its canonical identity and
        ``settings_json`` explicitly; recomputing from absent columns would silently
        produce a default-settings key.
        """
        if expression is not None and canonical_key is None:
            canonical_key = canonical.canonical_key(expression, settings)
        if expression is not None and expression_hash is None:
            expression_hash = canonical.expression_hash(expression)
        if expression is not None and settings_hash is None:
            settings_hash = canonical.settings_hash(settings)
        timestamp = now_iso()
        owned = conn is None
        conn = conn or self._conn
        if owned:
            self._conn.execute("BEGIN IMMEDIATE")
        try:
            added = self._upsert_active_alpha_row(
                conn,
                brain_alpha_id,
                canonical_key=canonical_key,
                expression_hash=expression_hash,
                settings_hash=settings_hash,
                sharpe=sharpe,
                fitness=fitness,
                turnover=turnover,
                pnl_ref=pnl_ref,
                timestamp=timestamp,
            )
            if added:  # a membership change invalidates cached correlation checks
                self.bump_active_set_version(conn)
            if owned:
                conn.execute("COMMIT")
        except BaseException:
            if owned:
                conn.execute("ROLLBACK")
            raise

    def _upsert_active_alpha_row(
        self,
        conn: sqlite3.Connection,
        brain_alpha_id: str,
        *,
        canonical_key: str | None,
        expression_hash: str | None,
        settings_hash: str | None,
        sharpe: float | None,
        fitness: float | None,
        turnover: float | None,
        pnl_ref: str | None,
        timestamp: str,
    ) -> bool:
        """Insert/update one ACTIVE row; returns True when the id was not tracked before."""
        existed = conn.execute(
            "SELECT 1 FROM active_alphas WHERE brain_alpha_id=?", (brain_alpha_id,)
        ).fetchone() is not None
        conn.execute(
            """
            INSERT INTO active_alphas(brain_alpha_id, canonical_key, expression_hash, settings_hash, sharpe,
                   fitness, turnover, pnl_ref, first_seen_at, last_seen_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(brain_alpha_id) DO UPDATE SET
                canonical_key=COALESCE(excluded.canonical_key, active_alphas.canonical_key),
                sharpe=COALESCE(excluded.sharpe, active_alphas.sharpe),
                fitness=COALESCE(excluded.fitness, active_alphas.fitness),
                turnover=COALESCE(excluded.turnover, active_alphas.turnover),
                pnl_ref=COALESCE(excluded.pnl_ref, active_alphas.pnl_ref),
                last_seen_at=excluded.last_seen_at
            """,
            (
                brain_alpha_id, canonical_key, expression_hash, settings_hash,
                sharpe, fitness, turnover, pnl_ref, timestamp, timestamp,
            ),
        )
        return not existed

    def _upsert_active_from_candidate(
        self, conn: sqlite3.Connection, brain_alpha_id: str, candidate: Mapping[str, Any]
    ) -> None:
        """Copy a candidate's stored identity and metrics into the live-book snapshot."""
        candidate = dict(candidate)  # sqlite3.Row is not a Mapping but converts cleanly
        added = self._upsert_active_alpha_row(
            conn,
            brain_alpha_id,
            canonical_key=str(candidate["canonical_key"]) if candidate.get("canonical_key") else None,
            expression_hash=str(candidate["expression_hash"]) if candidate.get("expression_hash") else None,
            settings_hash=str(candidate["settings_hash"]) if candidate.get("settings_hash") else None,
            sharpe=candidate.get("sharpe"),
            fitness=candidate.get("fitness"),
            turnover=candidate.get("turnover"),
            pnl_ref=None,
            timestamp=now_iso(),
        )
        if added:
            self.bump_active_set_version(conn)

    def active_alpha_ids(self) -> list[str]:
        return [row["brain_alpha_id"] for row in self._conn.execute(
            "SELECT brain_alpha_id FROM active_alphas ORDER BY brain_alpha_id"
        )]

    def active_set_version(self) -> int:
        """Monotonic version of the ACTIVE book; cached correlation checks pin this."""
        try:
            return int(self.get_meta(META_ACTIVE_SET_VERSION) or 0)
        except (TypeError, ValueError):
            return 0

    def bump_active_set_version(self, conn: sqlite3.Connection | None = None) -> int:
        """Increment the ACTIVE version after a membership change."""
        version = self.active_set_version() + 1
        sql = "INSERT INTO meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        params = (META_ACTIVE_SET_VERSION, str(version))
        if conn is not None:
            conn.execute(sql, params)
            self.log_event("portfolio", "active_set", "version_bumped", payload={"version": version}, conn=conn)
        else:
            with self._tx() as owned:
                owned.execute(sql, params)
                self.log_event("portfolio", "active_set", "version_bumped", payload={"version": version}, conn=owned)
        return version

    def sync_active_set(
        self, alphas: Mapping[str, Mapping[str, Any]] | Iterable[str]
    ) -> dict[str, int]:
        """Reconcile the local snapshot with the platform ACTIVE book.

        ``alphas`` maps each ACTIVE id to its platform IS metrics, or is a plain iterable of
        ids when only membership is known. Metrics are stored for *every* entry, not just
        new ones: SKILL.md 7.2 lets a materially better Sharpe justify a correlated alpha,
        and that decision needs the Sharpe of the alpha the candidate correlates *with*, so
        a membership-only sync would leave the exception permanently unevaluable.

        New ids are recorded and any membership change bumps the version, which is what
        makes every previously cached correlation check stale. Ids that disappeared from
        the platform are kept: their PnL is still a useful correlation reference.
        """
        if isinstance(alphas, Mapping):
            records = {str(key): dict(value) for key, value in alphas.items() if key}
        else:
            records = {str(alpha_id): {} for alpha_id in alphas if alpha_id}
        remote = set(records)
        timestamp = now_iso()
        with self._tx() as conn:
            local = {str(row["brain_alpha_id"]) for row in conn.execute("SELECT brain_alpha_id FROM active_alphas")}
            added = remote - local
            removed = local - remote
            for alpha_id in sorted(remote):
                metrics = records[alpha_id]
                if alpha_id in local and not metrics:
                    continue  # nothing new to record about an already-tracked id
                self._upsert_active_alpha_row(
                    conn, alpha_id, canonical_key=None, expression_hash=None, settings_hash=None,
                    sharpe=metrics.get("sharpe"), fitness=metrics.get("fitness"),
                    turnover=metrics.get("turnover"), pnl_ref=None, timestamp=timestamp,
                )
            version = self.bump_active_set_version(conn) if (added or removed) else self.active_set_version()
        return {"added": len(added), "removed": len(removed), "version": version, "total": len(remote)}

    def active_alpha_sharpes(self) -> dict[str, float]:
        """Sharpe per known ACTIVE alpha (ids with no recorded metric are omitted).

        The local self-correlation gate compares a candidate's Sharpe against the alpha it
        actually correlates with, so it needs this map rather than a book-wide average.
        """
        return {
            str(row["brain_alpha_id"]): float(row["sharpe"])
            for row in self._conn.execute(
                "SELECT brain_alpha_id, sharpe FROM active_alphas WHERE sharpe IS NOT NULL"
            )
        }

    def cache_active_pnl(self, brain_alpha_id: str, dates: Sequence[str], values: Sequence[float]) -> None:
        """Cache an ACTIVE alpha's daily PnL series locally."""
        timestamp = now_iso()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO active_pnl(brain_alpha_id, dates_json, values_json, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(brain_alpha_id) DO UPDATE SET dates_json=excluded.dates_json, "
                "values_json=excluded.values_json, updated_at=excluded.updated_at",
                (brain_alpha_id, json.dumps(list(dates)), json.dumps(list(values)), timestamp),
            )
            conn.execute("UPDATE active_alphas SET pnl_ref=? WHERE brain_alpha_id=?",
                         (f"active_pnl:{brain_alpha_id}", brain_alpha_id))

    def active_pnl(self) -> dict[str, tuple[list[str], list[float]]]:
        """Every locally cached ACTIVE PnL series, keyed by alpha id."""
        cached: dict[str, tuple[list[str], list[float]]] = {}
        for row in self._conn.execute("SELECT * FROM active_pnl"):
            try:
                dates = json.loads(row["dates_json"])
                values = json.loads(row["values_json"])
            except ValueError:
                continue
            cached[str(row["brain_alpha_id"])] = ([str(d) for d in dates], [float(v) for v in values])
        return cached

    def active_pnl_ids(self) -> list[str]:
        return [str(row["brain_alpha_id"]) for row in self._conn.execute(
            "SELECT brain_alpha_id FROM active_pnl ORDER BY brain_alpha_id"
        )]

    def record_correlation_check(
        self,
        candidate_id: int,
        max_corr: float | None,
        max_corr_alpha_id: str | None = None,
        *,
        active_set_version: int | None = None,
        status: str = "ok",
        checked_at: str | None = None,
    ) -> None:
        """Store the local self-correlation result for a candidate.

        ``status`` records *why* a check is unusable (unavailable PnL, too little overlap,
        a flat series, an incomplete book) so the gate can hold the candidate explicitly
        instead of reading a missing number as "low correlation".
        """
        timestamp = checked_at or now_iso()
        with self._tx() as conn:
            conn.execute(
                "UPDATE candidates SET self_corr=?, max_corr_alpha_id=?, corr_checked_at=?, active_set_version=?, "
                "corr_status=?, updated_at=? WHERE id=?",
                (max_corr, max_corr_alpha_id, timestamp, active_set_version, status, timestamp, candidate_id),
            )
            self.log_event(
                "candidate", candidate_id, "correlation_checked",
                payload={"max_corr": max_corr, "max_corr_alpha_id": max_corr_alpha_id,
                         "status": status, "active_set_version": active_set_version}, conn=conn,
            )

    def mark_stale_correlations(self) -> int:
        """Flag cached checks whose ACTIVE version is no longer current."""
        version = self.active_set_version()
        timestamp = now_iso()
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE candidates SET corr_status='stale', updated_at=? "
                "WHERE corr_status IS NOT NULL AND corr_status <> 'stale' AND COALESCE(active_set_version, -1) <> ?",
                (timestamp, version),
            )
            return int(cursor.rowcount or 0)

    def correlation_status(self) -> dict[str, Any]:
        """Observability for the local correlation pipeline (Priority 3)."""
        counts = {str(row["value"]): int(row["n"]) for row in self._conn.execute(
            "SELECT COALESCE(corr_status,'unchecked') AS value, COUNT(*) AS n FROM candidates GROUP BY corr_status"
        )}
        return {
            "active_set_version": self.active_set_version(),
            "active_alphas": len(self.active_alpha_ids()),
            "cached_pnl_series": len(self.active_pnl_ids()),
            "candidate_checks": counts,
        }

    # -- durable knowledge -------------------------------------------------

    @staticmethod
    def _knowledge_privacy(privacy_class: str) -> str:
        value = str(privacy_class or "").upper()
        if value not in PRIVACY_CLASSES:
            raise ValueError(f"privacy_class must be one of {sorted(PRIVACY_CLASSES)}")
        return value

    @staticmethod
    def _knowledge_json(value: Any, *, field_name: str) -> str:
        try:
            return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name} is not JSON-serializable") from exc

    @classmethod
    def _assert_knowledge_safe(cls, values: Any, privacy_class: str) -> str:
        """Reject credentials before they can enter any learning table."""
        privacy = cls._knowledge_privacy(privacy_class)
        encoded = cls._knowledge_json(values, field_name="knowledge payload")
        def has_secret_key(value: Any) -> bool:
            if isinstance(value, Mapping):
                for key, nested in value.items():
                    if re.search(r"(?i)(password|secret|credential|api[_-]?key|token)", str(key)):
                        return True
                    if has_secret_key(nested):
                        return True
            elif isinstance(value, (list, tuple, set)):
                return any(has_secret_key(item) for item in value)
            return False

        if _SECRET_MARKER_RE.search(encoded) or has_secret_key(values):
            raise ValueError("credential-like material cannot enter the learning store")
        if privacy == "SECRET":
            raise ValueError("SECRET data is never accepted by the learning store")
        return privacy

    def record_observation(
        self,
        *,
        subject_type: str,
        subject_key: str,
        claim: str,
        value: Any,
        scope: Mapping[str, Any] | None = None,
        evidence_group: str,
        provenance: Mapping[str, Any] | None = None,
        source_event_id: int | None = None,
        candidate_id: int | None = None,
        simulation_id: str | None = None,
        submission_id: int | None = None,
        privacy_class: str = "PRIVATE",
        lifecycle_state: str = "active",
    ) -> int:
        """Store one scoped observation without turning it into a rule automatically.

        ``evidence_group`` is the independence boundary used by evaluation: multiple
        mutations from one simulation/campaign cannot manufacture independent support.
        """
        if not str(subject_type).strip() or not str(subject_key).strip() or not str(claim).strip():
            raise ValueError("subject_type, subject_key, and claim are required")
        if not str(evidence_group).strip():
            raise ValueError("evidence_group is required")
        privacy = self._assert_knowledge_safe(
            {"claim": claim, "value": value, "scope": scope or {}, "provenance": provenance or {}},
            privacy_class,
        )
        state = str(lifecycle_state).lower()
        if state not in KNOWLEDGE_OBSERVATION_STATES:
            raise ValueError(f"unknown observation lifecycle state: {state}")
        timestamp = now_iso()
        with self._tx() as conn:
            if source_event_id is not None:
                existing = conn.execute(
                    "SELECT id FROM knowledge_observations WHERE source_event_id=?", (int(source_event_id),)
                ).fetchone()
                if existing is not None:
                    return int(existing["id"])
            cursor = conn.execute(
                """
                INSERT INTO knowledge_observations(
                    subject_type, subject_key, claim, value_json, scope_json, evidence_group,
                    provenance_json, source_event_id, candidate_id, simulation_id, submission_id,
                    privacy_class, lifecycle_state, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    str(subject_type), str(subject_key), str(claim), self._knowledge_json(value, field_name="value"),
                    self._knowledge_json(scope or {}, field_name="scope"), str(evidence_group),
                    self._knowledge_json(provenance or {}, field_name="provenance"), source_event_id,
                    candidate_id, simulation_id, submission_id, privacy, state, timestamp,
                ),
            )
            observation_id = int(cursor.lastrowid)
            self.log_event(
                "knowledge", observation_id, "observation_recorded", operation="learn.observe",
                candidate_id=candidate_id, simulation_id=simulation_id, submission_id=submission_id,
                payload={"claim": str(claim), "privacy_class": privacy, "evidence_group": str(evidence_group)},
                conn=conn,
            )
            return observation_id

    def observations(self, *, subject_type: str | None = None, subject_key: str | None = None,
                     claim: str | None = None, privacy_class: str | None = None,
                     lifecycle_state: str = "active") -> list[dict[str, Any]]:
        """Read observations with structured filters; payloads are decoded for agents."""
        clauses = ["1=1"]
        params: list[Any] = []
        if subject_type is not None:
            clauses.append("subject_type=?")
            params.append(subject_type)
        if subject_key is not None:
            clauses.append("subject_key=?")
            params.append(subject_key)
        if claim is not None:
            clauses.append("claim=?")
            params.append(claim)
        if privacy_class is not None:
            clauses.append("privacy_class=?")
            params.append(self._knowledge_privacy(privacy_class))
        if lifecycle_state:
            clauses.append("lifecycle_state=?")
            params.append(lifecycle_state)
        rows = self.query(
            "SELECT * FROM knowledge_observations WHERE " + " AND ".join(clauses) + " ORDER BY id", params
        )
        for row in rows:
            for key in ("value_json", "scope_json", "provenance_json"):
                try:
                    row[key[:-5]] = json.loads(row[key])
                except (TypeError, ValueError):
                    row[key[:-5]] = {}
        return rows

    def _sync_rule_fts(self, conn: sqlite3.Connection, rule: Mapping[str, Any]) -> None:
        if self.get_meta("knowledge_fts5") != "available":
            return
        conn.execute("DELETE FROM knowledge_rules_fts WHERE rule_id=?", (int(rule["id"]),))
        conn.execute(
            "INSERT INTO knowledge_rules_fts(rule_id, rule_key, title, body, scope, state, privacy_class) VALUES(?,?,?,?,?,?,?)",
            (
                int(rule["id"]), rule["rule_key"], rule["title"], rule["body"],
                rule["scope_json"], rule["state"], rule["privacy_class"],
            ),
        )

    def _refresh_rule_evidence_counts(self, conn: sqlite3.Connection, rule_id: int) -> None:
        counts = conn.execute(
            """
            SELECT polarity, COUNT(*) AS n FROM knowledge_rule_evidence e
            JOIN knowledge_observations o ON o.id=e.observation_id
            WHERE e.rule_id=? AND o.lifecycle_state='active' GROUP BY polarity
            """,
            (rule_id,),
        )
        values = {str(row["polarity"]): int(row["n"]) for row in counts}
        conn.execute(
            "UPDATE knowledge_rules SET support_count=?, contradiction_count=?, updated_at=? WHERE id=?",
            (values.get("support", 0), values.get("contradiction", 0), now_iso(), rule_id),
        )

    def propose_rule(
        self,
        *,
        rule_key: str | None = None,
        title: str,
        body: str,
        scope: Mapping[str, Any] | None = None,
        evidence: Iterable[tuple[int, str] | Mapping[str, Any]] = (),
        provenance: Mapping[str, Any] | None = None,
        privacy_class: str = "SANITIZED",
        owner: str = "agent",
        pinned: bool = False,
    ) -> int:
        """Create a PROPOSED rule and attach explicit supporting/contradicting evidence."""
        if not str(title).strip() or not str(body).strip():
            raise ValueError("rule title and body are required")
        privacy = self._assert_knowledge_safe(
            {"title": title, "body": body, "scope": scope or {}, "provenance": provenance or {}},
            privacy_class,
        )
        if privacy in {"PUBLIC", "SANITIZED"} and _SECRET_MARKER_RE.search(str(body)):
            raise ValueError("public rule contains credential-like material")
        state = "pinned" if pinned else "proposed"
        if state not in KNOWLEDGE_RULE_STATES:
            raise ValueError(f"unknown rule state: {state}")
        if rule_key is None:
            rule_key = "rule-" + hashlib.sha256(
                f"{title}\\x1f{body}\\x1f{self._knowledge_json(scope or {}, field_name='scope')}".encode("utf-8")
            ).hexdigest()[:24]
        timestamp = now_iso()
        try:
            with self._tx() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO knowledge_rules(
                        rule_key, title, body, scope_json, state, provenance_json, privacy_class,
                        owner, pinned, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        str(rule_key), str(title), str(body), self._knowledge_json(scope or {}, field_name="scope"),
                        state, self._knowledge_json(provenance or {}, field_name="provenance"), privacy,
                        str(owner), int(bool(pinned)), timestamp, timestamp,
                    ),
                )
                rule_id = int(cursor.lastrowid)
                for item in evidence:
                    if isinstance(item, Mapping):
                        observation_id = int(item["observation_id"])
                        polarity = str(item.get("polarity", "support"))
                    else:
                        observation_id, polarity = int(item[0]), str(item[1])
                    self._attach_rule_evidence(conn, rule_id, observation_id, polarity)
                rule = conn.execute("SELECT * FROM knowledge_rules WHERE id=?", (rule_id,)).fetchone()
                self._refresh_rule_evidence_counts(conn, rule_id)
                rule = conn.execute("SELECT * FROM knowledge_rules WHERE id=?", (rule_id,)).fetchone()
                self._sync_rule_fts(conn, rule)
                self.log_event("knowledge", rule_id, "rule_proposed", operation="learn.propose",
                               result_class="proposal", payload={"rule_key": str(rule_key), "privacy_class": privacy}, conn=conn)
                return rule_id
        except ValueError as exc:
            if "incompatible" in str(exc):
                self.log_event("knowledge", rule_key, "rule_evidence_rejected", operation="learn.propose",
                               payload={"reason": "scope_incompatible", "rule_key": str(rule_key)})
            raise

    def _rule_evidence_rows(self, conn: sqlite3.Connection, rule_id: int, *,
                            only_active: bool = True) -> list[dict[str, Any]]:
        """Central lifecycle-aware evidence resolution for one rule.

        Evaluation and durable recall use only ``active`` observations by default;
        retracted/superseded rows stay inspectable via ``only_active=False``.
        """
        sql = (
            "SELECT e.*, o.claim, o.value_json, o.scope_json, o.evidence_group, o.privacy_class,"
            " o.lifecycle_state FROM knowledge_rule_evidence e "
            "JOIN knowledge_observations o ON o.id=e.observation_id WHERE e.rule_id=?"
        )
        params: list[Any] = [int(rule_id)]
        if only_active:
            sql += " AND o.lifecycle_state='active'"
        sql += " ORDER BY e.created_at, e.observation_id"
        return [dict(row) for row in conn.execute(sql, params)]

    def _attach_rule_evidence(self, conn: sqlite3.Connection, rule_id: int, observation_id: int, polarity: str) -> None:
        if polarity not in {"support", "contradiction"}:
            raise ValueError("evidence polarity must be support or contradiction")
        observation = conn.execute("SELECT * FROM knowledge_observations WHERE id=?", (observation_id,)).fetchone()
        if observation is None:
            raise KeyError(f"observation {observation_id} not found")
        rule = conn.execute("SELECT * FROM knowledge_rules WHERE id=?", (rule_id,)).fetchone()
        if rule is None:
            raise KeyError(f"rule {rule_id} not found")
        try:
            rule_scope = json.loads(rule["scope_json"] or "{}")
        except ValueError:
            rule_scope = {}
        try:
            obs_scope = json.loads(observation["scope_json"] or "{}")
        except ValueError:
            obs_scope = {}
        if not _scopes_compatible(rule_scope if isinstance(rule_scope, dict) else {},
                                  obs_scope if isinstance(obs_scope, dict) else {}):
            # No in-transaction audit here: the caller logs the rejection in its
            # own transaction so the record survives the rollback of this attempt.
            raise ValueError(
                f"observation {observation_id} scope is incompatible with rule {rule_id} scope"
            )
        conn.execute(
            "INSERT OR IGNORE INTO knowledge_rule_evidence(rule_id, observation_id, polarity, independence_group, created_at) "
            "SELECT ?, id, ?, evidence_group, ? FROM knowledge_observations WHERE id=?",
            (rule_id, polarity, now_iso(), observation_id),
        )

    def attach_rule_evidence(self, rule_id: int, observation_id: int, polarity: str = "support") -> None:
        """Add auditable evidence to a proposal without changing its lifecycle."""
        try:
            with self._tx() as conn:
                rule = conn.execute("SELECT * FROM knowledge_rules WHERE id=?", (rule_id,)).fetchone()
                if rule is None:
                    raise KeyError(f"rule {rule_id} not found")
                self._attach_rule_evidence(conn, rule_id, observation_id, polarity)
                self._refresh_rule_evidence_counts(conn, rule_id)
                self.log_event("knowledge", rule_id, "rule_evidence_attached", operation="learn.evidence",
                               payload={"observation_id": observation_id, "polarity": polarity}, conn=conn)
        except ValueError as exc:
            # Scope rejections must stay auditable even though the attempt rolls back.
            if "incompatible" in str(exc):
                self.log_event("knowledge", rule_id, "rule_evidence_rejected", operation="learn.evidence",
                               payload={"observation_id": observation_id, "polarity": polarity,
                                        "reason": "scope_incompatible"})
            raise

    def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM knowledge_rules WHERE id=?", (rule_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        for key in ("scope_json", "provenance_json", "evaluation_json"):
            raw = result.get(key)
            try:
                result[key[:-5] if key.endswith("_json") else key] = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                result[key[:-5] if key.endswith("_json") else key] = {}
        result["evidence"] = self.query(
            """
            SELECT e.*, o.claim, o.value_json, o.scope_json, o.evidence_group, o.privacy_class,
                   o.lifecycle_state
            FROM knowledge_rule_evidence e JOIN knowledge_observations o ON o.id=e.observation_id
            WHERE e.rule_id=? ORDER BY e.created_at, e.observation_id
            """, (rule_id,)
        )
        return result

    def list_rules(self, *, state: str | None = None, privacy_class: str | None = None) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: list[Any] = []
        if state is not None:
            if state not in KNOWLEDGE_RULE_STATES:
                raise ValueError(f"unknown rule state: {state}")
            clauses.append("state=?")
            params.append(state)
        if privacy_class is not None:
            clauses.append("privacy_class=?")
            params.append(self._knowledge_privacy(privacy_class))
        return self.query("SELECT * FROM knowledge_rules WHERE " + " AND ".join(clauses) + " ORDER BY id", params)

    def recall_knowledge(self, query: str, *, scope: Mapping[str, Any] | None = None,
                         states: Iterable[str] = ("active", "pinned"),
                         max_privacy: str = "PRIVATE", limit: int = 20,
                         include_proposed: bool = False) -> list[dict[str, Any]]:
        """FTS5-first recall with state/privacy filters and a structured scope check.

        Only durable ``active``/``pinned`` guidance is returned by default;
        ``proposed`` hypotheses require explicit opt-in via ``include_proposed``
        or an explicit ``states`` override (research/review workflows).
        """
        if not str(query).strip():
            return []
        wanted_states = [str(value) for value in states]
        if include_proposed and "proposed" not in wanted_states:
            wanted_states = [*wanted_states, "proposed"]
        max_rank = PRIVACY_RANK[self._knowledge_privacy(max_privacy)]
        rows: list[dict[str, Any]] = []
        if self.get_meta("knowledge_fts5") == "available":
            try:
                placeholders = ",".join("?" for _ in wanted_states)
                rows = self.query(
                    "SELECT r.* FROM knowledge_rules r JOIN knowledge_rules_fts f ON f.rule_id=r.id "
                    f"WHERE knowledge_rules_fts MATCH ? AND r.state IN ({placeholders}) ORDER BY rank LIMIT ?",
                    [query, *wanted_states, int(limit) * 4],
                )
            except sqlite3.OperationalError:
                rows = []
        if not rows:
            like = f"%{query}%"
            placeholders = ",".join("?" for _ in wanted_states)
            rows = self.query(
                f"SELECT * FROM knowledge_rules WHERE (title LIKE ? OR body LIKE ? OR rule_key LIKE ?) "
                f"AND state IN ({placeholders}) ORDER BY updated_at DESC LIMIT ?",
                [like, like, like, *wanted_states, int(limit) * 4],
            )
        result: list[dict[str, Any]] = []
        for row in rows:
            if PRIVACY_RANK.get(str(row.get("privacy_class")), 99) > max_rank:
                continue
            try:
                row_scope = json.loads(row.get("scope_json") or "{}")
            except ValueError:
                row_scope = {}
            if scope and any(row_scope.get(key) not in (None, value) for key, value in scope.items()):
                continue
            result.append(row)
            if len(result) >= limit:
                break
        return result

    def evaluate_rule(self, rule_id: int, *, min_support: int = 2,
                      min_independent_groups: int = 2, max_contradiction_ratio: float = 0.5) -> dict[str, Any]:
        """Evaluate promotion readiness without promoting.

        Advisory free-text rules use the evidence/privacy gate only. Rules that
        declare a structured provenance.effect are executable policy and must
        also pass deterministic historical replay before they may become active.
        Supported replay effects currently use kind=candidate_filter with
        declarative conditions over stored candidate fields plus explicit
        acceptance thresholds.
        """
        rule = self.get_rule(rule_id)
        if rule is None:
            raise KeyError(f"rule {rule_id} not found")
        active_evidence = [item for item in rule["evidence"]
                           if str(item.get("lifecycle_state") or "active") == "active"]
        support = [item for item in active_evidence if item["polarity"] == "support"]
        contradiction = [item for item in active_evidence if item["polarity"] == "contradiction"]
        support_groups = {str(item["independence_group"]) for item in support}
        ratio = len(contradiction) / max(len(support), 1)
        evidence_passed = (
            len(support) >= int(min_support)
            and len(support_groups) >= int(min_independent_groups)
            and ratio <= float(max_contradiction_ratio)
            and str(rule["privacy_class"]) in {"PUBLIC", "SANITIZED"}
        )

        provenance = rule.get("provenance") or {}
        effect = provenance.get("effect") if isinstance(provenance, dict) else None
        rule_mode = "executable" if isinstance(effect, dict) and effect else "advisory"
        replay: dict[str, Any]
        replay_passed = True

        if rule_mode == "advisory":
            replay = {
                "status": "not_required",
                "reason": "advisory rule has no executable effect",
                "evaluator": "candidate-filter-replay-v1",
                "dataset": None, "baseline": None, "metrics": None, "checks": None,
                "result": None,
            }
        elif str(effect.get("kind") or "") != "candidate_filter":
            replay_passed = False
            replay = {
                "status": "unsupported_effect",
                "reason": f"unsupported executable effect kind: {effect.get('kind')!r}",
                "evaluator": "candidate-filter-replay-v1",
                "dataset": None, "baseline": None, "metrics": None, "checks": None,
                "result": False,
            }
        else:
            conditions = effect.get("conditions")
            acceptance = effect.get("acceptance")
            if not isinstance(conditions, list) or not conditions or not isinstance(acceptance, dict) or not acceptance:
                replay_passed = False
                replay = {
                    "status": "invalid_spec",
                    "reason": "candidate_filter requires non-empty conditions and acceptance",
                    "evaluator": "candidate-filter-replay-v1",
                    "dataset": None, "baseline": None, "metrics": None, "checks": None,
                    "result": False,
                }
            else:
                historical = self.query(
                    """
                    SELECT id, status, is_pass, sharpe, fitness, turnover, self_corr,
                           signal_family, generation, attempt_count, expected_quality,
                           novelty_score, failure_risk, mutation_type
                    FROM candidates
                    WHERE attempt_count > 0
                      AND status NOT IN ('QUEUED','RETRY','SIMULATING')
                    ORDER BY id
                    """
                )
                try:
                    if not all(isinstance(condition, Mapping) for condition in conditions):
                        raise ValueError("every replay condition must be an object")
                    selected = [
                        row for row in historical
                        if all(_replay_condition_matches(row, condition) for condition in conditions)
                    ]
                except ValueError as exc:
                    replay_passed = False
                    replay = {
                        "status": "invalid_spec", "reason": str(exc),
                        "evaluator": "candidate-filter-replay-v1",
                        "dataset": {"count": len(historical),
                                    "max_candidate_id": max((int(r["id"]) for r in historical), default=None)},
                        "baseline": _replay_metrics(historical), "metrics": None,
                        "checks": None, "result": False,
                    }
                else:
                    baseline = _replay_metrics(historical)
                    metrics = _replay_metrics(selected)
                    checks: dict[str, bool] = {}

                    def delta(metric: str) -> float | None:
                        a, b = metrics.get(metric), baseline.get(metric)
                        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
                            return None
                        return float(a) - float(b)

                    if "min_selected" in acceptance:
                        checks["min_selected"] = metrics["count"] >= int(acceptance["min_selected"])
                    if "min_pass_rate_delta" in acceptance:
                        value = delta("pass_rate")
                        checks["min_pass_rate_delta"] = value is not None and value >= float(acceptance["min_pass_rate_delta"])
                    if "max_wasted_rate_delta" in acceptance:
                        value = delta("wasted_rate")
                        checks["max_wasted_rate_delta"] = value is not None and value <= float(acceptance["max_wasted_rate_delta"])
                    if "min_diversity_ratio" in acceptance:
                        checks["min_diversity_ratio"] = (
                            float(metrics["diversity_ratio"]) >= float(acceptance["min_diversity_ratio"])
                        )
                    if "min_diversity_delta" in acceptance:
                        value = delta("diversity_ratio")
                        checks["min_diversity_delta"] = value is not None and value >= float(acceptance["min_diversity_delta"])
                    if "max_mean_turnover_delta" in acceptance:
                        value = delta("mean_turnover")
                        checks["max_mean_turnover_delta"] = value is not None and value <= float(acceptance["max_mean_turnover_delta"])
                    if "max_mean_abs_corr_delta" in acceptance:
                        value = delta("mean_abs_corr")
                        checks["max_mean_abs_corr_delta"] = value is not None and value <= float(acceptance["max_mean_abs_corr_delta"])
                    if "min_mean_sharpe_delta" in acceptance:
                        value = delta("mean_sharpe")
                        checks["min_mean_sharpe_delta"] = value is not None and value >= float(acceptance["min_mean_sharpe_delta"])
                    if "min_mean_fitness_delta" in acceptance:
                        value = delta("mean_fitness")
                        checks["min_mean_fitness_delta"] = value is not None and value >= float(acceptance["min_mean_fitness_delta"])

                    replay_passed = bool(historical) and bool(selected) and bool(checks) and all(checks.values())
                    replay = {
                        "status": "passed" if replay_passed else "failed",
                        "evaluator": "candidate-filter-replay-v1",
                        "dataset": {
                            "count": len(historical),
                            "max_candidate_id": max((int(r["id"]) for r in historical), default=None),
                        },
                        "baseline": baseline,
                        "metrics": metrics,
                        "checks": checks,
                        "result": replay_passed,
                        "effect": effect,
                    }

        passed = evidence_passed and replay_passed
        evaluation = {
            "passed": passed,
            "rule_mode": rule_mode,
            "evidence_passed": evidence_passed,
            "support": len(support), "contradiction": len(contradiction),
            "independent_groups": len(support_groups), "contradiction_ratio": ratio,
            "active_evidence": len(active_evidence),
            "ignored_non_active_evidence": len(rule["evidence"]) - len(active_evidence),
            "requirements": {"min_support": min_support, "min_independent_groups": min_independent_groups,
                             "max_contradiction_ratio": max_contradiction_ratio},
            "replay": replay,
        }
        timestamp = now_iso()
        with self._tx() as conn:
            conn.execute("UPDATE knowledge_rules SET evaluation_json=?, updated_at=? WHERE id=?",
                         (json.dumps(evaluation, sort_keys=True), timestamp, rule_id))
            self.log_event("knowledge", rule_id, "rule_evaluated", operation="learn.evaluate",
                           result_class="pass" if passed else "hold", payload=evaluation, conn=conn)
        return evaluation

    def transition_rule(self, rule_id: int, target: str, *, expected_version: int | None = None,
                        actor: str = "agent", force: bool = False) -> dict[str, Any]:
        """Promote/reject/weaken/retire a rule with version and pinned-owner protection.

        State/flag invariant: entering ``pinned`` always sets ``pinned=1``;
        leaving ``pinned`` requires explicit ``force`` and clears the flag, so a
        rule in the pinned state is always protected.
        """
        if target not in KNOWLEDGE_RULE_STATES:
            raise ValueError(f"unknown rule state: {target}")
        timestamp = now_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM knowledge_rules WHERE id=?", (rule_id,)).fetchone()
            if row is None:
                raise KeyError(f"rule {rule_id} not found")
            if expected_version is not None and int(row["version"]) != int(expected_version):
                raise ValueError(f"rule version mismatch: expected {expected_version}, current {row['version']}")
            if (bool(row["pinned"]) or row["owner"] != "agent") and not force and target != "pinned":
                raise PermissionError("user-owned or pinned rules require force to change")
            if target == "active" and not force:
                evaluation = json.loads(row["evaluation_json"] or "{}")
                if not evaluation.get("passed"):
                    raise ValueError("rule has not passed its evaluation gate")
            if target == "pinned" and not force:
                evaluation = json.loads(row["evaluation_json"] or "{}")
                if not evaluation.get("passed"):
                    raise ValueError("rule has not passed its evaluation gate")
            version = int(row["version"]) + 1
            pinned_flag = 1 if target == "pinned" else 0
            if target != "pinned" and bool(row["pinned"]) and not force:
                raise PermissionError("leaving pinned state requires force")
            conn.execute(
                "UPDATE knowledge_rules SET state=?, pinned=?, version=?, updated_at=? WHERE id=?",
                (target, pinned_flag, version, timestamp, rule_id),
            )
            updated = conn.execute("SELECT * FROM knowledge_rules WHERE id=?", (rule_id,)).fetchone()
            self._sync_rule_fts(conn, updated)
            self.log_event("knowledge", rule_id, "rule_transitioned", operation="learn.transition",
                           result_class=target, payload={"from": row["state"], "to": target, "version": version,
                                                          "actor": actor}, conn=conn)
            return dict(updated)

    def upsert_knowledge_aggregate(self, *, aggregate_key: str, subject_type: str, subject_key: str,
                                    scope: Mapping[str, Any] | None, metrics: Mapping[str, Any],
                                    sample_count: int, privacy_class: str = "PRIVATE") -> None:
        """Persist family/lineage aggregates without copying raw account-linked records."""
        privacy = self._assert_knowledge_safe({"scope": scope or {}, "metrics": metrics}, privacy_class)
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO knowledge_aggregates(aggregate_key, subject_type, subject_key, scope_json,
                       metrics_json, sample_count, privacy_class, updated_at) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(aggregate_key) DO UPDATE SET subject_type=excluded.subject_type,
                       subject_key=excluded.subject_key, scope_json=excluded.scope_json,
                       metrics_json=excluded.metrics_json, sample_count=excluded.sample_count,
                       privacy_class=excluded.privacy_class, updated_at=excluded.updated_at
                """,
                (str(aggregate_key), str(subject_type), str(subject_key), self._knowledge_json(scope or {}, field_name="scope"),
                 self._knowledge_json(metrics, field_name="metrics"), int(sample_count), privacy, now_iso()),
            )

    def review_contradicted_rules(self, *, max_contradiction_ratio: float = 0.5) -> list[dict[str, Any]]:
        """Weaken active rules whose new active evidence materially invalidates them.

        Never deletes evidence or rules: ``active -> weakened`` requires later
        review/evaluation before reactivation, and repeatedly contradicted
        weakened rules retire. Idempotent.
        """
        weakened: list[dict[str, Any]] = []
        for row in self.query("SELECT * FROM knowledge_rules WHERE state IN ('active','weakened') ORDER BY id"):
            rule_id = int(row["id"])
            full = self.get_rule(rule_id)
            if full is None:
                continue
            active_evidence = [item for item in full["evidence"]
                               if str(item.get("lifecycle_state") or "active") == "active"]
            support = sum(1 for item in active_evidence if item["polarity"] == "support")
            contradiction = sum(1 for item in active_evidence if item["polarity"] == "contradiction")
            ratio = contradiction / max(support, 1)
            target: str | None = None
            if full["state"] == "active" and ratio > float(max_contradiction_ratio):
                target = "weakened"
            elif full["state"] == "weakened" and contradiction >= 3 and ratio > 1.0:
                target = "retired"
            if target is None:
                continue
            try:
                updated = self.transition_rule(rule_id, target, actor="review-worker")
            except (ValueError, PermissionError, KeyError):
                continue
            weakened.append({"rule_id": rule_id, "from": full["state"], "to": target,
                             "support": support, "contradiction": contradiction,
                             "ratio": ratio, "version": updated.get("version")})
        return weakened

    def review_knowledge(self, *, min_support: int = 2, min_groups: int = 2,
                         limit: int = 500) -> dict[str, Any]:
        """Idempotent review worker: events -> PRIVATE observations -> proposals.

        Materializes new simulation/submission observations, refreshes
        family aggregates/dirty scopes, generates proposal candidates for
        well-supported subjects, and flags contradicted rules. Autonomous
        proposal generation never promotes: promotion stays behind explicit
        evaluation + transition.
        """
        materialized = self.materialize_event_observations(limit=limit)
        submission_materialized = self.materialize_submission_observations(limit=limit)
        aggregates = self.refresh_knowledge_aggregates()
        proposals = self.generate_proposal_candidates(min_support=min_support, min_groups=min_groups)
        flagged = self.review_contradicted_rules()
        return {"materialized_simulation": materialized, "materialized_submission": submission_materialized,
                "aggregates": aggregates, "proposals": proposals, "flagged": flagged}

    def materialize_event_observations(self, *, limit: int = 500) -> dict[str, int]:
        """Turn simulation events into scoped evidence without proposing global rules.

        This is the first half of ``events -> observations -> proposal``. Each observation
        is private by default, tied to the originating event, and grouped by lineage so a
        parameter grid cannot masquerade as independent evidence.
        """
        rows = self.query(
            """
            SELECT e.*, c.expression_hash, c.skeleton_hash, c.signal_family, c.parent_id,
                   c.settings_json, c.sharpe, c.fitness, c.turnover
            FROM events e LEFT JOIN candidates c
              ON e.entity='simulation' AND CAST(e.entity_id AS INTEGER)=c.id
            LEFT JOIN knowledge_observations o ON o.source_event_id=e.id
            WHERE e.event='result' AND o.id IS NULL
            ORDER BY e.id LIMIT ?
            """, (max(int(limit), 0),)
        )
        created = 0
        skipped = 0
        for row in rows:
            if not row.get("expression_hash") and not row.get("skeleton_hash"):
                skipped += 1
                continue
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                payload = {}
            try:
                settings = json.loads(row.get("settings_json") or "{}")
            except (TypeError, ValueError):
                settings = {}
            scope = {
                key: settings.get(key) for key in ("instrumentType", "region", "universe", "delay", "neutralization")
                if settings.get(key) is not None
            }
            if row.get("signal_family"):
                scope["signal_family"] = row["signal_family"]
            root = row.get("parent_id") or row.get("entity_id") or row["id"]
            value = {
                "is_pass": payload.get("is_pass"),
                "sharpe": payload.get("sharpe", row.get("sharpe")),
                "fitness": payload.get("fitness", row.get("fitness")),
                "turnover": payload.get("turnover", row.get("turnover")),
                "result_class": payload.get("reason") or row.get("result_class"),
            }
            self.record_observation(
                subject_type="signal_structure", subject_key=str(row.get("skeleton_hash") or row["expression_hash"]),
                claim="simulation_outcome", value=value, scope=scope,
                evidence_group=f"lineage:{root}",
                provenance={"source": "events", "event_id": row["id"], "event": "simulation.result"},
                source_event_id=int(row["id"]), candidate_id=int(row["entity_id"]) if row.get("entity_id") else None,
                simulation_id=row.get("simulation_id"), privacy_class="PRIVATE",
            )
            created += 1
        return {"created": created, "skipped": skipped, "scanned": len(rows)}

    def materialize_submission_observations(self, *, limit: int = 500) -> dict[str, int]:
        """Turn canonical submission-result events into scoped PRIVATE observations.

        Candidate status mirrors are intentionally excluded: one submission outcome
        must produce one evidence item, not a duplicate "independent" observation.
        ACTIVE/rejection portfolio changes are already represented by the submission
        result itself. Idempotent per source event.
        """
        rows = self.query(
            """
            SELECT e.*, c.id AS candidate_row_id, s.id AS submission_row_id,
                   c.signal_family, c.settings_json, c.sharpe, c.fitness, c.turnover,
                   c.skeleton_hash, c.expression_hash, c.parent_id
            FROM events e
            LEFT JOIN submissions s
              ON e.entity='submission' AND CAST(e.entity_id AS INTEGER)=s.id
            LEFT JOIN candidates c
              ON c.id = CASE
                  WHEN e.entity='submission' THEN s.candidate_id
                  WHEN e.entity='candidate' THEN CAST(e.entity_id AS INTEGER)
                  ELSE NULL
              END
            LEFT JOIN knowledge_observations o ON o.source_event_id=e.id
            WHERE e.entity='submission' AND e.event='result' AND o.id IS NULL
            ORDER BY e.id LIMIT ?
            """, (max(int(limit), 0),)
        )
        created = 0
        skipped = 0
        for row in rows:
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                payload = {}
            to_status = str(row.get("to_status") or payload.get("status") or "")
            if to_status not in ("ACTIVE", "REJECTED", "SELF_CORR_FAIL", "PLATFORM_REJECTED",
                                 "SUBMISSION_READY", "EXHAUSTED"):
                skipped += 1
                continue
            try:
                settings = json.loads(row.get("settings_json") or "{}")
            except (TypeError, ValueError):
                settings = {}
            scope = {key: settings.get(key) for key in ("region", "universe", "delay")
                     if settings.get(key) is not None}
            if row.get("signal_family"):
                scope["signal_family"] = row["signal_family"]
            subject_key = str(row.get("skeleton_hash") or row.get("expression_hash")
                              or f"candidate:{row.get('candidate_row_id')}")
            root = row.get("parent_id") or row.get("candidate_row_id") or row["id"]
            self.record_observation(
                subject_type="signal_structure", subject_key=subject_key,
                claim="submission_outcome",
                value={"status": to_status, "sharpe": row.get("sharpe"),
                       "fitness": row.get("fitness"), "turnover": row.get("turnover"),
                       "reason": payload.get("message") or payload.get("reason")},
                scope=scope, evidence_group=f"lineage:{root}",
                provenance={"source": "events", "event_id": row["id"], "event": row.get("event")},
                source_event_id=int(row["id"]),
                candidate_id=int(row["candidate_row_id"]) if row.get("candidate_row_id") is not None else None,
                submission_id=(
                    int(row["submission_row_id"]) if row.get("submission_row_id") is not None
                    else row.get("submission_id")
                ),
                privacy_class="PRIVATE",
            )
            created += 1
        return {"created": created, "skipped": skipped, "scanned": len(rows)}

    def refresh_knowledge_aggregates(self) -> dict[str, int]:
        """Rebuild aggregates without mixing observations from different scopes."""
        rows = self.query(
            "SELECT subject_type, subject_key, scope_json, value_json FROM knowledge_observations "
            "WHERE lifecycle_state='active'"
        )
        grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for row in rows:
            try:
                scope = json.loads(row.get("scope_json") or "{}")
            except ValueError:
                scope = {}
            if not isinstance(scope, dict):
                scope = {}
            try:
                value = json.loads(row.get("value_json") or "{}")
            except ValueError:
                value = {}
            if not isinstance(value, dict):
                value = {}
            scope_raw = json.dumps(scope, sort_keys=True, separators=(",", ":"))
            key = (str(row["subject_type"]), str(row["subject_key"]), scope_raw)
            grouped.setdefault(key, []).append({"scope": scope, "value": value})
        updated = 0
        for (subject_type, subject_key, scope_raw), items in grouped.items():
            passes = sum(1 for item in items if item["value"].get("is_pass") is True
                         or str(item["value"].get("status") or "") == "ACTIVE")
            scope = json.loads(scope_raw)
            scope_token = hashlib.sha256(scope_raw.encode("utf-8")).hexdigest()[:16]
            self.upsert_knowledge_aggregate(
                aggregate_key=f"{subject_type}:{subject_key}:{scope_token}",
                subject_type=subject_type, subject_key=subject_key, scope=scope,
                metrics={"samples": len(items), "passes": passes,
                         "pass_rate": round(passes / max(len(items), 1), 4)},
                sample_count=len(items), privacy_class="PRIVATE",
            )
            updated += 1
        return {"aggregates": updated, "observations": len(rows)}

    def generate_proposal_candidates(self, *, min_support: int = 2, min_groups: int = 2) -> list[dict[str, Any]]:
        """Propose (never promote) rules for well-supported subjects. Idempotent."""
        rows = self.query(
            "SELECT * FROM knowledge_observations WHERE lifecycle_state='active' ORDER BY id"
        )
        grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for row in rows:
            try:
                scope = json.loads(row.get("scope_json") or "{}")
            except ValueError:
                scope = {}
            try:
                value = json.loads(row.get("value_json") or "{}")
            except ValueError:
                value = {}
            if value.get("is_pass") is not True and str(value.get("status") or "") != "ACTIVE":
                continue
            key = (str(row["subject_type"]), str(row["subject_key"]), json.dumps(scope, sort_keys=True))
            grouped.setdefault(key, []).append(row)
        created: list[dict[str, Any]] = []
        for (subject_type, subject_key, scope_raw), items in grouped.items():
            groups = {str(item["evidence_group"]) for item in items}
            if len(items) < min_support or len(groups) < min_groups:
                continue
            try:
                scope = json.loads(scope_raw)
            except ValueError:
                scope = {}
            rule_key = "auto-" + hashlib.sha256(
                f"{subject_type}\x1f{subject_key}\x1f{scope_raw}".encode("utf-8")).hexdigest()[:24]
            if self.query("SELECT id FROM knowledge_rules WHERE rule_key=?", (rule_key,)):
                continue
            title = f"Supporting evidence for {subject_key}"
            body = (f"Independent observations ({len(items)} across {len(groups)} lineage groups) "
                    f"support retaining {subject_key} for further review. Advisory only until evaluated.")
            try:
                rule_id = self.propose_rule(
                    rule_key=rule_key, title=title, body=body, scope=scope,
                    evidence=[(int(item["id"]), "support") for item in items],
                    provenance={"source": "review-worker", "subject_type": subject_type,
                                "subject_key": subject_key}, privacy_class="SANITIZED",
                )
            except (ValueError, KeyError):
                continue
            created.append({"rule_id": rule_id, "subject_key": subject_key,
                            "support": len(items), "groups": len(groups)})
        return created

    def record_skill_mutation(
        self, *, operation: str, actor: str, expected_sha: str | None, before_sha: str,
        after_sha: str, backup_sha: str, backup_path: str, rule_id: int | None,
        privacy_class: str, version: int, result: str = "applied",
    ) -> int:
        """Record an atomic tracked-skill mutation in the same private audit store."""
        privacy = self._knowledge_privacy(privacy_class)
        timestamp = now_iso()
        with self._tx() as conn:
            cursor = conn.execute(
                """
                INSERT INTO skill_mutations(operation, actor, expected_sha, before_sha, after_sha,
                       backup_sha, backup_path, rule_id, privacy_class, version, result, created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (operation, actor, expected_sha, before_sha, after_sha, backup_sha, backup_path,
                 rule_id, privacy, int(version), result, timestamp),
            )
            mutation_id = int(cursor.lastrowid)
            self.log_event("skill", mutation_id, "mutation_recorded", operation=operation,
                           result_class=result, payload={"rule_id": rule_id, "privacy_class": privacy}, conn=conn)
            return mutation_id

    def _record_skill_mutation_in_tx(
        self, conn: sqlite3.Connection, *, operation: str, actor: str,
        expected_sha: str | None, before_sha: str, after_sha: str,
        backup_sha: str, backup_path: str, rule_id: int | None,
        privacy_class: str, result: str = "applied",
    ) -> dict[str, Any]:
        """Bump skill_version and append the ledger using an already-open write transaction."""
        privacy = self._knowledge_privacy(privacy_class)
        timestamp = now_iso()
        row = conn.execute("SELECT value FROM meta WHERE key='skill_version'").fetchone()
        try:
            version = int(row["value"]) + 1 if row is not None else 1
        except (TypeError, ValueError):
            version = 1
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('skill_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(version),),
        )
        cursor = conn.execute(
            """
            INSERT INTO skill_mutations(operation, actor, expected_sha, before_sha, after_sha,
                   backup_sha, backup_path, rule_id, privacy_class, version, result, created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (operation, actor, expected_sha, before_sha, after_sha, backup_sha, backup_path,
             rule_id, privacy, int(version), result, timestamp),
        )
        mutation_id = int(cursor.lastrowid)
        self.log_event(
            "skill", mutation_id, "mutation_recorded", operation=operation,
            result_class=result, payload={"rule_id": rule_id, "privacy_class": privacy}, conn=conn,
        )
        return {"mutation_id": mutation_id, "version": version}

    def record_skill_mutation_atomic(
        self, *, operation: str, actor: str, expected_sha: str | None, before_sha: str,
        after_sha: str, backup_sha: str, backup_path: str, rule_id: int | None,
        privacy_class: str, result: str = "applied", conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Bump skill_version and insert the mutation ledger row atomically.

        An existing transaction may supply ``conn``; this keeps the public mutation
        boundary injectable for failure recovery while preserving the caller's lock and
        transaction. Without a connection the method owns an IMMEDIATE transaction.
        """
        if conn is not None:
            return self._record_skill_mutation_in_tx(
                conn, operation=operation, actor=actor, expected_sha=expected_sha,
                before_sha=before_sha, after_sha=after_sha, backup_sha=backup_sha,
                backup_path=backup_path, rule_id=rule_id, privacy_class=privacy_class,
                result=result,
            )
        with self._tx() as owned:
            return self._record_skill_mutation_in_tx(
                owned, operation=operation, actor=actor, expected_sha=expected_sha,
                before_sha=before_sha, after_sha=after_sha, backup_sha=backup_sha,
                backup_path=backup_path, rule_id=rule_id, privacy_class=privacy_class,
                result=result,
            )

    def knowledge_status(self) -> dict[str, Any]:
        """Counts/capabilities for the agent-agnostic knowledge interface."""
        def grouped(table: str, column: str) -> dict[str, int]:
            return {str(row["value"]): int(row["n"]) for row in self._conn.execute(
                f"SELECT {column} AS value, COUNT(*) AS n FROM {table} GROUP BY {column}"
            )}
        return {
            "fts5": self.get_meta("knowledge_fts5") == "available",
            "observations": int(self._conn.execute("SELECT COUNT(*) AS n FROM knowledge_observations").fetchone()["n"]),
            "rules": grouped("knowledge_rules", "state"),
            "privacy": grouped("knowledge_rules", "privacy_class"),
            "aggregates": int(self._conn.execute("SELECT COUNT(*) AS n FROM knowledge_aggregates").fetchone()["n"]),
            "mutations": int(self._conn.execute("SELECT COUNT(*) AS n FROM skill_mutations").fetchone()["n"]),
        }

    # -- meta (capabilities, schema facts) ---------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    # -- coordination gates -------------------------------------------------

    def acquire_gate(
        self,
        gate_name: str,
        owner: str,
        *,
        slots: int = 1,
        lease_seconds: float = DEFAULT_GATE_LEASE_SECONDS,
    ) -> bool:
        """Claim one of N concurrent slots for a named activity (a DB-backed semaphore).

        Expired slots are reclaimed first, so a crashed holder cannot wedge the gate, and
        an owner refreshing its own slot is idempotent. A caller that gets False should
        exit without doing the guarded work rather than queue behind the gate.
        """
        timestamp = now_iso()
        expires = plus_seconds_iso(lease_seconds)
        slot_count = max(int(slots), 1)
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM coordination_gates WHERE gate_name=? AND expires_at <= ?",
                (gate_name, timestamp),
            )
            existing = conn.execute(
                "SELECT 1 FROM coordination_gates WHERE gate_name=? AND owner=?",
                (gate_name, owner),
            ).fetchone()
            held = int(conn.execute(
                "SELECT COUNT(*) AS n FROM coordination_gates WHERE gate_name=?", (gate_name,)
            ).fetchone()["n"])
            if existing is None and held >= slot_count:
                return False
            conn.execute(
                "INSERT INTO coordination_gates(gate_name, owner, acquired_at, expires_at) "
                "VALUES(?,?,?,?) ON CONFLICT(gate_name, owner) DO UPDATE SET "
                "acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
                (gate_name, owner, timestamp, expires),
            )
            return True

    def release_gate(self, gate_name: str, owner: str) -> bool:
        """Release a gate slot; idempotent and safe after the lease already expired."""
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM coordination_gates WHERE gate_name=? AND owner=?", (gate_name, owner)
            )
            return cursor.rowcount > 0

    # -- generic read access -----------------------------------------------

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        """Read-only helper for aggregations (ranking, observability)."""
        return [dict(row) for row in self._conn.execute(sql, tuple(params))]

    # -- observability -----------------------------------------------------

    def counts(self, table: str, column: str = "status") -> dict[str, int]:
        if table not in ("candidates", "simulations", "submissions"):
            raise ValueError(f"unknown table: {table}")
        if column not in ("status",):
            raise ValueError(f"unknown column: {column}")
        rows = self._conn.execute(f"SELECT {column} AS value, COUNT(*) AS n FROM {table} GROUP BY {column}")
        return {str(row["value"]): int(row["n"]) for row in rows}

    def stats(self, *, window_hours: float = 24.0) -> StatusReport:
        """Throughput snapshot: counts plus generated/simulated per hour."""
        since = plus_seconds_iso(-3600.0 * window_hours)
        report = StatusReport(
            candidates=self.counts("candidates"),
            simulations=self.counts("simulations"),
            submissions=self.counts("submissions"),
            cache_hits=int(self._conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE event='cache_hit'"
            ).fetchone()["n"]),
            active_alphas=int(self._conn.execute("SELECT COUNT(*) AS n FROM active_alphas").fetchone()["n"]),
            events=int(self._conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]),
        )
        hours = max(window_hours, 1e-6)
        report.generated_per_hour = round(self._conn.execute(
            "SELECT COUNT(*) AS n FROM candidates WHERE created_at >= ?", (since,)
        ).fetchone()["n"] / hours, 3)
        report.validated_per_hour = round(self._conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event='validation_passed' AND created_at >= ?",
            (since,),
        ).fetchone()["n"] / hours, 3)
        report.simulated_per_hour = round(self._conn.execute(
            "SELECT COUNT(*) AS n FROM simulations WHERE completed_at IS NOT NULL AND completed_at >= ?", (since,)
        ).fetchone()["n"] / hours, 3)
        cache_misses = int(self._conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event='cache_miss'"
        ).fetchone()["n"])
        simulation_total = max(int(self._conn.execute("SELECT COUNT(*) AS n FROM simulations").fetchone()["n"]), 1)
        done_total = int(self._conn.execute("SELECT COUNT(*) AS n FROM simulations WHERE status='DONE'").fetchone()["n"])
        pass_total = int(self._conn.execute("SELECT COUNT(*) AS n FROM simulations WHERE is_pass=1").fetchone()["n"])
        corr_checked = int(self._conn.execute(
            "SELECT COUNT(*) AS n FROM candidates WHERE corr_status IS NOT NULL"
        ).fetchone()["n"])
        corr_pass = int(self._conn.execute(
            "SELECT COUNT(*) AS n FROM candidates WHERE corr_status IN ('ok','empty_book') "
            "AND (self_corr IS NULL OR ABS(self_corr) < ?)", (0.7,)
        ).fetchone()["n"])
        submission_total = int(self._conn.execute("SELECT COUNT(*) AS n FROM submissions").fetchone()["n"])
        active_submissions = int(self._conn.execute(
            "SELECT COUNT(*) AS n FROM submissions WHERE status='ACTIVE'"
        ).fetchone()["n"])
        report.cache_hit_rate = round(
            report.cache_hits / max(report.cache_hits + cache_misses, 1), 4)
        report.simulation_success_rate = round(done_total / simulation_total, 4)
        report.is_pass_rate = round(pass_total / max(done_total, 1), 4)
        report.correlation_pass_rate = round(corr_pass / max(corr_checked, 1), 4)
        report.submission_success_rate = round(active_submissions / max(submission_total, 1), 4)
        active_since = plus_seconds_iso(-7 * 24 * 3600.0)
        report.active_alphas_per_week = float(self._conn.execute(
            "SELECT COUNT(*) AS n FROM active_alphas WHERE first_seen_at >= ?", (active_since,)
        ).fetchone()["n"])
        report.simulations_per_is_pass = round(done_total / pass_total, 4) if pass_total else None
        active_count = len(self.active_alpha_ids())
        report.simulations_per_active_alpha = (
            round(done_total / active_count, 4) if active_count else None
        )
        return report


#: Local Sharpe shim for a correlated candidate. Off by default: BRAIN's SELF_CORRELATION
#: check is a hard 0.70 limit with no Sharpe exception, so every candidate this admitted
#: (0.71-0.92 locally) came back ``SELF_CORRELATION=FAIL`` from the platform and stayed
#: UNSUBMITTED. Set it above 1.0 (or --correlation-exception-ratio) only for a deliberate
#: experiment; it cannot buy platform acceptance. A ratio of 0 disables the exception.
CORRELATION_EXCEPTION_RATIO = 0.0


def correlation_reasons(
    candidate: Mapping[str, Any],
    *,
    limit: float = 0.7,
    active_set_version: int | None = None,
    active_sharpes: Mapping[str, float] | None = None,
    exception_ratio: float = CORRELATION_EXCEPTION_RATIO,
) -> list[str]:
    """Why a candidate's local self-correlation does not clear the gate.

    A missing number is never treated as "low correlation": every unusable state names
    itself (unavailable, insufficient, degenerate, incomplete, stale) so the candidate is
    held explicitly and re-checked at submission time.

    ``active_sharpes`` maps ACTIVE alpha ids to their Sharpe. Supplying it (with an
    ``exception_ratio`` above 1) is the local Sharpe shim, which compares the candidate
    against the alpha it actually correlates with (``max_corr_alpha_id``) -- never against a
    book-wide average, which would let a weak alpha ride on someone else's strength.
    The shim is off by default because it buys nothing on the platform: BRAIN applies a hard
    0.70 limit and refuses every candidate admitted this way. An unknown Sharpe for the
    correlated id is a block too, so the shim is never assumed.
    """
    status = str(candidate.get("corr_status") or "")
    version = candidate.get("active_set_version")
    self_corr = candidate.get("self_corr")
    if active_set_version is not None and version is not None and version != active_set_version:
        return ["local self-correlation is stale (the ACTIVE book changed since the check)"]
    if status == "empty_book":
        # Nothing on the book to correlate against; BRAIN's own SELF_CORRELATION stays final.
        return []
    if status != "ok" or not isinstance(self_corr, (int, float)):
        detail = {
            "unavailable": "candidate PnL was unavailable",
            "insufficient": "too little overlapping daily history",
            "degenerate": "a PnL series was flat or non-finite",
            "incomplete": "the ACTIVE book could not be fully cached",
            "stale": "the ACTIVE book changed since the check",
        }.get(status, "it has not been checked yet")
        return [f"local self-correlation is missing or unusable ({detail})"]
    if abs(self_corr) < limit:
        return []
    if exception_ratio > 0 and active_sharpes is not None:
        old_sharpe = active_sharpes.get(str(candidate.get("max_corr_alpha_id")))
        new_sharpe = candidate.get("sharpe")
        if isinstance(old_sharpe, (int, float)) and isinstance(new_sharpe, (int, float)):
            if new_sharpe >= old_sharpe * exception_ratio:
                return []  # materially better Sharpe; BRAIN's own check remains the confirmation
            return [f"self-correlation {self_corr:.2f} >= {limit} and sharpe {new_sharpe:.2f} is below "
                    f"{exception_ratio:.2f}x the correlated alpha's {old_sharpe:.2f}"]
        return [f"self-correlation {self_corr:.2f} >= {limit} and the correlated alpha's sharpe is unknown"]
    return [f"self-correlation {self_corr:.2f} >= {limit}"]



def submission_gate(
    candidate: Mapping[str, Any],
    *,
    active_keys: set[str] | None = None,
    thresholds: Mapping[str, float] | None = None,
    require_correlation: bool = False,
    correlation_limit: float = 0.7,
    active_set_version: int | None = None,
    active_sharpes: Mapping[str, float] | None = None,
    correlation_exception_ratio: float = CORRELATION_EXCEPTION_RATIO,
) -> tuple[bool, list[str]]:
    """Submission gates: metrics floors, no duplicate ACTIVE alpha, local corr."""
    limits = {**IS_THRESHOLDS, **(thresholds or {})}
    reasons: list[str] = []
    sharpe = candidate.get("sharpe")
    fitness = candidate.get("fitness")
    turnover = candidate.get("turnover")
    if not isinstance(sharpe, (int, float)) or sharpe < limits["sharpe"]:
        reasons.append(f"sharpe<{limits['sharpe']}")
    if not isinstance(fitness, (int, float)) or fitness < limits["fitness"]:
        reasons.append(f"fitness<{limits['fitness']}")
    if not isinstance(turnover, (int, float)) or not (limits["turnover_min"] <= turnover <= limits["turnover_max"]):
        reasons.append("turnover outside configured range")
    if not candidate.get("brain_alpha_id"):
        reasons.append("no BRAIN alpha id (nothing to submit)")
    if active_keys:
        if str(candidate.get("canonical_key")) in active_keys:
            reasons.append("an identical alpha is already ACTIVE")
        elif str(candidate.get("brain_alpha_id")) in active_keys:
            reasons.append("this alpha is already ACTIVE")
    if require_correlation:
        reasons.extend(
            correlation_reasons(
                candidate,
                limit=correlation_limit,
                active_set_version=active_set_version,
                active_sharpes=active_sharpes,
                exception_ratio=correlation_exception_ratio,
            )
        )
    return (not reasons), reasons


def resolve_db_path(path: str | Path | None = None) -> Path:
    """Explicit path > ``WQ_RESEARCH_DB`` > <repo root>/research.db."""
    if path:
        return Path(path)
    return Path(os.environ.get(DB_ENV_VAR) or DEFAULT_DB_PATH)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_rows(input_path: Path) -> list[dict[str, str]]:
    with input_path.open(newline="", encoding="utf-8") as handle:
        return [row for row in csv.DictReader(handle) if (row.get("code") or "").strip()]


def cmd_init(db: ResearchDB, _args: argparse.Namespace) -> int:
    print(f"research.db ready at {db.path} (schema v{SCHEMA_VERSION})")
    return 0


def cmd_status(db: ResearchDB, _args: argparse.Namespace) -> int:
    report = db.stats()
    payload = {"db": str(db.path), **report.as_dict()}
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def cmd_queue(db: ResearchDB, args: argparse.Namespace) -> int:
    input_path = Path(args.input)
    if not input_path.exists():
        print(f"input CSV not found: {input_path}", file=sys.stderr)
        return 1
    outcomes: dict[str, int] = {}
    for row in _load_rows(input_path):
        try:
            settings = settings_from_row(row)
        except ValueError as exc:
            outcomes["bad_settings"] = outcomes.get("bad_settings", 0) + 1
            print(f"SKIPPED {row['code'][:60]!r}: {exc}", file=sys.stderr)
            continue
        outcome = db.queue_candidate(
            row["code"],
            settings,
            source=row.get("source") or input_path.name,
            signal_family=row.get("signal_family") or None,
            priority=float(row.get("priority") or 0.0),
        )
        outcomes[outcome.action] = outcomes.get(outcome.action, 0) + 1
    print(json.dumps({"input": str(input_path), "outcomes": outcomes}, indent=2, sort_keys=True))
    return 0


def cmd_cache(db: ResearchDB, args: argparse.Namespace) -> int:
    cached = db.cache_lookup(args.expression, settings_from_row(vars(args)))
    print(json.dumps(cached or {}, indent=2, sort_keys=True, default=str))
    return 0 if cached else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", help=f"path to research.db (default: ${DB_ENV_VAR} or <repo root>/research.db)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create/upgrade the schema").set_defaults(func=cmd_init)
    sub.add_parser("status", help="print queue/cache counters as JSON").set_defaults(func=cmd_status)

    queue = sub.add_parser("queue", help="normalize + dedup + queue candidates from a CSV")
    queue.add_argument("input", help="CSV with a code column and optional settings columns")
    queue.set_defaults(func=cmd_queue)

    cache = sub.add_parser("cache", help="print the cached result for an exact request (exit 1 on miss)")
    cache.add_argument("expression")
    for column in SETTINGS_COLUMNS:
        cache.add_argument(f"--{column}")
    cache.set_defaults(func=cmd_cache)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    with ResearchDB.open(args.db) as db:
        return int(args.func(db, args))


if __name__ == "__main__":
    sys.exit(main())
