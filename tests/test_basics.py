import pytest
from conftest import BATCH, ORACLE, TSQL

from migconv.lexer import join, tokenize
from migconv.naming import Naming, to_snake
from migconv.objects import detect_dialect, find_objects
from migconv.types import map_type


@pytest.mark.parametrize("path", [TSQL, ORACLE, BATCH])
def test_tokenizer_is_lossless(path):
    text = path.read_text(encoding="utf-8")
    assert join(tokenize(text)) == text


def test_tokens_kinds():
    toks = [t for t in tokenize("SELECT @a = N'x''y', [Col] -- c\n/* b */ :NEW.x #tmp 1.5e3") if not t.trivia]
    kinds = [(t.kind, t.text) for t in toks]
    assert ("var", "@a") in kinds and ("string", "N'x''y'") in kinds and ("qident", "[Col]") in kinds
    assert ("var", ":NEW") in kinds and ("word", "#tmp") in kinds and ("number", "1.5e3") in kinds


def test_find_tsql_objects():
    objs = find_objects(TSQL.read_text(encoding="utf-8"))
    kinds = [(o.kind, o.fqn) for o in objs]
    assert len(objs) == 9
    assert ("function", "dbo.fn_AvailableBalance") in kinds
    assert ("trigger", "dbo.trg_Transactions_Audit") in kinds
    assert ("view", "dbo.vw_AccountBalances") in kinds
    assert all(o.dialect == "tsql" for o in objs)


def test_find_oracle_objects():
    objs = find_objects(ORACLE.read_text(encoding="utf-8"))
    assert [o.kind for o in objs] == ["package", "package", "function", "procedure", "trigger", "view",
                                      "procedure", "procedure"]
    assert objs[0].package_body is False and objs[1].package_body is True
    assert all(o.dialect == "oracle" for o in objs)


def test_object_line_numbers_point_at_create():
    text = TSQL.read_text(encoding="utf-8")
    lines = text.splitlines()
    for o in find_objects(text):
        assert "CREATE" in lines[o.line - 1].upper(), o.fqn


@pytest.mark.parametrize(("text", "dialect"), [
    ("CREATE PROCEDURE p @a int AS SELECT @a\nGO", "tsql"),
    ("CREATE OR REPLACE PROCEDURE p(a NUMBER) IS v VARCHAR2(10); BEGIN v := 'x'; END;\n/", "oracle"),
    ("SELECT NVL(a, 0) FROM dual;\n/\n", "oracle"),
    ("SELECT ISNULL(a, 0), GETDATE()\nGO", "tsql"),
])
def test_detect_dialect(text, dialect):
    assert detect_dialect(text) == dialect


@pytest.mark.parametrize(("src", "dialect", "expected"), [
    ("money", "tsql", "numeric(19,4)"),
    ("smallmoney", "tsql", "numeric(10,4)"),
    ("decimal(19,4)", "tsql", "numeric(19,4)"),
    ("nvarchar(max)", "tsql", "text"),
    ("varchar(20)", "tsql", "varchar(20)"),
    ("nchar(3)", "tsql", "char(3)"),
    ("varbinary(max)", "tsql", "bytea"),
    ("datetime", "tsql", "timestamp(3)"),
    ("datetime2(7)", "tsql", "timestamp(6)"),
    ("datetimeoffset(7)", "tsql", "timestamptz(6)"),
    ("uniqueidentifier", "tsql", "uuid"),
    ("bit", "tsql", "boolean"),
    ("tinyint", "tsql", "smallint"),
    ("float", "tsql", "double precision"),
    ("float(24)", "tsql", "real"),
    ("sysname", "tsql", "varchar(128)"),
    ("NUMBER", "oracle", "numeric"),
    ("NUMBER(18,2)", "oracle", "numeric(18,2)"),
    ("NUMBER(*,0)", "oracle", "numeric(38,0)"),
    ("VARCHAR2(30 CHAR)", "oracle", "varchar(30)"),
    ("VARCHAR2", "oracle", "text"),
    ("DATE", "oracle", "timestamp(0)"),
    ("TIMESTAMP(6) WITH TIME ZONE", "oracle", "timestamptz(6)"),
    ("CLOB", "oracle", "text"),
    ("BLOB", "oracle", "bytea"),
    ("PLS_INTEGER", "oracle", "integer"),
    ("SYS_REFCURSOR", "oracle", "refcursor"),
    ("loans.loan_accounts.loan_id%TYPE", "oracle", "loans.loan_accounts.loan_id%type"),
])
def test_map_type(src, dialect, expected):
    assert map_type(src, dialect)[0] == expected


def test_money_type_is_flagged():
    assert map_type("money", "tsql")[1] == ["MC-MONEY-TYPE"]


@pytest.mark.parametrize(("name", "snake"), [
    ("AvailableBalance", "available_balance"), ("TxnId", "txn_id"), ("GLEntries", "gl_entries"),
    ("CVV2", "cvv2"), ("loan_id", "loan_id"), ("IFSC", "ifsc"),
])
def test_to_snake(name, snake):
    assert to_snake(name) == snake


def test_naming():
    n = Naming({"dbo": "core"}, snake_case=True)
    assert n.qualified("dbo", "Accounts") == "core.accounts"
    assert n.ident("User") == '"user"'  # reserved word quoted
    assert Naming.param("@FromAccountId") == "p_from_account_id"
    assert Naming.local("@NewBalance") == "v_new_balance"
    assert Naming().ident("#Work") == "work"
