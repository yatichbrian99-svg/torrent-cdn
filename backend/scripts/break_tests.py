#!/usr/bin/env python3
"""Break tests: prove the security-critical tests can actually fail.

For each control we introduce the exact bug the control exists to stop, run the
test that is supposed to catch it, and require that test to fail. The file is
restored in a ``finally`` block, its hash is checked, and the test is re-run to
prove the suite is green again.

A mutation whose test still passes means the test is decorative. That is a
finding, not a flake.

Usage::

    python scripts/break_tests.py --out ../docs/tcdn-ai/evidence/06-break-tests/break-tests.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MUTATIONS = [
    {
        "control": "a stale second settlement returns the existing outcome (C13/Y1)",
        "path": "app/ai/store.py",
        "find": '        if stored.status in {"settled", "disputed", "failed", "expired"}:\n',
        "replace": "        if False:  # C13/Y1 mutant: ignore the stored settled status\n",
        "test": "tests/test_ai_double_settlement.py::test_memory_store_stale_second_settlement_posts_nothing_and_keeps_totals",
    },
    {
        "control": "a measurement whose settlement lost the request pool budget still settles (C12/Z1)",
        "path": "app/ai/service.py",
        "find": (
            "        except TimeoutError:\n"
            "            # C12/Z1: the measurement path runs inside the customer's request, so"
        ),
        "replace": (
            "        except LookupError:\n"
            "            # C12/Z1: the measurement path runs inside the customer's request, so"
        ),
        "test": (
            "tests/test_ai_deferred_close_deadline.py"
            "::test_a_measurement_whose_settlement_lost_the_budget_still_settles"
        ),
    },
    {
        "control": "a live pull consumer's late abort measurement is waited for (C12/Z2b)",
        "path": "app/ai/service.py",
        "find": "            await self._wait_for_late_gateway_measurement(job_id)\n",
        "replace": "            pass  # Z2b mutant: close at zero before the abort measurement\n",
        "test": (
            "tests/test_ai_deferred_close_deadline.py"
            "::test_a_late_abort_measurement_is_not_capped_by_missing_measurement"
        ),
    },
    {
        "control": "receipt signature verification",
        "path": "app/ai/receipts.py",
        "find": '    if not crypto.verify(\n        RECEIPT_DOMAIN, payload, str(document.get("sig", "")), worker_public_key\n    ):',
        "replace": '    if False and not crypto.verify(\n        RECEIPT_DOMAIN, payload, str(document.get("sig", "")), worker_public_key\n    ):',
        "test": "tests/test_ai_components.py::TestReceipts::test_flipped_signature_rejected",
    },
    {
        "control": "signature domain separation",
        "path": "app/ai/crypto.py",
        "find": '    return domain.encode("ascii") + b"\\x00" + canonical_json(payload)',
        "replace": "    return canonical_json(payload)",
        "test": "tests/test_ai_core.py::TestCrypto",
    },
    {
        "control": "AEAD associated data binding",
        "path": "app/ai/crypto.py",
        "find": "        return AESGCM(key).decrypt(nonce, ciphertext, aad)",
        "replace": '        return AESGCM(key).decrypt(nonce, ciphertext, b"")',
        "test": "tests/test_ai_core.py::TestCrypto::test_aead_roundtrip_and_tamper",
    },
    {
        "control": "ticket replay cache",
        "path": "app/ai/tickets.py",
        "find": "        if claim_replay and not self.replay.claim(",
        "replace": "        if False and not self.replay.claim(",
        "test": "tests/test_ai_core.py::TestTickets::test_replay_is_rejected",
    },
    {
        "control": "credit hold cannot overdraw",
        "path": "app/ai/ledger.py",
        "find": "            if available < amount_micro:",
        "replace": "            if False:",
        "test": "tests/test_ai_core.py::TestLedger::test_hold_cannot_exceed_available",
    },
    {
        "control": "simulated attestation refused in production",
        "path": "app/ai/attestation.py",
        "find": '        if verdict.status == "simulated" and self.settings.is_production:',
        "replace": '        if False and verdict.status == "simulated" and self.settings.is_production:',
        "test": "tests/test_ai_components.py::TestAttestation::test_simulated_verdict_rejected_in_production",
    },
    {
        "control": "AI admin endpoints require an admin a session token can prove",
        "path": "app/ai/routes.py",
        "find": "Depends(require_admin_jwt)",
        "replace": 'Depends(lambda: "mutant")',
        "test": "tests/test_ai_api.py::TestAccountIsolation::test_api_key_cannot_reach_admin",
        # Every admin route in app/ai/routes.py. The count is pinned so a new
        # admin endpoint that forgets the dependency shows up as a harness
        # error instead of an untested route. It moved from 5 to 10 when the
        # operator surface grew (workers, status, kill switch, refunds, API-key
        # creation, verification queue/decision, and their read routes); the
        # mutation still proves the guard is what refuses a client token. Ten to
        # eleven when the coverage report endpoint was added (C6b/Part 3), and
        # thirteen after C10 added /admin/health and /admin/health/status.
        "occurrences": 13,
    },
    {
        "control": "a CDN API key cannot spend admin money authority (F-6)",
        "path": "app/auth.py",
        "find": (
            "    if credentials.credentials.startswith(API_KEY_PREFIX):\n"
            "        raise HTTPException(\n"
            "            status_code=status.HTTP_403_FORBIDDEN,\n"
        ),
        "replace": "    if False:\n        raise HTTPException(\n            status_code=status.HTTP_403_FORBIDDEN,\n",
        "test": (
            "tests/test_admin_jwt_only.py"
            "::test_an_admin_api_key_is_refused_and_never_reaches_the_admin_lookup"
        ),
    },
    {
        "control": "the origin shard fetch dials the address that was validated (F-3)",
        "path": "app/ai/shards.py",
        "find": "            transport=PinnedHTTPTransport(self._target.ip, verify=verify),\n",
        "replace": "            transport=None,\n",
        "test": (
            "tests/test_ai_ssrf_pinning.py::TestOriginRebindingIsClosed"
            "::test_rebinding_dns_cannot_move_the_origin_connect"
        ),
    },
    {
        "control": "Merkle proof verification",
        "path": "app/ai/shards.py",
        "find": "    return crypto.constant_time_eq(current, root)",
        "replace": "    return True",
        "test": "tests/test_ai_components.py::TestShards::test_manifest_merkle_and_signature",
    },
    {
        "control": "payment webhook signature",
        "path": "app/ai/payments.py",
        "find": '        if not hmac.compare_digest(expected, signature or ""):',
        "replace": "        if False:",
        "test": "tests/test_ai_billing.py::TestFakeProvider::test_bad_signature_rejected",
        "occurrences": 2,
    },
    {
        "control": "gateway rejects unsupported/confidential OpenAI params",
        "path": "app/ai/gateway.py",
        # Both layers are removed on purpose: the reject-unsupported and
        # reject-unknown checks are independent, so mutating only one leaves the
        # other enforcing (and the test correctly still passes).
        "find": (
            "    for key, reason in UNSUPPORTED_PARAMS.items():\n"
            "        if body.get(key) is not None:\n"
            "            raise _invalid(\n"
            '                f"{key} is not supported: {reason}",\n'
            "                param=key,\n"
            '                code="unsupported_parameter",\n'
            "            )\n"
            "    unknown = sorted(set(body) - ALLOWED_PARAMS)\n"
        ),
        "replace": "    unknown: list[str] = []\n",
        "test": (
            "tests/test_ai_openai_compat.py::TestOfficialClient"
            "::test_tools_are_rejected_not_silently_ignored"
        ),
    },
    {
        "control": "credit hold carries engine-token headroom",
        "path": "app/ai/service.py",
        "find": (
            "        hold_extra_tokens = self.settings.hold_input_margin_tokens + (\n"
            "            request.prompt_tokens_estimate * self.settings.hold_input_margin_pct // 100\n"
            "        )\n"
        ),
        "replace": "        hold_extra_tokens = 0\n",
        "test": (
            "tests/test_ai_service.py::TestHoldHeadroomAndDisputes"
            "::test_engine_chat_template_overhead_settles_within_the_hold"
        ),
    },
    {
        "control": "a worker receipt bills the job with no client ack",
        "path": "app/ai/service.py",
        "find": (
            "        job.receipt = document\n"
            "        return await self._reconcile_and_settle(job, receipt)\n"
        ),
        "replace": (
            "        job.receipt = document\n"
            '        return self._settlement_response(job, "awaiting client ack")\n'
        ),
        "test": (
            "tests/test_ai_service.py::TestEncryptedJob"
            "::test_placement_worker_receipt_ack_settlement"
        ),
    },
    {
        "control": "an over-hold receipt is capped at the hold and flagged",
        "path": "app/ai/service.py",
        "find": (
            "            review_reason = (\n"
            '                f"{review_reason}+settlement_exceeds_hold"\n'
            "                if review_reason\n"
            '                else "settlement_exceeds_hold"\n'
            "            )\n"
        ),
        "replace": "            review_reason = review_reason\n",
        # The control moved when the two billing authorities (gateway
        # measurement, then the hold) were unified: the test that pins the
        # hold-cap reason now lives with the rest of the settlement authority
        # tests and asserts both facts at once.
        "test": (
            "tests/test_ai_node_billing.py::TestGatewayBillingAuthority"
            "::test_the_two_authorities_stack_measurement_then_hold"
        ),
    },
    {
        "control": "the gateway's own count outranks an overclaiming receipt",
        "path": "app/ai/service.py",
        "find": "        if self.settings.gateway_billing_authority and measurement is not None:\n",
        "replace": "        if False:\n",
        "test": (
            "tests/test_ai_node_billing.py::TestGatewayBillingAuthority"
            "::test_an_overclaiming_receipt_is_billed_at_the_gateways_count"
        ),
    },
    {
        "control": "an overclaiming node is suspended for review",
        "path": "app/ai/service.py",
        "find": "        held = await self.store.hold_node_for_review(node_id, reason)\n",
        "replace": "        held = node\n",
        "test": (
            "tests/test_ai_node_billing.py::TestNodeOverclaimReview"
            "::test_an_overclaiming_node_is_suspended_and_its_payouts_held"
        ),
    },
    {
        "control": "payouts of a node under review are held, not paid",
        "path": "app/ai/service.py",
        "find": "        if node is not None and node.payouts_held:\n",
        "replace": "        if False:\n",
        "test": (
            "tests/test_ai_node_billing.py::TestNodeOverclaimReview"
            "::test_held_payouts_are_recorded_but_not_paid"
        ),
    },
    {
        "control": "the per-key concurrency cap is enforced",
        "path": "app/ai/service.py",
        "find": (
            "        if active >= self.settings.max_concurrent_jobs_per_key:\n"
            "            raise ConcurrencyLimitExceeded(\n"
        ),
        "replace": ("        if False:\n            raise ConcurrencyLimitExceeded(\n"),
        "test": (
            "tests/test_ai_service.py::TestConcurrentJobCap"
            "::test_the_cap_refuses_before_any_work_and_creates_no_job"
        ),
    },
    {
        "control": "the background-loop supervisor backs off and restarts",
        "path": "app/ai/supervision.py",
        "find": "            delay = min(delay * 2, max_delay)\n",
        "replace": "            delay = base_delay\n",
        "test": (
            "tests/test_ai_supervision.py::TestSupervisor"
            "::test_the_backoff_doubles_and_is_capped"
        ),
    },
    {
        "control": "the AI schema migration is gated on ENABLE_TCDN_AI",
        "path": "app/main.py",
        "find": (
            "    if _ai_enabled:\n"
            "        try:\n"
            "            pool = await get_db_pool()\n"
            "            async with pool.acquire() as conn:\n"
            "                await conn.execute(AI_TABLES_DDL)\n"
        ),
        "replace": (
            "    if True:\n"
            "        try:\n"
            "            pool = await get_db_pool()\n"
            "            async with pool.acquire() as conn:\n"
            "                await conn.execute(AI_TABLES_DDL)\n"
        ),
        "test": (
            "tests/test_ai_migrations.py"
            "::test_the_ai_schema_is_only_migrated_when_the_flag_is_on"
        ),
    },
    {
        "control": "attestation nonce consumption is atomic (redis)",
        "path": "app/ai/redis_cache.py",
        "find": (
            '            getdel = getattr(self._redis, "getdel", None)\n'
            "            if getdel is not None:\n"
            "                return await getdel(key)\n"
        ),
        "replace": (
            "            value = await self._redis.get(key)\n"
            "            await self._redis.delete(key)\n"
            "            return value\n"
        ),
        "test": (
            "tests/test_ai_redis.py::TestNonceConsumptionIsAtomic"
            "::test_the_redis_store_has_exactly_one_winner"
        ),
    },
    {
        "control": "attestation nonce consumption is atomic (in-process)",
        "path": "app/ai/nonce_store.py",
        "find": "            record = self._nonces.pop(nonce, None)\n",
        "replace": "            record = self._nonces.get(nonce, None)\n",
        "test": (
            "tests/test_ai_redis.py::TestNonceConsumptionIsAtomic"
            "::test_the_in_process_store_has_exactly_one_winner"
        ),
    },
    {
        "control": "a disposable inbox cannot claim the signup credit",
        "path": "app/ai/service.py",
        "find": (
            "        if self.settings.signup_block_disposable_email"
            " and is_disposable_domain(\n"
        ),
        "replace": "        if False and is_disposable_domain(\n",
        "test": (
            "tests/test_ai_signup_abuse.py::TestFarmingAttempts"
            "::test_disposable_inbox_is_refused"
        ),
    },
    {
        "control": "one verified identity claims one signup credit (plus-addressing)",
        "path": "app/ai/service.py",
        "find": "        if await self.store.count_grants_for_identity(identity_hash):\n",
        "replace": "        if False:\n",
        "test": (
            "tests/test_ai_signup_abuse.py::TestFarmingAttempts"
            "::test_plus_addressing_cannot_claim_a_second_grant"
        ),
    },
    {
        "control": "the signup credit has a daily rate ceiling",
        "path": "app/ai/service.py",
        "find": (
            "        if (\n"
            "            await self.store.count_signup_grants_since(day_start)\n"
            "            >= self.settings.signup_daily_cap\n"
            "        ):\n"
        ),
        "replace": "        if False:\n",
        "test": (
            "tests/test_ai_signup_abuse.py::TestFarmingAttempts"
            "::test_daily_cap_bounds_the_rate_and_resets_the_next_day"
        ),
    },
    {
        "control": "production refuses an auto-verified address for the signup credit",
        "path": "app/ai/service.py",
        "find": (
            '        auto_proof_ok = proof == "auto" and (\n'
            "            not self.settings.is_production or "
            "self.settings.signup_allow_auto_verified\n"
            "        )\n"
            '        if proof != "link" and not auto_proof_ok:\n'
        ),
        "replace": "        if False:\n",
        "test": (
            "tests/test_ai_signup_abuse.py::TestFarmingAttempts"
            "::test_production_refuses_an_auto_verified_address"
        ),
    },
    {
        "control": "a gateway stream cut before the worker receipt is a failure",
        "path": "app/ai/gateway.py",
        # C10 moved this block one level deeper (12 spaces) when the measurement
        # path was wrapped; the anchor follows the code, the mutation does not.
        "find": (
            "            if not receipt:\n"
            "                # The worker's final frame carries the signed receipt."
        ),
        "replace": (
            "            if False:\n"
            "                # The worker's final frame carries the signed receipt."
        ),
        "test": (
            "tests/test_ai_openai_compat.py::TestOfficialClient"
            "::test_a_worker_that_dies_mid_stream_is_an_error_not_a_truncated_answer"
        ),
    },
    {
        "control": "an SSE stream cut before the worker receipt is an error event",
        "path": "app/ai/routes_openai.py",
        "find": (
            "        if not receipt:\n"
            "            # A clean end of stream with no final frame is a worker that died"
        ),
        "replace": (
            "        if False:\n"
            "            # A clean end of stream with no final frame is a worker that died"
        ),
        "test": (
            "tests/test_ai_openai_compat.py::TestOfficialClient"
            "::test_a_worker_that_dies_mid_stream_is_an_error_not_a_truncated_answer"
        ),
    },
    {
        "control": "customer credits cannot be cashed out (inference-only debits)",
        "path": "app/ai/ledger.py",
        "find": "        and kind not in CREDIT_ACCOUNT_DEBIT_KINDS\n",
        "replace": "        and False\n",
        "test": (
            "tests/test_ai_signup_abuse.py::TestSignupCreditIsNotWithdrawable"
            "::test_the_ledger_refuses_a_cash_out_debit"
        ),
    },
    {
        "control": "job ownership on client ack",
        "path": "app/ai/service.py",
        "find": "        if job.account_id != auth.account_id:",
        "replace": "        if False:",
        "test": (
            "tests/test_authorization_matrix.py::TestAIRoleMatrix"
            "::test_foreign_account_cannot_ack_another_tenants_job"
        ),
    },
    {
        # The gate itself, not a test that wraps it: `sql_injection_audit.py` is
        # the blocking CI check behind the 40018 exception, so "it can fail" has
        # to be asked of the script. The mutation is the exact bug the rule
        # forbids: a query assembled with an f-string and the account id
        # interpolated into the text instead of bound.
        "control": "static SQL audit catches interpolated SQL",
        "path": "app/ai/store.py",
        "find": (
            '                """\n'
            "                    SELECT count(*) FROM ai_jobs\n"
            "                    WHERE account_id = $1 AND status = 'placed'\n"
            '                    """,\n'
            "                _uuid(account_id),\n"
        ),
        "replace": (
            '                f"""\n'
            "                    SELECT count(*) FROM ai_jobs\n"
            "                    WHERE account_id = '{account_id}' AND status = 'placed'\n"
            '                    """,\n'
        ),
        "check": ["scripts/sql_injection_audit.py"],
    },
    # ── C11/B5: seven controls that had no break test ──────────────────────────
    {
        # One source is a hint, two engines agreeing is a conviction. A single
        # source confirming would let one lying engine penalise an honest node.
        "control": "conviction needs two independent engines",
        "path": "app/ai/store.py",
        "find": "        return self.sources >= 2",
        "replace": "        return self.sources >= 1",
        "test": (
            "tests/test_ai_canaries.py::TestCanaryPath"
            "::test_single_source_failure_never_penalises"
        ),
    },
    {
        # A fixed period fires a whole sweep at every boundary; jitter spreads
        # it. The test pins the jitter, so a fixed period must fail.
        "control": "canary schedule is jittered per node and cycle",
        "path": "app/ai/routes.py",
        "find": "    return max(1, int(interval * (1 + jitter_fraction * fraction)))",
        "replace": "    return max(1, int(interval))",
        "test": (
            "tests/test_ai_canary_schedule.py"
            "::test_the_period_is_jittered_deterministically"
        ),
    },
    {
        # The floor is what keeps verification capacity from being sold to
        # customers: without it a busy fleet can verify nothing.
        "control": "verification lane keeps its reserved slots",
        "path": "app/ai/service.py",
        "find": "        return min(free - 1, max(1, math.ceil(free * fraction)))",
        "replace": "        return 0",
        "test": (
            "tests/test_ai_verification_capacity.py"
            "::test_the_floor_is_a_share_with_a_minimum_and_a_cap"
        ),
    },
    {
        # Two different executions of one canary are a conflict. Accepting the
        # second overwrites the first verdict and can launder a failure.
        "control": "duplicate execution receipt is a conflict",
        "path": "app/ai/service.py",
        "find": (
            "        if run.output_sha256 is not None:\n"
            "            if not crypto.constant_time_eq(run.output_sha256, digest):"
        ),
        "replace": ("        if run.output_sha256 is not None:\n            if False:"),
        "test": (
            "tests/test_ai_adversary_c8.py::TestCanaryAttacks"
            "::test_x1_replaying_a_different_answer_is_refused"
        ),
    },
    {
        # An aborted stream must still be measured for the frames it delivered,
        # otherwise a disconnect is free tokens. The abort path writes its own
        # count -- with 0 the test that reads the delivery must fail.
        "control": "aborted gateway stream still measures its frames",
        "path": "app/ai/gateway.py",
        "find": "                    completion_tokens=max(frames, estimate_tokens(text)),",
        "replace": "                    completion_tokens=0,",
        "test": (
            "tests/test_ai_gateway_stalled_reader.py"
            "::test_a_client_that_stops_reading_is_measured_and_released"
        ),
    },
    {
        # A spent budget that queues again is the unbounded stacking the limit
        # exists to stop; it must fail instead.
        "control": "spent pool budget fails fast",
        "path": "app/database.py",
        "find": (
            "                if remaining <= 0:\n"
            "                    # The request already spent its whole wait budget. Queueing\n"
            "                    # again is exactly the unbounded stacking this prevents, so\n"
            "                    # fail now; main.py turns this into a 503 + Retry-After.\n"
            '                    raise TimeoutError("db pool wait budget exhausted for this request")'
        ),
        "replace": (
            "                if remaining <= 0:\n"
            '                    kwargs["timeout"] = 0.001\n'
        ),
        "test": (
            "tests/test_db_pool_budget.py::TestOneWaitBudgetPerRequest"
            "::test_a_spent_budget_raises_immediately_instead_of_queueing_again"
        ),
    },
    {
        # The response is built from the model's own fields; a direct **result
        # turned every multi-owner comparison into a 500 (C10/S-a: 52 of 52).
        "control": "verification receipt response never 500s on diagnostics",
        "path": "app/ai/service.py",
        "find": (
            "                return VerificationReceiptResponse(\n"
            '                    status=str(result.get("status") or "unknown"),'
        ),
        "replace": (
            "                return VerificationReceiptResponse(**result)\n"
            "                return VerificationReceiptResponse(  # noqa: unreachable\n"
            '                    status=str(result.get("status") or "unknown"),'
        ),
        "test": (
            "tests/test_ai_verification_receipt_route.py"
            "::test_a_comparison_shape_with_extra_keys_does_not_500_the_route"
        ),
    },
]


