"""
SQL-injection regression guard.

The codebase rule is that **every** asyncpg query is a plain string literal
with ``$1``/``$2``/... placeholders and the values passed as separate
arguments — parameterized, so the driver binds the values and never re-parses
them as SQL. The AST-based scanner in ``scripts/sql_injection_audit.py``
enforces this statically; this test:

* runs the scanner over the whole app tree (fails the suite if any
  non-parameterized query is introduced), and
* guards the guard — the scanner itself must flag every known dynamic-SQL
  form (f-string, concatenation, %-format, .format(), unverifiable variable)
  and accept the legitimate forms (DDL constants + ``$N`` placeholders).
"""
import os
import subprocess
import sys
import tempfile
import textwrap

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
AUDIT_SCRIPT = os.path.join(BACKEND_DIR, "scripts", "sql_injection_audit.py")
APP_DIR = os.path.join(BACKEND_DIR, "app")


def _run_audit(target: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, AUDIT_SCRIPT, target],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,  # the audit exits non-zero on findings; tests assert returncode
    )


def _write(root: str, relpath: str, content: str) -> str:
    path = os.path.join(root, relpath)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content)
    return path


def test_sql_injection_audit_is_clean():
    """Everything that runs SQL must be parameterized — the whole backend tree.

    The root is ``backend/``, not ``backend/app/``: ops and bootstrap scripts open
    connections to the same database, so leaving them out of the gate left a hole a
    reviewer had to notice by hand. Widening it surfaced one real identifier
    interpolation (``scripts/canary_scan.py``, now a reviewed exemption) and five
    prose false positives the Gate B rule now ignores.
    """
    assert os.path.isfile(AUDIT_SCRIPT), f"audit script missing: {AUDIT_SCRIPT}"
    result = _run_audit(BACKEND_DIR)
    assert result.returncode == 0, (
        "SQL injection audit failed:\n" + result.stdout + result.stderr
    )
    # The exclusions are part of the claim, so they must be visible in the output.
    assert "excluded dir:  tests/" in result.stdout
    assert "scripts/break_tests.py" in result.stdout
    assert "not covered" in result.stdout


def test_the_audit_covers_scripts_and_not_only_the_app(tmp_path):
    """Proof of scope: an f-string query in ``scripts/`` is a finding.

    Before the root moved, `backend/scripts/**` was invisible to this gate.
    """
    _write(tmp_path, "app/__init__.py", "")
    _write(
        tmp_path,
        "scripts/ops_thing.py",
        textwrap.dedent(
            """\
            async def bad(conn, table):
                return await conn.fetch(f"SELECT * FROM {table} WHERE id = 1")
            """
        ),
    )
    result = _run_audit(str(tmp_path))
    assert result.returncode == 1, result.stdout
    assert "ops_thing.py:2" in result.stdout


def test_a_stale_exemption_fails_the_run(tmp_path):
    """An exemption whose site stopped offending must be removed, not left behind."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("sqli_audit", AUDIT_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    # Point the exemption table at a line that cannot produce a finding.
    module.EXEMPTIONS = {("scripts/cleanish.py", 99): "stale on purpose"}
    _write(tmp_path, "scripts/cleanish.py", "async def ok(conn):\n    return await conn.fetch('SELECT 1')\n")
    findings = module.audit_tree(str(tmp_path))
    assert any("stale exemption" in f for f in findings), findings


def test_audit_accepts_legitimate_patterns():
    """DDL constants (same-module + relative import) and $N-parameterized
    queries are the sanctioned forms and must pass."""
    with tempfile.TemporaryDirectory() as tmp:
        _write(tmp, "app/database.py", 'USERS_TABLE_DDL = """CREATE TABLE IF NOT EXISTS users (id UUID PRIMARY KEY)"""\n')
        _write(tmp, "app/__init__.py", "")
        _write(tmp, "app/routes/__init__.py", "")
        _write(tmp, "app/routes/auth.py", textwrap.dedent("""\
            from ..database import USERS_TABLE_DDL

            async def ok(conn):
                await conn.execute(USERS_TABLE_DDL)
                await conn.fetchval("SELECT COUNT(*) FROM users")
                await conn.fetchrow("SELECT * FROM users WHERE id = $1", 1)
        """))
        result = _run_audit(os.path.join(tmp, "app"))
        assert result.returncode == 0, (
            "audit rejected legitimate patterns:\n" + result.stdout
        )


def test_audit_flags_every_dynamic_sql_form():
    """Guard the guard: each known dynamic-SQL vector must be flagged.

    The last vector (a function-local variable holding a query) is flagged by
    design: only module-level constants can be statically verified as plain
    literals, so an unverifiable variable fails closed.
    """
    vectors = [
        ('await conn.execute(f"SELECT * FROM users WHERE name = {x}")', "f-string"),
        ('await conn.fetchrow("SELECT * FROM users WHERE id = " + x)', "concatenat"),
        ('sql = "UPDATE users SET plan = %s" % x\n        await conn.execute(sql)', "format"),
        ('await conn.execute("DELETE FROM users WHERE id = {}".format(x))', "format"),
        ('sql = "SELECT * FROM users"\n        await conn.execute(sql)', "variable"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        for i, (body, _needle) in enumerate(vectors):
            _write(tmp, f"p{i}.py", f"async def bad(conn, x):\n        {body}\n")
        result = _run_audit(tmp)
        assert result.returncode == 1, (
            "audit failed to flag dynamic SQL:\n" + result.stdout
        )
        for i, (_body, needle) in enumerate(vectors):
            assert needle in result.stdout, (
                f"vector {i} ({needle}) not flagged:\n{result.stdout}"
            )
