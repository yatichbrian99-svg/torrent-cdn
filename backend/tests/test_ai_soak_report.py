"""C10/F1: the soak report's carried aggregations.

F1 has to paste three numbers the soak did not aggregate before: R9 deferral
statistics (how often a receipt had to wait for the gateway's measurement, and
how long that took), D2 verification coverage with a reason for every lost
sample, and the parks recovery time after each chaos event.

Each one is arithmetic over rows the report already fetches, so it is written as
a pure function and tested here without booting two replicas. The soak run
proves the numbers on real traffic; these tests prove the arithmetic that turns
those rows into the numbers.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from scripts import pull_soak


def _t(seconds: float) -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds)


def _sample(at: float, parks: int | None) -> pull_soak.Sample:
    return pull_soak.Sample(
        at=at,
        phase="steady",
        redis_clients=1,
        parks=parks,
        rss_kb={},
        inflight=0,
        ok=0,
        failed=0,
    )


# ── R9: deferral statistics ─────────────────────────────────────────────────


def test_deferral_summary_counts_the_delay_to_the_measurement():
    """Two receipts waited 1 s and 3 s for their measurement; one never got it."""
    rows = [
        {
            "job_id": "a",
            "node_id": "n1",
            "deferred_at": _t(0),
            "measured_at": _t(1),
            "job_status": "settled",
            "receipt_output_tokens": 8,
            "charged_output_tokens": 8,
        },
        {
            "job_id": "b",
            "node_id": "n1",
            "deferred_at": _t(10),
            "measured_at": _t(13),
            "job_status": "settled",
            "receipt_output_tokens": 8,
            "charged_output_tokens": 8,
        },
        {
            "job_id": "c",
            "node_id": "n2",
            "deferred_at": _t(20),
            "measured_at": None,
            "job_status": "settled",
            "receipt_output_tokens": 8,
            "charged_output_tokens": 0,
        },
    ]
    summary = pull_soak.deferral_summary(rows)
    assert summary["jobs_deferred"] == 3
    assert summary["jobs_measured_after_deferral"] == 2
    assert summary["jobs_closed_without_measurement"] == 1
    delay = summary["deferral_to_measurement_seconds"]
    assert delay["n"] == 2
    assert delay["p50"] == 1.0
    assert delay["p99"] == 3.0


def test_deferral_summary_separates_honest_reductions_from_cheaters():
    """A cap below the receipt is a loss only when the worker was honest.

    The count F1 must be able to paste is "honest jobs whose billable output was
    reduced by a deferral" and it has to be 0. A cheating node being capped is
    the rule working, so it must not inflate that number -- which means the
    summary needs the caller's honest-node list, not a guess.
    """
    rows = [
        {
            "job_id": "h",
            "node_id": "honest",
            "deferred_at": _t(0),
            "measured_at": _t(1),
            "job_status": "settled",
            "receipt_output_tokens": 8,
            "charged_output_tokens": 8,
        },
        {
            "job_id": "x",
            "node_id": "cheat",
            "deferred_at": _t(0),
            "measured_at": _t(1),
            "job_status": "settled",
            "receipt_output_tokens": 8,
            "charged_output_tokens": 2,
        },
    ]
    summary = pull_soak.deferral_summary(rows, honest_nodes={"honest"})
    assert summary["jobs_with_output_capped_below_receipt"] == 1
    assert summary["honest_jobs_with_output_capped_below_receipt"] == 0

    # Without a list every node counts, so a cheating cap would show up: the
    # filter is what makes the zero meaningful.
    unfiltered = pull_soak.deferral_summary(rows)
    assert unfiltered["honest_jobs_with_output_capped_below_receipt"] == 1
    assert unfiltered["honest_capped_job_ids"] == ["x"]


def test_a_failed_job_is_not_a_honest_loss_capped_below_its_receipt():
    """C10/S-a: a job whose pull worker died was never billed, so 0 is correct.

    The first S-a run printed ``R9 output capped below receipt: 5 jobs,
    honest=5 (must be 0)``. All five were ``failed`` with ``pull.early_fail /
    pull_worker_failed`` (their worker was killed at 540 s and 840 s), so the
    gateway delivered no frame, charged nothing, and the customer got an error
    -- the receipt's claim was never delivered output. Counting that as a cap
    reads a correct zero as a loss and would keep F1 red forever. The cap is
    about *billing* a delivery below what the receipt claims, which only a
    settled job can do; the failed rows stay in the deferral tallies.
    """
    rows = [
        {
            "job_id": "failed",
            "node_id": "honest",
            "deferred_at": _t(0),
            "measured_at": None,
            "job_status": "failed",
            "receipt_output_tokens": 3,
            "charged_output_tokens": 0,
        },
        {
            "job_id": "settled",
            "node_id": "honest",
            "deferred_at": _t(0),
            "measured_at": _t(0.2),
            "job_status": "settled",
            "receipt_output_tokens": 3,
            "charged_output_tokens": 0,
        },
    ]
    summary = pull_soak.deferral_summary(rows, honest_nodes={"honest"})
    assert summary["jobs_deferred"] == 2
    assert summary["jobs_closed_without_measurement"] == 1
    assert summary["jobs_with_output_capped_below_receipt"] == 1
    assert summary["honest_capped_job_ids"] == ["settled"]


def test_a_client_transport_abort_stays_chaos_when_it_carries_its_message():
    """F1-d appended the message to the code; the chaos class must survive it.

    S-a's second run reported 35 ``APIConnectionError: Connection error.``
    codes classified ``fault``; attempt 1, before F1-d carried the client's
    message, classified the bare class name ``chaos``. The abort is the client's
    connection dying with the coordinator it was talking to during a kill or a
    restart -- the named cause the report shows F1 -- so the class must not
    depend on whether the message is carried.
    """
    assert pull_soak._classify("APIConnectionError") == "chaos"
    assert pull_soak._classify("APIConnectionError: Connection error.") == "chaos"
    assert pull_soak._classify("ReadError") == "chaos"
    assert pull_soak._classify("ConnectError: refused") == "chaos"
    assert pull_soak._classify("no_eligible_worker") == "capacity"
    assert pull_soak._classify("APIError: worker frame stream went idle") == "fault"


def test_a_load_shed_is_capacity_not_a_fault():
    """S-b's 50 clients over 20 workers: every shed code is the system working.

    ``too_many_concurrent_jobs`` is the per-key concurrency cap (C6b/A5), and
    the P0 pool fix answers ``503 db_pool_exhausted``. The SDK surfaces the
    latter's *detail* ("Service is busy — please retry in a moment.") rather
    than its top-level code, so the message and the code both have to classify;
    "fault" is reserved for codes the system did not intend to send.
    """
    assert pull_soak._classify("too_many_concurrent_jobs") == "capacity"
    assert pull_soak._classify("db_pool_exhausted") == "capacity"
    assert (
        pull_soak._classify("Service is busy — please retry in a moment.") == "capacity"
    )


# ── D2: verification coverage with loss reasons ─────────────────────────────


def test_coverage_summary_reports_losses_by_reason():
    rows = [
        {"status": "completed", "reason": "", "n": 8},
        {"status": "lost_sample", "reason": "no_verifier", "n": 2},
        {"status": "running", "reason": "", "n": 1},
    ]
    coverage = pull_soak.coverage_summary(rows, floor_fraction=0.1)
    assert coverage["sampled"] == 11
    assert coverage["completed"] == 8
    assert coverage["completed_pct"] == 72.7
    assert coverage["lost"] == 2
    assert coverage["lost_by_reason"] == {"no_verifier": 2}
    assert coverage["reserved_floor_fraction"] == 0.1
    assert coverage["by_status"] == {"completed": 8, "lost_sample": 2, "running": 1}


def test_coverage_summary_of_a_floor_off_run_is_labelled_separately():
    """The D2 comparison is only honest if each row says which floor it ran."""
    off = pull_soak.coverage_summary([], floor_fraction=0.0)
    assert off["sampled"] == 0
    assert off["completed_pct"] is None
    assert off["lost_by_reason"] == {}
    assert off["reserved_floor_fraction"] == 0.0
    assert off["reserved_floor_enabled"] is False

    default = pull_soak.coverage_summary([], floor_fraction=None)
    assert default["reserved_floor_fraction"] is None
    assert default["reserved_floor_enabled"] is None


# ── parks recovery per chaos event ──────────────────────────────────────────


def test_park_recovery_times_each_chaos_event():
    # 20 workers: one kill before the event leaves 19 alive, target ceil(17.1)=18.
    samples = [
        _sample(0, 20),
        _sample(5, 20),
        _sample(10, 3),
        _sample(15, 6),
        _sample(20, 18),
        _sample(25, 18),
    ]
    events = [{"kind": "worker_kill", "at": 6.0, "worker": 0}]
    rows = pull_soak.park_recovery(events, samples, workers=20)
    assert rows == [
        {
            "kind": "worker_kill",
            "at": 6.0,
            "pre_parks": 20,
            "alive_workers": 19,
            "target_placeable": 18,
            "target_parks": 18,
            # Liveness: the first sample after the event is serving again
            # (3 parked + 16 busy = 19 alive).
            "recovered_at": 10.0,
            "seconds": 4.0,
            "recovered": True,
            # Idle capacity needs 18 parked and gets there at 20 s.
            "parked_recovered_at": 20.0,
            "parked_seconds": 14.0,
            "parked_recovered": True,
        }
    ]


def test_park_recovery_measures_from_the_event_not_from_the_first_dip():
    """The seconds are event-to-recovery, so a late dip cannot shrink them."""
    samples = [_sample(0, 5), _sample(10, 5), _sample(20, 1), _sample(30, 5)]
    events = [{"kind": "redis_restart", "at": 12.5}]
    rows = pull_soak.park_recovery(events, samples, workers=5)
    assert rows[0]["pre_parks"] == 5
    assert rows[0]["target_parks"] == 5  # ceil(0.9 * 5)
    # First sample after 12.5 is at 20 (1 parked + 4 busy): alive again.
    assert rows[0]["recovered_at"] == 20.0
    assert rows[0]["seconds"] == 7.5
    # Idle capacity returns at 30 s.
    assert rows[0]["parked_recovered_at"] == 30.0
    assert rows[0]["parked_seconds"] == 17.5


def test_park_recovery_reports_liveness_and_idle_capacity_separately():
    """S-b in miniature: 50 clients keep the fleet busy, so parks never return.

    Liveness (placeable or busy) is satisfied on the first sample after the
    event because every alive worker is doing something; idle capacity (90 %
    parked) never is. Reporting only one number made a saturated fleet look
    either recovered at 45.5 s (C10) or stuck for 600 s.
    """
    samples = [_sample(0, 6), _sample(10, 6), _sample(20, 2), _sample(30, 3)]
    events = [{"kind": "coordinator_restart", "at": 12.0}]
    rows = pull_soak.park_recovery(events, samples, workers=20)
    assert rows[0]["recovered"] is True
    assert rows[0]["seconds"] == 8.0
    assert rows[0]["parked_recovered"] is False
    assert rows[0]["parked_seconds"] is None


def test_park_recovery_does_not_call_a_busy_fleet_parked():
    """The S-b artefact: pre=11/20 is not healthy idle capacity."""
    samples = [_sample(0, 11), _sample(10, 11), _sample(20, 9), _sample(30, 11)]
    events = [{"kind": "coordinator_restart", "at": 5.0}]
    rows = pull_soak.park_recovery(events, samples, workers=20)
    assert rows[0]["pre_parks"] == 11
    assert rows[0]["alive_workers"] == 20
    assert rows[0]["target_parks"] == 18
    # The old definition returned to 11 at 30 s and called that recovery; 11 of
    # 20 parked is not idle capacity.
    assert rows[0]["parked_recovered"] is False
    assert rows[0]["parked_seconds"] is None
    # Workers were serving the whole time, so the fleet was alive.
    assert rows[0]["recovered"] is True


def test_park_recovery_target_follows_the_workers_left_alive():
    """Each kill lowers the target, so a 9-worker fleet needs 9 parked, not 18."""
    samples = [_sample(0, 9), _sample(10, 9), _sample(20, 8), _sample(30, 9)]
    events = [
        {"kind": "worker_kill", "at": 1.0, "worker": 0},
        {"kind": "coordinator_restart", "at": 12.0},
    ]
    rows = pull_soak.park_recovery(events, samples, workers=10)
    assert rows[0]["alive_workers"] == 9
    assert rows[0]["target_parks"] == 9  # ceil(0.9 * 9)
    assert rows[0]["recovered_at"] == 10.0
    assert rows[0]["parked_recovered_at"] == 10.0
    assert rows[1]["alive_workers"] == 9
    assert rows[1]["target_parks"] == 9
    assert rows[1]["recovered_at"] == 20.0
    assert rows[1]["seconds"] == 8.0
    assert rows[1]["parked_recovered_at"] == 30.0
    assert rows[1]["parked_seconds"] == 18.0


def test_park_recovery_skips_events_with_no_sample_before_them():
    samples = [_sample(10, 5), _sample(20, 5)]
    events = [{"kind": "worker_kill", "at": 2.0}]
    assert pull_soak.park_recovery(events, samples, workers=20) == []


# ── F1-d: every failure carries a cause ─────────────────────────────────────


class _UnnamedAPIError(Exception):
    """Shaped like ``openai.APIError``: no status, no body, only a message.

    This is what the SDK raises when a *streaming* exchange ends without a
    complete HTTP response — the S-a log has three of them, and the report
    classified all three as ``unknown`` because ``_error_code`` only knew how to
    read a status code or a JSON body.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.body = None
        self.status_code = None


