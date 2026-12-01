"""Offline tests for submission idempotency and recovery (Priority 4 regression coverage).

The scenarios are the ones that used to require hand-editing research.db: a crash
immediately before the POST, a crash immediately after it, a run that times out with
checks pending, an expired lease, a transient submit error, and a worker restart.
Nothing here touches BRAIN: a fake client records what the worker actually POSTed.
"""
from __future__ import annotations

import json

import pytest

import brain_api
import reconcile_check_pending as rcp
import research_db as rdb
import submission_worker as sw
from test_scheduler import FakeClock


class FakeSubmitClient:
    """Configurable stand-in for the submission half of BrainClient."""

    def __init__(
        self,
        *,
        alpha_id=None,
        status="UNSUBMITTED",
        checks=None,
        submit_outcome="submitted",
        submit_errors=None,
        submit_checks_body=None,
        date_submitted=None,
    ) -> None:
        self.alpha_id = alpha_id
        self.status = status
        self.checks = list(checks or [])
        self.submit_outcome = submit_outcome
        self.submit_errors = list(submit_errors or [])
        # What BRAIN returns inside the POST response itself (a refused submit says so there).
        self.submit_checks_body = list(submit_checks_body or [])
        self.date_submitted = date_submitted
        self.posts: list[str] = []
        self.check_reads = 0
        self.status_reads = 0

    def submit_alpha(self, alpha_id):
        if self.submit_errors:
            return {"outcome": "error", "detail": str(self.submit_errors.pop(0))}
        self.posts.append(alpha_id)
        return {"outcome": self.submit_outcome, "detail": "",
                "checks": list(self.submit_checks_body)}

    def submit_checks(self, alpha_id):
        self.check_reads += 1
        return list(self.checks)

    def alpha_state(self, alpha_id):
        self.status_reads += 1
        submitted = self.date_submitted
        if submitted is None and self.status not in ("", "UNSUBMITTED"):
            submitted = "2026-01-01T00:00:00+00:00"
        return {"status": self.status, "dateSubmitted": submitted}

    def alpha_status(self, alpha_id):
        self.status_reads += 1
        return self.status

    def close(self):
        pass


class _Resp:
    """Minimal requests-like response."""

    def __init__(self, payload, status_code=200, content=None):
        self._payload = payload
        self.status_code = status_code
        self.content = (json.dumps(payload).encode() if payload is not None else b"") if content is None else content
        self.text = self.content.decode()

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class SilentSubmitClient(brain_api.BrainClient):
    """A real BrainClient over fake HTTP for ``/alphas/{id}/check``.

    BRAIN answers ``/check`` with an empty body while the submission checks are still
    computing, so the fallback to the alpha record stays under test; with
    ``check_payload`` set it also covers the normal case where ``/check`` carries the
    platform's verdict. Keeps the real ``submit_checks`` logic under test.
    """

    def __init__(self, alpha_payload, check_payload=None):
        super().__init__()
        self.alpha_payload = alpha_payload
        self.check_payload = check_payload
        self.posts: list[str] = []
        self.check_reads = 0
        self.submit_reads = 0

    def get(self, url, **kwargs):
        url = str(url)
        if url.endswith("/check"):
            self.check_reads += 1
            if self.check_payload is None:
                return _Resp(None, 200, content=b"")  # still computing
            return _Resp(self.check_payload)
        if url.endswith("/submit"):
            self.submit_reads += 1
        return _Resp(self.alpha_payload)

    def post(self, url, **kwargs):
        self.posts.append(str(url))
        return _Resp({}, 201)


@pytest.fixture()
def db(tmp_path):
    with rdb.ResearchDB.open(tmp_path / "research.db") as store:
        yield store


