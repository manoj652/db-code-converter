"""Fix recipes: what `explain_rule` teaches the model, and what the offline model applies.

Each recipe rewrites one kind of MIGCONV-TODO into PL/pgSQL that keeps the source semantics.
They are deliberately conservative: when the source does not match the expected shape, the
recipe returns nothing and the object is left for a developer.
"""

from __future__ import annotations

import re
from typing import Any

from ..emit import split_top
from ..issues import RULES, ConvertedObject
from ..naming import Naming
from ..sqlxlate import Todo, Translator
from .todos import find_todos, replace_todo

KNOWLEDGE: dict[str, dict[str, str]] = {
    "MC-UPDATE-FROM-ALIAS": {
        "fix": "Name the real table after UPDATE with its alias (UPDATE schema.table AS a), drop the alias from "
               "the SET columns (PostgreSQL rejects SET a.col), move the other joined tables into FROM and their "
               "ON conditions into WHERE, ANDed with the original WHERE.",
        "example": "UPDATE core.accounts AS a SET available_balance = a.balance FROM core.branches AS b "
                   "WHERE b.branch_code = a.branch_code AND a.status = 'A';",
    },
    "MC-DELETE-TOP": {
        "fix": "PostgreSQL DELETE has no TOP/LIMIT. Delete by row identity from a limited subquery: "
               "DELETE FROM t WHERE ctid IN (SELECT ctid FROM t WHERE <cond> LIMIT n). Use the primary key "
               "instead of ctid when the table has one and a deterministic batch order matters.",
        "example": "DELETE FROM core.audit_trail WHERE ctid IN (SELECT ctid FROM core.audit_trail "
                   "WHERE changed_at < p_before LIMIT 1000);",
    },
    "MC-ROWNUM": {
        "fix": "ROWNUM in the same query block as ORDER BY filters BEFORE sorting in Oracle, which is almost always "
               "a latent bug. Convert to ORDER BY ... LIMIT n (the evident intent: first n after sorting), keep "
               "INTO STRICT for SELECT INTO, and say in the rationale that this changes Oracle's literal "
               "behaviour so the business owner can confirm.",
        "example": "SELECT loan_id INTO STRICT v_id FROM loans.loan_accounts WHERE branch_code = p_branch "
                   "ORDER BY disbursed_on DESC LIMIT 1;",
    },
    "MC-OUTER-JOIN-PLUS": {
        "fix": "Rewrite the comma join as ANSI joins: the table whose columns carry (+) is the optional side "
               "(LEFT JOIN it), conditions with (+) become its ON clause without the marker, every other "
               "condition stays in WHERE. A WHERE filter on the optional table keeps Oracle's behaviour of "
               "dropping the NULL-extended rows - do not move it into ON unless the source did.",
        "example": "SELECT l.loan_id, s.installment_no FROM loans.loan_accounts AS l LEFT JOIN "
                   "loans.repayment_schedule AS s ON s.loan_id = l.loan_id WHERE s.paid_flag = 'N'",
    },
    "MC-AUTONOMOUS": {
        "fix": "An autonomous audit logger must keep its rows when the caller rolls back. Write the row through a "
               "separate connection with the sanctioned logging-table pattern: PERFORM dblink_exec("
               "'audit_loopback', format('INSERT INTO <log table> (cols) VALUES (%L, %L, now())', v1, v2)); "
               "and remove the COMMIT. 'audit_loopback' is a dblink foreign server the DBA creates once.",
        "example": "PERFORM dblink_exec('audit_loopback', format('INSERT INTO loans.loan_audit_log (loan_id, "
                   "message, logged_at) VALUES (%L, %L, now())', p_loan_id, p_message));",
    },
    "MC-ERROR-VAR": {
        "fix": "T-SQL checks @@ERROR after a statement; in PL/pgSQL a failing statement raises and aborts the call, "
               "so the check's error branch can never run. Remove the guard (with a comment) and prove with an "
               "equivalence test that the success path is unchanged. Use an EXCEPTION block only if the source "
               "branch did something other than return an error code.",
        "example": "-- @@ERROR check removed: a failing UPDATE raises in PostgreSQL",
    },
    "MC-BULK": {
        "fix": "Replace BULK COLLECT + FORALL with one set-based statement (UPDATE ... WHERE key IN (SELECT ...)).",
        "example": "UPDATE loans.repayment_schedule SET paid_flag = 'Y' WHERE loan_id = p_loan_id "
                   "AND due_date <= p_upto;",
    },
    "MC-DYNAMIC-SQL-TEXT": {
        "fix": "Rebuild the SQL text with target names and format('%I', ...) / format('%L', ...) or EXECUTE ... "
               "USING. Dynamic SQL cannot be added by the agent: this needs a developer and a security review.",
        "example": "OPEN p_result FOR EXECUTE format('SELECT txn_id FROM core.transactions WHERE account_id = $1 "
                   "ORDER BY %I', p_sort_by) USING p_account_id;",
    },
}


