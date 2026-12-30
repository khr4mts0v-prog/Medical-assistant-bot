"""Stage 0 lab analyte normalization and chart-friendly series builder.

Reads the already-extracted, encrypted ``docs.analysis.lab_results`` payloads
(via ``database.search`` rows) and builds per-analyte time series for charts.

Conservative by construction:

* Analyte aliases merge only when explicitly listed in ``ANALYTE_REGISTRY`` and
  proven unique across the registry at import time. Unregistered or ambiguous
  names are never merged: each distinct spelling becomes its own series key.
* Unit conversions apply only the explicit, safe factors below (power-of-ten
  metric scaling within the same quantity kind). Unknown units are never
  converted or merged into a canonical unit; they stay a separate series.
* No reference ranges are invented and none are emitted.
* Qualitative and censored results are retained for the accessible data table;
  only numeric values are plotted. Rows without a marker name or value are dropped.
"""
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

# ---------------------------------------------------------------------------
# Analyte registry: canonical key -> {display, aliases, canonical_unit, units}
# ---------------------------------------------------------------------------
# ``units`` maps a normalized unit spelling to an explicit multiplicative factor
# that converts a value expressed in that unit to the canonical unit. Only
# power-of-ten metric scaling within the same quantity kind is allowed here.
# A unit absent from this map is treated as unknown for that analyte: it is kept
# verbatim as its own series and is never converted or merged.
ANALYTE_REGISTRY: dict[str, dict[str, Any]] = {
    "hemoglobin": {
        "display": "Гемоглобин",
        "aliases": ["гемоглобин", "гемоглобин крови", "hemoglobin", "hb", "hgb"],
        "canonical_unit": "g/L",
        "units": {
            "g/l": 1.0,
            "г/л": 1.0,
            "g/dl": 10.0,
            "г/дл": 10.0,
            "mg/l": 0.001,
            "мг/л": 0.001,
            "mg/dl": 0.01,
            "мг/дл": 0.01,
        },
    },
    "ferritin": {
        "display": "Ферритин",
        "aliases": ["ферритин", "ferritin"],
        "canonical_unit": "мкг/л",
        "units": {
            "мкг/л": 1.0,
            "ug/l": 1.0,
            "µg/l": 1.0,
            "ng/ml": 1.0,
            "нг/мл": 1.0,
            "mg/l": 1000.0,
            "мг/л": 1000.0,
        },
    },
    "glucose": {
        "display": "Глюкоза",
        "aliases": ["глюкоза", "глюкоза крови", "glucose"],
        "canonical_unit": "mmol/L",
        "units": {
            "mmol/l": 1.0,
            "ммоль/л": 1.0,
            "mol/l": 1000.0,
            "моль/л": 1000.0,
        },
    },
    "alt": {
        "display": "АЛТ",
        "aliases": ["алт", "alt", "аланинаминотрансфераза"],
        "canonical_unit": "U/L",
        "units": {"u/l": 1.0, "ед/л": 1.0, "е/л": 1.0, "iu/l": 1.0},
    },
    "ast": {
        "display": "АСТ",
        "aliases": ["аст", "ast", "аспартатаминотрансфераза"],
        "canonical_unit": "U/L",
        "units": {"u/l": 1.0, "ед/л": 1.0, "е/л": 1.0, "iu/l": 1.0},
    },
    "tsh": {
        "display": "ТТГ",
        "aliases": ["ттг", "tsh", "тиреотропный гормон"],
        "canonical_unit": "mIU/L",
        "units": {"miu/l": 1.0, "ммме/л": 1.0, "мме/л": 1.0},
    },
    "creatinine": {
        "display": "Креатинин",
        "aliases": ["креатинин", "creatinine"],
        "canonical_unit": "мкмоль/л",
        "units": {"мкмоль/л": 1.0, "umol/l": 1.0, "µmol/l": 1.0},
    },
}


def _norm_key(value: Any) -> str:
    text = str(value or "").strip().casefold().replace("ё", "е")
    return " ".join(re.sub(r"[^0-9a-zа-яё]+", " ", text).split())


def _norm_text(value: Any, limit: int = 160) -> str:
    return " ".join(str(value or "").split())[:limit]


def _norm_unit_key(value: Any) -> str:
    return " ".join(_norm_text(value).casefold().split())


def _numeric_value(value: Any):
    text = str(value or "").strip().replace(" ", "").replace(",", ".")
    if not text or text.startswith(("<", ">", "≤", "≥")):
        return None
    if not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _date_key(value: Any):
    text = str(value or "").strip()
    if not text:
        return date.min
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y.%m.%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            pass
    return date.min


def _source_ref(row: dict) -> dict:
    doc_id = row.get("id")
    try:
        doc_id = int(doc_id) if doc_id is not None else 0
    except (TypeError, ValueError):
        doc_id = 0
    return {
        "document_id": doc_id,
        "name": _norm_text(row.get("name") or "Документ без названия", 255),
        "date": _norm_text(row.get("date"), 40) or None,
        "kind": _norm_text(row.get("kind") or "не определён", 100),
    }


