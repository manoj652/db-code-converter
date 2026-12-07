"""Set up the live equivalence lab (docker compose or CI service containers).

    python scripts/live_lab.py sqlserver            # CoreBanking tables + data + T-SQL routines
    python scripts/live_lab.py oracle               # LOANS tables + data + PL/SQL package, trigger, routines
    python scripts/live_lab.py postgres migconv-out # target tables + converted code (deploy.sql) + data

Connection settings come from the same environment variables the equivalence YAML files use.
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "examples"
E = os.environ.get


def secret(name: str) -> str:
    """Lab passwords come only from the environment (.env.example), never from code."""
    if name not in os.environ:
        sys.exit(f"Set {name} first (copy .env.example to .env and load it).")
    return os.environ[name]


def wait(fn, what: str, timeout: int = 600):
    start, last = time.time(), None
    while time.time() - start < timeout:
        try:
            return fn()
        except Exception as e:  # container still starting
            last = e
            time.sleep(5)
    raise SystemExit(f"{what} not reachable after {timeout}s: {last}")


def _batches(path: Path, sep: str) -> list[str]:
    text = path.read_text(encoding="utf-8")
    return [b for b in re.split(sep, text, flags=re.M | re.I) if b.strip()]


def sqlserver() -> None:
    import pyodbc

    driver = E("MSSQL_DRIVER", "ODBC Driver 18 for SQL Server")
    base = (f"DRIVER={{{driver}}};SERVER={E('MSSQL_HOST', 'localhost')},1433;UID=sa;"
            f"PWD={secret('MSSQL_SA_PASSWORD')};Encrypt=yes;TrustServerCertificate=yes")
    conn = wait(lambda: pyodbc.connect(base, autocommit=True, timeout=5), "SQL Server")
    for b in _batches(EX / "verify" / "sqlserver_setup.sql", r"^\s*GO\s*$"):
        conn.cursor().execute(b)
    conn.close()
    conn = pyodbc.connect(base + ";DATABASE=CoreBanking", autocommit=True)
    for b in _batches(EX / "tsql" / "corebanking.sql", r"^\s*GO\s*$"):
        conn.cursor().execute(b)
    print("SQL Server: CoreBanking tables, data and T-SQL routines deployed")


def oracle() -> None:
    import oracledb

    dsn = f"{E('ORA_HOST', 'localhost')}:1521/{E('ORA_SERVICE', 'FREEPDB1')}"
    conn = wait(lambda: oracledb.connect(user="system", password=secret("ORA_PASSWORD"), dsn=dsn), "Oracle")
    cur = conn.cursor()
    for path in (EX / "verify" / "oracle_setup.sql", EX / "oracle" / "loans.sql"):
        for stmt in _batches(path, r"^\s*/\s*$"):
            s = "\n".join(ln for ln in stmt.splitlines() if not ln.strip().startswith("--")).strip()
            if s:
                cur.execute(s)
    errors = cur.execute("SELECT name, type, line, text FROM all_errors WHERE owner = 'LOANS'").fetchall()
    conn.commit()
    if errors:
        raise SystemExit(f"PL/SQL compile errors: {errors}")
    print("Oracle: LOANS tables, data and PL/SQL deployed (no compile errors)")


def postgres(out_dir: str) -> None:
    import psycopg

    dsn = secret("PG_DSN")
    with wait(lambda: psycopg.connect(dsn, autocommit=True), "PostgreSQL") as c:
        c.execute((EX / "target" / "postgres_schema.sql").read_text(encoding="utf-8"))
        c.execute((Path(out_dir) / "converted" / "deploy.sql").read_text(encoding="utf-8"))
        c.execute((EX / "verify" / "postgres_data.sql").read_text(encoding="utf-8"))
    print("PostgreSQL: target tables, converted routines and data deployed")


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    if what == "sqlserver":
        sqlserver()
    elif what == "oracle":
        oracle()
    elif what == "postgres":
        postgres(sys.argv[2] if len(sys.argv) > 2 else "migconv-out")
    else:
        raise SystemExit(__doc__)
