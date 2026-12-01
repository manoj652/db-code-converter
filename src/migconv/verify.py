"""Behavioural equivalence: run the same scenario on the source routine and the converted one,
then compare what they left behind (or the errors they raised).

Each case runs inside a transaction that is rolled back on both sides, so the databases end
exactly as they started. Results are compared value by value with driver-neutral normalisation
(Decimal vs float, GUID case, time zones, CHAR padding).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .values import equal, show

_ENV = re.compile(r"\$\{([A-Za-z_]\w*)(?::-([^}]*))?\}")


def _expand(v: Any) -> Any:
    if isinstance(v, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), m.group(2) if m.group(2) is not None else ""), v)
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_expand(x) for x in v]
    return v


@dataclass
class CaseResult:
    name: str
    passed: bool
    detail: str
    source_rows: int | None = None
    target_rows: int | None = None
    seconds: float = 0.0
    diffs: list[str] = field(default_factory=list)


class Side:
    """A DB-API connection for one side: sqlserver (pyodbc), oracle (oracledb) or postgres (psycopg)."""

    def __init__(self, cfg: dict[str, Any]):
        self.engine = cfg.get("engine", "postgres")
        if self.engine == "postgres":
            import psycopg

            self.db = psycopg.connect(cfg["dsn"])
        elif self.engine == "sqlserver":
            import pyodbc

            self.db = pyodbc.connect(cfg["odbc"], autocommit=False)
        elif self.engine == "oracle":
            import oracledb

            oracledb.defaults.fetch_decimals = True
            self.db = oracledb.connect(user=cfg["user"], password=cfg["password"], dsn=cfg["dsn"])
        else:
            raise ValueError(f"Unsupported engine {self.engine}")

    def run(self, statements: list[str]) -> None:
        cur = self.db.cursor()
        for s in statements:
            if s and s.strip():
                cur.execute(s)

    def query(self, sql: str) -> list[tuple]:
        cur = self.db.cursor()
        cur.execute(sql)
        return [tuple(r) for r in cur.fetchall()]

    def rollback(self) -> None:
        self.db.rollback()

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.close()


def _as_list(v: Any) -> list[str]:
    if v is None:
        return []
    return [v] if isinstance(v, str) else list(v)


def _run_side(side: Side, call: list[str], check: str | None) -> tuple[list[tuple] | None, str | None]:
    try:
        side.run(call)
        rows = side.query(check) if check else []
        return rows, None
    except Exception as e:  # the routine raised: that is a result too
        return None, " ".join(str(e).split())[:300]
    finally:
        side.rollback()


def compare_rows(a: list[tuple], b: list[tuple], tol: float = 1e-9) -> list[str]:
    diffs = []
    if len(a) != len(b):
        diffs.append(f"row count {len(a)} vs {len(b)}")
    for i, (ra, rb) in enumerate(zip(a, b, strict=False)):
        if len(ra) != len(rb):
            diffs.append(f"row {i + 1}: {len(ra)} vs {len(rb)} columns")
            continue
        for j, (x, y) in enumerate(zip(ra, rb, strict=False)):
            if not equal(x, y, tol):
                diffs.append(f"row {i + 1} col {j + 1}: {show(x)} vs {show(y)}")
    return diffs


def run_cases(path: Path, only: str | None = None) -> list[CaseResult]:
    spec = _expand(yaml.safe_load(path.read_text(encoding="utf-8")))
    src, tgt = Side(spec["source"]), Side(spec["target"])
    try:
        setup = spec.get("setup") or {}
        if setup.get("source"):
            src.run(_as_list(setup["source"]))
            src.commit()
        if setup.get("target"):
            tgt.run(_as_list(setup["target"]))
            tgt.commit()
        results = []
        for case in spec.get("cases", []):
            if only and only.lower() not in case["name"].lower():
                continue
            t0 = time.perf_counter()
            check = case.get("check") or {}
            a, ea = _run_side(src, _as_list(case.get("source")), check.get("source"))
            b, eb = _run_side(tgt, _as_list(case.get("target")), check.get("target"))
            expect_error = bool(case.get("expect_error"))
            if ea or eb:
                if ea and eb and expect_error:
                    res = CaseResult(case["name"], True, "both sides raised, as expected")
                else:
                    res = CaseResult(case["name"], False,
                                     f"source error: {ea or '-'} | target error: {eb or '-'}")
            elif expect_error:
                res = CaseResult(case["name"], False, "expected an error on both sides; none raised")
            else:
                diffs = compare_rows(a, b, float(case.get("tolerance", 1e-9)))
                res = CaseResult(case["name"], not diffs, "results identical" if not diffs else diffs[0],
                                 len(a), len(b), diffs=diffs[:20])
            res.seconds = round(time.perf_counter() - t0, 3)
            results.append(res)
        return results
    finally:
        src.close()
        tgt.close()


def junit(results: list[CaseResult]) -> str:
    from xml.sax.saxutils import escape, quoteattr

    cases = []
    for r in results:
        body = "" if r.passed else f"<failure message={quoteattr(r.detail[:200])}>{escape(chr(10).join(r.diffs or [r.detail]))}</failure>"
        cases.append(f'  <testcase classname="migconv.equivalence" name={quoteattr(r.name)} time="{r.seconds}">{body}</testcase>')
    failures = sum(1 for r in results if not r.passed)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="equivalence" tests="{len(results)}" '
            f'failures="{failures}">\n' + "\n".join(cases) + "\n</testsuite>\n")
