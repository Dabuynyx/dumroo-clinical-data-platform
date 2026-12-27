"""Normalization and validation rules for dates, generic drug names, and lab units."""

from __future__ import annotations

import math
import re
from datetime import date

MIN_VALID_YEAR = 1900
MAX_VALID_YEAR = 2026

# Canonical date format: YYYY-MM-DD (handles YYYY-MM-DD and ISO timestamps YYYY-MM-DDTHH:MM:SSZ).
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?$")

# Drug normalization patterns.
_BRAND_RE = re.compile(r"\[[^\]]*\]")
_PREFIX_RE = re.compile(
    r"^(?:abuse-deterrent\s+)?(?:\d+(?:\.\d+)?\s*(?:hr|actuat|ml|mg|mcg|unt)\s+)+",
    re.IGNORECASE,
)
_DOSE_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:mg/ml|mg/hr|mg/actuat|unt/ml|mcg/ml|mcg/hr|mg|mcg|ml|g|unt|%|meq|actuat|hr)\b",
    re.IGNORECASE,
)
_FORM_WORDS = frozenset(
    {
        "oral",
        "tablet",
        "tablets",
        "capsule",
        "capsules",
        "extended",
        "delayed",
        "release",
        "injectable",
        "injection",
        "solution",
        "suspension",
        "prefilled",
        "syringe",
        "pen",
        "injector",
        "inhaler",
        "metered",
        "dose",
        "dry",
        "powder",
        "mucosal",
        "spray",
        "transdermal",
        "system",
        "patch",
        "chewable",
        "topical",
        "cream",
        "ointment",
        "gel",
        "liquid",
        "film",
        "coated",
        "vial",
        "cartridge",
        "implant",
        "vaginal",
        "ring",
        "ophthalmic",
        "drops",
        "nasal",
        "sublingual",
        "buccal",
        "rectal",
        "suppository",
        "kit",
        "pack",
        "auto",
        "disintegrating",
        "effervescent",
        "er",
        "xr",
        "sr",
        "hr",
        "24hr",
        "12hr",
        "mg",
        "ml",
        "mcg",
        "unt",
        "actuat",
        "meq",
        "porcine",
        "human",
        "regular",
        "isophane",
        "oysk",
        "abuse-deterrent",
    }
)
_SALT_WORDS = frozenset(
    {
        "hydrochloride",
        "hydrocholoride",  # Typo present in source Synthea dataset (Amiodarone).
        "hcl",
        "hydrobromide",
        "sodium",
        "potassium",
        "calcium",
        "acetate",
        "sulfate",
        "phosphate",
        "tartrate",
        "maleate",
        "fumarate",
        "succinate",
        "citrate",
        "bitartrate",
        "besylate",
        "mesylate",
        "malate",
        "nitrate",
        "gluconate",
        "lactate",
        "chloride",
        "carbonate",
        "benzoate",
        "palmitate",
        "valerate",
        "propionate",
        "dipropionate",
        "acetonide",
        "diacetate",
        "cypionate",
        "enanthate",
        "decanoate",
        "tromethamine",
        "meglumine",
        "medoxomil",
        "olmesartan",
    }
)

# Canonical unit conversions keyed by LOINC code: (from_unit) -> (target_unit, converter_fn).
# Verified directly against multi-unit LOINC codes in coherent-clinical-data-csv.
UNIT_CONVERSIONS: dict[str, dict[str, tuple[str, object]]] = {
    "4548-4": {
        "%": ("%", lambda v: v),
        "mmol/mol": ("%", lambda v: round((v / 10.929) + 2.15, 4)),
    },
    "10834-0": {
        "g/L": ("g/L", lambda v: v),
        "g/dL": ("g/L", lambda v: round(v * 10.0, 4)),
    },
    "6768-6": {
        "U/L": ("U/L", lambda v: v),
        "[iU]/L": ("U/L", lambda v: v),
    },
    "1742-6": {
        "U/L": ("U/L", lambda v: v),
        "[iU]/L": ("U/L", lambda v: v),
    },
    "1920-8": {
        "U/L": ("U/L", lambda v: v),
        "[iU]/L": ("U/L", lambda v: v),
    },
    "33914-3": {
        "mL/min/{1.73_m2}": ("mL/min/{1.73_m2}", lambda v: v),
        "mL/min": ("mL/min/{1.73_m2}", lambda v: v),
    },
}

