"""Compile every converted object on a real PostgreSQL target, without leaving anything behind.

Each object is created inside its own savepoint of one transaction that is rolled back at the
end (unless --commit). With the plpgsql_check extension available, routine bodies are also
checked statically (unknown columns, type mismatches) instead of only at first execution.
"""

from __future__ import annotations

from pathlib import Path

from .convert import DEPLOY_ORDER, Run


def compile_check(run: Run, dsn: str, schema_sql: Path | None = None, commit: bool = False) -> dict:
    try:
        import psycopg
    except ImportError as e:  # pragma: no cover
        raise SystemExit("compile-check needs psycopg: pip install \"db-code-converter[postgres]\"") from e

    deep = False
    with psycopg.connect(dsn) as conn:
        cur = conn.cursor()
        if schema_sql:
            cur.execute(schema_sql.read_text(encoding="utf-8"))
        try:
            cur.execute("SAVEPOINT ext")
            cur.execute("CREATE EXTENSION IF NOT EXISTS plpgsql_check")
            deep = True
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT ext")
        for o in sorted(run.objects, key=lambda x: (DEPLOY_ORDER.get(x.kind, 9), x.target_fqn)):
            if o.todo_count and "DO $$ BEGIN RAISE" in o.target_text:
                o.compiled, o.compile_error = False, "object not converted (MIGCONV-TODO)"
                continue
            cur.execute("SAVEPOINT obj")
            try:
                cur.execute(o.target_text)
                if deep and o.kind in ("procedure", "function"):
                    problems = _plpgsql_check(cur, o.target_schema, o.target_name)
                    if problems:
                        raise RuntimeError("; ".join(problems[:3]))
                cur.execute("RELEASE SAVEPOINT obj")
                o.compiled, o.compile_error = True, None
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT obj")
                o.compiled, o.compile_error = False, str(e).splitlines()[0][:300]
        server = cur.execute("SELECT version()").fetchone()[0].split(",")[0]
        if commit:
            conn.commit()
        else:
            conn.rollback()
    run.metadata["compile_check"] = {"server": server, "plpgsql_check": deep, "committed": commit}
    return run.metadata["compile_check"]


def _plpgsql_check(cur, schema: str, name: str) -> list[str]:
    rows = cur.execute(
        "SELECT p.oid FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = %s AND p.proname = %s", (schema, name.strip('"'))).fetchall()
    out = []
    for (oid,) in rows:
        for r in cur.execute("SELECT level, message FROM plpgsql_check_function_tb(%s) WHERE level = 'error'",
                             (oid,)).fetchall():
            out.append(f"{r[0]}: {r[1]}")
    return out
