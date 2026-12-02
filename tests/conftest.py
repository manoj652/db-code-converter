from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from migconv.convert import Run, run_conversion
from migconv.naming import Naming

ROOT = Path(__file__).resolve().parents[1]
EX = ROOT / "examples"
TSQL = EX / "tsql" / "corebanking.sql"
BATCH = EX / "tsql" / "batch_ops.sql"
ORACLE = EX / "oracle" / "loans.sql"
SCHEMA = EX / "target" / "postgres_schema.sql"
MAPS = {"dbo": "core", "LOANS": "loans"}


@pytest.fixture(scope="session")
def naming() -> Naming:
    return Naming(MAPS, snake_case=True)


@pytest.fixture(scope="session")
def bank_run() -> Run:
    return run_conversion([TSQL, ORACLE], "aurora-postgresql", None, MAPS, True, "test")


@pytest.fixture(scope="session")
def by_name(bank_run):
    return {o.fqn: o for o in bank_run.objects}


@pytest.fixture(scope="session")
def pg_dsn():
    """A live PostgreSQL: MIGCONV_PG_DSN (CI service) or a throwaway pgserver; skipped otherwise."""
    dsn = os.environ.get("MIGCONV_PG_DSN")
    if dsn:
        yield dsn
        return
    try:
        import pgserver
    except ImportError:
        pytest.skip("no PostgreSQL available (set MIGCONV_PG_DSN or pip install pgserver)")
    srv = pgserver.get_server(tempfile.mkdtemp(), cleanup_mode="stop")
    yield srv.get_uri()
    srv.cleanup()


@pytest.fixture
def sandbox_dsn(pg_dsn, request):
    """A fresh, empty database on the test server for one agent sandbox (the sandbox resets schemas)."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    name = "agent_" + "".join(ch for ch in request.node.name.lower() if ch.isalnum())[:40]
    with psycopg.connect(pg_dsn, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {name}")
    params = conninfo_to_dict(pg_dsn)
    params["dbname"] = name
    yield make_conninfo(**params)
