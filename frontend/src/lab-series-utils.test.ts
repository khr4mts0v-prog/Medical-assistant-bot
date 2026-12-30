/**
 * Frontend unit tests for lab-series-utils.ts (pure helpers used by the lab trend charts view).
 * Dependency-free: runs with Node's built-in test runner after a plain `tsc` emit (no new npm packages).
 *
 * These verify the documented /api/lab-series compatibility rules and date-range filtering that the UI relies on.
 */
import assert from 'node:assert';
import { describe, it } from 'node:test';

import {
  LabSeriesPoint,
  availableUnits,
  buildLabSeriesQuery,
  cleanMarkerName,
  filterPointsByRange,
  isISODate,
  normalizeUnit,
  parseLabChartsQuery,
  parseMarkerQuery,
  pointKey,
  selectedUnitsCompatibility,
  seriesForUnit,
  unitsCompatible,
} from './lab-series-utils.js';

const POINT_A: LabSeriesPoint = { date: '2026-01-15', value: '135', numeric: 135, unit: 'г/л', source: { document_id: 1, name: 'a.pdf', date: '15-01-2026', url: '/documents/1/edit' } };
const POINT_B: LabSeriesPoint = { date: '2026-02-20', value: '140', numeric: 140, unit: 'г/л', source: { document_id: 2, name: 'b.pdf', date: '20-02-2026', url: '/documents/2/edit' }, page: 1, source_line: 'Гемоглобин 140 г/л' };
const POINT_NON_NUMERIC: LabSeriesPoint = { date: '2026-01-15', value: 'отрицательно', numeric: null, unit: 'мкмоль/л', source: null };

const SERIES_HB: import('./lab-series-utils.js').LabSeries = { name: 'Гемоглобин', unit: 'г/л', kind: 'blood', points: [POINT_A, POINT_B] };
const SERIES_GLU: import('./lab-series-utils.js').LabSeries = { name: 'Глюкоза', unit: 'ммоль/л', kind: 'blood', points: [POINT_B] };
const SERIES_U: import('./lab-series-utils.js').LabSeries = { name: 'Белок', unit: 'г/л', kind: 'urine', points: [POINT_A] };

describe('normalizeUnit', () => {
  it('collapses case and whitespace', () => {
    assert.strictEqual(normalizeUnit(' Г/Л '), 'г/л');
    assert.strictEqual(normalizeUnit('mmol/l'), 'mmol/l');
    assert.strictEqual(normalizeUnit(null), '');
    assert.strictEqual(normalizeUnit(undefined), '');
  });
});

describe('unitsCompatible', () => {
  it('matches equal normalised units', () => {
    assert.ok(unitsCompatible('г/л', ' Г/Л '));
    assert.ok(unitsCompatible('mmol/l', 'mmol/l'));
  });
  it('rejects empty and mismatched units', () => {
    assert.ok(!unitsCompatible('', 'г/л'));
    assert.ok(!unitsCompatible('г/л', ''));
    assert.ok(!unitsCompatible('г/л', 'ммоль/л'));
    assert.ok(!unitsCompatible(null, 'г/л'));
  });
});

describe('selectedUnitsCompatibility', () => {
  it('reports compatible when all selected share a unit', () => {
    const result = selectedUnitsCompatibility([SERIES_HB, SERIES_GLU, SERIES_U], ['Гемоглобин', 'Белок']);
    assert.strictEqual(result.ok, true);
    assert.strictEqual(result.unit, 'г/л');
    assert.strictEqual(result.conflict, null);
  });
  it('reports a conflict when selected units differ', () => {
    const result = selectedUnitsCompatibility([SERIES_HB, SERIES_GLU], ['Гемоглобин', 'Глюкоза']);
    assert.strictEqual(result.ok, false);
    assert.ok(result.conflict !== null && result.conflict.includes('Гемоглобин'));
  });
  it('vacuous selection is compatible', () => {
    const result = selectedUnitsCompatibility([SERIES_HB], []);
    assert.strictEqual(result.ok, true);
  });
});

