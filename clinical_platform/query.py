"""Privacy-preserving aggregate cohort query engine with k=10 suppression and audit logging."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MIN_CELL_SIZE = 10
ALLOWED_OPS = frozenset({">", ">=", "<", "<=", "="})


def research_question_spec() -> dict[str, Any]:
    """Return the declarative specification for the hackathon research question."""
    return {
        "name": "adult_t2d_metformin_elevated_hba1c",
        "diagnosis_code": "44054006",
        "medication_generic": "metformin",
        "min_age_at_first_med": 18,
        "lab_code": "4548-4",
        "lab_op": ">",
        "lab_value": 5.7,
        "lab_after_first_med": True,
    }


def _check_differencing_risk(
    conn: sqlite3.Connection,
    session_id: str,
    raw_count: int,
) -> bool:
    """Detect whether this query differs from a recent query in the same session by 1..9 patients."""
    rows = conn.execute(
        """
        SELECT raw_count FROM query_audit
        WHERE session_id = ?
        ORDER BY id DESC
        LIMIT 25
        """,
        (session_id,),
    ).fetchall()
    for (prev_count,) in rows:
        diff = abs(raw_count - prev_count)
        if 0 < diff < MIN_CELL_SIZE:
            return True
    return False


def execute_cohort_query(
    db_path: str | Path,
    spec: dict[str, Any],
    session_id: str = "default",
) -> dict[str, Any]:
    """Count distinct patients matching a declarative cohort specification.

    Never returns individual patient records or IDs. Suppresses counts below k=10.
    """
    diagnosis_code = (spec.get("diagnosis_code") or "").strip() or None
    medication_generic = (spec.get("medication_generic") or "").strip().lower() or None
    medication_code = (spec.get("medication_code") or "").strip() or None
    min_age = spec.get("min_age_at_first_med")
    lab_code = (spec.get("lab_code") or "").strip() or None
    lab_op = (spec.get("lab_op") or ">").strip()
    lab_value = spec.get("lab_value")
    lab_after_first_med = bool(spec.get("lab_after_first_med", False))

    if not any([diagnosis_code, medication_generic, medication_code, lab_code]):
        raise ValueError("Query must specify at least one of diagnosis_code, medication_generic, medication_code, or lab_code.")
    if lab_code is not None and lab_value is None:
        raise ValueError("lab_value is required when lab_code is specified.")
    if lab_op not in ALLOWED_OPS:
        raise ValueError(f"Unsupported lab_op '{lab_op}'. Allowed: {sorted(ALLOWED_OPS)}")
    if min_age is not None:
        min_age = int(min_age)
        if min_age < 0 or min_age > 130:
            raise ValueError("min_age_at_first_med must be between 0 and 130.")
    if lab_after_first_med and not (medication_generic or medication_code):
        raise ValueError("lab_after_first_med requires medication_generic or medication_code.")

    ctes: list[str] = []
    params: list[Any] = []
    joins: list[str] = []
    wheres: list[str] = []

    if medication_generic or medication_code:
        med_conds = []
        if medication_generic:
            med_conds.append("generic_name = ?")
            params.append(medication_generic)
        if medication_code:
            med_conds.append("code = ?")
            params.append(medication_code)
        ctes.append(
            f"""
            first_med AS (
                SELECT patient_id, MIN(start_date) AS first_med_date
                FROM medications
                WHERE {' AND '.join(med_conds)}
                GROUP BY patient_id
            )
            """
        )
        joins.append("JOIN first_med fm ON fm.patient_id = p.patient_id")

    if min_age is not None:
        if not (medication_generic or medication_code):
            raise ValueError("min_age_at_first_med requires medication_generic or medication_code.")
        # Exact completed calendar-year age:
        # (event_year - birth_year) - (event_mmdd < birth_mmdd) >= min_age
        wheres.append(
            """
            ((CAST(strftime('%Y', fm.first_med_date) AS INTEGER) - CAST(strftime('%Y', p.birthdate) AS INTEGER))
             - (CASE WHEN strftime('%m-%d', fm.first_med_date) < strftime('%m-%d', p.birthdate) THEN 1 ELSE 0 END)) >= ?
            """
        )
        params.append(min_age)

    if diagnosis_code:
        wheres.append(
            "EXISTS (SELECT 1 FROM conditions c WHERE c.patient_id = p.patient_id AND c.code = ?)"
        )
        params.append(diagnosis_code)

    if lab_code:
        lab_clause = [
            "o.patient_id = p.patient_id",
            "o.code = ?",
            f"o.value_numeric {lab_op} ?",
        ]
        params.append(lab_code)
        params.append(float(lab_value))
        if lab_after_first_med:
            lab_clause.append("o.obs_date > fm.first_med_date")
        wheres.append(f"EXISTS (SELECT 1 FROM observations o WHERE {' AND '.join(lab_clause)})")

    with_prefix = f"WITH {', '.join(ctes)}" if ctes else ""
    where_clause = f"WHERE {' AND '.join(wheres)}" if wheres else ""
    sql = f"""
        {with_prefix}
        SELECT COUNT(DISTINCT p.patient_id)
        FROM patients p
        {' '.join(joins)}
        {where_clause}
    """

    conn = sqlite3.connect(str(db_path))
    try:
        raw_count = int(conn.execute(sql, params).fetchone()[0])
        suppressed = raw_count < MIN_CELL_SIZE
        returned_count = None if suppressed else raw_count
        diff_alert = _check_differencing_risk(conn, session_id=session_id, raw_count=raw_count)

        conn.execute(
            """
            INSERT INTO query_audit (session_id, created_at, query_json, raw_count, returned_count, suppressed, differencing_alert)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                datetime.now(timezone.utc).isoformat(),
                json.dumps(spec, sort_keys=True),
                raw_count,
                returned_count,
                1 if suppressed else 0,
                1 if diff_alert else 0,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "query": spec,
        "count": returned_count,
        "suppressed": suppressed,
        "suppression_threshold": MIN_CELL_SIZE,
        "differencing_alert": diff_alert,
        "message": (
            f"Count suppressed: fewer than {MIN_CELL_SIZE} patients match this query."
            if suppressed
            else "Aggregate count returned without individual records."
        ),
    }


def get_database_stats(db_path: str | Path) -> dict[str, Any]:
    """Return non-identifying aggregate database statistics and audit summaries."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("patients", "conditions", "medications", "observations", "rejected_rows", "query_audit")
        }
        rej = [
            {"source_file": r[0], "reason": r[1], "count": r[2]}
            for r in conn.execute(
                "SELECT source_file, reason, COUNT(*) FROM rejected_rows GROUP BY source_file, reason ORDER BY source_file, reason"
            ).fetchall()
        ]
        norm = [
            {"source_file": r[0], "rule_name": r[1], "rows_affected": r[2], "description": r[3]}
            for r in conn.execute(
                "SELECT source_file, rule_name, rows_affected, description FROM normalization_audit ORDER BY source_file, rule_name"
            ).fetchall()
        ]
        meta = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
    finally:
        conn.close()
    return {
        "table_counts": tables,
        "rejections": rej,
        "normalization_rules": norm,
        "shift_dates": json.loads(meta.get("shift_dates", "false")),
        "pipeline_version": meta.get("pipeline_version", "unknown"),
    }
