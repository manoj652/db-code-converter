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


@pytest.fixture
def nameless(tmp_path, monkeypatch) -> str:
    """Run as a user with no name, like `docker run --user 10001`. Returns what the evidence should say.

    The lookup itself is real, so it fails the way it does on this system and Python version. `tmp_path` comes
    first because pytest won't use a temporary folder that belongs to another user id.
    """
    for var in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.delenv(var, raising=False)
    if not hasattr(os, "getuid"):  # Windows has no user ids, but it knows the account without the variables
        return os.getlogin()
    monkeypatch.setattr(os, "getuid", lambda: 10001)  # not in /etc/passwd
    return "uid-10001"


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
