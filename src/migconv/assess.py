"""Cloud-compatibility assessment of database code, per target service.

Same-engine moves (SQL Server -> Azure SQL / RDS / Cloud SQL, Oracle -> RDS for Oracle) keep the
code but hit service limits: no xp_cmdshell, no cross-database queries on Azure SQL Database,
no SQL Agent outside Managed Instance / RDS / Cloud SQL, no ALTER SYSTEM on RDS ... Moves to a
managed PostgreSQL also lose these features entirely and need a replacement service.

The limits below are summarised from each provider's documentation; always confirm against the
current "unsupported features" page of the target service before sign-off.
"""

from __future__ import annotations

import re

from .issues import ConvertedObject

TARGETS: dict[str, dict] = {
    "postgres": {"engine": "postgres", "label": "PostgreSQL (generic)"},
    "aurora-postgresql": {"engine": "postgres", "label": "Amazon Aurora PostgreSQL"},
    "rds-postgresql": {"engine": "postgres", "label": "Amazon RDS for PostgreSQL"},
    "cloudsql-postgresql": {"engine": "postgres", "label": "Google Cloud SQL for PostgreSQL"},
    "alloydb": {"engine": "postgres", "label": "Google Cloud AlloyDB"},
    "azure-postgresql-flexible": {"engine": "postgres", "label": "Azure Database for PostgreSQL Flexible Server"},
    "azure-sql-database": {"engine": "sqlserver", "label": "Azure SQL Database"},
    "azure-sql-managed-instance": {"engine": "sqlserver", "label": "Azure SQL Managed Instance"},
    "rds-sqlserver": {"engine": "sqlserver", "label": "Amazon RDS for SQL Server"},
    "cloudsql-sqlserver": {"engine": "sqlserver", "label": "Google Cloud SQL for SQL Server"},
    "rds-oracle": {"engine": "oracle", "label": "Amazon RDS for Oracle"},
    "oracle-database-at-azure": {"engine": "oracle", "label": "Oracle Database@Azure / @Google Cloud"},
}

