import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ChevronRight, FileText, HeartPulse, Search, TriangleAlert, X } from 'lucide-react';
import {
  LabSeries,
  LabSeriesPoint,
  LabSeriesResponse,
  availableUnits,
  buildLabSeriesQuery,
  filterPointsByRange,
  parseLabChartsQuery,
  pointKey,
  selectedUnitsCompatibility,
} from './lab-series-utils';

type LabChartsProps = {
  familyId: number;
  patient: string;
  onNavigate: (url: string) => void;
};

type HoveredPoint = { seriesName: string; point: LabSeriesPoint } | null;

const SERIES_COLORS = ['#2f6fdd', '#d97706', '#16a34a', '#db2777', '#7c3aed', '#0e7490', '#c2410c', '#b45309'] as const;

const DEFAULT_LIMITATIONS = [
  'Сведения извлечены из документов и не являются независимо подтверждённым диагнозом.',
  'Результаты OCR и извлечённые показатели необходимо сверять с оригиналом.',
  'Динамика по нескольким показателям строится только при совпадающих единицах измерения.',
];

function parseDetail(text: string, status: number): string {
  let detail = '';
  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === 'object') {
      if (typeof parsed.detail === 'string' && parsed.detail.trim()) detail = parsed.detail.trim();
      else if (typeof parsed.message === 'string' && parsed.message.trim()) detail = parsed.message.trim();
    }
  } catch {
    detail = String(text).replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
  }
  const statusText = 'HTTP ' + status;
  if (!detail) return 'Не удалось загрузить данные для графика (' + statusText + ').';
  return (detail.length > 420 ? detail.slice(0, 420) + '…' : detail) + ' (' + statusText + ').';
}

function formatDateLabel(value: string): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return value || 'дата не указана';
  const [year, month, day] = value.split('-');
  return day + '.' + month + '.' + year;
}

function formatValue(point: LabSeriesPoint): string {
  if (point.numeric === null || point.numeric === undefined) return (point.value || '—') + ' (не число)';
  return point.value || '—';
}

const chartPadLeft = 54;
const chartPadRight = 16;
const chartPadTop = 16;
const chartPadBottom = 30;
const chartPlotHeightValue = 240;

function chartPlotWidth(width: number): number {
  return Math.max(0, width - chartPadLeft - chartPadRight);
}

function isISOPointDate(value: string | null | undefined): boolean {
  return Boolean(value) && /^\d{4}-\d{2}-\d{2}$/.test(String(value));
}

function normalizeUnitLocal(value: string | null | undefined): string {
  return String(value ?? '').toLowerCase().replace(/\s+/g, ' ').trim();
}

