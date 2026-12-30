/**
 * lab-series-utils.ts — pure helpers for the interactive lab trend charts view (Stage 0, frontend only).
 *
 * Planned additive backend API (consumed, not implemented here — backend files are out of scope for Stage 0):
 *
 *   GET /api/lab-series?family_id={number}&patient={urlencoded-string}[&from={YYYY-MM-DD}[&to={YYYY-MM-DD}[&markers={urlencoded comma-separated analyte names}]]]
 *
 *   Headers: Accept: application/json, credentials: same-origin.
 *
 *   200 response contract (documented here so the UI and the future backend stay aligned):
 *   {
 *     "schema_version": 1,            // integer, must be 1
 *     "family_id": 123,               // echoed family id
 *     "patient": "Иванов Александр",   // echoed/resolved patient display name
 *     "generated_at": "2026-12-30T12:00:00Z", // ISO-8601 UTC timestamp
 *     "series": [                     // one entry per analyte that has at least one usable point
 *       {
 *         "name": "Гемоглобин",       // analyte display name (deduplicated, human readable)
 *         "unit": "г/л",              // NORMALISED unit for the whole series (lowercase, whitespace-collapsed)
 *         "kind": "blood" | "urine" | "other" | null, // specimen hint when known
 *         "points": [                 // sorted by date ascending, one per (date, numeric value) — ambiguous same-day duplicates dropped
 *           {
 *             "date": "2026-01-15",   // ISO date YYYY-MM-DD
 *             "value": "135",          // original display value as extracted from the document
 *             "numeric": 135,          // parsed numeric value, null when the value is non-numeric (e.g. "< 5", "neg")
 *             "unit": "г/л",           // normalised unit of this point (matches series.unit)
 *             "source": {              // source document reference used for the point details link
 *               "document_id": 42,
 *               "name": "Анализ крови 15-01-2026.pdf",
 *               "date": "15-01-2026",
 *               "url": "/families/123/documents/42/edit"
 *             },
 *             "page": 2 | null,        // source page when known
 *             "source_line": "Гемоглобин 135 г/л" | null // raw OCR fragment when known
 *           }
 *         ]
 *       }
 *     ],
 *     "limitations": [ "Извлечено из документов; сверяйте с оригиналами." ]
 *   }
 *
 *   Errors (all non-2xx are surfaced by the UI as the error state, message taken from body.detail when JSON):
 *     400 — missing/invalid family_id or patient, bad date or marker filter (JSON {detail: string})
 *     401 — unauthenticated (the SPA session guard handles redirects; the view shows the message until navigation)
 *     403 — not enough rights for the family archive
 *     404 — family or patient not found in this archive
 *     501 — endpoint not implemented yet (Stage 0 backend does not exist; the view renders this as a clear error)
 *
 *   Compatibility rule (enforced client-side regardless of the backend): several selected series may be drawn on a
 *   shared axis only when their normalised units are equal. Otherwise the view keeps a single series and shows an
 *   incompatibility notice asking the user to deselect the conflicting analyte.
 *
 *   Date-range filtering: `from`/`to` are YYYY-MM-DD and are inclusive on both ends; the view also re-applies the same
 *   filter client-side so the chart stays correct even if a backend ignores the hints.
 */

export type LabSeriesKind = 'blood' | 'urine' | 'other' | null;

export interface LabSeriesSource {
  document_id: number;
  name: string;
  date: string;
  url: string;
  page?: number | null;
  source_line?: string | null;
}

export interface LabSeriesPoint {
  date: string;
  value: string;
  numeric: number | null;
  unit: string;
  source: LabSeriesSource | null;
  page?: number | null;
  source_line?: string | null;
}

export interface LabSeries {
  name: string;
  unit: string;
  kind: LabSeriesKind;
  points: LabSeriesPoint[];
}

export interface LabSeriesResponse {
  schema_version: number;
  family_id: number;
  patient: string;
  generated_at: string;
  series: LabSeries[];
  limitations: string[];
}

export interface ParsedQuery {
  familyId: number | null;
  patient: string;
  from: string;
  to: string;
  markers: string[];
}

/** Normalise a unit for comparison: lowercase + collapse whitespace. Empty stays empty. */
export function normalizeUnit(unit: string | null | undefined): string {
  return String(unit ?? '').toLowerCase().replace(/\s+/g, ' ').trim();
}

/** True when two normalised units are non-empty and equal. */
export function unitsCompatible(a: string | null | undefined, b: string | null | undefined): boolean {
  const na = normalizeUnit(a);
  const nb = normalizeUnit(b);
  return na !== '' && nb !== '' && na === nb;
}

export function seriesUnit(series: LabSeries): string {
  return normalizeUnit(series.unit);
}

