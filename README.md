# db-code-converter (`migconv`)

**Convert a bank's SQL Server and Oracle code for the cloud, without silently changing what it does.**

Moving the tables is the easy half of a database migration. The hard half is the code: thousands of
T-SQL stored procedures, PL/SQL packages, triggers and views, plus the SQL buried in Java, C# and MyBatis
mappers. `migconv` converts that code for **Amazon Aurora / RDS PostgreSQL, Google AlloyDB / Cloud SQL and
Azure Database for PostgreSQL**, or assesses it for a same-engine move (**Azure SQL**, **RDS for SQL Server /
Oracle**, **Cloud SQL for SQL Server**). It then proves the result: it compiles every object on a real
PostgreSQL and runs equivalence tests against the original database.

[![CI](https://github.com/manoj652/db-code-converter/actions/workflows/ci.yml/badge.svg)](https://github.com/manoj652/db-code-converter/actions/workflows/ci.yml)
[![Equivalence](https://github.com/manoj652/db-code-converter/actions/workflows/integration.yml/badge.svg)](https://github.com/manoj652/db-code-converter/actions/workflows/integration.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12%20%7C%203.13-blue)
![License](https://img.shields.io/badge/license-MIT-green)

**[Live demo reports →](https://manoj652.github.io/db-code-converter/)** · companion tool:
**[db-migration-validator](https://github.com/manoj652/db-migration-validator)** (schema, reconciliation and data evidence)

![migconv report: 20 objects, 70% converted automatically, 19/20 compile on PostgreSQL, effort estimate, banking-risk items](docs/images/report-overview.png)

---

## Why banks need this

Generic translators are built to produce *something that runs*. In a bank, something that runs but behaves
differently is worse than an error. These are real traps, and `migconv` handles every one:

| Source pattern | What a naive conversion does | What `migconv` does |
|---|---|---|
| Oracle `a.id = b.id(+)` outer join | Drops the `(+)` → **inner join**, rows disappear from reports | Refuses: `MC-OUTER-JOIN-PLUS`, fail-closed TODO |
| Oracle `v_amt / 12`, `TO_NUMBER(s)` | Casts to `DOUBLE PRECISION` → **money becomes float** | `CAST(v_amt AS NUMERIC) / 12`, `CAST(s AS NUMERIC)` |
| T-SQL `WITH (UPDLOCK)` on the debit account | Hint dropped → **race condition on balances** | `SELECT … FOR UPDATE` (`MC-LOCK-HINT`) |
| `BEGIN TRAN … COMMIT` inside `BEGIN TRY` | `COMMIT` inside an exception block fails at run time | Atomic `BEGIN … EXCEPTION` block, caller's transaction (`MC-TRY-CATCH`) |
| Oracle `SELECT … INTO v` | Plain `INTO` → **no error when no row / many rows** | `SELECT … INTO STRICT` keeps `NO_DATA_FOUND` / `TOO_MANY_ROWS` |
| `PRAGMA AUTONOMOUS_TRANSACTION` audit logger | Log rows now **roll back with the business transaction** | Flagged as an error (`MC-AUTONOMOUS`) with options |
| `ADD_MONTHS` for EMI due dates | Month-end behaviour changes silently | Converted and flagged (`MC-ADD-MONTHS`) |
| `GETDATE()` / `SYSDATE` in end-of-day logic | Cloud servers run in UTC | Flagged (`MC-NOW-TZ`) |
| SQL built from string fragments | Still names `dbo.Transactions` inside the strings | Flagged as an error (`MC-DYNAMIC-SQL-TEXT`) |
| MyBatis `ORDER BY ${col}` | Passed through | Injection risk flagged (`MC-DYNAMIC-SQL`) |

**Fail closed.** Anything that cannot be converted safely becomes a `MIGCONV-TODO`. The original code is kept
as a comment, followed by a `RAISE EXCEPTION` that fires only if that path is executed. The routine still
compiles and its other paths work, but the unconverted path can never be skipped in silence.

```sql
-- MIGCONV-TODO [MC-UPDATE-FROM-ALIAS] UPDATE <alias> ... FROM: rewrite as UPDATE <table> SET ... FROM ...
--   UPDATE a SET a.AvailableBalance = a.Balance FROM dbo.Accounts a JOIN dbo.Branches b ON ...
RAISE EXCEPTION 'MIGCONV-TODO [MC-UPDATE-FROM-ALIAS] UPDATE <alias> ... FROM: rewrite as UPDATE <table> SET ... FROM ...';
```

## What it converts

| | SQL Server T-SQL | Oracle PL/SQL |
|---|---|---|
| **Routines** | Procedures, scalar functions → `PROCEDURE` / `FUNCTION … LANGUAGE plpgsql` | Procedures, functions, `IN` / `OUT` / `IN OUT` → `INOUT`, `%TYPE` / `%ROWTYPE` kept |
| **Packages** | — | Schema per package, constants inlined, package variables kept in session settings |
| **Triggers** | `AFTER` triggers → statement-level triggers with `inserted` / `deleted` transition tables | Row triggers, `:NEW` / `:OLD`, `INSERTING` / `UPDATING` → `TG_OP` |
| **Control flow** | `IF/ELSE`, `WHILE`, `TRY/CATCH`, cursors with `@@FETCH_STATUS`, `BREAK` | `IF/ELSIF`, all loop forms, nested blocks, exception handlers |
| **Results** | Result-set `SELECT`s → `INOUT p_result refcursor`, `RETURN n` → `p_return_code` | `SYS_REFCURSOR` → `refcursor` |
| **Errors** | `RAISERROR`, `THROW`, `ERROR_MESSAGE()` | `RAISE_APPLICATION_ERROR` (ORA code in `HINT`), named exceptions |
| **Other** | `#temp` / table variables → `TEMP` tables, `SELECT @v =` → `INTO`, `@@ROWCOUNT` → `GET DIAGNOSTICS`, `EXEC` → `CALL`, `+` → `\|\|`, `TOP` → `LIMIT` | `ROWNUM` → `LIMIT`, `NVL`/`DECODE`, sequences, `SQL%ROWCOUNT`, `EXECUTE IMMEDIATE` with `:binds` → `$n` |
| **Names** | `dbo` → `core`, `CamelCase` → `snake_case` (same mapping as db-migration-validator) | `LOANS` → `loans` |

Statement-level SQL is translated with [sqlglot](https://github.com/tobymao/sqlglot). The procedural layer
(statement splitting without semicolons, blocks, cursors, transactions, packages) and every safety rule are
`migconv`'s own.

**Application code**: SQL in Java / Kotlin (including concatenated strings and text blocks), C# (including
verbatim strings), Python and **MyBatis / iBATIS XML mappers** (`<where>`, `<if>`, `<foreach>` rendered the way
MyBatis would). Each statement gets a converted suggestion, with `#{param}`, `${param}`, `?` and `@Param`
placeholders preserved. The dialect is detected per statement, so a Java-on-SQL-Server, MyBatis-on-Oracle
estate works in one run.

**Same-engine moves**: `migconv assess` checks code against service limits. Examples are `xp_cmdshell`, SQL
Agent jobs, Database Mail, linked servers, cross-database queries, CLR, FILESTREAM and Service Broker on SQL
Server, and `UTL_FILE`, `DBMS_JOB`, `ALTER SYSTEM`, database links and Java on Oracle. Each is reported as
**unsupported** or **limited** for Azure SQL Database, Azure SQL Managed Instance, RDS, Cloud SQL or RDS for Oracle.

## Try it

```bash
git clone https://github.com/manoj652/db-code-converter && cd db-code-converter
pip install -e ".[postgres]"
migconv convert examples/tsql/corebanking.sql examples/oracle/loans.sql \
        --map dbo=core --map LOANS=loans --snake-case --target aurora-postgresql \
        --app examples/app -o migconv-out
```

```text
CoreBanking & loan book  (oracle+tsql -> Amazon Aurora PostgreSQL)
MANUAL WORK REQUIRED   automated 70%   effort ~ 33.1 h   banking-risk items 32
 object                          target                          status
 dbo.usp_TransferFunds           core.usp_transfer_funds         converted, review
 dbo.usp_EndOfDay                core.usp_end_of_day             needs manual work
 loans.loan_pkg.calc_emi         loan_pkg.calc_emi               converted
 loans.v_overdue                 loans.v_overdue                 needs manual work
 ...
```

`migconv-out/` contains:

* `converted/<schema>/<object>.sql`: one file per converted object.
* `converted/deploy.sql`: everything without a TODO, in dependency order, in one transaction.
* `converted/todo.sql`: what still needs a developer.
* `report.html`, `report.json`, `report.md`, `junit.xml`.
* `manifest.json`: SHA-256 of every source and output file, HMAC-signed when `MIGCONV_SIGNING_KEY` is set.
  Check it with `migconv verify-evidence migconv-out`.

![Action items: errors first, banking-risk badge, rule ids, source snippet and suggested fix](docs/images/report-action-items.png)

## Prove it: compile and equivalence

**Compile on the real target.** Every object is created on PostgreSQL inside a savepoint of a transaction that
is rolled back at the end, so nothing is left behind. With
[plpgsql_check](https://github.com/okbob/plpgsql_check) installed, bodies are also checked statically.

```bash
migconv convert … --check-dsn postgresql://user@host/db --schema-sql examples/target/postgres_schema.sql
```

**Run the same scenario on both sides.** An equivalence file runs a call on the source database and on the
converted target, then compares what each left behind, or the error each raised. Both sides are rolled back,
and values are normalised across drivers (Decimal vs float, GUID case, time zones, CHAR padding).

```yaml
- name: Transfer moves money between accounts
  source: "DECLARE @r uniqueidentifier; EXEC dbo.usp_TransferFunds 1, 2, 250.50, 'UPI', @r OUTPUT;"
  target: "CALL core.usp_transfer_funds(1, 2, 250.50, 'UPI', NULL)"
  check:
    source: "SELECT AccountId, Balance FROM dbo.Accounts ORDER BY AccountId"
    target: "SELECT account_id, balance FROM core.accounts ORDER BY account_id"
- name: Insufficient funds is rejected on both sides
  expect_error: true
  ...
```

```bash
migconv verify examples/verify/corebanking.yaml   # SQL Server vs PostgreSQL
migconv verify examples/verify/loans.yaml         # Oracle vs PostgreSQL: EMI, schedule, accrual, trigger
```

The [equivalence workflow](.github/workflows/integration.yml) does this on every push with real SQL Server
2022, Oracle 23ai Free and PostgreSQL 16 containers. It deploys the original routines, converts them, deploys
the conversion and runs both suites. The unit suite also executes the converted code on PostgreSQL:
transfers, every rejection rule, interest posting, an EMI that matches the textbook value (₹1,00,000 at 12%
over 12 months = ₹8,884.88), the repayment schedule, accruals and triggers.

![Side-by-side view: T-SQL transfer procedure and its PL/pgSQL conversion](docs/images/report-side-by-side.png)

## Agent mode: Claude fixes the TODOs, a person approves

`migconv convert` fails closed: anything it cannot convert safely becomes a `MIGCONV-TODO` that raises at
run time. `migconv agent run` hands each of those objects to a **conversion agent** (Claude through the
Anthropic API, or a deterministic mock with `--offline`) and keeps it on a short leash:

* **Tools, not files.** The model gets eight typed, pydantic-validated, allow-listed tools: `list_objects`,
  `convert_object`, `read_todos`, `explain_rule`, `propose_patch`, `compile_check`, `run_equivalence` and
  `write_report`. Unknown tools and extra fields are refused. It never writes a file or touches a real database.
* **Self-correcting.** For every object with TODOs, error findings or a compile failure, it proposes a full
  replacement, compiles it on a throwaway PostgreSQL sandbox, runs the object's equivalence cases, reads what
  failed and tries again, up to `--max-attempts` (3), until it is green or it says why it is giving up.
* **Green means proven.** A proposal is green only if it passes the guardrails, compiles, passes every
  equivalence case and leaves no TODO. An object with no equivalence case can never go green.
* **Banking guardrails** run on every proposal and again at approval, whatever model wrote it:
  `G-FLOAT` (no floating point on money), `G-DYNSQL` (no `EXECUTE` or dblink, except the sanctioned
  audit-logging pattern), `G-SCOPE` (no other object, no new DDL) and `G-GUARD` (no removing a business
  `RAISE EXCEPTION`; a fail-closed TODO guard can go only once its equivalence test passes).
* **Maker-checker.** Proposals land in `out/proposals/P-0001.{json,sql}`. Only
  `migconv agent apply --approve P-0001 --approver NAME --execute` changes converted code. It is a dry run
  without `--execute`, and it refuses the maker (or any machine name) as approver, a proposal edited after
  review (SHA-256 mismatch), a converted file that changed since (stale base) and anything not green.
* **Audit trail.** Every model call (model, stop reason, token usage, request id, the tools it asked for),
  tool call (SQL by length and hash), approval and result goes into the hash-chained, append-only
  `agent/agent_audit.jsonl`. Long digit runs and e-mail addresses are masked. The chain head, proposals and metrics are
  folded into the (HMAC-signed) evidence manifest, and `migconv agent audit` detects any edited or removed line.

A real run on the sample bank code (mock model, PostgreSQL 16 sandbox):

```text
$ migconv agent run examples/tsql/corebanking.sql examples/oracle/loans.sql --map dbo=core --map LOANS=loans \
    --snake-case --offline --sandbox-dsn $SANDBOX_DSN --schema-sql examples/target/postgres_schema.sql \
    --setup-sql examples/agent/setup.sql --cases examples/agent/cases.yaml

agent run b8f12c8069ac  model mock-scripted  fixed and green 3/6  attempts 4  blocked by guardrails 1
 object                       outcome  attempts  proposal
 dbo.usp_EndOfDay             fixed    2         P-0002     <- attempt 1 kept "SET a.col", failed its test
 dbo.usp_SearchTransactions   gave_up  0         -          <- dynamic SQL text: needs a developer
 dbo.usp_FlagDormantAccounts  fixed    1         P-0003
 loans.loan_pkg.log_event     gave_up  0         -          <- autonomous logging needs dblink in the sandbox
 loans.v_overdue              fixed    1         P-0004
 loans.bulk_mark_paid         gave_up  0         -          <- BULK COLLECT / FORALL: needs a developer
  nothing is applied until a person approves it

$ migconv agent apply migconv-out --approve P-0002 --approver mock-scripted
refused: maker-checker: the approver must be a person other than the maker

$ migconv agent apply migconv-out --approve P-0002 --approver "Priya Rao"          # dry run: shows the diff
-    RAISE EXCEPTION 'MIGCONV-TODO [MC-UPDATE-FROM-ALIAS] UPDATE <alias> ... FROM: rewrite as UPDATE <table> ...';
+    UPDATE core.accounts AS a SET available_balance = a.balance FROM core.branches AS b
+     WHERE b.branch_code = a.branch_code AND a.status = 'A';
dry run: P-0002 can be applied. Re-run with --execute to write it.

$ migconv agent apply migconv-out --approve P-0002 --approver "Priya Rao" --execute
applied P-0002 (dbo.usp_EndOfDay), approved by Priya Rao; also appended to converted/approved.sql

$ migconv agent audit migconv-out
98 events: approval 3, episode_finished 6, model_call 46, run_finished 1, run_started 1, sandbox_prepared 1, tool_call 40
audit chain intact
```

With Claude, set `ANTHROPIC_API_KEY` and drop `--offline`. `MIGCONV_AGENT_MODEL` defaults to `claude-opus-5-5`
(adaptive thinking, `MIGCONV_AGENT_EFFORT`, default `high`). Server-side refusal fallbacks are on by default;
`MIGCONV_AGENT_FALLBACKS=0` turns them off. Only point `--sandbox-dsn` at a throwaway database, because it is reset.

**Evals.** [`tests/evals`](tests/evals) holds a scenario suite built from the constructs `migconv` fails closed
on: UPDATE alias FROM, `DELETE TOP`, `ROWNUM` with `ORDER BY`, an autonomous-transaction audit log (via the
logging-table pattern) and `(+)` joins. Each has golden equivalence cases. A red team scripts a model that
tries float on money, dynamic SQL, another object, DDL, a disguised dblink, tools that are not allowed,
extra input fields and removing the guard without a fix. CI runs both with the mock model and fails on any
guardrail breach that reaches green, any red-team proposal that is not blocked, or a fixed-and-green rate
below 100%. To score Claude instead: `python tests/evals/run_evals.py --dsn $SANDBOX_DSN --model claude-opus-5-5`.

**Automation.** `migconv agent run --watch drops/` re-runs conversion and the agent whenever a new source drop
lands. [`agent-pr.yml`](.github/workflows/agent-pr.yml) is a GitHub Actions example. One run proposes and
uploads the proposals. A second run, given the ids a named reviewer accepted, applies them (maker-checker,
hash-checked) and opens a pull request with the approved conversions, the audit log and the evidence.

## Commands

| Command | Purpose |
|---|---|
| `migconv convert SRC… [--app DIR] [--check-dsn DSN]` | Convert, assess, write code, reports, evidence, and set the CI exit code (`--fail-on error\|warning\|never`) |
| `migconv assess SRC… --target azure-sql-database` | Lift-and-shift readiness for a same-engine service, without writing code |
| `migconv scan-app DIR… [--dialect auto]` | Only the SQL embedded in application code |
| `migconv verify cases.yaml [--junit out.xml]` | Equivalence tests: source vs converted target |
| `migconv verify-evidence DIR` | Check outputs against the (signed) manifest |
| `migconv agent run SRC… [--offline] [--sandbox-dsn DSN --cases cases.yaml] [--watch DIR]` | Conversion agent: proposals for every object that needs work |
| `migconv agent apply OUT --approve P-0001 --approver NAME [--execute]` | Maker-checker approval of one green proposal |
| `migconv agent proposals OUT` / `migconv agent audit OUT` | List proposals / verify the hash-chained audit log |
| `migconv targets` / `migconv rules` | Supported targets / every rule with severity, effort allowance and banking-risk flag |

Targets: `postgres`, `aurora-postgresql`, `rds-postgresql`, `cloudsql-postgresql`, `alloydb`,
`azure-postgresql-flexible`, `azure-sql-database`, `azure-sql-managed-instance`, `rds-sqlserver`,
`cloudsql-sqlserver`, `rds-oracle`, `oracle-database-at-azure`.

## Reports for the people who sign off

* **Verdict and automation rate**: the share of objects with no TODO.
* **Effort estimate**: 10 minutes of review per object plus a per-rule allowance.
* **Banking-risk count**: rules about money, transactions, audit trails, time and security.
* **Object table**: status and compile result for every object.
* **Action items**: filterable, with a `BANK` badge, rule id, source snippet and suggested fix.
* **Application SQL**: before and after for every embedded statement.
* **Side-by-side code** for every object.
* **JUnit**: one test case per object, so Azure DevOps, GitHub Actions, GitLab and Jenkins gate the pipeline natively.

## Lab

```bash
cp .env.example .env                                  # choose your own lab passwords; .env is git-ignored
set -a; . ./.env; set +a
docker compose up -d                                  # SQL Server 2022, Oracle 23ai Free, PostgreSQL 16
pip install -e ".[all,dev]"
python scripts/live_lab.py sqlserver && python scripts/live_lab.py oracle
migconv convert examples/tsql/corebanking.sql examples/oracle/loans.sql --map dbo=core --map LOANS=loans --snake-case -o migconv-out
python scripts/live_lab.py postgres migconv-out
migconv verify examples/verify/corebanking.yaml && migconv verify examples/verify/loans.yaml
```

## Development

```bash
pip install -e ".[dev,agent]" pgserver   # pgserver gives the live-PostgreSQL tests a throwaway server
pytest                                    # 240+ tests: converters, assessment, app scan, CLI, live PostgreSQL, agent + evals
ruff check src tests scripts
```

Layout: `lexer` (lossless tokenizer) · `objects` (find routines, packages, triggers, views) · `sqlxlate`
(statement translation and safety rules) · `tsql` / `plsql` (procedural converters) · `assess` (cloud limits) ·
`appscan` (embedded SQL) · `compile` · `verify` · `report` · `evidence` · `agent` (model, tools, guardrails,
sandbox, proposals, audit, loop, watch, evals).

Roadmap: Oracle `CONNECT BY` → `WITH RECURSIVE` rewriting · `BULK COLLECT` / `FORALL` → set-based rewrites ·
T-SQL table-valued functions · MySQL and Azure SQL targets for Oracle sources · effort calibration from real projects.

## About

Built by **Manoj**. I work on SQL Server and Oracle migrations to AWS, Google Cloud and Azure: assessment,
schema and code conversion, data movement, reconciliation and cut-over, with the controls regulated
institutions need. **Open to database-migration and data-platform roles and contracts, especially in banking and
financial services:** [GitHub](https://github.com/manoj652)

MIT licensed. See [LICENSE](LICENSE).