def explain(rule_id: str) -> dict[str, Any]:
    sev, minutes, bank, meaning = RULES.get(rule_id, ("unknown", 0, False, "Unknown rule"))
    k = KNOWLEDGE.get(rule_id, {})
    return {"rule_id": rule_id, "severity": sev, "banking_risk": bank, "meaning": meaning,
            "effort_minutes": minutes, "how_to_fix": k.get("fix", "No recipe: needs a developer."),
            "example": k.get("example", "")}


# --------------------------------------------------------------------------- offline recipes
def _obj() -> ConvertedObject:
    return ConvertedObject("procedure", "", "", "", 0, "")


def _varmap(original: str, current: str) -> dict[str, str]:
    vm = {}
    for var in set(re.findall(r"@\w+", original)):
        p, v = Naming.param(var), Naming.local(var)
        vm[var.lower()] = p if re.search(rf"\b{p}\b", current) else v
    return vm


def _table(name: str, naming: Naming) -> str:
    parts = [p.strip("[]\"") for p in name.split(".")]
    return naming.qualified(parts[-2], parts[-1]) if len(parts) >= 2 else naming.ident(parts[0])


def _update_alias_from(orig: str, current: str, naming: Naming, attempt: int) -> str | None:
    m = re.match(r"UPDATE\s+(\w+)\s+SET\s+(.+?)\s+FROM\s+(.+?)(?:\s+WHERE\s+(.+))?$", " ".join(orig.split()), re.I)
    if not m:
        return None
    alias, sets, from_, where = m.groups()
    parts = re.split(r"\s+(?:INNER\s+)?JOIN\s+", from_, flags=re.I)
    first = re.match(r"([\w.\[\]]+)\s+(?:AS\s+)?(\w+)$", parts[0].strip())
    if not first or first.group(2).lower() != alias.lower():
        return None
    xl, vm = Translator("tsql", naming), _varmap(orig, current)
    others, conds = [], []
    for j in parts[1:]:
        jm = re.match(r"([\w.\[\]]+)\s+(?:AS\s+)?(\w+)\s+ON\s+(.+)$", j.strip(), re.I)
        if not jm:
            return None
        others.append(f"{_table(jm.group(1), naming)} AS {naming.ident(jm.group(2))}")
        conds.append(xl.condition(jm.group(3), _obj(), 0, vm))
    if where:
        conds.append(xl.condition(where, _obj(), 0, vm))
    set_items = []
    for item in split_top(sets):
        col, expr = item.split("=", 1)
        col = col.strip()
        if attempt > 1 or "." not in col:  # first attempt keeps the alias: the equivalence run catches it
            col = col.split(".")[-1]
            col = naming.ident(col)
        else:
            a, c = col.split(".", 1)
            col = f"{naming.ident(a)}.{naming.ident(c)}"
        set_items.append(f"{col} = {xl.expression(expr, _obj(), 0, vm)}")
    stmt = f"UPDATE {_table(first.group(1), naming)} AS {naming.ident(alias)} SET {', '.join(set_items)}"
    if others:
        stmt += f" FROM {', '.join(others)}"
    if conds:
        stmt += " WHERE " + " AND ".join(f"({c})" if " OR " in c.upper() else c for c in conds)
    return stmt + ";"


def _delete_top(orig: str, current: str, naming: Naming) -> str | None:
    m = re.match(r"DELETE\s+TOP\s*\(\s*(\d+)\s*\)\s+(?:FROM\s+)?([\w.\[\]]+)(?:\s+WHERE\s+(.+))?$",
                 " ".join(orig.split()), re.I)
    if not m:
        return None
    n, tbl, where = int(m.group(1)), _table(m.group(2), naming), m.group(3)
    cond = Translator("tsql", naming).condition(where, _obj(), 0, _varmap(orig, current)) if where else "TRUE"
    return f"DELETE FROM {tbl} WHERE ctid IN (SELECT ctid FROM {tbl} WHERE {cond} LIMIT {n});"


def _rownum_order(orig: str, naming: Naming) -> str | None:
    text = " ".join(orig.split())
    m = re.search(r"\bROWNUM\s*(<=|<)\s*(\d+)", text, re.I)
    if not m or not re.search(r"\bORDER\s+BY\b", text, re.I):
        return None
    n = int(m.group(2)) - (1 if m.group(1) == "<" else 0)
    text = re.sub(r"\s+AND\s+ROWNUM\s*(<=|<)\s*\d+|ROWNUM\s*(<=|<)\s*\d+\s+AND\s+", " ", text, flags=re.I)
    text = re.sub(r"\s+WHERE\s+ROWNUM\s*(<=|<)\s*\d+", "", text, flags=re.I)
    if re.search(r"\bROWNUM\b", text, re.I):
        return None
    sql = Translator("oracle", naming).statement(text, _obj(), 0, {})
    sql = re.sub(r"\bINTO\s+(?!STRICT\b)", "INTO STRICT ", sql, count=1, flags=re.I) if " INTO " in sql.upper() else sql
    return f"{sql} LIMIT {n};"


