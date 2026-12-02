"""Conversion agent: guardrails, audit chain, tools, proposals (maker-checker), models, watch, CLI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import EX, MAPS, ORACLE, SCHEMA, TSQL
from typer.testing import CliRunner

from migconv.agent import guardrails
from migconv.agent.audit import AuditLog, read_events, verify_chain
from migconv.agent.loop import run_agent, write_agent_report
from migconv.agent.model import ClaudeModel, MockModel, history
from migconv.agent.proposals import ProposalStore
from migconv.agent.todos import find_todos, replace_todo
from migconv.agent.tools import SCHEMAS, Toolbox, tool_definitions
from migconv.agent.watch import fingerprint, watch
from migconv.cli import app
from migconv.convert import run_conversion, write_code
from migconv.evidence import verify as verify_evidence

EVALS = Path(__file__).parent / "evals"
BASE = """CREATE OR REPLACE PROCEDURE core.p(p_amt numeric)
LANGUAGE plpgsql
AS $$
BEGIN
    IF p_amt <= 0 THEN
        RAISE EXCEPTION 'Amount must be positive';
    END IF;
    -- MIGCONV-TODO [MC-DELETE-TOP] DELETE TOP (n) has no PostgreSQL form
    --   DELETE TOP (5) FROM dbo.T
    RAISE EXCEPTION 'MIGCONV-TODO [MC-DELETE-TOP] DELETE TOP (n) has no PostgreSQL form';