function LabChartsReactView({ familyId, patient, onNavigate }: LabChartsProps) {
  const [payload, setPayload] = useState<LabSeriesResponse | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [selectedNames, setSelectedNames] = useState<string[]>([]);
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [appliedFrom, setAppliedFrom] = useState('');
  const [appliedTo, setAppliedTo] = useState('');
  const [hovered, setHovered] = useState<HoveredPoint>(null);
  const [focusedPoint, setFocusedPoint] = useState<HoveredPoint>(null);
  const chartRef = useRef<HTMLDivElement | null>(null);
  const [chartWidth, setChartWidth] = useState(720);

  const backUrl = useMemo(
    () => '/families/' + familyId + '/patients/' + encodeURIComponent(patient),
    [familyId, patient],
  );

  const load = useCallback(async () => {
    setBusy(true);
    setError('');
    const query = buildLabSeriesQuery(familyId, patient, appliedFrom, appliedTo, []);
    const url = '/api/lab-series' + (query ? '?' + query : '');
    try {
      const response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' }, cache: 'no-store' });
      const text = await response.text();
      if (!response.ok) throw new Error(parseDetail(text, response.status));
      const data = JSON.parse(text) as LabSeriesResponse;
      if (!data || !Array.isArray(data.series)) throw new Error('Некорректный ответ /api/lab-series: нет списка series.');
      setPayload(data);
      const requested = new Set<string>();
      for (const name of parseLabChartsQuery(location.search).markers) {
        const match = (data.series || []).find((s) => s.name === name);
        if (match) requested.add(match.name);
      }
      const initial =
        requested.size > 0
          ? Array.from(requested)
          : data.series && data.series.length > 0
            ? [data.series[0].name]
            : [];
      setSelectedNames(initial);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Не удалось загрузить данные для графика');
      setPayload(null);
    } finally {
      setBusy(false);
    }
  }, [familyId, patient, appliedFrom, appliedTo]);

  useEffect(() => {
    let active = true;
    void load();
    return () => {
      active = false;
    };
  }, [load]);

  useEffect(() => {
    const el = chartRef.current;
    if (!el) return;
    const measure = () => setChartWidth(Math.max(280, Math.round(el.getBoundingClientRect().width)));
    measure();
    const ro = new ResizeObserver(() => measure());
    ro.observe(el);
    return () => ro.disconnect();
  }, [busy]);

  const seriesList = useMemo(() => (payload?.series || []).filter((s) => s && Array.isArray(s.points)), [payload]);

  const filteredSeries = useMemo(
    () => seriesList.map((s) => ({ ...s, points: filterPointsByRange(s.points, appliedFrom, appliedTo) })),
    [seriesList, appliedFrom, appliedTo],
  );

  const selectedSeries = useMemo(
    () => filteredSeries.filter((s) => selectedNames.includes(s.name)),
    [filteredSeries, selectedNames],
  );

  const compatibility = useMemo(
    () => selectedUnitsCompatibility(filteredSeries, selectedNames),
    [filteredSeries, selectedNames],
  );

  const chartableSeries = useMemo(() => {
    if (selectedSeries.length === 0) return [];
    if (compatibility.ok) return selectedSeries;
    // Incompatible multi-selection: keep only the first selected series on the shared axis so units never mix.
    return [selectedSeries[0]];
  }, [selectedSeries, compatibility]);

  const allPoints = useMemo(() => {
    const points: LabSeriesPoint[] = [];
    for (const s of chartableSeries) for (const p of s.points) points.push(p);
    return points;
  }, [chartableSeries]);

  const numericPoints = useMemo(
    () => allPoints.filter((p) => p.numeric !== null && p.numeric !== undefined),
    [allPoints],
  );

  const dateDomain = useMemo(() => {
    const dates = new Set<string>();
    for (const s of chartableSeries) for (const p of s.points) if (isISOPointDate(p.date)) dates.add(p.date);
    return Array.from(dates).sort();
  }, [chartableSeries]);

  const valueDomain = useMemo(() => {
    if (numericPoints.length === 0) return { min: 0, max: 1 };
    const values = numericPoints.map((p) => p.numeric as number);
    const min = Math.min(...values);
    const max = Math.max(...values);
    if (min === max) return { min: min - 1, max: max + 1 };
    const pad = (max - min) * 0.08;
    return { min: min - pad, max: max + pad };
  }, [numericPoints]);

  const unitLabel = useMemo(() => {
    if (compatibility.ok && compatibility.unit) return compatibility.unit;
    const units = new Set<string>();
    for (const s of chartableSeries) {
      const u = normalizeUnitLocal(s.unit);
      if (u) units.add(u);
    }
    return units.size === 1 ? Array.from(units)[0] : '';
  }, [chartableSeries, compatibility]);

  const xScale = useCallback(
    (date: string) => {
      if (dateDomain.length === 0) return chartPadLeft;
      const idx = dateDomain.indexOf(date);
      if (idx === -1) return chartPadLeft;
      return chartPadLeft + (idx / Math.max(1, dateDomain.length - 1)) * chartPlotWidth(chartWidth);
    },
    [dateDomain, chartWidth],
  );

  const yScale = useCallback(
    (value: number) => {
      const { min, max } = valueDomain;
      const range = max - min || 1;
      return chartPadTop + ((max - value) / range) * chartPlotHeightValue;
    },
    [valueDomain],
  );

  const applyRange = () => {
    setAppliedFrom(from);
    setAppliedTo(to);
  };

  const resetRange = () => {
    setFrom('');
    setTo('');
    setAppliedFrom('');
    setAppliedTo('');
    setHovered(null);
    setFocusedPoint(null);
  };

  const toggleMarker = (name: string) => {
    setSelectedNames((current) => {
      if (current.includes(name)) return current.filter((n) => n !== name);
      return [...current, name];
    });
    setHovered(null);
    setFocusedPoint(null);
  };

  const selectOnly = (name: string) => {
    setSelectedNames([name]);
    setHovered(null);
    setFocusedPoint(null);
  };

  const clearSelection = () => {
    setSelectedNames([]);
    setHovered(null);
    setFocusedPoint(null);
  };

  const selectAllCompatible = () => {
    const units = availableUnits(filteredSeries);
    if (units.length === 0) return;
    const counts = new Map<string, number>();
    for (const s of filteredSeries) {
      const u = normalizeUnitLocal(s.unit) || '(без единицы)';
      counts.set(u, (counts.get(u) || 0) + 1);
    }
    let bestUnit = units[0];
    for (const u of units) if ((counts.get(u) || 0) > (counts.get(bestUnit) || 0)) bestUnit = u;
    const names = filteredSeries.filter((s) => normalizeUnitLocal(s.unit) === bestUnit).map((s) => s.name);
    setSelectedNames(names);
    setHovered(null);
    setFocusedPoint(null);
  };

  const focusedOrHovered = hovered || focusedPoint;

  return (
    <div className="lab-charts-screen">
      <header className="lab-charts-header">
        <div>
          <div className="eyebrow">ДИНАМИКА АНАЛИЗОВ</div>
          <h1>{patient || 'Пациент'}</h1>
          <p className="lead">Лабораторные показатели крови и мочи по датам из документов архива.</p>
        </div>
        <button type="button" className="button-link" onClick={() => onNavigate(backUrl)}>
          <ChevronRight size={16} style={{ transform: 'rotate(180deg)' }} /> К карточке пациента
        </button>
      </header>

      {error && (
        <div className="error-banner" role="alert">
          {error}
          <button type="button" onClick={() => void load()}>Повторить</button>
        </div>
      )}

      {!error && compatibility.conflict && (
        <div className="notice-warning lab-charts-notice" role="status">
          <TriangleAlert size={17} />
          <span>
            {compatibility.conflict} Сейчас на общей шкале показан только первый выбранный показатель, пока единицы не совпадут.
          </span>
        </div>
      )}

      <section className="card lab-charts-filters">
        <h2>Фильтры и показатели</h2>
        <div className="lab-charts-range">
          <label htmlFor="lab-charts-from">Период: с</label>
          <input id="lab-charts-from" type="date" value={from} onChange={(e) => setFrom(e.target.value)} />
          <span>по</span>
          <input id="lab-charts-to" type="date" value={to} onChange={(e) => setTo(e.target.value)} />
          <button type="button" onClick={applyRange}>Применить</button>
          <button type="button" className="secondary" onClick={resetRange}>Сбросить</button>
        </div>

        <div className="lab-charts-marker-tools">
          <strong>Показатели ({selectedNames.length} выбрано)</strong>
          <div>
            <button type="button" className="button-link" onClick={selectAllCompatible}>Выбрать совместимые</button>
            <button type="button" className="button-link" onClick={clearSelection}>Очистить</button>
          </div>
        </div>

        {busy && <div className="skeleton"><div /><div /><div /></div>}

        {!busy && filteredSeries.length === 0 && (
          <div className="lab-charts-empty card">
            <Search size={24} />
            <strong>Нет данных для выбранного периода и показателей</strong>
            <p className="muted">Измени период или выбери другой показатель. Кровь и мочу с разными единицами нельзя строить на одной шкале.</p>
          </div>
        )}

        {!busy && filteredSeries.length > 0 && (
          <div className="lab-charts-markers" role="group" aria-label="Выбор лабораторных показателей">
            {filteredSeries.map((s, index) => {
              const unit = normalizeUnitLocal(s.unit) || 'без единицы';
              const isSelected = selectedNames.includes(s.name);
              const incompatible = isSelected && !compatibility.ok && normalizeUnitLocal(s.unit) !== compatibility.unit;
              return (
                <button
                  type="button"
                  key={s.name}
                  className={'lab-charts-marker' + (isSelected ? ' selected' : '') + (incompatible ? ' incompatible' : '')}
                  onClick={() => toggleMarker(s.name)}
                  onContextMenu={(e) => {
                    e.preventDefault();
                    selectOnly(s.name);
                  }}
                  aria-pressed={isSelected}
                  title={
                    incompatible
                      ? 'Единица не совпадает с уже выбранными — на общей шкале этот показатель скрыт, пока единицы не совпадут.'
                      : s.name + ' · ' + unit + ' · ' + s.points.length + (s.points.length === 1 ? ' точка' : ' точек')
                  }
                >
                  <span
                    className="lab-charts-marker-swatch"
                    style={{ background: SERIES_COLORS[index % SERIES_COLORS.length] }}
                    aria-hidden="true"
                  />
                  <span className="lab-charts-marker-copy">
                    <strong>{s.name}</strong>
                    <small>
                      {unit} · {s.points.length} {s.points.length === 1 ? 'точка' : s.points.length > 1 && s.points.length < 5 ? 'точки' : 'точек'}
                      {s.kind ? ` · ${s.kind === 'blood' ? 'кровь' : s.kind === 'urine' ? 'моча' : s.kind}` : ''}
                    </small>
                  </span>
                  {isSelected && <X size={16} className="lab-charts-marker-remove" aria-hidden="true" />}
                </button>
              );
            })}
          </div>
        )}
      </section>

      {!busy && payload && filteredSeries.length > 0 && selectedNames.length === 0 && (
        <div className="lab-charts-empty card">
          <HeartPulse size={24} />
          <strong>Выбери показатель, чтобы построить график</strong>
          <p className="muted">
            Можно выбрать несколько — но только если их единицы измерения совпадают. Клик правой кнопкой оставляет один показатель.
          </p>
        </div>
      )}

      {!busy && chartableSeries.length > 0 && numericPoints.length === 0 && (
        <section className="card lab-charts-chart-card">
          <div className="lab-charts-empty">
            <Search size={24} />
            <strong>Нет числовых значений для построения</strong>
            <p className="muted">Качественные и пороговые результаты нельзя честно отобразить числовой линией. Они сохранены ниже без преобразования.</p>
          </div>
          <details className="lab-charts-table" open>
            <summary>Результаты по датам · {chartableSeries.reduce((count, item) => count + item.points.length, 0)} точек</summary>
            <table>
              <caption className="visually-hidden">Качественные лабораторные показатели по датам</caption>
              <thead><tr><th scope="col">Дата</th><th scope="col">Показатель</th><th scope="col">Значение</th><th scope="col">Единица</th><th scope="col">Источник</th></tr></thead>
              <tbody>
                {chartableSeries.map((s) => s.points.map((p) => (
                  <tr key={pointKey(s.name, p)}>
                    <td>{formatDateLabel(p.date)}</td><th scope="row">{s.name}</th><td>{p.value || '—'}</td>
                    <td>{normalizeUnitLocal(p.unit) || '—'}</td>
                    <td>{p.source ? <button type="button" className="button-link" onClick={() => onNavigate(p.source!.url)}>{p.source.name}</button> : '—'}</td>
                  </tr>
                )))}
              </tbody>
            </table>
          </details>
        </section>
      )}

      {!busy && chartableSeries.length > 0 && numericPoints.length > 0 && (
        <section className="card lab-charts-chart-card">
          <div className="lab-charts-chart-head">
            <h2>График по датам</h2>
            <span className="lab-charts-unit">{unitLabel}</span>
          </div>
          <div ref={chartRef} className="lab-charts-chart-wrap">
            <LabChartSvg
              width={chartWidth}
              series={chartableSeries}
              colors={SERIES_COLORS}
              xScale={xScale}
              yScale={yScale}
              dateDomain={dateDomain}
              unitLabel={unitLabel}
              onHover={setHovered}
              onFocus={setFocusedPoint}
            />
          </div>

          {focusedOrHovered && (
            <div className="lab-charts-point-details" role="region" aria-live="polite">
              <div>
                <strong>{focusedOrHovered.seriesName}</strong>
                <span> · {formatDateLabel(focusedOrHovered.point.date)}</span>
                <span className="lab-charts-point-value"> {formatValue(focusedOrHovered.point)} {unitLabel}</span>
              </div>
              {focusedOrHovered.point.source ? (
                <button
                  type="button"
                  className="button-link lab-charts-source-link"
                  onClick={() => onNavigate(focusedOrHovered.point.source!.url)}
                >
                  <FileText size={15} /> Источник: {focusedOrHovered.point.source.name}
                  {focusedOrHovered.point.source.date ? ' · ' + focusedOrHovered.point.source.date : ''}
                  {focusedOrHovered.point.page ? ' · стр. ' + focusedOrHovered.point.page : ''}
                  <ChevronRight size={15} />
                </button>
              ) : (
                <span className="muted">Источник не указан.</span>
              )}
              {focusedOrHovered.point.source_line && (
                <p className="muted lab-charts-source-line">{focusedOrHovered.point.source_line}</p>
              )}
            </div>
          )}

          <details className="lab-charts-table">
            <summary>Таблица данных (доступная альтернатива графику) · {allPoints.length} точек</summary>
            <table>
              <caption className="visually-hidden">Лабораторные показатели по датам</caption>
              <thead>
                <tr>
                  <th scope="col">Дата</th>
                  <th scope="col">Показатель</th>
                  <th scope="col">Значение</th>
                  <th scope="col">Единица</th>
                  <th scope="col">Источник</th>
                </tr>
              </thead>
              <tbody>
                {chartableSeries.map((s) =>
                  s.points.map((p) => (
                    <tr key={pointKey(s.name, p)}>
                      <td>{formatDateLabel(p.date)}</td>
                      <th scope="row">{s.name}</th>
                      <td>{formatValue(p)}</td>
                      <td>{normalizeUnitLocal(p.unit) || '—'}</td>
                      <td>
                        {p.source ? (
                          <button type="button" className="button-link" onClick={() => onNavigate(p.source!.url)}>
                            {p.source.name}
                          </button>
                        ) : (
                          '—'
                        )}
                      </td>
                    </tr>
                  )),
                )}
              </tbody>
            </table>
          </details>
        </section>
      )}

      {(payload?.limitations?.length ?? 0) > 0 ? (
        <details className="lab-charts-limitations">
          <summary>Ограничения и оговорки</summary>
          <ul>
            {(payload!.limitations || []).map((item, index) => (
              <li key={index}>{item}</li>
            ))}
          </ul>
        </details>
      ) : (
        <details className="lab-charts-limitations">
          <summary>Ограничения и оговорки</summary>
          <ul>{DEFAULT_LIMITATIONS.map((item, index) => <li key={index}>{item}</li>)}</ul>
        </details>
      )}
    </div>
  );
}