/** Resolve the shared unit for a set of selected series names (order-preserving against `series`). */
export function selectedUnitsCompatibility(
  seriesList: LabSeries[],
  selectedNames: string[],
): { ok: boolean; unit: string; conflict: string | null } {
  const selected = seriesList.filter((s) => selectedNames.includes(s.name));
  const units = selected.map((s) => normalizeUnit(s.unit)).filter((u) => u !== '');
  if (units.length === 0) return { ok: true, unit: '', conflict: null };
  const first = units[0];
  const differing = units.find((u) => u !== first);
  if (differing) {
    const aName = selected.find((s) => normalizeUnit(s.unit) === first)?.name ?? '';
    const bName = selected.find((s) => normalizeUnit(s.unit) === differing)?.name ?? '';
    return {
      ok: false,
      unit: first,
      conflict: `Единицы измерения различаются: «${aName || first}» — ${first || 'без единицы'}, «${bName || differing}» — ${differing || 'без единицы'}. Показатели с разными единицами нельзя строить на одной шкале.`,
    };
  }
  return { ok: true, unit: first, conflict: null };
}

/** Keep only points inside the inclusive YYYY-MM-DD window. Empty bounds are ignored. */
export function filterPointsByRange(points: LabSeriesPoint[], from: string, to: string): LabSeriesPoint[] {
  const fromOk = isISODate(from) ? from : '';
  const toOk = isISODate(to) ? to : '';
  if (!fromOk && !toOk) return points;
  return points.filter((p) => {
    if (!isISODate(p.date)) return false;
    if (fromOk && p.date < fromOk) return false;
    if (toOk && p.date > toOk) return false;
    return true;
  });
}

export function isISODate(value: string | null | undefined): boolean {
  if (!value) return false;
  return /^\d{4}-\d{2}-\d{2}$/.test(value.trim());
}

/** Trim helper used for marker names from query strings. */
export function cleanMarkerName(name: string | null | undefined): string {
  return String(name ?? '').replace(/\s+/g, ' ').trim();
}

/** Split a comma-separated marker query into clean names (empty entries dropped). */
export function parseMarkerQuery(value: string | null | undefined): string[] {
  if (!value) return [];
  return String(value)
    .split(',')
    .map((part) => cleanMarkerName(part))
    .filter(Boolean);
}

/** Parse the chart query from the current URL search string. */
export function parseLabChartsQuery(search: string): ParsedQuery {
  const params = new URLSearchParams(search.startsWith('?') ? search : '?' + search);
  const familyId = Number(params.get('family_id') || params.get('familyId') || 0);
  return {
    familyId: Number.isInteger(familyId) && familyId > 0 ? familyId : null,
    patient: cleanMarkerName(params.get('patient') ?? ''),
    from: isISODate(params.get('from') ?? '') ? (params.get('from') ?? '').trim() : '',
    to: isISODate(params.get('to') ?? '') ? (params.get('to') ?? '').trim() : '',
    markers: parseMarkerQuery(params.get('markers') ?? params.get('marker') ?? ''),
  };
}

/** Build the query string for the backend (additive hints: from/to/markers are optional). */
export function buildLabSeriesQuery(familyId: number | null, patient: string, from: string, to: string, markers: string[]): string {
  const params = new URLSearchParams();
  if (familyId !== null) params.set('family_id', String(familyId));
  if (patient) params.set('patient', patient);
  if (isISODate(from)) params.set('from', from);
  if (isISODate(to)) params.set('to', to);
  const cleanMarkers = markers.map((m) => cleanMarkerName(m)).filter(Boolean);
  if (cleanMarkers.length) params.set('markers', cleanMarkers.join(','));
  return params.toString();
}

/** Collect distinct normalised units across a series list (non-empty only), in order of appearance. */
export function availableUnits(seriesList: LabSeries[]): string[] {
  const seen = new Set<string>();
  const units: string[] = [];
  for (const s of seriesList) {
    const u = normalizeUnit(s.unit);
    if (u && !seen.has(u)) {
      seen.add(u);
      units.push(u);
    }
  }
  return units;
}

/** Return the subset of selected series whose unit matches `unit`. */
export function seriesForUnit(seriesList: LabSeries[], selectedNames: string[], unit: string): LabSeries[] {
  const target = normalizeUnit(unit);
  return seriesList
    .filter((s) => selectedNames.includes(s.name))
    .filter((s) => normalizeUnit(s.unit) === target)
    .map((s) => ({ ...s, points: [...s.points].sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0)) }));
}

/** Stable numeric id used for DOM keys and aria labels. */
export function pointKey(seriesName: string, point: LabSeriesPoint): string {
  return `${seriesName}::${point.date}::${point.value}`;
}