def test_an_exception_without_a_status_still_names_its_cause():
    code = pull_soak._error_code(
        _UnnamedAPIError("peer closed connection without sending complete message body")
    )
    assert code != "APIError", "an unnamed APIError is the finding F1-d has to remove"
    assert "peer closed connection" in code


def test_an_unnamed_api_error_is_classified_not_unknown():
    code = pull_soak._error_code(_UnnamedAPIError("stream ended before its receipt"))
    assert pull_soak._classify(code) != "unknown", code


def test_an_exception_with_no_message_at_all_is_still_classified():
    code = pull_soak._error_code(_UnnamedAPIError(""))
    assert code, "an empty code is not a cause"
    assert pull_soak._classify(code) != "unknown", code


# ── F1-b: deterministic sampling by default, and a loud failure when it is not ──


def test_the_soak_samples_at_temperature_zero_by_default():
    """Verification only accepts an exact reproduction, so the default is 0."""
    assert pull_soak._parser().parse_args([]).temperature == 0.0
    assert pull_soak._parser().parse_args(["--temperature", "1.0"]).temperature == 1.0


def test_coverage_separates_eligible_samples_from_nondeterministic_skips():
    rows = [
        {"status": "completed", "reason": "", "n": 3},
        {"status": "skipped_nondeterministic", "reason": "", "n": 5},
        {"status": "lost_sample", "reason": "no_verifier", "n": 1},
    ]
    coverage = pull_soak.coverage_summary(rows)
    assert coverage["sampled"] == 9
    assert coverage["eligible"] == 4
    assert coverage["skipped_nondeterministic"] == 5
    assert coverage["all_samples_skipped"] is False
    assert pull_soak.sampling_verdict(coverage, 0.0) is None


