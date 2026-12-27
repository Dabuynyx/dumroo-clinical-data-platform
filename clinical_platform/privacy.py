"""Privacy controls: HMAC pseudonymization, date shifting, PII redaction, and leak scanning."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
from datetime import date, timedelta
from typing import Iterable

PII_COLUMNS = frozenset(
    {
        "Id",
        "PATIENT",
        "ENCOUNTER",
        "PAYER",
        "SSN",
        "DRIVERS",
        "PASSPORT",
        "PREFIX",
        "FIRST",
        "LAST",
        "SUFFIX",
        "MAIDEN",
        "ADDRESS",
        "BIRTHPLACE",
        "CITY",
        "COUNTY",
        "ZIP",
        "LAT",
        "LON",
    }
)


def generate_salt() -> bytes:
    """Return a cryptographically random 32-byte salt."""
    return os.urandom(32)


def load_or_create_salt(salt_hex: str | None = None) -> bytes:
    """Decode a hex salt if provided, otherwise generate a fresh random salt."""
    if salt_hex:
        salt = bytes.fromhex(salt_hex)
        if len(salt) < 16:
            raise ValueError("Salt must be at least 16 bytes (32 hex characters).")
        return salt
    return generate_salt()


class PrivacyContext:
    """Per-run pseudonymization and deterministic per-patient date shifting."""

    def __init__(self, salt: bytes, shift_dates: bool = True, max_shift_days: int = 180):
        if len(salt) < 16:
            raise ValueError("Privacy salt must be at least 16 bytes.")
        self.salt = salt
        self.shift_dates = shift_dates
        self.max_shift_days = max_shift_days
        self._id_cache: dict[tuple[str, str], str] = {}
        self._shift_cache: dict[str, int] = {}

    def _digest(self, domain: str, value: str) -> bytes:
        msg = f"{domain}:{value}".encode("utf-8")
        return hmac.new(self.salt, msg, hashlib.sha256).digest()

    def pseudonymize(self, entity_type: str, raw_id: str | None) -> str | None:
        """Return a stable pseudonymous token for a raw identifier within this run."""
        if not raw_id:
            return None
        key = (entity_type, raw_id)
        cached = self._id_cache.get(key)
        if cached is not None:
            return cached
        token = f"{entity_type}-{self._digest(f'id:{entity_type}', raw_id).hex()[:16]}"
        self._id_cache[key] = token
        return token

    def patient_shift_days(self, raw_patient_id: str) -> int:
        """Return a deterministic integer shift in [-max_shift_days, +max_shift_days]."""
        if not self.shift_dates:
            return 0
        cached = self._shift_cache.get(raw_patient_id)
        if cached is not None:
            return cached
        raw_int = int.from_bytes(self._digest("date_shift", raw_patient_id)[:4], "big")
        span = 2 * self.max_shift_days + 1
        shift = (raw_int % span) - self.max_shift_days
        self._shift_cache[raw_patient_id] = shift
        return shift

    def shift_date(self, iso_date: str | None, shift_days: int) -> str | None:
        """Shift a normalized YYYY-MM-DD date string by shift_days."""
        if not iso_date or shift_days == 0:
            return iso_date
        return (date.fromisoformat(iso_date) + timedelta(days=shift_days)).isoformat()


def redact_preview(row: dict[str, str]) -> str:
    """Serialize a CSV row for audit logging with all PII fields redacted."""
    sanitized = {}
    for key, val in row.items():
        if key in PII_COLUMNS:
            sanitized[key] = "[REDACTED]" if val else ""
        else:
            sanitized[key] = val[:80] if isinstance(val, str) else val
    return json.dumps(sanitized, ensure_ascii=True, separators=(",", ":"))


def scan_for_pii(
    db_path: str,
    raw_patient_ids: Iterable[str],
    sample_ssns: Iterable[str],
    sample_names: Iterable[str],
    max_checks_per_category: int = 500,
) -> dict[str, object]:
    """Verify no raw patient IDs, SSNs, or patient names appear in the SQLite database."""
    raw_ids = [v for v in raw_patient_ids if v][:max_checks_per_category]
    ssns = [v for v in sample_ssns if v][:max_checks_per_category]
    # Only check distinctive names (>= 5 chars) to avoid false positives on common substrings.
    names = [v for v in sample_names if v and len(v) >= 5][:max_checks_per_category]

    needles = (
        [("patient_id", v) for v in raw_ids]
        + [("ssn", v) for v in ssns]
        + [("name", v) for v in names]
    )
    needle_set = {v: cat for cat, v in needles}
    leaks: list[dict[str, str]] = []

    conn = sqlite3.connect(db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        # Fast targeted checks on all text-bearing tables.
        for table in tables:
            cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
            text_cols = [
                row[1]
                for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                if "TEXT" in (row[2] or "").upper() or row[2] == ""
            ]
            if not text_cols:
                continue
            for col in text_cols:
                # Exact match check for IDs and SSNs via temp table join would be overkill;
                # query distinct values only for low-cardinality columns or scan rejected_rows.
                if table == "rejected_rows" and col == "redacted_preview":
                    for (val,) in conn.execute(f'SELECT "{col}" FROM "{table}"'):
                        if not val:
                            continue
                        for needle, cat in needle_set.items():
                            if needle in val:
                                leaks.append({"table": table, "column": col, "category": cat})
                                if len(leaks) >= 20:
                                    break
                else:
                    # Check exact equality using chunked IN queries for speed on 1.5M-row tables.
                    probe_vals = list(needle_set.keys())
                    for i in range(0, len(probe_vals), 250):
                        chunk = probe_vals[i : i + 250]
                        placeholders = ",".join("?" for _ in chunk)
                        row = conn.execute(
                            f'SELECT "{col}" FROM "{table}" WHERE "{col}" IN ({placeholders}) LIMIT 1',
                            chunk,
                        ).fetchone()
                        if row is not None:
                            leaks.append(
                                {
                                    "table": table,
                                    "column": col,
                                    "category": needle_set[row[0]],
                                }
                            )
                            if len(leaks) >= 20:
                                break
            if len(leaks) >= 20:
                break
    finally:
        conn.close()

    return {
        "checked_patient_ids": len(raw_ids),
        "checked_ssns": len(ssns),
        "checked_names": len(names),
        "leaks_found": len(leaks),
        "leaks": leaks,
        "status": "PASS" if not leaks else "FAIL",
    }