def _ready_candidate(db, expression="rank(close)", *, settings=None, family="fundamental"):
    """A simulated, IS-passing candidate sitting in the submission queue."""
    settings = {"decay": 20, "neutralization": "INDUSTRY", **(settings or {})}
    outcome = db.queue_candidate(expression, settings, signal_family=family)
    db.claim_simulation("worker", candidate_id=outcome.candidate_id)
    db.record_simulation_result(
        candidate_id=outcome.candidate_id,
        status="DONE",
        metrics={"sharpe": 1.6, "fitness": 1.3, "turnover": 0.05},
        checks=[{"name": "LOW_SHARPE", "result": "PASS"}],
        brain_alpha_id=f"A{outcome.candidate_id}",
    )
    return db.get_candidate(outcome.candidate_id)


def _worker(db, client, **kwargs):
    clock = FakeClock()
    kwargs.setdefault("max_runtime", None)
    kwargs.setdefault("poll_interval", 0.0)
    kwargs.setdefault("max_polls", 2)
    return sw.SubmissionWorker(db, client, clock=clock, sleep=clock.sleep, **kwargs)


def _clear_backoff(db):
    """Operator/test convenience: pretend a retry window already elapsed."""
    db.query("UPDATE submissions SET next_attempt_at=NULL")


def _open_submission(db):
    return db.query("SELECT * FROM submissions ORDER BY id DESC LIMIT 1")[0]


# ---------------------------------------------------------------------------
# Crash before vs. after the POST
# ---------------------------------------------------------------------------