def run(mutation: dict) -> subprocess.CompletedProcess:
    """Run the harness for one control.

    Two shapes: a pytest node id (``test``), or a whole command (``check``) for
    controls that are a *gate* rather than a test — the SQL-injection AST audit
    is a script that exits non-zero, and "can it actually fail" has to be asked
    of the script itself, not of a test that wraps it.
    """
    if "check" in mutation:
        command = [sys.executable, *mutation["check"]]
    else:
        command = [
            sys.executable,
            "-m",
            "pytest",
            mutation["test"],
            "-q",
            "-p",
            "no:cacheprovider",
        ]
    return subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def tail(proc: subprocess.CompletedProcess, lines: int = 6) -> str:
    text = (proc.stdout + proc.stderr).strip().splitlines()
    return "\n".join(text[-lines:])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="")
    parser.add_argument(
        "--only",
        default="",
        help="run only the controls whose name contains this text",
    )
    args = parser.parse_args()

    results = []
    unproven = 0
    for mutation in MUTATIONS:
        if args.only and args.only not in mutation["control"]:
            continue
        path = ROOT / mutation["path"]
        original = path.read_text()
        original_hash = hashlib.sha256(original.encode()).hexdigest()
        expected = mutation.get("occurrences", 1)
        found = original.count(mutation["find"])
        entry = {
            "control": mutation["control"],
            "file": mutation["path"],
            "test": mutation.get("test") or " ".join(mutation["check"]),
        }
        if found != expected:
            entry.update(
                status="HARNESS-ERROR",
                detail=f"expected {expected} occurrence(s), found {found}",
            )
            results.append(entry)
            unproven += 1
            # A drifted mutation target used to be counted but never printed, so
            # the summary said "1 unproven" without naming the control.
            print(f"{entry['status']:10} {mutation['control']}: {entry['detail']}")
            continue

        baseline = run(mutation)
        entry["baseline"] = "pass" if baseline.returncode == 0 else "FAIL"
        if baseline.returncode != 0:
            entry.update(
                status="HARNESS-ERROR",
                detail="baseline test already fails before mutation:\n"
                + tail(baseline),
            )
            results.append(entry)
            unproven += 1
            print(f"{entry['status']:10} {mutation['control']}: baseline test fails")
            continue

        try:
            path.write_text(original.replace(mutation["find"], mutation["replace"]))
            mutated = run(mutation)
        finally:
            path.write_text(original)

        restored_hash = hashlib.sha256(path.read_text().encode()).hexdigest()
        after = run(mutation)
        entry.update(
            mutated_exit=mutated.returncode,
            mutated_output=tail(mutated),
            restored=restored_hash == original_hash,
            after_restore="pass" if after.returncode == 0 else "FAIL",
        )
        if mutated.returncode != 0 and entry["restored"] and after.returncode == 0:
            entry["status"] = "CAUGHT"
        else:
            entry["status"] = "NOT-CAUGHT"
            unproven += 1
        results.append(entry)
        print(f"{entry['status']:10} {mutation['control']}")

    report = {"mutations": results, "unproven": unproven}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, indent=2))
    print(
        f"\n{len(results) - unproven}/{len(results)} controls proven; {unproven} unproven"
    )
    return 0 if unproven == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
