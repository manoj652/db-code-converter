# db-code-converter (`migconv`)

Convert SQL Server T-SQL and Oracle PL/SQL (plus SQL embedded in Java, C# and MyBatis) for AWS, Google Cloud and Azure targets, built for bank migration programmes.

- Fail-closed conversion: anything not converted safely becomes a `MIGCONV-TODO` that raises if executed.
- Banking risk rules: money as float, lost row locks, transaction control, autonomous transactions, time zones, dynamic SQL.
- Compile check on a real PostgreSQL, equivalence tests, HTML/JSON/Markdown/JUnit reports and a signed evidence manifest.
- Companion to [db-migration-validator](https://github.com/manoj652/db-migration-validator).

```bash
pip install -e ".[dev]"
migconv convert examples/tsql/corebanking.sql examples/oracle/loans.sql --map dbo=core --map LOANS=loans --snake-case --app examples/app -o out
```

MIT licensed.
