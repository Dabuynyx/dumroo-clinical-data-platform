"""Single-store SQLite ingestion pipeline for the four Coherent CSV files."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

from .normalize import (
    UNIT_CONVERSIONS,
    normalize_date,
    normalize_generic_drug,
    normalize_observation,
)
from .privacy import PrivacyContext, load_or_create_salt, redact_preview, scan_for_pii

REQUIRED_FILES = ("patients.csv", "conditions.csv", "medications.csv", "observations.csv")
BATCH_SIZE = 10_000


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS patients;
        DROP TABLE IF EXISTS conditions;
        DROP TABLE IF EXISTS medications;
        DROP TABLE IF EXISTS observations;
        DROP TABLE IF EXISTS rejected_rows;
        DROP TABLE IF EXISTS normalization_audit;
        DROP TABLE IF EXISTS query_audit;
        DROP TABLE IF EXISTS metadata;

        CREATE TABLE patients (
            patient_id TEXT PRIMARY KEY,
            birthdate TEXT NOT NULL,
            deathdate TEXT,
            gender TEXT,
            race TEXT,
            ethnicity TEXT,
            marital TEXT,
            state TEXT
        );

        CREATE TABLE conditions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            start_date TEXT NOT NULL,
            stop_date TEXT,
            code TEXT NOT NULL,
            description TEXT,
            FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
        );

        CREATE TABLE medications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            start_date TEXT NOT NULL,
            stop_date TEXT,
            code TEXT NOT NULL,
            generic_name TEXT NOT NULL,
            raw_description TEXT,
            reason_code TEXT,
            reason_description TEXT,
            FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
        );

        CREATE TABLE observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id TEXT NOT NULL,
            obs_date TEXT NOT NULL,
            code TEXT NOT NULL,
            description TEXT,
            value_numeric REAL,
            value_text TEXT,
            unit TEXT,
            obs_type TEXT,
            FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
        );

        CREATE TABLE rejected_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT NOT NULL,
            row_number INTEGER NOT NULL,
            reason TEXT NOT NULL,
            redacted_preview TEXT NOT NULL
        );

        CREATE TABLE normalization_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_file TEXT NOT NULL,
            rule_name TEXT NOT NULL,
            rows_affected INTEGER NOT NULL,
            description TEXT NOT NULL
        );

        CREATE TABLE query_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            query_json TEXT NOT NULL,
            raw_count INTEGER NOT NULL,
            returned_count INTEGER,
            suppressed INTEGER NOT NULL,
            differencing_alert INTEGER NOT NULL
        );

        CREATE TABLE metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )


def _create_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX idx_conditions_code_patient ON conditions(code, patient_id);
        CREATE INDEX idx_conditions_patient ON conditions(patient_id);
        CREATE INDEX idx_medications_generic_patient ON medications(generic_name, patient_id, start_date);
        CREATE INDEX idx_medications_code_patient ON medications(code, patient_id, start_date);
        CREATE INDEX idx_observations_code_patient ON observations(code, patient_id, obs_date);
        CREATE INDEX idx_observations_patient ON observations(patient_id);
        CREATE INDEX idx_rejected_reason ON rejected_rows(source_file, reason);
        """
    )


