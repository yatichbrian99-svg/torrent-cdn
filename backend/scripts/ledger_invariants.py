#!/usr/bin/env python3
"""Whole-ledger invariants for the TCDN-AI credit ledger (S2).

Read-only. Runs five checks against a live Postgres database — the soak's, a
local dev database, or staging — and exits non-zero if any of them fails, so it
can gate a soak run, a deploy, or an incident review.

The invariants, and why each one is separate:

1. ``ledger_balanced``      Every posting transfers a positive amount between
                            two *different*, non-empty accounts. The ledger can
                            only net to zero if each row is a real two-sided
                            transfer; a row from an account to itself, a
                            zero/negative amount, or a blank side is the shape
                            corruption takes here.
2. ``job_totals_match_ledger``  A settled job's customer-side legs
                            (job_compute + job_seeder + job_platform) sum to
                            exactly the job's ``total_micro``. A job that is not
                            settled must have no customer-side legs at all.
3. ``splits_exact``         Recomputes the 70/10/20 split from the job's own
                            recorded percentages: the legs must sum to the
                            total, compute and seeder are floored, and the
                            platform receives the remainder — byte for byte the
                            rule in ``app.ai.ledger.split_amounts``. Percentages
                            that do not sum to 100 are a finding too.
4. ``no_negative_available`` No customer account's spendable balance
                            (credits received minus postings minus still-open
                            holds) is negative. This is the invariant a hold is
                            supposed to enforce.
5. ``no_orphan_holds``      No hold is still ``open`` for a job that has no row
                            or has already reached a terminal state. An open
                            hold on an in-flight job is normal and counted, not
                            reported.

Usage::

    python scripts/ledger_invariants.py --database-url postgresql://...
    python scripts/ledger_invariants.py --json > report.json

``--database-url`` falls back to ``DATABASE_URL`` then ``TEST_POSTGRES_URL``.
The password, if any, is never printed: the URL is not echoed, only the host and
database name.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any

#: Job states that must never still be holding credits.
TERMINAL_JOB_STATES = ("settled", "expired", "disputed", "failed", "cancelled")
#: The only legs that charge a customer. Anything else (a verification run's
#: platform-funded payout, a top-up) must not appear as a settlement leg.
CUSTOMER_LEG_KINDS = ("job_compute", "job_seeder", "job_platform")


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str = ""
    count: int = 0
    findings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "count": self.count,
            "detail": self.detail,
            "findings": self.findings[:50],
        }


@dataclass
class Report:
    database: str
    checks: list[CheckResult] = field(default_factory=list)
    open_holds: int = 0
    open_hold_micro: int = 0
    ledger_entries: int = 0
    ledger_micro: int = 0

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    def describe(self) -> str:
        lines = [f"database: {self.database}"]
        for check in self.checks:
            verdict = "PASS" if check.ok else "FAIL"
            suffix = f" — {check.detail}" if check.detail else ""
            lines.append(f"{verdict} {check.name} ({check.count}){suffix}")
        lines.append(
            f"open holds: {self.open_holds} ({self.open_hold_micro} micro); "
            f"ledger entries: {self.ledger_entries} ({self.ledger_micro} micro)"
        )
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "database": self.database,
            "ok": self.ok,
            "checks": [check.as_dict() for check in self.checks],
            "open_holds": self.open_holds,
            "open_hold_micro": self.open_hold_micro,
            "ledger_entries": self.ledger_entries,
            "ledger_micro": self.ledger_micro,
        }


def _public_target(url: str) -> str:
    """Host/database only: never echo a password back into a log or report."""
    without_scheme = url.split("://", 1)[-1]
    host_part = without_scheme.rsplit("@", 1)[-1]
    return host_part


async def _check_balanced(conn) -> CheckResult:
    row = await conn.fetchrow(
        """
        SELECT COUNT(*) AS entries,
               COALESCE(SUM(amount_micro), 0) AS total,
               COUNT(*) FILTER (WHERE amount_micro <= 0) AS non_positive,
               COUNT(*) FILTER (WHERE debit_account = credit_account) AS self_sided,
               COUNT(*) FILTER (
                   WHERE debit_account IS NULL OR credit_account IS NULL
                      OR btrim(debit_account) = '' OR btrim(credit_account) = ''
               ) AS blank_side
        FROM ai_ledger_entries
        """
    )
    findings: list[str] = []
    if row["non_positive"]:
        findings.append(f"{row['non_positive']} postings with a non-positive amount")
    if row["blank_side"]:
        findings.append(f"{row['blank_side']} postings with a blank account side")
    if row["self_sided"]:
        rows = await conn.fetch(
            """SELECT debit_account, COUNT(*) AS n
               FROM ai_ledger_entries WHERE debit_account = credit_account
               GROUP BY debit_account ORDER BY n DESC LIMIT 10"""
        )
        findings.extend(
            f"{record['debit_account']}: {record['n']} self-sided postings"
            for record in rows
        )
    # What this check deliberately does NOT claim: that "sum of debits equals
    # sum of credits" proves anything. Each row is one transfer of one amount to
    # two accounts, so those two sums are the same expression and can never
    # differ. The invariants that can actually break are per-job (check 2), per
    # split (check 3) and per account (check 4); this check is the structural
    # precondition all three rely on.
    return CheckResult(
        name="ledger_balanced",
        ok=not findings,
        count=int(row["entries"]),
        detail=f"{row['entries']} postings, {int(row['total'])} micro moved"
        if not findings
        else "; ".join(findings[:5]),
        findings=findings,
    )


async def _check_job_totals(conn) -> CheckResult:
    rows = await conn.fetch(
        """
        WITH legs AS (
            SELECT job_id,
                   SUM(amount_micro) AS settled_micro,
                   COUNT(*) AS leg_count
            FROM ai_ledger_entries
            WHERE kind = ANY($1::text[]) AND job_id IS NOT NULL
            GROUP BY job_id
        )
        SELECT j.job_id, j.status, j.total_micro,
               COALESCE(legs.settled_micro, 0) AS settled_micro,
               COALESCE(legs.leg_count, 0) AS leg_count
        FROM ai_jobs j
        LEFT JOIN legs ON legs.job_id = j.job_id
        WHERE (j.status = 'settled'
               AND COALESCE(legs.settled_micro, 0) <> j.total_micro)
           OR (j.status <> 'settled' AND COALESCE(legs.leg_count, 0) > 0)
        ORDER BY j.job_id
        LIMIT 100
        """,
        list(CUSTOMER_LEG_KINDS),
    )
    findings = [
        (
            f"{row['job_id']} ({row['status']}): legs={row['settled_micro']} "
            f"total={row['total_micro']} legs={row['leg_count']}"
        )
        for row in rows
    ]
    total = await conn.fetchval("SELECT COUNT(*) FROM ai_jobs WHERE status = 'settled'")
    return CheckResult(
        name="job_totals_match_ledger",
        ok=not findings,
        count=int(total or 0),
        detail=f"{total} settled jobs match their postings"
        if not findings
        else f"{len(findings)} job(s) disagree: " + "; ".join(findings[:5]),
        findings=findings,
    )


async def _check_splits(conn) -> CheckResult:
    rows = await conn.fetch(
        """
        SELECT j.job_id, j.total_micro, j.compute_micro, j.seeder_micro,
               j.platform_micro, j.split_compute_pct, j.split_seeder_pct,
               j.split_platform_pct,
               COALESCE((
                   SELECT SUM(amount_micro) FROM ai_ledger_entries e
                   WHERE e.job_id = j.job_id AND e.kind = 'job_compute'
               ), 0) AS leg_compute,
               COALESCE((
                   SELECT SUM(amount_micro) FROM ai_ledger_entries e
                   WHERE e.job_id = j.job_id AND e.kind = 'job_seeder'
               ), 0) AS leg_seeder,
               COALESCE((
                   SELECT SUM(amount_micro) FROM ai_ledger_entries e
                   WHERE e.job_id = j.job_id AND e.kind = 'job_platform'
               ), 0) AS leg_platform
        FROM ai_jobs j
        WHERE j.status = 'settled'
        ORDER BY j.job_id
        """
    )
    findings: list[str] = []
    for row in rows:
        pcts = (
            row["split_compute_pct"],
            row["split_seeder_pct"],
            row["split_platform_pct"],
        )
        if any(value is None for value in pcts):
            findings.append(f"{row['job_id']}: split percentages are NULL")
            continue
        compute_pct, seeder_pct, platform_pct = (int(value) for value in pcts)
        if compute_pct + seeder_pct + platform_pct != 100:
            findings.append(
                f"{row['job_id']}: split {compute_pct}/{seeder_pct}/{platform_pct} "
                "does not sum to 100"
            )
            continue
        total = int(row["total_micro"])
        expected_compute = total * compute_pct // 100
        expected_seeder = total * seeder_pct // 100
        expected_platform = total - expected_compute - expected_seeder
        expected = (expected_compute, expected_seeder, expected_platform)
        recorded = (
            int(row["compute_micro"]),
            int(row["seeder_micro"]),
            int(row["platform_micro"]),
        )
        posted = (
            int(row["leg_compute"]),
            int(row["leg_seeder"]),
            int(row["leg_platform"]),
        )
        if recorded != expected:
            findings.append(
                f"{row['job_id']}: recorded {recorded} != expected {expected} "
                f"for total {total}"
            )
        elif posted != expected:
            findings.append(
                f"{row['job_id']}: posted {posted} != expected {expected} "
                f"for total {total}"
            )
    return CheckResult(
        name="splits_exact",
        ok=not findings,
        count=len(rows),
        detail=f"{len(rows)} settled jobs split exactly"
        if not findings
        else "; ".join(findings[:5]),
        findings=findings,
    )


async def _check_available(conn) -> CheckResult:
    """Spendable balance per customer account: credits - postings - open holds."""
    accounts = await conn.fetch(
        """
        WITH movements AS (
            SELECT credit_account AS account, amount_micro AS delta
            FROM ai_ledger_entries
            UNION ALL
            SELECT debit_account, -amount_micro
            FROM ai_ledger_entries
        ),
        balances AS (
            SELECT account, SUM(delta) AS balance
            FROM movements
            WHERE account LIKE 'account:%:credits'
            GROUP BY account
        ),
        holds AS (
            SELECT 'account:' || account_id::text || ':credits' AS account,
                   SUM(amount_micro) AS held
            FROM ai_holds
            WHERE status = 'open'
            GROUP BY 1
        )
        SELECT b.account, b.balance, COALESCE(h.held, 0) AS held,
               b.balance - COALESCE(h.held, 0) AS available
        FROM balances b
        LEFT JOIN holds h ON h.account = b.account
        WHERE b.balance - COALESCE(h.held, 0) < 0
        ORDER BY available
        LIMIT 100
        """
    )
    findings = [
        f"{row['account']}: balance={row['balance']} held={row['held']} "
        f"available={row['available']}"
        for row in accounts
    ]
    checked = await conn.fetchval(
        """SELECT COUNT(DISTINCT account) FROM (
               SELECT credit_account AS account FROM ai_ledger_entries
               UNION SELECT debit_account FROM ai_ledger_entries
           ) a WHERE account LIKE 'account:%:credits'"""
    )
    return CheckResult(
        name="no_negative_available",
        ok=not findings,
        count=int(checked or 0),
        detail=f"{checked or 0} customer accounts have a non-negative balance"
        if not findings
        else "; ".join(findings[:5]),
        findings=findings,
    )


async def _check_orphan_holds(conn) -> CheckResult:
    rows = await conn.fetch(
        """
        SELECT h.job_id, h.amount_micro, j.status AS job_status
        FROM ai_holds h
        LEFT JOIN ai_jobs j ON j.job_id = h.job_id
        WHERE h.status = 'open'
          AND (j.job_id IS NULL OR j.status = ANY($1::text[]))
        ORDER BY h.job_id
        LIMIT 100
        """,
        list(TERMINAL_JOB_STATES),
    )
    findings = [
        f"{row['job_id']}: hold {row['amount_micro']} micro still open, job "
        f"{row['job_status'] or 'missing'}"
        for row in rows
    ]
    open_holds = await conn.fetchrow(
        """SELECT COUNT(*) AS n, COALESCE(SUM(amount_micro), 0) AS total
           FROM ai_holds WHERE status = 'open'"""
    )
    return CheckResult(
        name="no_orphan_holds",
        ok=not findings,
        count=int(open_holds["n"] or 0),
        detail="no open hold belongs to a finished job"
        if not findings
        else "; ".join(findings[:5]),
        findings=findings,
    )


async def run_checks(database_url: str) -> Report:
    import asyncpg

    report = Report(database=_public_target(database_url))
    pool = await asyncpg.create_pool(database_url, min_size=1, max_size=2)
    try:
        async with pool.acquire() as conn:
            report.checks = [
                await _check_balanced(conn),
                await _check_job_totals(conn),
                await _check_splits(conn),
                await _check_available(conn),
                await _check_orphan_holds(conn),
            ]
            totals = await conn.fetchrow(
                """SELECT COUNT(*) AS n, COALESCE(SUM(amount_micro), 0) AS total
                   FROM ai_ledger_entries"""
            )
            holds = await conn.fetchrow(
                """SELECT COUNT(*) AS n, COALESCE(SUM(amount_micro), 0) AS total
                   FROM ai_holds WHERE status = 'open'"""
            )
            report.ledger_entries = int(totals["n"] or 0)
            report.ledger_micro = int(totals["total"] or 0)
            report.open_holds = int(holds["n"] or 0)
            report.open_hold_micro = int(holds["total"] or 0)
    finally:
        await pool.close()
    return report


def _resolve_url(explicit: str | None) -> str:
    url = (
        explicit
        or os.environ.get("DATABASE_URL")
        or os.environ.get("TEST_POSTGRES_URL")
        or ""
    )
    if not url:
        raise SystemExit(
            "--database-url is required (or set DATABASE_URL / TEST_POSTGRES_URL)"
        )
    return url


async def _main(args: argparse.Namespace) -> int:
    report = await run_checks(_resolve_url(args.database_url))
    if args.json:
        print(json.dumps(report.as_dict(), indent=2))
    else:
        print(report.describe())
    return 0 if report.ok or args.report_only else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", default=None, help="Postgres DSN")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="print the findings but exit 0 (for a soak report, not a gate)",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
