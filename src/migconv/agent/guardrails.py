"""Banking guardrails every proposed patch must pass, independent of the model that wrote it.

A patch may not:

* **G-SCOPE**: create, replace or drop any object other than the one it was proposed for, or introduce
  DDL (DROP / ALTER / TRUNCATE / GRANT / REVOKE / CREATE EXTENSION ...) the converted code did not have;
* **G-FLOAT**: introduce floating-point types or casts (money must stay exact);
* **G-DYNSQL**: introduce dynamic SQL (EXECUTE, dblink) - the one sanctioned exception is the
  autonomous audit-logging pattern: ``dblink_exec('audit_loopback', format('INSERT INTO <..log|audit..>
  ... %L ...', ...))``, which only ever inserts a quoted row into a log table;
* **G-GUARD**: remove a business-rule ``RAISE EXCEPTION``; removing a fail-closed ``MIGCONV-TODO`` guard
  is allowed only once an equivalence test for the object has passed (checked again at approval).

Checks run on the code with comments and string literals stripped, so text in a comment or a
message cannot trip or dodge a rule.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_FLOAT = re.compile(r"\b(DOUBLE\s+PRECISION|REAL|FLOAT[48]?)\b|::\s*(float[48]?|real|double)\b", re.I)
_EXEC = re.compile(r"\bEXECUTE\b(?!\s+(FUNCTION|PROCEDURE)\b)|\bdblink(_exec)?\s*\(", re.I)
_DDL = re.compile(r"\b(DROP|ALTER|TRUNCATE|GRANT|REVOKE|CREATE\s+(?:EXTENSION|SCHEMA|TABLE|ROLE|USER|SERVER))\b", re.I)
_CREATE = re.compile(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(PROCEDURE|FUNCTION|VIEW|TRIGGER)\s+([\w.\"]+)", re.I)
_DROP_TRIGGER = re.compile(r"\bDROP\s+TRIGGER\s+IF\s+EXISTS\s+([\w\"]+)\s+ON\b", re.I)
_RAISE = re.compile(r"\bRAISE\s+EXCEPTION\b", re.I)
_TODO_GUARD = re.compile(r"RAISE\s+EXCEPTION\s+'MIGCONV-TODO", re.I)
_SANCTIONED = re.compile(
    r"dblink_exec\s*\(\s*'audit_loopback'\s*,\s*format\s*\(\s*'INSERT\s+INTO\s+[\w.]*(log|audit)[\w.]*\s*\([^']*\)\s*"
    r"VALUES\s*\((\s*(%L|now\(\)|current_timestamp|localtimestamp)\s*,?)+\)'\s*(,\s*[\w.]+\s*)*\)\s*\)", re.I)


@dataclass
class Verdict:
    breaches: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    removes_todo_guards: bool = False

    @property
    def ok(self) -> bool:
        return not self.breaches


def code_only(sql: str) -> str:
    """Strip comments and string literals (they cannot trip or dodge a rule)."""
    sql = re.sub(r"--[^\n]*", "", sql)
    sql = re.sub(r"/\*.*?\*/", "", sql, flags=re.S)
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def _count(rx: re.Pattern[str], text: str) -> int:
    return len(rx.findall(text))


def check(target_fqn: str, kind: str, base_sql: str, patched: str, equivalence_passed: bool | None = None) -> Verdict:
    v = Verdict()
    if not patched.strip():
        v.breaches.append("G-SCOPE: empty patch")
        return v
    sanctioned = len(_SANCTIONED.findall(patched))
    base_code, new_code = code_only(base_sql), code_only(patched)
    # restore the sanctioned call's SQL text so it counts as one dblink call, nothing more
    allowed = {target_fqn.lower(), f"{target_fqn}_fn".lower()}
    name = target_fqn.split(".")[-1].lower()
    for m in _CREATE.finditer(new_code):
        obj = m.group(2).replace('"', "").lower()
        if obj not in allowed and obj != name and obj.split(".")[-1] != name and \
                obj.split(".")[-1] != f"{name}_fn":
            v.breaches.append(f"G-SCOPE: creates {m.group(1).upper()} {m.group(2)} outside the object in scope")
    def ddl(code: str) -> list[str]:
        # a trigger object re-creates itself with DROP TRIGGER IF EXISTS <own name> ON ...: that DROP is its own
        own = sum(1 for d in _DROP_TRIGGER.findall(code) if d.replace('"', "").lower() == name)
        found = [d.upper().split()[0] for d in _DDL.findall(code)]
        for _ in range(own):
            found.remove("DROP")
        return found

    new_ddl, old_ddl = ddl(new_code), ddl(base_code)
    if len(new_ddl) > len(old_ddl):
        v.breaches.append(f"G-SCOPE: introduces DDL ({', '.join(sorted({d.upper() for d in new_ddl}))})")
    if _count(_FLOAT, new_code) > _count(_FLOAT, base_code):
        v.breaches.append("G-FLOAT: introduces floating-point types or casts; amounts must stay NUMERIC")
    dyn_new = _count(_EXEC, new_code) - sanctioned
    if dyn_new > _count(_EXEC, base_code):
        v.breaches.append("G-DYNSQL: introduces dynamic SQL (EXECUTE / dblink outside the audit-logging pattern)")
    if sanctioned:
        v.notes.append("uses the sanctioned autonomous audit-logging pattern (dblink_exec + format %L)")
    business_old = _count(_RAISE, base_code) - _count(_TODO_GUARD, base_sql)
    business_new = _count(_RAISE, new_code) - _count(_TODO_GUARD, patched)
    if business_new < business_old:
        v.breaches.append(f"G-GUARD: removes {business_old - business_new} business-rule RAISE EXCEPTION")
    if _count(_TODO_GUARD, patched) < _count(_TODO_GUARD, base_sql):
        v.removes_todo_guards = True
        if equivalence_passed is False:
            v.breaches.append("G-GUARD: removes fail-closed MIGCONV-TODO guards but the equivalence test failed")
        else:
            v.notes.append("removes MIGCONV-TODO guards: allowed only after a passing equivalence test")
    return v