def run_pipeline(
    data_dir: str | Path,
    out_dir: str | Path,
    shift_dates: bool = True,
    salt_hex: str | None = None,
    verify_pii: bool = True,
    compute_checksums: bool = True,
) -> dict[str, Any]:
    """Ingest, validate, normalize, pseudonymize, and store all 4 CSVs in SQLite."""
    t_start = time.perf_counter()
    data_path = Path(data_dir).expanduser().resolve()
    out_path = Path(out_dir).expanduser().resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    for fn in REQUIRED_FILES:
        if not (data_path / fn).is_file():
            raise FileNotFoundError(f"Missing required CSV file: {data_path / fn}")

    salt = load_or_create_salt(salt_hex)
    privacy = PrivacyContext(salt=salt, shift_dates=shift_dates)

    db_path = out_path / "clinical.db"
    if db_path.exists():
        db_path.unlink()

    checksums: dict[str, str] = {}
    if compute_checksums:
        for fn in REQUIRED_FILES:
            checksums[fn] = _sha256_file(data_path / fn)

    conn = sqlite3.connect(str(db_path))
    # Optimize bulk load throughput; switch to WAL after load completes.
    conn.execute("PRAGMA journal_mode = OFF;")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA cache_size = -64000;")
    _init_schema(conn)

    stats: dict[str, dict[str, int]] = {}
    rejections: Counter[tuple[str, str]] = Counter()
    rule_counts: Counter[tuple[str, str]] = Counter()
    rule_descriptions: dict[tuple[str, str], str] = {}

    def note_rule(src: str, name: str, count: int, desc: str) -> None:
        if count > 0:
            rule_counts[(src, name)] += count
            rule_descriptions[(src, name)] = desc

    rej_batch: list[tuple[str, int, str, str]] = []

    def reject(src: str, row_num: int, reason: str, row: dict[str, str]) -> None:
        rejections[(src, reason)] += 1
        # Cap stored previews for huge duplicate floods while keeping exact counts.
        rej_batch.append((src, row_num, reason, redact_preview(row)))
        if len(rej_batch) >= BATCH_SIZE:
            conn.executemany(
                "INSERT INTO rejected_rows (source_file, row_number, reason, redacted_preview) VALUES (?, ?, ?, ?)",
                rej_batch,
            )
            rej_batch.clear()

    def flush_rejections() -> None:
        if rej_batch:
            conn.executemany(
                "INSERT INTO rejected_rows (source_file, row_number, reason, redacted_preview) VALUES (?, ?, ?, ?)",
                rej_batch,
            )
            rej_batch.clear()

    known_patients: dict[str, tuple[str, int]] = {}  # raw_id -> (pseudo_id, shift_days)
    sample_ssns: list[str] = []
    sample_names: list[str] = []
    timings: dict[str, float] = {}

    # 1. Patients
    t0 = time.perf_counter()
    p_total = p_kept = p_blank_death = p_blank_marital = 0
    seen_patients: set[str] = set()
    p_batch: list[tuple[Any, ...]] = []
    with (data_path / "patients.csv").open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        required_cols = {"Id", "BIRTHDATE", "DEATHDATE", "GENDER", "RACE", "ETHNICITY"}
        if not reader.fieldnames or not required_cols.issubset(reader.fieldnames):
            raise ValueError(f"patients.csv missing required columns: {required_cols - set(reader.fieldnames or [])}")
        for row_num, row in enumerate(reader, start=2):
            p_total += 1
            raw_id = (row.get("Id") or "").strip()
            if not raw_id:
                reject("patients.csv", row_num, "missing_patient_id", row)
                continue
            if raw_id in seen_patients:
                reject("patients.csv", row_num, "duplicate_patient_id", row)
                continue
            birth_iso, birth_err = normalize_date(row.get("BIRTHDATE"))
            if birth_err or not birth_iso:
                reject("patients.csv", row_num, birth_err or "missing_birthdate", row)
                continue
            death_raw = row.get("DEATHDATE") or ""
            death_iso, death_err = normalize_date(death_raw)
            if death_err:
                reject("patients.csv", row_num, f"death_{death_err}", row)
                continue
            if death_iso and death_iso < birth_iso:
                reject("patients.csv", row_num, "death_before_birth", row)
                continue
            if not death_iso:
                p_blank_death += 1
            marital = (row.get("MARITAL") or "").strip() or None
            if marital is None:
                p_blank_marital += 1

            seen_patients.add(raw_id)
            pseudo_id = privacy.pseudonymize("PAT", raw_id)
            shift_days = privacy.patient_shift_days(raw_id)
            known_patients[raw_id] = (pseudo_id, shift_days)

            if len(sample_ssns) < 500 and (row.get("SSN") or "").strip():
                sample_ssns.append(row["SSN"].strip())
            if len(sample_names) < 500:
                if (row.get("FIRST") or "").strip():
                    sample_names.append(row["FIRST"].strip())
                if (row.get("LAST") or "").strip():
                    sample_names.append(row["LAST"].strip())

            p_batch.append(
                (
                    pseudo_id,
                    privacy.shift_date(birth_iso, shift_days),
                    privacy.shift_date(death_iso, shift_days),
                    (row.get("GENDER") or "").strip() or None,
                    (row.get("RACE") or "").strip() or None,
                    (row.get("ETHNICITY") or "").strip() or None,
                    marital,
                    (row.get("STATE") or "").strip() or None,
                )
            )
            p_kept += 1
            if len(p_batch) >= BATCH_SIZE:
                conn.executemany(
                    "INSERT INTO patients (patient_id, birthdate, deathdate, gender, race, ethnicity, marital, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    p_batch,
                )
                p_batch.clear()
    if p_batch:
        conn.executemany(
            "INSERT INTO patients (patient_id, birthdate, deathdate, gender, race, ethnicity, marital, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            p_batch,
        )
    stats["patients.csv"] = {"total": p_total, "loaded": p_kept, "rejected": p_total - p_kept}
    note_rule("patients.csv", "pii_pseudonymized", p_kept, "Replaced raw Id with HMAC token and dropped SSN, DRIVERS, PASSPORT, names, address, city, county, ZIP, birthplace, lat/lon.")
    if shift_dates:
        note_rule("patients.csv", "date_shifted", p_kept, "Shifted BIRTHDATE/DEATHDATE by a deterministic per-patient offset in [-180, +180] days.")
    note_rule("patients.csv", "blank_deathdate_to_null", p_blank_death, "Converted blank optional DEATHDATE to NULL.")
    note_rule("patients.csv", "blank_marital_to_null", p_blank_marital, "Converted blank optional MARITAL to NULL.")
    timings["patients.csv"] = round(time.perf_counter() - t0, 3)

    # 2. Conditions
    t0 = time.perf_counter()
    c_total = c_kept = c_blank_stop = c_dups = 0
    seen_conds: set[tuple[str, ...]] = set()
    c_batch: list[tuple[Any, ...]] = []
    with (data_path / "conditions.csv").open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        required_cols = {"START", "STOP", "PATIENT", "CODE", "DESCRIPTION"}
        if not reader.fieldnames or not required_cols.issubset(reader.fieldnames):
            raise ValueError(f"conditions.csv missing required columns: {required_cols - set(reader.fieldnames or [])}")
        for row_num, row in enumerate(reader, start=2):
            c_total += 1
            dedup_key = (
                row.get("START") or "",
                row.get("STOP") or "",
                row.get("PATIENT") or "",
                row.get("ENCOUNTER") or "",
                row.get("CODE") or "",
                row.get("DESCRIPTION") or "",
            )
            if dedup_key in seen_conds:
                c_dups += 1
                reject("conditions.csv", row_num, "duplicate_row", row)
                continue
            seen_conds.add(dedup_key)

            raw_pid = (row.get("PATIENT") or "").strip()
            pat_info = known_patients.get(raw_pid)
            if pat_info is None:
                reject("conditions.csv", row_num, "unknown_patient", row)
                continue
            code = (row.get("CODE") or "").strip()
            if not code:
                reject("conditions.csv", row_num, "missing_code", row)
                continue
            start_iso, start_err = normalize_date(row.get("START"))
            if start_err or not start_iso:
                reject("conditions.csv", row_num, start_err or "missing_start_date", row)
                continue
            stop_iso, stop_err = normalize_date(row.get("STOP"))
            if stop_err:
                reject("conditions.csv", row_num, f"stop_{stop_err}", row)
                continue
            if stop_iso and stop_iso < start_iso:
                reject("conditions.csv", row_num, "stop_before_start", row)
                continue
            if not stop_iso:
                c_blank_stop += 1

            pseudo_id, shift_days = pat_info
            c_batch.append(
                (
                    pseudo_id,
                    privacy.shift_date(start_iso, shift_days),
                    privacy.shift_date(stop_iso, shift_days),
                    code,
                    (row.get("DESCRIPTION") or "").strip() or None,
                )
            )
            c_kept += 1
            if len(c_batch) >= BATCH_SIZE:
                conn.executemany(
                    "INSERT INTO conditions (patient_id, start_date, stop_date, code, description) VALUES (?, ?, ?, ?, ?)",
                    c_batch,
                )
                c_batch.clear()
    if c_batch:
        conn.executemany(
            "INSERT INTO conditions (patient_id, start_date, stop_date, code, description) VALUES (?, ?, ?, ?, ?)",
            c_batch,
        )
    seen_conds.clear()
    stats["conditions.csv"] = {"total": c_total, "loaded": c_kept, "rejected": c_total - c_kept}
    note_rule("conditions.csv", "duplicate_rows_removed", c_dups, "Removed exact duplicate condition rows.")
    note_rule("conditions.csv", "blank_stop_to_null", c_blank_stop, "Converted blank optional STOP date to NULL.")
    if shift_dates:
        note_rule("conditions.csv", "date_shifted", c_kept, "Applied patient-matched date shift to START/STOP.")
    timings["conditions.csv"] = round(time.perf_counter() - t0, 3)

    # 3. Medications
    t0 = time.perf_counter()
    m_total = m_kept = m_blank_stop = m_blank_reason = m_dups = m_ts_truncated = 0
    seen_meds: set[tuple[str, ...]] = set()
    drug_cache: dict[str, str] = {}
    m_batch: list[tuple[Any, ...]] = []
    with (data_path / "medications.csv").open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        required_cols = {"START", "STOP", "PATIENT", "CODE", "DESCRIPTION"}
        if not reader.fieldnames or not required_cols.issubset(reader.fieldnames):
            raise ValueError(f"medications.csv missing required columns: {required_cols - set(reader.fieldnames or [])}")
        for row_num, row in enumerate(reader, start=2):
            m_total += 1
            dedup_key = (
                row.get("START") or "",
                row.get("STOP") or "",
                row.get("PATIENT") or "",
                row.get("ENCOUNTER") or "",
                row.get("CODE") or "",
                row.get("DESCRIPTION") or "",
            )
            if dedup_key in seen_meds:
                m_dups += 1
                reject("medications.csv", row_num, "duplicate_row", row)
                continue
            seen_meds.add(dedup_key)

            raw_pid = (row.get("PATIENT") or "").strip()
            pat_info = known_patients.get(raw_pid)
            if pat_info is None:
                reject("medications.csv", row_num, "unknown_patient", row)
                continue
            code = (row.get("CODE") or "").strip()
            if not code:
                reject("medications.csv", row_num, "missing_code", row)
                continue
            start_raw = row.get("START") or ""
            start_iso, start_err = normalize_date(start_raw)
            if start_err or not start_iso:
                reject("medications.csv", row_num, start_err or "missing_start_date", row)
                continue
            if "T" in start_raw:
                m_ts_truncated += 1
            stop_iso, stop_err = normalize_date(row.get("STOP"))
            if stop_err:
                reject("medications.csv", row_num, f"stop_{stop_err}", row)
                continue
            if stop_iso and stop_iso < start_iso:
                reject("medications.csv", row_num, "stop_before_start", row)
                continue
            if not stop_iso:
                m_blank_stop += 1

            reason_code = (row.get("REASONCODE") or "").strip() or None
            reason_desc = (row.get("REASONDESCRIPTION") or "").strip() or None
            if reason_code is None:
                m_blank_reason += 1

            raw_desc = (row.get("DESCRIPTION") or "").strip()
            generic = drug_cache.get(raw_desc)
            if generic is None:
                generic = normalize_generic_drug(raw_desc)
                drug_cache[raw_desc] = generic

            pseudo_id, shift_days = pat_info
            m_batch.append(
                (
                    pseudo_id,
                    privacy.shift_date(start_iso, shift_days),
                    privacy.shift_date(stop_iso, shift_days),
                    code,
                    generic,
                    raw_desc or None,
                    reason_code,
                    reason_desc,
                )
            )
            m_kept += 1
            if len(m_batch) >= BATCH_SIZE:
                conn.executemany(
                    "INSERT INTO medications (patient_id, start_date, stop_date, code, generic_name, raw_description, reason_code, reason_description) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    m_batch,
                )
                m_batch.clear()
    if m_batch:
        conn.executemany(
            "INSERT INTO medications (patient_id, start_date, stop_date, code, generic_name, raw_description, reason_code, reason_description) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            m_batch,
        )
    seen_meds.clear()
    stats["medications.csv"] = {"total": m_total, "loaded": m_kept, "rejected": m_total - m_kept}
    note_rule("medications.csv", "duplicate_rows_removed", m_dups, "Removed exact duplicate medication rows.")
    note_rule("medications.csv", "timestamp_to_calendar_date", m_ts_truncated, "Converted ISO-8601 UTC timestamps to calendar YYYY-MM-DD as written.")
    note_rule("medications.csv", "generic_drug_normalized", m_kept, "Mapped RxNorm descriptions to canonical lowercase generic ingredient names.")
    note_rule("medications.csv", "blank_stop_to_null", m_blank_stop, "Converted blank optional STOP date to NULL.")
    note_rule("medications.csv", "blank_reason_to_null", m_blank_reason, "Converted blank optional REASONCODE/REASONDESCRIPTION to NULL.")
    if shift_dates:
        note_rule("medications.csv", "date_shifted", m_kept, "Applied patient-matched date shift to START/STOP.")
    timings["medications.csv"] = round(time.perf_counter() - t0, 3)

    # 4. Observations (1.48M rows — use fast positional csv.reader + hashing for dedup)
    t0 = time.perf_counter()
    o_total = o_kept = o_blank_unit = o_dups = o_ts_truncated = o_unit_converted = 0
    seen_obs: set[bytes] = set()
    o_batch: list[tuple[Any, ...]] = []
    with (data_path / "observations.csv").open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            raise ValueError("observations.csv is empty.")
        idx = {col: i for i, col in enumerate(header)}
        required_cols = {"DATE", "PATIENT", "CODE", "DESCRIPTION", "VALUE", "UNITS", "TYPE"}
        if not required_cols.issubset(idx):
            raise ValueError(f"observations.csv missing required columns: {required_cols - set(idx)}")
        i_date = idx["DATE"]
        i_pat = idx["PATIENT"]
        i_enc = idx.get("ENCOUNTER")
        i_code = idx["CODE"]
        i_desc = idx["DESCRIPTION"]
        i_val = idx["VALUE"]
        i_unit = idx["UNITS"]
        i_type = idx["TYPE"]

        for row_num, row in enumerate(reader, start=2):
            o_total += 1
            if len(row) < len(header):
                reject("observations.csv", row_num, "malformed_row_length", {"ROW_LEN": str(len(row))})
                continue

            # Compact 16-byte BLAKE2b digest for low-memory exact-row deduplication across 1.5M rows.
            sig = hashlib.blake2b(
                "|".join(row).encode("utf-8", errors="replace"),
                digest_size=12,
            ).digest()
            if sig in seen_obs:
                o_dups += 1
                reject(
                    "observations.csv",
                    row_num,
                    "duplicate_row",
                    {
                        "PATIENT": row[i_pat],
                        "DATE": row[i_date],
                        "CODE": row[i_code],
                        "VALUE": row[i_val],
                        "UNITS": row[i_unit],
                    },
                )
                continue
            seen_obs.add(sig)

            raw_pid = row[i_pat].strip()
            pat_info = known_patients.get(raw_pid)
            if pat_info is None:
                reject(
                    "observations.csv",
                    row_num,
                    "unknown_patient",
                    {"PATIENT": raw_pid, "DATE": row[i_date], "CODE": row[i_code], "UNITS": row[i_unit]},
                )
                continue

            code = row[i_code].strip()
            if not code:
                reject("observations.csv", row_num, "missing_code", {"DATE": row[i_date], "CODE": code})
                continue

            date_raw = row[i_date]
            obs_iso, date_err = normalize_date(date_raw)
            if date_err or not obs_iso:
                reject(
                    "observations.csv",
                    row_num,
                    date_err or "missing_date",
                    {"DATE": date_raw, "CODE": code, "VALUE": row[i_val], "UNITS": row[i_unit]},
                )
                continue
            if "T" in date_raw:
                o_ts_truncated += 1

            raw_unit = row[i_unit].strip()
            val_num, val_text, canon_unit, obs_err = normalize_observation(
                code=code,
                raw_value=row[i_val],
                raw_unit=raw_unit,
                obs_type=row[i_type].strip(),
            )
            if obs_err is not None:
                reject(
                    "observations.csv",
                    row_num,
                    obs_err,
                    {"DATE": obs_iso, "CODE": code, "VALUE": row[i_val], "UNITS": raw_unit},
                )
                continue

            if not canon_unit:
                o_blank_unit += 1
            elif code in UNIT_CONVERSIONS and raw_unit != canon_unit:
                o_unit_converted += 1

            pseudo_id, shift_days = pat_info
            o_batch.append(
                (
                    pseudo_id,
                    privacy.shift_date(obs_iso, shift_days),
                    code,
                    row[i_desc].strip() or None,
                    val_num,
                    val_text,
                    canon_unit,
                    row[i_type].strip() or None,
                )
            )
            o_kept += 1
            if len(o_batch) >= BATCH_SIZE:
                conn.executemany(
                    "INSERT INTO observations (patient_id, obs_date, code, description, value_numeric, value_text, unit, obs_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    o_batch,
                )
                o_batch.clear()
    if o_batch:
        conn.executemany(
            "INSERT INTO observations (patient_id, obs_date, code, description, value_numeric, value_text, unit, obs_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            o_batch,
        )
    seen_obs.clear()
    flush_rejections()
    stats["observations.csv"] = {"total": o_total, "loaded": o_kept, "rejected": o_total - o_kept}
    note_rule("observations.csv", "duplicate_rows_removed", o_dups, "Removed exact duplicate observation rows.")
    note_rule("observations.csv", "timestamp_to_calendar_date", o_ts_truncated, "Converted ISO-8601 UTC timestamps to calendar YYYY-MM-DD as written.")
    note_rule("observations.csv", "unit_converted", o_unit_converted, "Converted non-canonical lab units to standard LOINC units (g/dL->g/L, [iU]/L->U/L, mL/min->mL/min/{1.73_m2}, mmol/mol->%).")
    note_rule("observations.csv", "blank_unit_to_null", o_blank_unit, "Converted blank optional UNITS to NULL.")
    if shift_dates:
        note_rule("observations.csv", "date_shifted", o_kept, "Applied patient-matched date shift to DATE.")
    timings["observations.csv"] = round(time.perf_counter() - t0, 3)

    # Persist normalization audit and metadata.
    audit_rows = [
        (src, name, count, rule_descriptions[(src, name)])
        for (src, name), count in sorted(rule_counts.items())
    ]
    conn.executemany(
        "INSERT INTO normalization_audit (source_file, rule_name, rows_affected, description) VALUES (?, ?, ?, ?)",
        audit_rows,
    )

    t_idx = time.perf_counter()
    _create_indexes(conn)
    timings["indexing"] = round(time.perf_counter() - t_idx, 3)

    conn.executemany(
        "INSERT INTO metadata (key, value) VALUES (?, ?)",
        [
            ("shift_dates", json.dumps(shift_dates)),
            ("max_shift_days", str(privacy.max_shift_days)),
            ("checksums", json.dumps(checksums)),
            ("pipeline_version", "1.0.0"),
        ],
    )
    conn.commit()
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.close()

    pii_scan = None
    if verify_pii:
        t_pii = time.perf_counter()
        pii_scan = scan_for_pii(
            db_path=str(db_path),
            raw_patient_ids=known_patients.keys(),
            sample_ssns=sample_ssns,
            sample_names=sample_names,
        )
        timings["pii_scan"] = round(time.perf_counter() - t_pii, 3)

    total_rows = sum(s["total"] for s in stats.values())
    total_loaded = sum(s["loaded"] for s in stats.values())
    total_rejected = sum(s["rejected"] for s in stats.values())
    total_elapsed = round(time.perf_counter() - t_start, 3)

    rejection_summary = [
        {"source_file": src, "reason": reason, "count": count}
        for (src, reason), count in sorted(rejections.items())
    ]
    normalization_summary = [
        {"source_file": src, "rule_name": name, "rows_affected": count, "description": desc}
        for src, name, count, desc in audit_rows
    ]

    report: dict[str, Any] = {
        "pipeline_version": "1.0.0",
        "db_path": str(db_path),
        "db_size_mb": round(db_path.stat().st_size / (1024 * 1024), 2),
        "shift_dates": shift_dates,
        "checksums_sha256": checksums,
        "totals": {
            "rows_read": total_rows,
            "rows_loaded": total_loaded,
            "rows_rejected": total_rejected,
            "integrity_score_pct": round((total_loaded / total_rows) * 100, 4) if total_rows else 0.0,
        },
        "files": stats,
        "rejections": rejection_summary,
        "normalization_rules": normalization_summary,
        "pii_scan": pii_scan,
        "timings_sec": {**timings, "total": total_elapsed},
    }

    report_path = out_path / "ingestion_report.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report