# (pattern, feature, {target: "unsupported" | "limited"}, replacement hint)
# Targets not listed for a feature support it. "postgres" covers every managed PostgreSQL target.
_PG = "postgres"
TSQL_FEATURES = [
    (r"\bxp_cmdshell\b", "xp_cmdshell (OS commands)",
     {"azure-sql-database": "unsupported", "azure-sql-managed-instance": "unsupported", "rds-sqlserver": "unsupported",
      "cloudsql-sqlserver": "unsupported", _PG: "unsupported"}, "Move OS work to an application job / cloud function"),
    (r"\bsp_OA(Create|Method|GetProperty)\b", "OLE Automation procedures",
     {"azure-sql-database": "unsupported", "azure-sql-managed-instance": "unsupported", "rds-sqlserver": "unsupported",
      "cloudsql-sqlserver": "unsupported", _PG: "unsupported"}, "Call the component from the application tier"),
    (r"\bmsdb\.dbo\.sp_(add_job|start_job|add_jobstep|add_schedule|update_job)\b", "SQL Server Agent jobs",
     {"azure-sql-database": "unsupported", _PG: "unsupported"},
     "Azure SQL Database: Elastic Jobs; PostgreSQL: pg_cron / cloud scheduler"),
    (r"\bsp_send_dbmail\b", "Database Mail",
     {"azure-sql-database": "unsupported", "cloudsql-sqlserver": "limited", _PG: "unsupported"},
     "Send notifications from the application / a messaging service"),
    (r"\bOPENQUERY\b|\bOPENDATASOURCE\b|\b\w+\.\w+\.\w+\.\w+\b|\bsp_addlinkedserver\b", "Linked servers",
     {"azure-sql-database": "unsupported", "azure-sql-managed-instance": "limited", "rds-sqlserver": "limited",
      "cloudsql-sqlserver": "limited", _PG: "unsupported"}, "postgres_fdw / data integration pipeline"),
    (r"\bOPENROWSET\s*\(\s*BULK\b|\bBULK\s+INSERT\b", "File-based bulk load",
     {"azure-sql-database": "limited", "azure-sql-managed-instance": "limited", "rds-sqlserver": "limited",
      "cloudsql-sqlserver": "limited", _PG: "limited"},
     "Load from object storage (Azure Blob / S3 / GCS) or COPY via the client"),
    (r"\bCREATE\s+ASSEMBLY\b|\bEXTERNAL\s+NAME\b", "CLR assemblies",
     {"azure-sql-database": "unsupported", "azure-sql-managed-instance": "limited", "rds-sqlserver": "unsupported",
      "cloudsql-sqlserver": "unsupported", _PG: "unsupported"}, "Rewrite in T-SQL / PL/pgSQL or the application"),
    (r"\bFILESTREAM\b|\bFILETABLE\b", "FILESTREAM / FileTable",
     {"azure-sql-database": "unsupported", "azure-sql-managed-instance": "unsupported", "rds-sqlserver": "unsupported",
      "cloudsql-sqlserver": "unsupported", _PG: "unsupported"}, "Store documents in object storage"),
    (r"\b(SEND\s+ON\s+CONVERSATION|BEGIN\s+DIALOG|RECEIVE\s+TOP)\b", "Service Broker",
     {"azure-sql-database": "unsupported", "azure-sql-managed-instance": "limited", "cloudsql-sqlserver": "limited",
      _PG: "unsupported"}, "A managed queue (SQS / Service Bus / Pub/Sub)"),
    (r"^\s*USE\s+\[?\w+\]?\s*;?\s*$", "USE <database>",
     {"azure-sql-database": "unsupported", _PG: "unsupported"}, "One database per connection"),
    (r"\b(?!sys\b|INFORMATION_SCHEMA\b)[A-Za-z_]\w*\.(?:dbo|[A-Za-z_]\w*)\.[A-Za-z_]\w*\b(?!\.)",
     "Cross-database (three-part) names",
     {"azure-sql-database": "unsupported"}, "Elastic query, or consolidate the databases"),
]
ORACLE_FEATURES = [
    (r"\bUTL_FILE\b", "UTL_FILE (server file system)",
     {"rds-oracle": "limited", _PG: "unsupported"},
     "RDS: directory objects via rdsadmin; PostgreSQL: object storage (aws_s3 / gcs) from the app"),
    (r"\bDBMS_JOB\b", "DBMS_JOB", {"rds-oracle": "limited", _PG: "unsupported"},
     "DBMS_SCHEDULER on Oracle; pg_cron / cloud scheduler on PostgreSQL"),
    (r"\bDBMS_SCHEDULER\b", "DBMS_SCHEDULER", {_PG: "unsupported"}, "pg_cron / cloud scheduler"),
    (r"\bALTER\s+SYSTEM\b", "ALTER SYSTEM", {"rds-oracle": "unsupported", _PG: "unsupported"},
     "rdsadmin procedures / parameter groups"),
    (r"\bLANGUAGE\s+(JAVA|C)\b|\bCREATE\s+(OR\s+REPLACE\s+)?(AND\s+COMPILE\s+)?JAVA\b", "External / Java procedures",
     {"rds-oracle": "limited", _PG: "unsupported"}, "Rewrite in PL/pgSQL or the application"),
    (r"@\w+\b(?![\w.]*\.(com|net|org)\b)", "Database links",
     {"rds-oracle": "limited", _PG: "unsupported"}, "postgres_fdw / oracle_fdw / integration pipeline"),
    (r"\b(DBA|V\$|GV\$)\w+|\bSYS\.\w+\$", "SYS / DBA dictionary access",
     {"rds-oracle": "limited", _PG: "unsupported"}, "Use ALL_* views / pg_catalog equivalents"),
    (r"\bDBMS_(LOB|SQL|CRYPTO|LOCK|PIPE|ALERT|AQ)\b", "DBMS_* supplied packages",
     {_PG: "unsupported"}, "orafce / pgcrypto / application code"),
]


def _strip_comments(text: str) -> str:
    """Remove comments and blank out string literals (keeps line numbers)."""
    text = re.sub(r"--[^\n]*|/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    return re.sub(r"'(?:[^']|'')*'", "''", text)


def assess_objects(objs: list[ConvertedObject], target: str) -> None:
    key = _PG if TARGETS[target]["engine"] == "postgres" else target
    for o in objs:
        if o.kind == "app-sql":
            continue
        text = _strip_comments(o.source_text)
        features = ORACLE_FEATURES if o.dialect == "oracle" else TSQL_FEATURES
        for pattern, name, limits, hint in features:
            level = limits.get(key)
            if not level:
                continue
            m = re.search(pattern, text, re.I | re.M)
            if not m:
                continue
            line = o.source_line + text[: m.start()].count("\n")
            rule = "MC-CLOUD-UNSUPPORTED" if level == "unsupported" else "MC-CLOUD-LIMITED"
            o.add(rule, f"{name}: {level} on {TARGETS[target]['label']}", line, m.group(0), hint)
