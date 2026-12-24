import getpass
import json
import os
import xml.etree.ElementTree as ET

import pytest
from conftest import BATCH, EX, ORACLE, TSQL
from typer.testing import CliRunner

from migconv.cli import app
from migconv.evidence import os_user
from migconv.issues import RULES

runner = CliRunner()


def convert(tmp_path, *extra):
    out = tmp_path / "out"
    res = runner.invoke(app, ["convert", str(TSQL), str(ORACLE), "--map", "dbo=core", "--map", "LOANS=loans",
                              "--snake-case", "--target", "aurora-postgresql", "--app", str(EX / "app"),
                              "-o", str(out), *extra])
    return res, out


def test_convert_writes_code_reports_and_evidence(tmp_path):
    res, out = convert(tmp_path)
    assert res.exit_code == 1, res.output  # objects need manual work -> CI gate fails
    assert "MANUAL WORK REQUIRED" in res.output
    code = out / "converted"
    assert (code / "core" / "usp_transfer_funds.sql").read_text(encoding="utf-8").startswith("-- Converted by migconv")
    assert (code / "loan_pkg" / "calc_emi.sql").exists() and (code / "loan_pkg" / "_package.sql").exists()
    deploy = (code / "deploy.sql").read_text(encoding="utf-8")
    todo = (code / "todo.sql").read_text(encoding="utf-8")
    assert "core.usp_transfer_funds" in deploy and "MIGCONV-TODO" not in deploy
    assert "core.usp_end_of_day" in todo and "loans.v_overdue" in todo
    assert deploy.index("FUNCTION core.fn_available_balance") < deploy.index("PROCEDURE core.usp_transfer_funds")
    assert deploy.index("PROCEDURE core.usp_transfer_funds") < deploy.index("CREATE TRIGGER trg_transactions_audit")

    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    s = data["summary"]
    assert s["objects"] == 20 and s["automation_rate"] == 70 and s["app_sql"] == 12
    assert data["verdict"] == "MANUAL WORK REQUIRED" and s["banking_risk_items"] > 10
    html = (out / "report.html").read_text(encoding="utf-8")
    for needle in ("core.usp_transfer_funds", "MC-UPDATE-FROM-ALIAS", "Banking risk only", "Application SQL",
                   "Source and converted code", "MIGCONV-TODO"):
        assert needle in html, needle
    assert "<script>alert" not in html
    md = (out / "report.md").read_text(encoding="utf-8")
    assert md.startswith("# Code conversion") and "| procedure | `dbo.usp_TransferFunds` |" in md
    suite = ET.parse(out / "junit.xml").getroot()
    assert int(suite.get("tests")) == 32 and int(suite.get("failures")) >= 5

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    paths = {f["path"] for f in manifest["files"]}
    assert {"converted/deploy.sql", "report.html", "junit.xml"} <= paths
    assert {s["path"].split("/")[-1] for s in manifest["sources"]} == {"corebanking.sql", "loans.sql"}
    assert runner.invoke(app, ["verify-evidence", str(out)]).exit_code == 0
    (out / "converted" / "deploy.sql").write_text("-- tampered", encoding="utf-8")
    bad = runner.invoke(app, ["verify-evidence", str(out)])
    assert bad.exit_code == 1 and "modified file: converted/deploy.sql" in bad.output


def test_evidence_is_written_for_a_user_with_no_name(tmp_path, nameless):
    res, out = convert(tmp_path, "-f", "json")
    assert res.exit_code == 1 and "MANUAL WORK REQUIRED" in res.output, res.output  # the verdict, not a crash
    assert json.loads((out / "manifest.json").read_text(encoding="utf-8"))["operator"] == nameless
    assert runner.invoke(app, ["verify-evidence", str(out)]).exit_code == 0


@pytest.mark.parametrize("error", [OSError, KeyError, ImportError])
def test_os_user_is_a_name_or_a_number_but_never_a_guess(error, monkeypatch):
    def fail():
        raise error  # which one it is depends on the Python version and the system

    monkeypatch.setattr(getpass, "getuser", lambda: "asha")
    assert os_user() == "asha"
    monkeypatch.setattr(getpass, "getuser", fail)
    monkeypatch.setattr(os, "getuid", lambda: 10001, raising=False)
    assert os_user() == "uid-10001"
    monkeypatch.delattr(os, "getuid")  # Windows
    monkeypatch.setattr(os, "getlogin", lambda: "ASHA")
    assert os_user() == "ASHA"
    monkeypatch.setattr(os, "getlogin", lambda: (_ for _ in ()).throw(OSError))
    assert os_user() is None


def test_fail_on_never(tmp_path):
    res, _ = convert(tmp_path, "--fail-on", "never")
    assert res.exit_code == 0


def test_signed_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("MIGCONV_SIGNING_KEY", "k1")
    res, out = convert(tmp_path, "--fail-on", "never", "-f", "json")
    assert "signed" in res.output
    assert json.loads((out / "manifest.json").read_text())["signature"]["alg"] == "HMAC-SHA256"
    assert runner.invoke(app, ["verify-evidence", str(out)]).exit_code == 0
    monkeypatch.setenv("MIGCONV_SIGNING_KEY", "wrong")
    assert runner.invoke(app, ["verify-evidence", str(out)]).exit_code == 1


def test_clean_conversion_passes(tmp_path):
    src = tmp_path / "ok.sql"
    src.write_text("CREATE PROCEDURE dbo.usp_Close @Id bigint AS\nBEGIN\n"
                   "UPDATE dbo.Accounts SET Status = 'C' WHERE AccountId = @Id\nEND\nGO\n")
    res = runner.invoke(app, ["convert", str(src), "-o", str(tmp_path / "o"), "-f", "json"])
    assert res.exit_code == 0, res.output
    assert json.loads((tmp_path / "o" / "report.json").read_text())["verdict"] == "CONVERTED"


def test_assess_command(tmp_path):
    res = runner.invoke(app, ["assess", str(BATCH), "--target", "azure-sql-database", "-o", str(tmp_path)])
    assert res.exit_code == 0, res.output
    data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    rules = {i["rule"] for o in data["objects"] for i in o["issues"]}
    assert rules == {"MC-CLOUD-UNSUPPORTED"}
    assert not (tmp_path / "converted").exists()


def test_scan_app_command(tmp_path):
    res = runner.invoke(app, ["scan-app", str(EX / "app" / "mybatis"), "--dialect", "oracle", "--map", "LOANS=loans",
                              "-o", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert len(json.loads((tmp_path / "report.json").read_text())["app_sql"]) == 5


def test_unknown_target(tmp_path):
    assert runner.invoke(app, ["convert", str(TSQL), "--target", "nope", "-o", str(tmp_path)]).exit_code != 0


def test_targets_rules_version():
    assert "alloydb" in runner.invoke(app, ["targets"]).output
    out = runner.invoke(app, ["rules", "--json"]).output
    assert json.loads(out)["MC-OUTER-JOIN-PLUS"]["banking_risk"] is True
    assert runner.invoke(app, ["--version"]).output.startswith("migconv ")


def test_rule_catalogue_is_complete():
    import pathlib
    import re

    src = "\n".join(p.read_text(encoding="utf-8") for p in pathlib.Path("src/migconv").rglob("*.py"))
    used = set(re.findall(r'"(MC-[A-Z0-9-]+)"', src))
    assert used - set(RULES) == set()
    assert all(sev in ("error", "warning", "info") for sev, *_ in RULES.values())