# LOINC codes that must always carry numeric values and compatible units.
STRICT_NUMERIC_LOINC = frozenset({"4548-4"})


def normalize_date(raw: str | None) -> tuple[str | None, str | None]:
    """Parse a date or ISO timestamp to calendar YYYY-MM-DD as written.

    Returns (normalized_date, error_reason).
    Blank input returns (None, None).
    """
    if raw is None:
        return None, None
    s = raw.strip()
    if not s:
        return None, None
    m = _DATE_RE.match(s)
    if not m:
        return None, "invalid_date_format"
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < MIN_VALID_YEAR or y > MAX_VALID_YEAR:
        return None, "date_out_of_range"
    try:
        parsed = date(y, mo, d)
    except ValueError:
        return None, "impossible_calendar_date"
    return parsed.isoformat(), None


def calendar_age_years(birth_iso: str, event_iso: str) -> int:
    """Compute exact age in completed calendar years on event_iso."""
    b = date.fromisoformat(birth_iso)
    e = date.fromisoformat(event_iso)
    return (e.year - b.year) - ((e.month, e.day) < (b.month, b.day))


def normalize_generic_drug(description: str | None) -> str:
    """Extract canonical lowercase generic ingredient name(s) from an RxNorm description.

    Examples:
        '24 HR Metformin hydrochloride 500 MG Extended Release Oral Tablet' -> 'metformin'
        'Acetaminophen 325 MG / Oxycodone Hydrochloride 5 MG Oral Tablet' -> 'acetaminophen / oxycodone'
        'Carbamazepine[Tegretol]' -> 'carbamazepine'
    """
    if not description:
        return "unknown"
    text = _BRAND_RE.sub(" ", description).lower()
    # Strip trailing/leading dosage prefixes before splitting combination drugs.
    parts = [p.strip() for p in text.split("/")]
    cleaned_parts: list[str] = []
    for part in parts:
        p = _PREFIX_RE.sub(" ", part)
        p = _DOSE_RE.sub(" ", p)
        tokens = re.findall(r"[a-z]+", p)
        kept = [t for t in tokens if t not in _FORM_WORDS and t not in _SALT_WORDS]
        if kept:
            # Preserve ingredient name; collapse duplicates while keeping order.
            deduped = list(dict.fromkeys(kept))
            name = " ".join(deduped)
            if name not in cleaned_parts:
                cleaned_parts.append(name)
    if not cleaned_parts:
        fallback = re.sub(r"\s+", " ", _BRAND_RE.sub(" ", description)).strip().lower()
        return fallback or "unknown"
    return " / ".join(cleaned_parts)


def normalize_observation(
    code: str,
    raw_value: str,
    raw_unit: str,
    obs_type: str,
) -> tuple[float | None, str | None, str | None, str | None]:
    """Validate and normalize an observation's numeric value and unit.

    Returns (numeric_value, text_value, canonical_unit, error_reason).
    If error_reason is not None, the caller must reject the row with that reason.
    """
    unit = (raw_unit or "").strip()
    val_str = (raw_value or "").strip()
    is_numeric = obs_type == "numeric" or code in STRICT_NUMERIC_LOINC

    if not is_numeric:
        return None, (val_str if val_str else None), (unit if unit else None), None

    if not val_str:
        return None, None, None, "missing_numeric_value"

    try:
        num = float(val_str)
    except ValueError:
        return None, None, None, "non_numeric_value"

    if not math.isfinite(num):
        return None, None, None, "non_finite_value"

    if code in UNIT_CONVERSIONS:
        mapping = UNIT_CONVERSIONS[code]
        if not unit:
            return None, None, None, "missing_unit"
        if unit not in mapping:
            return None, None, None, "incompatible_unit"
        canonical_unit, fn = mapping[unit]
        converted = float(fn(num))
        if code == "4548-4" and not (0.0 < converted <= 30.0):
            return None, None, None, "implausible_lab_value"
        return converted, None, canonical_unit, None

    return num, None, (unit if unit else None), None