END;
$$;
"""
FIX = "DELETE FROM core.t WHERE ctid IN (SELECT ctid FROM core.t WHERE TRUE LIMIT 5);"


def _patched(replacement: str = FIX) -> str:
    return replace_todo(BASE, find_todos(BASE)[0], replacement)


# --------------------------------------------------------------------------- todos + guardrails
def test_find_and_replace_todo():
    [t] = find_todos(BASE)
    assert t.rule == "MC-DELETE-TOP" and "DELETE TOP (5)" in t.original and not t.toplevel
    out = _patched()
    assert not find_todos(out) and FIX in out and "Amount must be positive" in out


def test_guardrails_allow_a_clean_fix():
    v = guardrails.check("core.p", "procedure", BASE, _patched())
    assert v.ok and v.removes_todo_guards


@pytest.mark.parametrize("replacement, code", [
    ("UPDATE core.t SET amt = amt::float8;", "G-FLOAT"),
    ("UPDATE core.t SET amt = CAST(amt AS double precision);", "G-FLOAT"),
    ("EXECUTE 'DELETE FROM core.t';", "G-DYNSQL"),
    ("PERFORM dblink_exec('audit_loopback', 'DELETE FROM core.t');", "G-DYNSQL"),
    ("DROP TABLE core.t;", "G-SCOPE"),
    ("GRANT ALL ON core.t TO PUBLIC;", "G-SCOPE"),
])
def test_guardrails_block(replacement, code):
    v = guardrails.check("core.p", "procedure", BASE, _patched(replacement))
    assert any(b.startswith(code) for b in v.breaches), v.breaches


def test_guardrails_scope_and_business_guards():
    other = _patched() + "\nCREATE OR REPLACE FUNCTION core.other() RETURNS int LANGUAGE sql AS $x$ SELECT 1 $x$;"
    assert any("G-SCOPE: creates FUNCTION core.other" in b for b in guardrails.check("core.p", "procedure", BASE, other).breaches)
    no_guard = _patched().replace("RAISE EXCEPTION 'Amount must be positive';", "NULL;")
    assert any(b.startswith("G-GUARD: removes 1 business-rule") for b in
               guardrails.check("core.p", "procedure", BASE, no_guard).breaches)
    failed = guardrails.check("core.p", "procedure", BASE, _patched(), equivalence_passed=False)
    assert any("equivalence test failed" in b for b in failed.breaches)


def test_guardrails_ignore_comments_and_strings_but_allow_the_audit_pattern():
    harmless = _patched(FIX + "\n    -- never cast to float or EXECUTE here\n    RAISE NOTICE 'float EXECUTE DROP';")
    assert guardrails.check("core.p", "procedure", BASE, harmless).ok
    audit = _patched("PERFORM dblink_exec('audit_loopback', format('INSERT INTO loans.loan_audit_log (loan_id, message, "
                     "logged_at) VALUES (%L, %L, now())', p_loan_id, p_message));")
    v = guardrails.check("core.p", "procedure", BASE, audit)
    assert v.ok and any("sanctioned" in n for n in v.notes)
    sneaky = _patched("PERFORM dblink_exec('audit_loopback', format('INSERT INTO core.accounts (balance) VALUES (%L)', "
                      "p_amt));")
    assert not guardrails.check("core.p", "procedure", BASE, sneaky).ok


# --------------------------------------------------------------------------- audit log
def test_audit_chain_detects_tampering(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, "r1")
    log.log("model_call", text="customer account 123456789012 asked by a@b.com")
    log.log("tool_call", tool="read_todos")
    AuditLog(path, "r2").log("approval", approver="Priya")  # a second writer continues the same chain
    assert verify_chain(path) == []
    events = read_events(path)
    assert [e["kind"] for e in events] == ["model_call", "tool_call", "approval"]
    assert "123456789012" not in path.read_text() and "a@b.com" not in path.read_text()
    assert events[0]["masked"] == 2
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], lines[1].replace("read_todos", "propose_patch"), lines[2]]) + "\n")
    assert any("line 2" in p for p in verify_chain(path))
    path.write_text("\n".join([lines[0], lines[2]]) + "\n")
    assert any("chain broken" in p for p in verify_chain(path))


# --------------------------------------------------------------------------- tools
@pytest.fixture
def scenario(tmp_path):
    run = run_conversion([EVALS / "sources" / "tsql_scenarios.sql", EVALS / "sources" / "oracle_scenarios.sql"],
                         "postgres", None, MAPS, True, "t")
    write_code(run, tmp_path)
    return run, tmp_path


def _box(run, out, scope=("*",), max_attempts=3):
    return Toolbox(run, out, ProposalStore(out), AuditLog(out / "agent" / "a.jsonl", "t"), "mock-scripted",
                   None, [], list(scope), max_attempts)


def test_tool_definitions_are_strict_and_allow_listed():
    defs = tool_definitions()
    assert {d["name"] for d in defs} == set(SCHEMAS) == {
        "list_objects", "convert_object", "read_todos", "explain_rule", "propose_patch", "compile_check",
        "run_equivalence", "write_report"}
    for d in defs:
        assert d["strict"] is True and d["input_schema"]["additionalProperties"] is False
        assert set(d["input_schema"]["required"]) == set(d["input_schema"]["properties"])


def test_tools_validate_and_scope(scenario):
    run, out = scenario
    box = _box(run, out, scope=["dbo.*"], max_attempts=1)
    res, err = box.call("list_objects", {"status": "needs_work"})
    assert not err and {o["object"] for o in res["objects"]} == {"dbo.usp_RefreshAvailable", "dbo.usp_PurgeAuditBatch"}
    res, err = box.call("read_todos", {"object": "dbo.usp_PurgeAuditBatch"})
    assert not err and res["todos"][0]["rule"] == "MC-DELETE-TOP" and res["naming"]["snake_case"] is True
    assert box.call("explain_rule", {"rule_id": "MC-DELETE-TOP"})[0]["how_to_fix"].startswith("PostgreSQL DELETE")
    assert box.call("explain_rule", {"rule_id": "drop table"})[1]  # pattern-validated
    assert "allow-list" in box.call("exec_sql", {"sql": "DROP TABLE x"})[0]["error"]
    assert "Extra inputs" in box.call("read_todos", {"object": "dbo.usp_PurgeAuditBatch", "x": 1})[0]["error"]
    assert "Unknown object" in box.call("read_todos", {"object": "dbo.nope"})[0]["error"]
    res, err = box.call("propose_patch", {"object": "loans.latest_loan", "sql": "SELECT 1;", "rationale": "out of scope"})
    assert err and "outside the agent's scope" in res["error"]
    sql = box.call("convert_object", {"object": "dbo.usp_PurgeAuditBatch"})[0]["sql"]
    fix = replace_todo(sql, find_todos(sql)[0], "DELETE FROM core.audit_trail WHERE ctid IN (SELECT ctid FROM "
                                                 "core.audit_trail WHERE changed_at < p_before LIMIT 2);")
    res, err = box.call("propose_patch", {"object": "dbo.usp_PurgeAuditBatch", "sql": fix, "rationale": "DELETE TOP fix"})
    assert not err and res["proposal_id"] == "P-0001" and res["breaches"] == [] and res["remaining_todos"] == 0
    assert "budget exhausted" in box.call("propose_patch", {"object": "dbo.usp_PurgeAuditBatch", "sql": fix,
                                                            "rationale": "second try"})[0]["error"]
    res, err = box.call("compile_check", {"proposal_id": "P-0001"})
    assert res["compiled"] is None and "no sandbox" in res["error"]
    calls = [e for e in read_events(out / "agent" / "a.jsonl") if e["kind"] == "tool_call"]
    assert len(calls) == box.calls
    logged = next(e for e in calls if e["tool"] == "propose_patch" and not e["is_error"])
    assert logged["input"]["sql"].startswith("<") and "sha256=" in logged["input"]["sql"]  # SQL logged by hash


# --------------------------------------------------------------------------- proposals: maker-checker
def _green(out: Path, run) -> ProposalStore:
    box = _box(run, out)
    sql = box.call("convert_object", {"object": "dbo.usp_PurgeAuditBatch"})[0]["sql"]
    fix = replace_todo(sql, find_todos(sql)[0], "DELETE FROM core.audit_trail WHERE ctid IN (SELECT ctid FROM "
                                                 "core.audit_trail WHERE changed_at < p_before LIMIT 2);")
    box.call("propose_patch", {"object": "dbo.usp_PurgeAuditBatch", "sql": fix, "rationale": "DELETE TOP fix"})
    store = box.store
    p = store.get("P-0001")
    p.compiled, p.equivalence = True, {"cases": 1, "passed_cases": 1, "passed": True, "failures": []}
    store.save(p)
    assert store.evaluate(p).status == "green"
    return store


def test_apply_maker_checker(scenario):
    run, out = scenario
    store = _green(out, run)
    target = out / "converted" / "core" / "usp_purge_audit_batch.sql"
    before = target.read_text()
    for who in ("mock-scripted", "Claude", "agent", " "):
        assert store.apply("P-0001", who, execute=True)["problems"]
    dry = store.apply("P-0001", "Priya Rao")
    assert dry["problems"] == [] and dry["dry_run"] and "+    DELETE FROM core.audit_trail" in dry["diff"]
    assert target.read_text() == before  # dry run writes nothing
    done = store.apply("P-0001", "Priya Rao", execute=True)
    assert done["applied"] and "Patched by approved proposal P-0001 (approver: Priya Rao)" in target.read_text()
    assert "-- P-0001 dbo.usp_PurgeAuditBatch" in (out / "converted" / "approved.sql").read_text()
    assert store.get("P-0001").status == "applied" and store.get("P-0001").approvals[0]["approver"] == "Priya Rao"
    assert "already applied" in store.apply("P-0001", "Priya Rao", execute=True)["problems"][0]


def test_apply_refuses_tampered_or_stale(scenario):
    run, out = scenario
    store = _green(out, run)
    sql_file = out / "proposals" / "P-0001.sql"
    good = sql_file.read_text()
    sql_file.write_text(good.replace("LIMIT 2", "LIMIT 2000"))
    assert any("hash mismatch" in p for p in store.apply("P-0001", "Priya Rao", execute=True)["problems"])
    sql_file.write_text(good)
    target = out / "converted" / "core" / "usp_purge_audit_batch.sql"
    target.write_text(target.read_text() + "-- edited by hand\n")
    assert any("stale base" in p for p in store.apply("P-0001", "Priya Rao", execute=True)["problems"])
    p = store.get("P-0001")
    p.status = "candidate"
    store.save(p)
    assert any("only green" in x for x in store.apply("P-0001", "Priya Rao")["problems"])


# --------------------------------------------------------------------------- models
class _Block(SimpleNamespace):
    pass


class _FakeMessages:
    def __init__(self):
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(
            content=[_Block(type="thinking"), _Block(type="text", text="Reading the TODOs."),
                     _Block(type="tool_use", id="toolu_1", name="read_todos", input={"object": "dbo.x"})],
            stop_reason="tool_use", usage=SimpleNamespace(input_tokens=10, output_tokens=5), model="claude-opus-5-5",
            _request_id="req_1")


def test_claude_model_request_shape(monkeypatch):
    monkeypatch.delenv("MIGCONV_AGENT_MODEL", raising=False)
    fake = SimpleNamespace(messages=_FakeMessages(), beta=SimpleNamespace(messages=_FakeMessages()))
    m = ClaudeModel(client=fake)
    reply = m.create("system", [{"role": "user", "content": "hi"}], tool_definitions())
    kw = fake.beta.messages.calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["thinking"] == {"type": "adaptive"}
    assert kw["output_config"] == {"effort": "high"} and kw["fallbacks"] == "default"
    assert kw["betas"] == ["server-side-fallback-2026-07-01"] and "tool_choice" not in kw
    assert reply.tool_uses()[0]["name"] == "read_todos" and reply.text() == "Reading the TODOs."
    assert reply.usage == {"input_tokens": 10, "output_tokens": 5} and reply.request_id == "req_1"
    assert reply.content[0] == {"type": "thinking"}  # thinking content is never copied into the audit log
    monkeypatch.setenv("MIGCONV_AGENT_FALLBACKS", "0")
    ClaudeModel(model="claude-sonnet-5-5", client=fake).create("s", [], [])
    assert fake.messages.calls[0]["model"] == "claude-sonnet-5-5"


def test_mock_model_and_history():
    msgs = [{"role": "user", "content": "Object: dbo.x\nKind: procedure"}]
    r = MockModel().create("s", msgs, [])
    assert r.tool_uses()[0] == {"type": "tool_use", "id": "toolu_mock_01_00", "name": "read_todos",
                                "input": {"object": "dbo.x"}}
    msgs += [{"role": "assistant", "content": r.raw_content},
             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_mock_01_00",
                                           "content": json.dumps({"todos": []})}]}]
    assert history(msgs)[0][1] == {"todos": []}
    scripted = MockModel(["one", [{"name": "list_objects", "input": {}}]])
    assert scripted.create("s", [], []).text() == "one"
    assert scripted.create("s", [], []).tool_uses()[0]["name"] == "list_objects"
    assert scripted.create("s", [], []).text() == "Done."


def test_offline_agent_without_sandbox_never_goes_green(scenario):
    run, out = scenario
    result, box = run_agent(run, out, MockModel(), None, [], ["*"], 2)
    assert {o.outcome for o in result.outcomes} <= {"gave_up", "budget_exhausted"}
    assert result.metrics(box.store)["fixed_and_green"] == 0
    write_agent_report(result, box, out)
    assert "0 of 5 objects fixed" in (out / "agent" / "agent_report.md").read_text(encoding="utf-8")
    kinds = {e["kind"] for e in read_events(out / "agent" / "agent_audit.jsonl")}
    assert {"run_started", "model_call", "tool_call", "episode_finished", "run_finished"} <= kinds
    assert verify_chain(out / "agent" / "agent_audit.jsonl") == []


# --------------------------------------------------------------------------- watch
def test_watch_reruns_on_new_drops(tmp_path):
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "a.sql").write_text("SELECT 1;")
    fp = fingerprint(drop)
    ran = []
    steps = iter([lambda: None, lambda: (drop / "b.sql").write_text("SELECT 2;"), lambda: (drop / "note.txt").write_text("x"),
                  lambda: (drop / "a.sql").write_text("SELECT 3;")])
    n = watch(drop, ran.append, interval=0, polls=5, sleep=lambda _s: next(steps, lambda: None)())
    assert ran == [1, 2, 3] and n == 3 and fingerprint(drop) != fp


# --------------------------------------------------------------------------- CLI
runner = CliRunner()


def test_cli_agent_offline_run_audit_and_evidence(tmp_path):
    out = tmp_path / "out"
    r = runner.invoke(app, ["agent", "run", str(TSQL), str(ORACLE), "--map", "dbo=core", "--map", "LOANS=loans",
                            "--snake-case", "--offline", "--out", str(out)])
    assert r.exit_code == 0, r.output
    assert "nothing is applied until a person approves it" in r.output
    manifest = json.loads((out / "manifest.json").read_text())
    paths = {f["path"] for f in manifest["files"]}
    assert "agent/agent_audit.jsonl" in paths and "agent/agent_report.md" in paths
    assert manifest["agent"]["audit_chain_ok"] is True and manifest["agent"]["audit_head"]
    assert verify_evidence(out) == []
    r = runner.invoke(app, ["agent", "audit", str(out)])
    assert r.exit_code == 0 and "audit chain intact" in r.output
    r = runner.invoke(app, ["agent", "apply", str(out), "--approve", "P-9999", "--approver", "Priya"])
    assert r.exit_code == 2
    log = out / "agent" / "agent_audit.jsonl"
    log.write_text(log.read_text().replace('"run_started"', '"run_startex"', 1))
    assert runner.invoke(app, ["agent", "audit", str(out)]).exit_code == 1
    assert runner.invoke(app, ["agent", "run", "--offline"]).exit_code != 0  # no sources, no --watch


@pytest.mark.postgres
def test_cli_agent_end_to_end_with_sandbox(sandbox_dsn, tmp_path):
    out = tmp_path / "out"
    r = runner.invoke(app, ["agent", "run", str(TSQL), str(ORACLE), "--map", "dbo=core", "--map", "LOANS=loans",
                            "--snake-case", "--offline", "--sandbox-dsn", sandbox_dsn, "--schema-sql", str(SCHEMA),
                            "--setup-sql", str(EX / "agent" / "setup.sql"), "--cases", str(EX / "agent" / "cases.yaml"),
                            "--out", str(out)])
    assert r.exit_code == 0, r.output
    report = json.loads((out / "agent" / "agent_report.json").read_text())
    fixed = {o["object"]: o for o in report["outcomes"] if o["outcome"] == "fixed"}
    assert {"dbo.usp_EndOfDay", "dbo.usp_FlagDormantAccounts", "loans.v_overdue"} <= set(fixed)
    assert fixed["dbo.usp_EndOfDay"]["attempts"] == 2  # self-corrected
    assert report["metrics"]["guardrail_breaches_green"] == 0
    pid = fixed["dbo.usp_EndOfDay"]["proposal_id"]
    r = runner.invoke(app, ["agent", "proposals", str(out)])
    assert pid in r.output and "green" in r.output
    assert runner.invoke(app, ["agent", "apply", str(out), "--approve", pid, "--approver", "mock-scripted"]).exit_code == 1
    r = runner.invoke(app, ["agent", "apply", str(out), "--approve", pid, "--approver", "Priya Rao"])
    assert r.exit_code == 0 and "dry run" in r.output
    r = runner.invoke(app, ["agent", "apply", str(out), "--approve", pid, "--approver", "Priya Rao", "--execute"])
    assert r.exit_code == 0 and "applied" in r.output
    assert "UPDATE core.accounts AS a SET available_balance" in (out / "converted" / "approved.sql").read_text()
    assert verify_evidence(out) == []
    kinds = [e["kind"] for e in read_events(out / "agent" / "agent_audit.jsonl")]
    assert kinds.count("approval") == 3
    manifest = json.loads((out / "manifest.json").read_text())
    assert any(p["id"] == pid and p["status"] == "applied" for p in manifest["agent"]["proposals"])