def _outer_join(select: str, naming: Naming) -> str | None:
    m = re.match(r"SELECT\s+(.+?)\s+FROM\s+(.+?)\s+WHERE\s+(.+)$", " ".join(select.split()), re.I)
    if not m:
        return None
    cols, from_, where = m.groups()
    tables = []
    for t in split_top(from_):
        tm = re.match(r"([\w.]+)\s+(\w+)$", t.strip())
        if not tm:
            return None
        tables.append((tm.group(1), tm.group(2)))
    if len(tables) != 2:
        return None
    conds = [c.strip() for c in re.split(r"\s+AND\s+", where, flags=re.I)]
    outer = [c for c in conds if "(+)" in c]
    plain = [c for c in conds if "(+)" not in c]
    opt = {re.match(r"(\w+)\.", c.split("(+)")[0].split()[-1]).group(1).lower() for c in outer
           if re.match(r"(\w+)\.", c.split("(+)")[0].split()[-1])}
    if len(opt) != 1:
        return None
    opt_alias = opt.pop()
    base = next(t for t in tables if t[1].lower() != opt_alias)
    optional = next(t for t in tables if t[1].lower() == opt_alias)
    on = " AND ".join(c.replace("(+)", "") for c in outer)
    sql = f"SELECT {cols} FROM {base[0]} {base[1]} LEFT JOIN {optional[0]} {optional[1]} ON {on}"
    if plain:
        sql += " WHERE " + " AND ".join(plain)
    return Translator("oracle", naming).statement(sql, _obj(), 0, {})


def _autonomous(current: str) -> str | None:
    m = re.search(r"INSERT INTO ([\w.]+) \(([^)]*)\) VALUES \((.*?)\);", current)
    if not m or not re.search(r"(log|audit)", m.group(1), re.I):
        return None
    cols, vals = m.group(2), split_top(m.group(3))
    fmt, args = [], []
    for v in vals:
        if v.upper() in ("CURRENT_TIMESTAMP", "NOW()", "LOCALTIMESTAMP"):
            fmt.append("now()")
        else:
            fmt.append("%L")
            args.append(v)
    call = (f"PERFORM dblink_exec('audit_loopback', format('INSERT INTO {m.group(1)} ({cols}) VALUES "
            f"({', '.join(fmt)})', {', '.join(args)}));")
    out = current.replace(m.group(0), call, 1)
    return re.sub(r"-- COMMIT \(removed: autonomous transaction not available, see MC-AUTONOMOUS\)",
                  "-- committed independently through the audit_loopback connection (autonomous)", out)


def mock_patch(fqn: str, current: str, payload: dict[str, Any], attempt: int,
               feedback: str = "") -> tuple[str, str] | None:
    naming = Naming(payload.get("naming", {}).get("schema_map"), payload.get("naming", {}).get("snake_case", False))
    blocks = find_todos(current)
    sql, notes = current, []
    try:
        for block in reversed(blocks):
            orig, rule = block.original, block.rule
            if rule == "MC-UPDATE-FROM-ALIAS":
                new = _update_alias_from(orig, current, naming, attempt)
            elif rule == "MC-DELETE-TOP":
                new = _delete_top(orig, current, naming)
            elif rule == "MC-ROWNUM":
                new = _rownum_order(orig, naming)
            elif rule == "MC-OUTER-JOIN-PLUS":
                vm = re.match(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:FORCE\s+)?VIEW\s+[\w.\"]+\s+AS\s+(.+)$",
                              " ".join(orig.split()), re.I)
                body = _outer_join(vm.group(1).rstrip(";") if vm else orig.rstrip(";"), naming)
                new = (f"CREATE OR REPLACE VIEW {payload['target_fqn']} AS\n{body};" if vm else
                       (f"{body};" if body else None)) if body else None
            elif rule == "MC-ERROR-VAR":
                new = "-- @@ERROR check removed: a failing statement raises and aborts the call in PostgreSQL"
            else:
                new = None
            if new is None:
                return None
            sql = replace_todo(sql, block, new)
            notes.append(f"{rule}: {KNOWLEDGE.get(rule, {}).get('fix', '')[:160]}")
    except Todo:
        return None
    if "MC-AUTONOMOUS" in payload.get("blocking_rules", []):
        new_sql = _autonomous(sql)
        if new_sql is None:
            return None
        sql = new_sql
        notes.append("MC-AUTONOMOUS: audit row written through the audit_loopback connection, so it survives a "
                     "rollback of the caller, as PRAGMA AUTONOMOUS_TRANSACTION did")
    if sql == current:
        return None
    rationale = f"Attempt {attempt}. " + " ".join(notes)
    if feedback:
        rationale += f" Previous attempt failed: {feedback[:200]}"
    return sql, rationale
