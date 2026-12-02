# Project brief

The refined requirement this project was built from.

> Build **db-code-converter** (`migconv`), an open-source, production-quality CLI that converts the *code* of
> banks moving from **SQL Server or Oracle** to the cloud, as the companion to db-migration-validator (which
> proves the schema and data).
>
> **Input:** T-SQL and PL/SQL source files (procedures, functions, triggers, views, package specs and bodies),
> optionally the application code that talks to the database (Java, Kotlin, C#, Python, MyBatis / iBATIS XML),
> a target service, and name mappings (schema renames, CamelCase → snake_case) shared with db-migration-validator.
>
> **Targets:** managed PostgreSQL on AWS (Aurora, RDS), Google Cloud (AlloyDB, Cloud SQL) and Azure (Flexible
> Server) with full conversion to PL/pgSQL, plus assessment-only for same-engine moves (Azure SQL Database /
> Managed Instance, RDS for SQL Server / Oracle, Cloud SQL for SQL Server, Oracle Database@Azure).
>
> **Conversion rules:** never change behaviour silently. Constructs that cannot be converted safely (Oracle `(+)`
> joins, `CONNECT BY`, `BULK COLLECT`, `@@ERROR`, `UPDATE alias FROM`, SQL assembled in strings) become
> fail-closed `MIGCONV-TODO` blocks that keep the original code and raise if executed. Banking-specific rules
> cover money never becoming float, row locks (`UPDLOCK` → `FOR UPDATE`), transaction control inside error
> handlers, `SELECT INTO STRICT`, autonomous-transaction audit logging, `ADD_MONTHS` month ends, server time
> zones, `NOLOCK` dirty reads, dynamic-SQL injection and Oracle empty strings.
>
> **Output:** converted code per object plus a dependency-ordered deploy script and a TODO script. Reports:
> HTML (verdict, automation rate, effort estimate, banking-risk count, action items with rule ids, application
> SQL, side-by-side code), JSON, Markdown and JUnit. An evidence manifest with SHA-256 of every source and output
> file, optionally HMAC-signed.
>
> **Proof:** compile every converted object on a real PostgreSQL (savepoints, rolled back; plpgsql_check when
> available) and run YAML equivalence cases that execute the same scenario on the source database and the
> converted target and compare results or errors.
>
> **Agent mode (0.2.0):** a Claude conversion agent works through every object that still needs manual work,
> using typed, allow-listed tools only. It proposes a fix, compiles it on a sandbox, runs the equivalence cases
> and self-corrects until green or out of attempts. Banking guardrails (no float on money, no dynamic SQL, no
> other objects or DDL, no removed fail-closed guards) and maker-checker approval with hash checks keep
> people in control. A hash-chained audit log of every model call, tool call and approval goes into the
> evidence manifest. An eval suite and red team run in CI with a deterministic mock model.
>
> **Engineering bar:** typed Python 3.10+, a lossless tokenizer, unit tests that need no database, tests that
> execute the converted banking code on PostgreSQL, and a GitHub Actions equivalence workflow with SQL Server,
> Oracle and PostgreSQL containers. A Pages demo of the sample reports, and a README a hiring manager in banking
> can evaluate in two minutes.