type LabChartSvgProps = {
  width: number;
  series: LabSeries[];
  colors: readonly string[];
  xScale: (date: string) => number;
  yScale: (value: number) => number;
  dateDomain: string[];
  unitLabel: string;
  onHover: (value: HoveredPoint) => void;
  onFocus: (value: HoveredPoint) => void;
};

function LabChartSvg({ width, series, colors, xScale, yScale, dateDomain, unitLabel, onHover, onFocus }: LabChartSvgProps) {
  const height = chartPadTop + chartPlotHeightValue + chartPadBottom;

  const xFor = (date: string) => xScale(date);
  const yFor = (value: number) => yScale(value);

  const gridlines = 4;

  return (
    <svg
      className="lab-charts-svg"
      viewBox={'0 0 ' + Math.round(width) + ' ' + height}
      preserveAspectRatio="xMidYMid meet"
      role="img"
      aria-label={
        series.length === 1
          ? 'График динамики показателя «' + series[0].name + '» по датам, единица ' + (unitLabel || 'не указана') + '. Подробные данные в таблице ниже.'
          : 'График динамики ' + series.length + ' показателей по датам на общей шкале (' + series.map((s) => s.name).join(', ') + '). Подробные данные в таблице ниже.'
      }
    >
      <title>Динамика лабораторных показателей</title>
      <desc>Числовые значения выбранных показателей по датам из документов архива. Полные данные приведены в таблице под графиком.</desc>

      <rect x={chartPadLeft} y={chartPadTop} width={chartPlotWidth(width)} height={chartPlotHeightValue} fill="#fbfdff" rx={10} />

      {Array.from({ length: gridlines + 1 }, (_, i) => {
        const y = chartPadTop + (i / gridlines) * chartPlotHeightValue;
        return (
          <line key={'grid-' + i} x1={chartPadLeft} y1={y} x2={width - chartPadRight} y2={y} stroke="#e4eaf2" strokeDasharray="3 4" />
        );
      })}

      {[0, Math.floor(dateDomain.length / 2), dateDomain.length - 1]
        .filter((value, position, arr) => arr.indexOf(value) === position)
        .map((idx) => {
          const date = dateDomain[idx];
          if (!date) return null;
          const x = xFor(date);
          return (
            <text key={'xtick-' + idx} x={x} y={height - 8} textAnchor="middle" fill="#70819b" fontSize={11}>
              {date.slice(8, 10) + '.' + date.slice(5, 7)}
            </text>
          );
        })}

      <text x={chartPadLeft - 8} y={chartPadTop + 12} textAnchor="end" fill="#8a98ad" fontSize={11}>
        {series.length ? unitLabel || normalizeUnitLocal(series[0].unit) || 'значение' : 'значение'}
      </text>

      {series.map((s, sIndex) => {
        const color = colors[sIndex % colors.length];
        const points = (s.points || [])
          .filter((p) => p.numeric !== null && p.numeric !== undefined && isISOPointDate(p.date))
          .sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0));
        const pathD = points
          .map(
            (p, i) =>
              (i === 0 ? 'M' : 'L') +
              ' ' +
              xFor(p.date).toFixed(2) +
              ' ' +
              yFor(p.numeric as number).toFixed(2),
          )
          .join(' ');
        return (
          <g key={'series-' + s.name} className="lab-charts-series" data-series={s.name}>
            {pathD ? <path d={pathD} fill="none" stroke={color} strokeWidth={2.25} strokeLinejoin="round" strokeLinecap="round" /> : null}
            {points.map((p) => {
              const x = xFor(p.date);
              const y = yFor(p.numeric as number);
              return (
                <circle
                  key={pointKey(s.name, p)}
                  cx={x}
                  cy={y}
                  r={4.5}
                  fill={color}
                  stroke="#fff"
                  strokeWidth={1.5}
                  className="lab-charts-point"
                  tabIndex={0}
                  role="button"
                  aria-label={s.name + ', ' + formatDateLabel(p.date) + ': ' + p.value + ' ' + normalizeUnitLocal(p.unit)}
                  onMouseEnter={() => onHover({ seriesName: s.name, point: p })}
                  onMouseLeave={() => onHover(null)}
                  onFocus={() => onFocus({ seriesName: s.name, point: p })}
                  onBlur={() => onFocus(null)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      onFocus({ seriesName: s.name, point: p });
                    }
                  }}
                />
              );
            })}
          </g>
        );
      })}
    </svg>
  );
}

export default LabChartsReactView;
