"""A disposable PostgreSQL where proposals are compiled and tested.

``prepare`` resets it from the target schema DDL, deploys every converted object that has no TODO
(so a patch sees its real dependencies), loads the test data and, when dblink is available, creates
the ``audit_loopback`` server used by the autonomous audit-logging pattern. Every compile and every
equivalence case then runs inside a transaction that is rolled back.

Only point ``--sandbox-dsn`` at a throwaway database: preparing it drops and recreates schemas.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..verify import compare_rows


@dataclass
class Case:
    name: str
    object: str
    run: list[str] = field(default_factory=list)
    check: str | None = None
    expect: list[list[Any]] | None = None
    expect_error: bool = False
    note: str = ""


def load_cases(path: Path | None) -> list[Case]:
    if not path:
        return []
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    out = []
    for c in data.get("cases", []):
        run = c.get("run") or []
        out.append(Case(c["name"], c["object"].lower(), [run] if isinstance(run, str) else list(run),
                        c.get("check"), c.get("expect"), bool(c.get("expect_error")), c.get("note", "")))
    return out


class Sandbox:
    def __init__(self, dsn: str, schema_sql: Path | None = None, setup_sql: Path | None = None):
        self.dsn, self.schema_sql, self.setup_sql = dsn, schema_sql, setup_sql
        self.dblink = False
        self.server = ""

    def _connect(self, autocommit: bool = False):
        import psycopg

        return psycopg.connect(self.dsn, autocommit=autocommit)

    def prepare(self, base_objects: list[str]) -> dict[str, Any]:
        deployed, failed = 0, []
        with self._connect(autocommit=True) as c:
            self.server = c.execute("SELECT version()").fetchone()[0].split(",")[0]
            if self.schema_sql:
                c.execute(Path(self.schema_sql).read_text(encoding="utf-8"))
            try:
                c.execute("CREATE EXTENSION IF NOT EXISTS dblink")
                info = c.info
                c.execute("DROP SERVER IF EXISTS audit_loopback CASCADE")
                c.execute(f"CREATE SERVER audit_loopback FOREIGN DATA WRAPPER dblink_fdw OPTIONS "
                          f"(host '{info.host or 'localhost'}', port '{info.port}', dbname '{info.dbname}')")
                pw = f", password '{info.password}'" if info.password else ""
                c.execute(f"CREATE USER MAPPING FOR CURRENT_USER SERVER audit_loopback OPTIONS "
                          f"(user '{info.user}'{pw})")
                self.dblink = True
            except Exception:
                self.dblink = False
            for sql in base_objects:
                try:
                    c.execute(sql)
                    deployed += 1
                except Exception as e:
                    failed.append(str(e).splitlines()[0][:120])
            if self.setup_sql:
                c.execute(Path(self.setup_sql).read_text(encoding="utf-8"))
        return {"server": self.server, "dblink": self.dblink, "deployed": deployed, "failed": failed}

    def compile(self, sql: str) -> tuple[bool, str | None]:
        with self._connect() as c:
            try:
                c.execute(sql)
                return True, None
            except Exception as e:
                return False, " ".join(str(e).split())[:300]
            finally:
                c.rollback()

    def run_cases(self, sql: str, cases: list[Case]) -> dict[str, Any]:
        failures, passed = [], 0
        for case in cases:
            token = uuid.uuid4().hex[:12]
            with self._connect() as c:
                try:
                    c.execute(sql)
                    err = None
                    rows: list[tuple] = []
                    try:
                        for stmt in case.run:
                            c.execute(stmt.replace("{token}", token))
                        if case.check:
                            rows = [tuple(r) for r in c.execute(case.check.replace("{token}", token)).fetchall()]
                    except Exception as e:
                        err = " ".join(str(e).split())[:200]
                    if case.expect_error:
                        ok = err is not None
                        detail = "expected an error, none raised" if not ok else ""
                    elif err:
                        ok, detail = False, f"raised: {err}"
                    else:
                        expect = [tuple(v.replace("{token}", token) if isinstance(v, str) else v for v in r)
                                  for r in (case.expect or [])]
                        diffs = compare_rows(expect, rows)
                        ok, detail = not diffs, "; ".join(diffs[:3])
                except Exception as e:  # the patch itself failed to deploy
                    ok, detail = False, f"patch did not deploy: {' '.join(str(e).split())[:200]}"
                finally:
                    c.rollback()
            if ok:
                passed += 1
            else:
                failures.append(f"{case.name}: {detail}")
        return {"cases": len(cases), "passed_cases": passed, "passed": bool(cases) and passed == len(cases),
                "failures": failures}