def test_expired_lease_before_post_returns_to_ready_and_retries(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1", lease_seconds=-1)  # crashed before mark_submission_posted

    recovered = db.recover_expired_leases()

    assert recovered["submissions"] == 1
    assert _open_submission(db)["status"] == "READY"
    assert _open_submission(db)["post_attempted_at"] is None

    client = FakeSubmitClient(status="ACTIVE", checks=[{"name": "SELF_CORRELATION", "result": "PASS"}])
    _worker(db, client, max_submissions=1).run()

    assert client.posts == [candidate["brain_alpha_id"]]  # the POST happened exactly once
    assert db.get_candidate(candidate["id"])["status"] == "ACTIVE"
    assert db.counts("submissions") == {"ACTIVE": 1}


def test_expired_lease_after_post_is_reconciled_and_not_resubmitted(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1", lease_seconds=-1)
    db.mark_submission_posted(submission_id)

    recovered = db.recover_expired_leases()
    assert recovered["submissions"] == 1
    assert _open_submission(db)["status"] == "CHECK_PENDING"

    client = FakeSubmitClient(status="ACTIVE", checks=[{"name": "SELF_CORRELATION", "result": "PASS"}])
    _worker(db, client, max_submissions=1).run()

    assert client.posts == []  # BRAIN already had it — no blind resubmit
    assert db.counts("submissions") == {"ACTIVE": 1}
    assert db.get_candidate(candidate["id"])["status"] == "ACTIVE"


def test_reconcile_keeps_pending_checks_reconcilable(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1", lease_seconds=-1)
    db.mark_submission_posted(submission_id)
    db.recover_expired_leases()
    _clear_backoff(db)

    client = FakeSubmitClient(status="UNSUBMITTED", checks=[{"name": "SELF_CORRELATION", "result": "PENDING"}])
    _worker(db, client, max_submissions=1).run()

    assert client.posts == []
    assert db.counts("submissions") == {"CHECK_PENDING": 1}
    assert db.get_candidate(candidate["id"])["status"] == "SUBMITTING"


def test_reconcile_returns_to_ready_only_when_brain_proves_not_submitted(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1", lease_seconds=-1)
    db.mark_submission_posted(submission_id)
    db.recover_expired_leases()

    client = FakeSubmitClient(status="UNSUBMITTED", checks=[])
    _worker(db, client, max_submissions=1).run()

    # Reconcile put the row back to READY, then the worker submitted it once.
    assert client.posts == [candidate["brain_alpha_id"]]
    assert db.counts("submissions") == {"CHECK_PENDING": 1}  # the new POST is pending checks


def test_submit_checks_read_the_platform_verdict_from_the_check_endpoint(db):
    """The alpha record's default PENDING must never mask the verdict /check publishes.

    This is the live failure: BRAIN accepted the POST, refused the alpha on
    SELF_CORRELATION and left it UNSUBMITTED. Its record still said PENDING, so reading the
    record kept 123 submissions "in progress" for weeks; /check carried the FAIL all along.
    """
    alpha_id = "A1NYG0VW"
    client = SilentSubmitClient(
        {
            "id": alpha_id,
            "status": "UNSUBMITTED",
            "dateSubmitted": None,
            "is": {"checks": [{"name": "SELF_CORRELATION", "result": "PENDING"}]},
        },
        {"is": {"checks": [{"name": "SELF_CORRELATION", "result": "FAIL", "value": 0.91}]}},
    )

    checks = client.submit_checks(alpha_id)

    assert client.check_reads == 1
    assert client.submit_reads == 0  # /submit is not a check source at all
    assert [c["name"] for c in checks] == ["SELF_CORRELATION"]
    assert checks[0]["result"] == "FAIL"


def test_submit_checks_fall_back_to_the_alpha_record_while_a_check_computes(db):
    """A silent /check must not read as "nothing is pending" when a check may be running."""
    alpha_id = "A1NYG0VW"
    client = SilentSubmitClient({
        "id": alpha_id,
        "status": "UNSUBMITTED",
        "is": {"checks": [{"name": "SELF_CORRELATION", "result": "PENDING"}]},
    })

    checks = client.submit_checks(alpha_id, retry_delay=0)

    assert client.check_reads == 3  # retried while the platform was still computing
    assert [c["name"] for c in checks] == ["SELF_CORRELATION"]
    assert checks[0]["result"] == "PENDING"


def test_reconcile_keeps_a_pending_alpha_pending_instead_of_resubmitting_it(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1", lease_seconds=-1)
    db.mark_submission_posted(submission_id)
    db.recover_expired_leases()
    _clear_backoff(db)

    client = SilentSubmitClient({
        "id": candidate["brain_alpha_id"],
        "status": "UNSUBMITTED",
        "is": {"checks": [{"name": "SELF_CORRELATION", "result": "PENDING"}]},
    })
    _worker(db, client, max_submissions=1).run()

    assert client.posts == []  # the pending alpha is never POSTed twice
    assert db.counts("submissions") == {"CHECK_PENDING": 1}


def test_a_failed_check_read_leaves_the_row_reconcilable(db):
    """A 429/expired session says nothing about the submission, so it must not decide it."""
    candidate = _ready_candidate(db)
    client = FakeSubmitClient(status="UNSUBMITTED")

    def rate_limited(_alpha_id):
        raise brain_api.RateLimitError("check read rate-limited", 30)

    client.submit_checks = rate_limited  # type: ignore[assignment]

    _worker(db, client, max_submissions=1).run()

    row = _open_submission(db)
    assert row["status"] == "CHECK_PENDING"
    assert "check read failed" in row["message"]


def test_submit_checks_raises_when_the_platform_cannot_be_read(monkeypatch):
    client = brain_api.BrainClient()

    def rate_limited(*_args, **_kwargs):
        raise brain_api.RateLimitError("check read rate-limited", retry_after=30)

    monkeypatch.setattr(client, "get", rate_limited)

    with pytest.raises(brain_api.RateLimitError):
        client.submit_checks("A1", retry_delay=0)


def test_a_refused_submission_in_the_post_body_settles_without_polling(db):
    """BRAIN can answer 201 and refuse the alpha in the same response.

    That body used to be discarded, so a refusal looked like "accepted, checks pending"
    and the row was polled and re-reconciled forever.
    """
    candidate = _ready_candidate(db)
    client = FakeSubmitClient(
        status="UNSUBMITTED",
        submit_checks_body=[{"name": "SELF_CORRELATION", "result": "FAIL", "value": 0.81}],
    )

    _worker(db, client, max_submissions=1).run()

    row = _open_submission(db)
    assert row["status"] == "SELF_CORR_FAIL"
    assert row["max_corr"] == 0.81
    assert client.posts == [candidate["brain_alpha_id"]]
    assert client.check_reads == 0  # the verdict arrived with the POST
    assert db.get_candidate(candidate["id"])["status"] == "REJECTED"


def test_classify_reconcile_prefers_a_failed_check_over_an_unsubmitted_alpha():
    checks = [{"name": "SELF_CORRELATION", "result": "FAIL", "value": 0.9}]

    verdict, message, max_corr = sw.classify_reconcile(
        status="UNSUBMITTED", submitted=False, checks=checks, posted_at=None,
    )

    assert (verdict, max_corr) == ("SELF_CORR_FAIL", 0.9)
    assert "SELF_CORRELATION" in message


def test_classify_reconcile_waits_out_the_post_grace_before_re_enqueueing():
    from datetime import datetime, timezone

    now = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
    pending = [{"name": "SELF_CORRELATION", "result": "PENDING"}]

    fresh = sw.classify_reconcile(status="UNSUBMITTED", submitted=False, checks=pending,
                                  posted_at="2026-10-25T11:59:00+00:00", now=now)
    stale = sw.classify_reconcile(status="UNSUBMITTED", submitted=False, checks=pending,
                                  posted_at="2026-10-25T10:00:00+00:00", now=now)

    assert fresh[0] == "CHECK_PENDING"
    assert stale[0] == "READY"  # no submission on record and the POST is long past


def test_classify_reconcile_keeps_a_proven_submission_pending():
    verdict, _, _ = sw.classify_reconcile(
        status="UNSUBMITTED", submitted=True,
        checks=[{"name": "SELF_CORRELATION", "result": "PASS", "value": 0.4}],
        posted_at="2026-01-01T00:00:00+00:00",
    )

    assert verdict == "CHECK_PENDING"


def test_a_retry_refreshes_the_post_grace_clock(db, monkeypatch):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])

    monkeypatch.setattr(rdb, "now_iso", lambda: "2026-10-03T19:41:56+00:00")
    db.mark_submission_posted(submission_id)

    # A second POST (same row) must move the grace window, not keep the first attempt's.
    monkeypatch.setattr(rdb, "now_iso", lambda: "2026-10-26T17:16:20+00:00")
    db.mark_submission_posted(submission_id)

    row = db.query("SELECT post_attempted_at FROM submissions WHERE id=?", (submission_id,))[0]
    assert row["post_attempted_at"] == "2026-10-26T17:16:20+00:00"


def test_reconcile_resolves_a_platform_correlation_failure(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1", lease_seconds=-1)
    db.mark_submission_posted(submission_id)
    db.recover_expired_leases()

    client = FakeSubmitClient(
        status="UNSUBMITTED",
        checks=[{"name": "SELF_CORRELATION", "result": "FAIL", "value": 0.91}],
    )
    _worker(db, client, max_submissions=1).run()

    row = _open_submission(db)
    assert row["status"] == "SELF_CORR_FAIL"
    assert row["max_corr"] == 0.91
    assert db.get_candidate(candidate["id"])["status"] == "REJECTED"


def test_timed_out_run_leaves_a_reconcilable_row_not_a_lost_one(db):
    candidate = _ready_candidate(db)
    # Checks never settle: the worker's poll budget runs out.
    client = FakeSubmitClient(status="UNSUBMITTED", checks=[])

    _worker(db, client, max_submissions=1, max_polls=1).run()

    assert db.counts("submissions") == {"CHECK_PENDING": 1}
    assert _open_submission(db)["post_attempted_at"] is not None

    # A later run reconciles the same row instead of resubmitting it.
    client.status = "ACTIVE"
    _worker(db, client, max_submissions=1).run()
    assert client.posts == [candidate["brain_alpha_id"]]  # only the original POST
    assert db.counts("submissions") == {"ACTIVE": 1}


def test_uncertain_submit_response_is_reconciled_before_any_retry(db):
    candidate = _ready_candidate(db)
    # The fake records that the POST reached BRAIN, but gives the worker no response.
    client = FakeSubmitClient(status="ACTIVE", submit_outcome="uncertain")

    _worker(db, client, max_submissions=1).run()

    assert client.posts == [candidate["brain_alpha_id"]]
    assert db.counts("submissions") == {"CHECK_PENDING": 1}

    _worker(db, client, max_submissions=1).run()

    assert client.posts == [candidate["brain_alpha_id"]]
    assert db.counts("submissions") == {"ACTIVE": 1}


# ---------------------------------------------------------------------------
# Reconcile throttling and the submit-checks cache
# ---------------------------------------------------------------------------


def _check_pending_row(db, candidate) -> int:
    """A submission whose POST outcome is unknown, i.e. reconcilable."""
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1", lease_seconds=-1)
    db.mark_submission_posted(submission_id)
    db.recover_expired_leases()
    return submission_id


def test_reconcile_ttl_stops_repeat_brain_queries_while_checks_are_pending(db):
    candidate = _ready_candidate(db)
    _check_pending_row(db, candidate)
    client = FakeSubmitClient(status="UNSUBMITTED",
                              checks=[{"name": "SELF_CORRELATION", "result": "PENDING"}])

    _worker(db, client, max_submissions=1).run()

    assert db.counts("submissions") == {"CHECK_PENDING": 1}
    assert client.status_reads == 1 and client.check_reads == 1
    assert _open_submission(db)["last_reconciled_at"] is not None

    # A second run inside the TTL window must not touch BRAIN for the same row.
    _worker(db, client, max_submissions=1).run()
    assert client.status_reads == 1 and client.check_reads == 1

    # An explicit full sweep (TTL 0) re-checks it.
    _worker(db, client, max_submissions=1, reconcile_ttl=0).run()
    assert client.status_reads == 2 and client.check_reads == 2


def test_cached_conclusive_checks_are_reused_instead_of_refetching(db):
    candidate = _ready_candidate(db)
    client = FakeSubmitClient(
        status="UNSUBMITTED",
        checks=[{"name": "SELF_CORRELATION", "result": "PASS", "value": 0.31}],
    )
    # The poll sees a PASS immediately, but the alpha is not ACTIVE yet: the run ends
    # CHECK_PENDING with a conclusive check snapshot persisted by the poll.
    _worker(db, client, max_submissions=1, max_polls=1).run()

    assert db.counts("submissions") == {"CHECK_PENDING": 1}
    assert client.check_reads == 1
    cached = {c["name"]: c for c in db.latest_submission_checks(candidate["brain_alpha_id"])}
    assert cached["SELF_CORRELATION"]["result"] == "PASS"
    assert cached["SELF_CORRELATION"]["value"] == 0.31

    client.status = "ACTIVE"
    _worker(db, client, max_submissions=1, reconcile_ttl=0).run()

    assert db.counts("submissions") == {"ACTIVE": 1}
    assert client.check_reads == 1  # the cached snapshot was conclusive
    assert client.status_reads == 2  # only the platform status needed a fresh read
    assert _open_submission(db)["max_corr"] == 0.31


def test_cached_self_correlation_failure_settles_without_touching_brain(db):
    candidate = _ready_candidate(db)
    submission_id = _check_pending_row(db, candidate)
    db.record_submission_checks(
        candidate["brain_alpha_id"],
        [{"name": "SELF_CORRELATION", "result": "FAIL", "value": 0.93}],
        submission_id=submission_id, candidate_id=candidate["id"],
    )
    client = FakeSubmitClient(status="UNSUBMITTED",
                              checks=[{"name": "SELF_CORRELATION", "result": "PASS"}])

    _worker(db, client, max_submissions=1).run()

    row = _open_submission(db)
    assert row["status"] == "SELF_CORR_FAIL" and row["max_corr"] == 0.93
    assert client.status_reads == 0 and client.check_reads == 0
    assert client.posts == []


def test_reconcile_script_exits_without_calls_when_the_gate_is_full(db, monkeypatch, capsys):
    db.acquire_gate(rcp.GATE_NAME, "other-run", slots=1, lease_seconds=600)
    candidate = _ready_candidate(db)
    _check_pending_row(db, candidate)
    client = FakeSubmitClient(status="ACTIVE")
    monkeypatch.setattr(rcp.brain_api, "BrainClient", lambda: client)

    assert rcp.main(["--db", str(db.path), "--max-concurrent", "1"]) == 0

    assert "gate full" in capsys.readouterr().out
    assert client.status_reads == 0 and client.check_reads == 0
    assert db.counts("submissions") == {"CHECK_PENDING": 1}  # untouched


def test_reconcile_script_persists_checks_and_throttles_until_the_ttl(db, monkeypatch):
    candidate = _ready_candidate(db)
    _check_pending_row(db, candidate)
    client = FakeSubmitClient(
        status="UNSUBMITTED",
        checks=[{"name": "SELF_CORRELATION", "result": "PENDING", "value": 0.5}],
    )
    monkeypatch.setattr(rcp.brain_api, "BrainClient", lambda: client)

    assert rcp.main(["--db", str(db.path), "--reconcile-ttl", "300"]) == 0
    assert client.status_reads == 1 and client.check_reads == 1
    cached = {c["name"]: c for c in db.latest_submission_checks(candidate["brain_alpha_id"])}
    assert cached["SELF_CORRELATION"]["result"] == "PENDING"

    assert rcp.main(["--db", str(db.path), "--reconcile-ttl", "300", "--owner", "second"]) == 0
    assert client.status_reads == 1 and client.check_reads == 1  # throttled inside the TTL

    # Once the alpha is ACTIVE there is nothing left for /check to add, so the zero-TTL
    # sweep settles on the status alone and keeps its call budget for undecided rows.
    client.status = "ACTIVE"
    assert rcp.main(["--db", str(db.path), "--reconcile-ttl", "0", "--owner", "third"]) == 0
    assert db.counts("submissions") == {"ACTIVE": 1}
    assert client.status_reads == 2 and client.check_reads == 1


@pytest.mark.parametrize(
    "status, expected",
    [(None, "uncertain"), (408, "uncertain"), (429, "uncertain"), (500, "uncertain"), (400, "error")],
)
def test_brain_client_distinguishes_uncertain_submit_failures(monkeypatch, status, expected):
    client = brain_api.BrainClient()

    def lost_post(*_args, **_kwargs):
        raise brain_api.BrainAPIError("submit failed", status=status)

    monkeypatch.setattr(client, "post", lost_post)

    assert client.submit_alpha("A1")["outcome"] == expected


def test_submit_alpha_does_not_retry_a_lost_response_inside_http_layer():
    """A timeout after POST may mean BRAIN accepted it; reconciliation must own retries."""

    class LostResponseSession:
        def __init__(self):
            self.calls = 0

        def request(self, method, url, **kwargs):
            self.calls += 1
            raise brain_api.requests.exceptions.Timeout("response lost after POST")

        def close(self):
            pass

    session = LostResponseSession()
    client = brain_api.BrainClient(session=session, retries=3)

    outcome = client.submit_alpha("A1")

    assert outcome["outcome"] == "uncertain"
    assert session.calls == 1


# ---------------------------------------------------------------------------
# Retry policy: backoff, automatic retry, attempt budget
# ---------------------------------------------------------------------------


def test_the_cli_runs_the_local_correlation_gate_by_default():
    """Submitting without the gate is what posted 123 duplicates BRAIN then refused."""
    parser = sw.build_parser()

    assert parser.parse_args([]).require_correlation is True
    assert parser.parse_args(["--require-correlation"]).require_correlation is True
    assert parser.parse_args(["--no-correlation-gate"]).require_correlation is False


def test_transient_submit_error_backs_off_then_retries_automatically(db):
    candidate = _ready_candidate(db)
    client = FakeSubmitClient(submit_errors=["HTTP 500 temporary"])

    _worker(db, client, max_submissions=1).run()

    row = _open_submission(db)
    assert row["status"] == "RETRY"
    assert row["next_attempt_at"] is not None
    assert row["attempt"] == 1
    # The backoff window is honoured: an immediate claim finds nothing.
    assert db.claim_submission("worker-2") is None

    _clear_backoff(db)
    client.status = "ACTIVE"
    client.checks = [{"name": "SELF_CORRELATION", "result": "PASS"}]
    _worker(db, client, max_submissions=1).run()

    assert db.counts("submissions") == {"ACTIVE": 1}
    assert db.get_candidate(candidate["id"])["status"] == "ACTIVE"


def test_submission_attempt_budget_retires_the_row_as_exhausted(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])

    db.claim_submission("worker-1")
    db.finish_submission(submission_id, "RETRY", message="boom", max_attempts=2)
    assert _open_submission(db)["status"] == "RETRY"

    _clear_backoff(db)
    db.claim_submission("worker-1")
    db.finish_submission(submission_id, "RETRY", message="boom", max_attempts=2)

    row = _open_submission(db)
    assert row["status"] == "EXHAUSTED"
    assert row["next_attempt_at"] is None
    assert "exhausted" in row["message"]
    # The candidate stays re-enqueueable instead of forcing a manual DB edit.
    assert db.get_candidate(candidate["id"])["status"] == "SUBMISSION_READY"
    assert db.expire_exhausted_submissions() == 0


def test_exhausted_sweep_retires_stale_retry_rows(db):
    candidate = _ready_candidate(db)
    db.enqueue_submission(candidate["id"])
    db.query("UPDATE submissions SET status='RETRY', attempt=7")

    assert db.expire_exhausted_submissions(5) == 1
    assert db.counts("submissions") == {"EXHAUSTED": 1}


def test_terminal_submission_rows_never_move_again(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("worker-1")
    db.finish_submission(submission_id, "ACTIVE", brain_alpha_id=candidate["brain_alpha_id"])

    with pytest.raises(ValueError):
        db.finish_submission(submission_id, "RETRY", message="zombie")


# ---------------------------------------------------------------------------
# Overlap, restart, and canonical identity
# ---------------------------------------------------------------------------


def test_two_workers_cannot_reach_the_same_submission(db):
    candidate = _ready_candidate(db)
    client = FakeSubmitClient(status="ACTIVE", checks=[{"name": "SELF_CORRELATION", "result": "PASS"}])

    first = _worker(db, client, max_submissions=1, worker_id="w1", lease_seconds=300)
    second = _worker(db, client, max_submissions=1, worker_id="w2")
    first.run()
    second.run()

    assert client.posts == [candidate["brain_alpha_id"]]
    assert db.counts("submissions") == {"ACTIVE": 1}


def test_restart_after_crash_does_not_duplicate_work(db):
    candidate = _ready_candidate(db)
    submission_id = db.enqueue_submission(candidate["id"])
    db.claim_submission("dead-worker", lease_seconds=-1)
    db.mark_submission_posted(submission_id)

    # "Crash": a brand-new worker object opens the same store and recovers.
    client = FakeSubmitClient(status="ACTIVE", checks=[{"name": "SELF_CORRELATION", "result": "PASS"}])
    _worker(db, client, max_submissions=1, worker_id="fresh").run()

    assert client.posts == []
    assert db.counts("submissions") == {"ACTIVE": 1}
    assert db.get_candidate(candidate["id"])["status"] == "ACTIVE"


def test_active_identity_uses_stored_settings_not_reconstructed_defaults(db):
    """Regression: non-default settings must keep their canonical key."""
    candidate = _ready_candidate(db, settings={"decay": 42, "neutralization": "SECTOR"})
    client = FakeSubmitClient(status="ACTIVE", checks=[{"name": "SELF_CORRELATION", "result": "PASS"}])

    _worker(db, client, max_submissions=1).run()

    active = db.query("SELECT * FROM active_alphas")[0]
    assert active["canonical_key"] == candidate["canonical_key"]
    assert active["settings_hash"] == candidate["settings_hash"]
    assert active["expression_hash"] == candidate["expression_hash"]
    # And the stored key really is the non-default one, not a defaults reconstruction.
    import canonical as canon

    assert candidate["canonical_key"] != canon.canonical_key(candidate["expression"], {})