def _build_alias_map(registry):
    alias_map = {}
    for key, entry in registry.items():
        for alias in entry["aliases"]:
            norm = _norm_key(alias)
            if norm in alias_map and alias_map[norm] != key:
                raise RuntimeError(
                    "Ambiguous analyte alias %r maps to both %r and %r; refusing to merge."
                    % (alias, alias_map[norm], key)
                )
            alias_map[norm] = key
    return alias_map


# Ambiguous aliases must never silently pick one canonical analyte. Build the
# alias map once and refuse to import if any alias maps to more than one key.
_ALIAS_MAP: dict[str, str] = _build_alias_map(ANALYTE_REGISTRY)


def _resolve_analyte(name: str):
    if not name or not name.strip():
        return None, None, False
    key = _norm_key(name)
    if not key:
        return None, None, False
    canonical = _ALIAS_MAP.get(key)
    if canonical:
        return canonical, ANALYTE_REGISTRY[canonical]["display"], True
    return key, _norm_text(name), False


def _convert(analyte_key: str, unit: str, numeric: Decimal):
    """Return (effective_unit, converted_float) for known units, else (raw_unit, None)."""
    if not unit:
        return unit, None
    entry = ANALYTE_REGISTRY.get(analyte_key)
    if entry is None:
        return unit, None
    factor = entry["units"].get(_norm_unit_key(unit))
    if factor is None:
        return unit, None
    return entry["canonical_unit"], float(numeric) * factor


def _analyte_matches(group: dict, analyte_filter: str) -> bool:
    if _norm_key(group["analyte"]) == analyte_filter:
        return True
    if _norm_key(group["analyte_display"]) == analyte_filter:
        return True
    entry = ANALYTE_REGISTRY.get(group["analyte"])
    if entry:
        for alias in entry["aliases"]:
            if _norm_key(alias) == analyte_filter:
                return True
    return False


def build_lab_series(rows, analyte: str | None = None, unit: str | None = None):
    """Build chart-friendly per-analyte series from document rows.

    ``rows`` are ``database.search`` results: each row carries an ``analysis``
    dict whose ``lab_results`` list holds {name, value, unit, date, source, page}.
    The document date is the source date; the per-item date is a fallback.
    """
    analyte_filter = _norm_key(analyte) if analyte else None
    unit_filter = _norm_unit_key(unit) if unit else None

    groups: dict[tuple[str, str], dict] = {}
    for row in rows or []:
        analysis = row.get("analysis") or {}
        source = _source_ref(row)
        source_date = source.get("date")
        for item in analysis.get("lab_results") or []:
            name = _norm_text(item.get("name"))
            value_text = _norm_text(item.get("value"))
            unit_text = _norm_text(item.get("unit")) or None
            numeric = _numeric_value(value_text)
            if not name or not value_text:
                # Rows without an analyte or a value cannot be displayed safely.
                continue
            analyte_key, display, registered = _resolve_analyte(name)
            if analyte_key is None:
                continue
            if numeric is not None:
                effective_unit, converted = _convert(analyte_key, unit_text, numeric)
                numeric_float = converted if converted is not None else float(numeric)
            else:
                # Keep qualitative values and censored values (<5, >100) out of
                # numeric plotting while preserving their exact source text.
                effective_unit, numeric_float = unit_text, None
            day = _date_key(source_date or item.get("date"))
            entry = {
                "date": source_date or _norm_text(item.get("date")) or None,
                "value": value_text,
                "numeric": numeric_float,
                "raw_unit": unit_text,
                "unit": effective_unit,
                "source": source,
                "document_id": source["document_id"],
                "page": item.get("page"),
                "source_line": _norm_text(item.get("source"), 350) or None,
                "duplicate": False,
                "_day": day,
            }
            group_key = (analyte_key, effective_unit or "")
            group = groups.get(group_key)
            if group is None:
                group = {
                    "analyte": analyte_key,
                    "analyte_display": display or analyte_key,
                    "unit": effective_unit,
                    "registry": registered,
                    "series": [],
                }
                groups[group_key] = group
                group["_seen"] = set()
            seen = group["_seen"]
            dup_sig = (entry["_day"], entry["numeric"], entry["value"], entry["unit"])
            if dup_sig in seen:
                entry["duplicate"] = True
            seen.add(dup_sig)
            group["series"].append(entry)

    result = []
    for group in groups.values():
        seen = group.pop("_seen", set())
        series = sorted(group["series"], key=lambda e: (e["_day"], e["document_id"], e["numeric"]))
        for e in series:
            e.pop("_day", None)
        if analyte_filter and not _analyte_matches(group, analyte_filter):
            continue
        if unit_filter and _norm_unit_key(group.get("unit") or "") != unit_filter:
            continue
        group["series"] = series
        result.append(group)

    result.sort(key=lambda g: (g["analyte_display"].casefold(), g["unit"] or ""))
    return result


def list_analytes(rows):
    """Return distinct canonical analyte keys that yield numeric series in ``rows``."""
    return sorted({g["analyte"] for g in build_lab_series(rows) if g.get("series")})
