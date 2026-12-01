"""Driver-neutral value normalisation (shared with db-migration-validator), so a value read
through pyodbc compares equal to the same value read through psycopg or oracledb."""

from __future__ import annotations

import math
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
TS_TOLERANCE = timedelta(milliseconds=1)  # SQL Server DATETIME is accurate to ~3.33 ms


def norm(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, Decimal):
        if v.is_nan():
            return float("nan")
        return int(v) if v == v.to_integral_value() else v.normalize()
    if isinstance(v, float):
        return int(v) if v.is_integer() and abs(v) < 2**53 else v
    if isinstance(v, datetime):
        if v.tzinfo is not None:
            v = v.astimezone(timezone.utc).replace(tzinfo=None)
        return v
    if isinstance(v, (date, time)):
        return v
    if isinstance(v, timedelta):
        return v.total_seconds()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v)
    if isinstance(v, uuid.UUID):
        return str(v).lower()
    if isinstance(v, str):
        s = v.rstrip(" ")
        return s.lower() if _GUID.match(s) else s
    return str(v)


def norm_key(values: tuple[Any, ...]) -> tuple[Any, ...]:
    out = []
    for v in values:
        n = norm(v)
        if isinstance(n, Decimal):
            n = float(n)
        out.append(n)
    return tuple(out)


def equal(a: Any, b: Any, float_tol: float = 1e-6, empty_is_null: bool = False) -> bool:
    a, b = norm(a), norm(b)
    if empty_is_null:
        a = None if a == "" else a
        b = None if b == "" else b
    if a is None or b is None:
        return a is None and b is None
    num = (int, float, Decimal)
    if isinstance(a, num) and isinstance(b, num):
        if isinstance(a, float) or isinstance(b, float):
            fa, fb = float(a), float(b)
            if math.isnan(fa) or math.isnan(fb):
                return math.isnan(fa) and math.isnan(fb)
            return math.isclose(fa, fb, rel_tol=float_tol, abs_tol=float_tol)
        return Decimal(a) == Decimal(b)
    if isinstance(a, datetime) and isinstance(b, datetime):
        return abs(a - b) <= TS_TOLERANCE
    if isinstance(a, datetime) and isinstance(b, date):
        return a.time() == time(0) and a.date() == b
    if isinstance(b, datetime) and isinstance(a, date):
        return b.time() == time(0) and b.date() == a
    if isinstance(a, bytes) and isinstance(b, str) or isinstance(b, bytes) and isinstance(a, str):
        ab = a if isinstance(a, bytes) else b
        s = b if isinstance(a, bytes) else a
        if len(ab) == 16 and _GUID.match(s):
            return str(uuid.UUID(bytes=ab)).lower() == s or str(uuid.UUID(bytes_le=ab)).lower() == s
        return ab.hex() == s.lower()
    if type(a) is not type(b):
        return str(a) == str(b)
    return a == b


def show(v: Any, limit: int = 60) -> str:
    n = norm(v)
    s = "NULL" if n is None else (n.hex() if isinstance(n, bytes) else str(n))
    return s if len(s) <= limit else s[: limit - 1] + "…"