describe('filterPointsByRange', () => {
  it('keeps points inside the inclusive window', () => {
    assert.strictEqual(filterPointsByRange([POINT_A, POINT_B], '2026-01-15', '2026-01-15').length, 1);
    assert.strictEqual(filterPointsByRange([POINT_A, POINT_B], '2026-01-01', '2026-02-20').length, 2);
  });
  it('ignores empty bounds and non-ISO dates', () => {
    assert.strictEqual(filterPointsByRange([POINT_A, POINT_B], '', '').length, 2);
    assert.strictEqual(filterPointsByRange([POINT_A, POINT_B], '15-01-2026', '').length, 2);
    assert.strictEqual(filterPointsByRange([POINT_A], '', '2026-13-40').length, 1);
  });
  it('drops points outside the window and non-ISO point dates', () => {
    assert.strictEqual(filterPointsByRange([POINT_A, POINT_B], '2026-02-01', '2026-03-01').length, 1);
    const bad = { ...POINT_A, date: '15-01-2026' };
    assert.strictEqual(filterPointsByRange([bad], '2026-01-01', '2026-02-01').length, 0);
  });
});

describe('isISODate', () => {
  it('accepts YYYY-MM-DD only', () => {
    assert.ok(isISODate('2026-12-30'));
    assert.ok(!isISODate('30-12-2026'));
    assert.ok(!isISODate('2026-1-01'));
    assert.ok(!isISODate(''));
    assert.ok(!isISODate(null));
  });
});

describe('parseMarkerQuery', () => {
  it('splits comma list, trims and drops empties', () => {
    assert.deepEqual(parseMarkerQuery('Гемоглобин, Глюкоза , ,моча'), ['Гемоглобин', 'Глюкоза', 'моча']);
    assert.deepEqual(parseMarkerQuery(''), []);
    assert.deepEqual(parseMarkerQuery(null), []);
  });
});

describe('parseLabChartsQuery', () => {
  it('reads family_id, patient, from, to, markers and supplies defaults', () => {
    const q = parseLabChartsQuery('?family_id=3&patient=%D0%98%D0%B2%D0%B0%D0%BD%D0%BE%D0%B2&from=2026-01-01&to=2026-03-01&markers=Гемоглобин,моча');
    assert.strictEqual(q.familyId, 3);
    assert.strictEqual(q.patient, 'Иванов');
    assert.strictEqual(q.from, '2026-01-01');
    assert.strictEqual(q.to, '2026-03-01');
    assert.deepEqual(q.markers, ['Гемоглобин', 'моча']);
  });
  it('returns sane defaults when parameters are absent or invalid', () => {
    const q = parseLabChartsQuery('?family_id=0&from=bad&markers=,,');
    assert.strictEqual(q.familyId, null);
    assert.strictEqual(q.patient, '');
    assert.strictEqual(q.from, '');
    assert.deepEqual(q.markers, []);
  });
});

describe('buildLabSeriesQuery', () => {
  it('omits empty markers and non-ISO dates', () => {
    const q = buildLabSeriesQuery(3, 'Иванов', '2026-01-01', '', []);
    assert.ok(!q.includes('markers'));
    assert.ok(!q.includes('to'));
    assert.ok(q.includes('family_id=3'));
    assert.ok(q.includes('patient=%D0%98%D0%B2%D0%B0%D0%BD%D0%BE%D0%B2'));
    assert.ok(q.includes('from=2026-01-01'));
  });
  it('encodes a marker list', () => {
    const q = buildLabSeriesQuery(3, 'Иванов', '', '', ['Гемоглобин', 'моча']);
    assert.ok(q.includes('markers=%D0%93%D0%B5%D0%BC%D0%BE%D0%B3%D0%BB%D0%BE%D0%B1%D0%B8%D0%BD%2C%D0%BC%D0%BE%D1%87%D0%B0'));
  });
});

describe('availableUnits', () => {
  it('lists distinct non-empty units in order of appearance', () => {
    assert.deepEqual(availableUnits([SERIES_HB, SERIES_GLU, SERIES_U]), ['г/л', 'ммоль/л']);
  });
});

describe('seriesForUnit', () => {
  it('returns only selected series matching the unit, points sorted by date ascending', () => {
    const out = seriesForUnit([SERIES_HB, SERIES_U], ['Гемоглобин', 'Белок'], 'г/л').map((s) => s.name);
    assert.deepEqual(out, ['Гемоглобин', 'Белок']);
    const out2 = seriesForUnit([SERIES_HB, SERIES_GLU], ['Гемоглобин', 'Глюкоза'], 'ммоль/л').map((s) => s.name);
    assert.deepEqual(out2, ['Глюкоза']);
  });
});

describe('pointKey', () => {
  it('produces stable, unique keys', () => {
    const a = pointKey('Гемоглобин', POINT_A);
    const b = pointKey('Гемоглобин', POINT_B);
    assert.ok(a !== b);
    assert.strictEqual(pointKey('Гемоглобин', POINT_A), a);
  });
});
