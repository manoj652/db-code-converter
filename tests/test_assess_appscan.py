from pathlib import Path

import pytest
from conftest import BATCH, EX, MAPS, ORACLE

from migconv.appscan import _flatten, find_sql, scan_app
from migconv.assess import TARGETS
from migconv.convert import run_conversion
from migconv.naming import Naming


def assessed(target, path=BATCH):
    run = run_conversion([path], target)
    return {o.fqn: {(i.rule, i.message.split(":")[0]) for i in o.issues} for o in run.objects}


def test_azure_sql_database_limits():
    a = assessed("azure-sql-database")
    export = a["dbo.usp_NightlyExport"]
    assert ("MC-CLOUD-UNSUPPORTED", "xp_cmdshell (OS commands)") in export
    assert ("MC-CLOUD-UNSUPPORTED", "Database Mail") in export
    assert ("MC-CLOUD-UNSUPPORTED", "Cross-database (three-part) names") in export
    assert ("MC-CLOUD-UNSUPPORTED", "SQL Server Agent jobs") in a["dbo.usp_ScheduleEndOfDay"]
    assert ("MC-CLOUD-UNSUPPORTED", "Linked servers") in a["dbo.usp_FxRatesFromTreasury"]


def test_managed_instance_is_more_permissive():
    a = assessed("azure-sql-managed-instance")
    assert ("MC-CLOUD-UNSUPPORTED", "xp_cmdshell (OS commands)") in a["dbo.usp_NightlyExport"]
    assert not any(r[1] == "SQL Server Agent jobs" for r in a["dbo.usp_ScheduleEndOfDay"])
    assert ("MC-CLOUD-LIMITED", "Linked servers") in a["dbo.usp_FxRatesFromTreasury"]


def test_rds_sqlserver():
    a = assessed("rds-sqlserver")
    assert a["dbo.usp_ScheduleEndOfDay"] == set()
    assert ("MC-CLOUD-UNSUPPORTED", "xp_cmdshell (OS commands)") in a["dbo.usp_NightlyExport"]


def test_postgres_target_flags_missing_services():
    a = assessed("aurora-postgresql")
    assert ("MC-CLOUD-UNSUPPORTED", "SQL Server Agent jobs") in a["dbo.usp_ScheduleEndOfDay"]


def test_same_engine_targets_keep_code():
    run = run_conversion([BATCH], "azure-sql-database")
    assert all(o.target_text == o.source_text for o in run.objects)


def test_oracle_on_rds():
    a = assessed("rds-oracle", ORACLE)
    assert all(not v for v in a.values())  # the loan book uses no RDS-restricted features
    pg = assessed("alloydb", ORACLE)
    assert ("MC-AUTONOMOUS", "PRAGMA AUTONOMOUS_TRANSACTION") in pg["loans.loan_pkg.log_event"]


def test_strings_and_comments_do_not_trigger_rules(tmp_path):
    p = tmp_path / "x.sql"
    p.write_text("CREATE PROCEDURE dbo.p AS\nBEGIN\n-- xp_cmdshell is banned here\nSELECT 'xp_cmdshell'\nEND\nGO\n")
    run = run_conversion([p], "azure-sql-database")
    assert not run.objects[0].issues


def test_targets_catalogue():
    assert {v["engine"] for v in TARGETS.values()} == {"postgres", "sqlserver", "oracle"}


# ---------------------------------------------------------------- application code
@pytest.fixture(scope="module")
def app():
    n = Naming(MAPS, snake_case=True)
    out = scan_app([EX / "app" / "java", EX / "app" / "csharp"], "tsql", n)
    out += scan_app([EX / "app" / "mybatis"], "oracle", Naming(MAPS))
    return {(Path(o.source_file).name, o.source_line): o for o in out}


def test_finds_all_embedded_sql(app):
    assert len(app) == 12
    assert {f for f, _ in app} == {"AccountDao.java", "StatementRepository.cs", "LoanMapper.xml"}


def test_java_concatenated_string(app):
    o = app[("AccountDao.java", 20)]
    assert o.target_text.endswith("ORDER BY balance DESC NULLS LAST LIMIT 20")
    assert {"MC-NOLOCK", "MC-APP-SQL"} <= {i.rule for i in o.issues}


def test_portable_sql_with_name_changes(app):
    o = app[("AccountDao.java", 37)]
    assert [i.rule for i in o.issues] == ["MC-APP-SQL-OK"] and o.target_text == \
        "SELECT account_id, balance FROM core.accounts WHERE branch_code = ?"


def test_procedure_calls_get_call_advice(app):
    o = app[("AccountDao.java", 41)]
    assert "CALL core.usp_transfer_funds(...)" in o.issues[0].suggestion


def test_csharp_named_parameters_kept(app):
    o = app[("StatementRepository.cs", 29)]
    assert "customer_id = @CustomerId" in o.target_text and "LIMIT 1" in o.target_text
    verbatim = app[("StatementRepository.cs", 9)]
    assert "MC-DATEDIFF" in {i.rule for i in verbatim.issues}


def test_mybatis(app):
    assert app[("LoanMapper.xml", 6)].status == "needs manual work"  # (+) join
    assert app[("LoanMapper.xml", 13)].target_text.endswith("WHERE branch_code = #{branch} LIMIT 50")
    dyn = app[("LoanMapper.xml", 18)]
    assert "WHERE status = #{status}" in dyn.target_text and "${sortColumn}" in dyn.target_text
    assert any(i.rule == "MC-DYNAMIC-SQL" for i in dyn.issues)
    assert "NEXTVAL('loans.accrual_seq')" in app[("LoanMapper.xml", 26)].target_text
    assert [i.rule for i in app[("LoanMapper.xml", 31)].issues] == ["MC-APP-SQL-OK"]


def test_flatten_mapper():
    import xml.etree.ElementTree as ET

    el = ET.fromstring('<select id="x">SELECT a FROM t <where><if test="1">AND b = #{b}</if></where>'
                       '<foreach open="(" close=")" collection="c">#{i}</foreach></select>')
    assert " ".join(_flatten(el).split()) == "SELECT a FROM t WHERE AND b = #{b} (#{i})"


def test_non_sql_strings_ignored(tmp_path):
    (tmp_path / "A.java").write_text('class A { String s = "Select your account"; String t = "hello"; }')
    assert find_sql([tmp_path]) == [] or all("Select your" not in f.sql for f in find_sql([tmp_path]))


def test_auto_dialect_for_a_mixed_estate():
    out = scan_app([EX / "app"], "auto", Naming(MAPS, snake_case=True))
    assert len(out) == 12 and not any(i.rule == "MC-PARSE" for o in out for i in o.issues)
    by_file = {Path(o.source_file).name: o.dialect for o in out}
    assert by_file == {"AccountDao.java": "tsql", "StatementRepository.cs": "tsql", "LoanMapper.xml": "oracle"}


@pytest.mark.parametrize(("sql", "dialect"), [
    ("SELECT TOP 5 a FROM dbo.T", "tsql"), ("SELECT NVL(a, 0) FROM t WHERE ROWNUM <= 1", "oracle"),
    ("SELECT a FROM t", "tsql"),
])
def test_guess_dialect(sql, dialect):
    from migconv.appscan import guess_dialect

    assert guess_dialect(sql, "tsql") == dialect