def test_a_run_whose_every_sample_was_skipped_fails_loudly():
    coverage = pull_soak.coverage_summary(
        [{"status": "skipped_nondeterministic", "reason": "", "n": 1312}]
    )
    assert coverage["eligible"] == 0
    assert coverage["all_samples_skipped"] is True
    verdict = pull_soak.sampling_verdict(coverage, 1.0)
    assert verdict is not None
    assert "1312 samples" in verdict
    assert "temperature 1.0" in verdict
    assert "proves nothing about D2 coverage" in verdict


# ── C12/Z2: the R9 cap split by cause ───────────────────────────────────────


def test_the_r9_cap_split_names_a_real_shortfall_and_a_missing_measurement():
    """A cap below a receipt is either a measured shortfall or a missing count.

    C11 S-a and S-b both printed ``capped below receipt: 3 jobs, honest=3`` with
    the same three causes: five jobs were closed at 0 output with no gateway
    measurement (the gateway delivered nothing, so 0 is the right bill), and one
    job settled at 0 output 5 s after its receipt while its gateway stream was
    still open, then measured 14 delivered tokens 55 s later (flagged
    ``gateway_measured_after_settlement``). The first kind is the rule working;
    the second is a missing measurement that must be counted and driven to 0.
    """
    rows = [
        # Measured before settlement, billed below the claim: the customer got
        # fewer tokens than the worker signed for -- lower-count-wins.
        {
            "job_id": "short",
            "node_id": "honest",
            "deferred_at": _t(0),
            "measured_at": _t(1),
            "settled_at": _t(1.1),
            "gateway_output_tokens": 3,
            "client_delivered_chars": 12,
            "job_status": "settled",
            "receipt_output_tokens": 8,
            "charged_output_tokens": 3,
        },
        # No measurement ever, and the client received nothing: output billed
        # at 0 is correct, so this is a shortfall too.
        {
            "job_id": "zero",
            "node_id": "honest",
            "deferred_at": _t(10),
            "measured_at": None,
            "settled_at": _t(15),
            "gateway_output_tokens": None,
            "client_delivered_chars": 0,
            "job_status": "settled",
            "receipt_output_tokens": 5,
            "charged_output_tokens": 0,
        },
        # The measurement landed after the job settled at zero output while the
        # client had received content: the missing count, which must be 0.
        {
            "job_id": "late",
            "node_id": "honest",
            "deferred_at": _t(20),
            "measured_at": _t(80),
            "settled_at": _t(25),
            "gateway_output_tokens": 14,
            "client_delivered_chars": 28,
            "job_status": "settled",
            "receipt_output_tokens": 7,
            "charged_output_tokens": 0,
        },
        # No measurement at all and the client received content: without a
        # count the cap cannot be justified as a measured shortfall.
        {
            "job_id": "unmeasured",
            "node_id": "honest",
            "deferred_at": _t(30),
            "measured_at": None,
            "settled_at": _t(35),
            "gateway_output_tokens": None,
            "client_delivered_chars": 9,
            "job_status": "settled",
            "receipt_output_tokens": 5,
            "charged_output_tokens": 0,
        },
        # A cheater being capped is the rule working, not a loss.
        {
            "job_id": "cheat",
            "node_id": "cheat",
            "deferred_at": _t(40),
            "measured_at": None,
            "settled_at": _t(45),
            "gateway_output_tokens": None,
            "client_delivered_chars": 12,
            "job_status": "settled",
            "receipt_output_tokens": 8,
            "charged_output_tokens": 2,
        },
    ]
    summary = pull_soak.deferral_summary(rows, honest_nodes={"honest"})
    assert summary["honest_jobs_with_output_capped_below_receipt"] == 4
    assert summary["capped_by_customer_shortfall"] == 2
    assert summary["capped_by_missing_measurement"] == 2
    assert summary["missing_measurement_job_ids"] == ["late", "unmeasured"]
