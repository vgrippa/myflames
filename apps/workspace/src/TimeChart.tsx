// Time-series line chart for Workload > OS and eBPF live trend cards.
// Uses SVG and workspace theme tokens only, pairs colors with line dash
// patterns and text labels (never color alone), leaves gaps for null values
// (never zero, never bridged), bucket-downsamples to <= 300 drawn points while
// keeping min/max peaks, offers hover + keyboard sample inspection (live region
// updated on key moves only), a "Show as table" disclosure, an info popover
// "How to read it", and fixed plot geometry so arriving points cause zero
// layout shift.
import { useMemo, useRef, useState, type KeyboardEvent, type MouseEvent, type ReactNode } from "react";
import { downsampleSeries, formatClockDuration, type SamplePoint } from "./collectState";
import { Disclosure, InfoPopover } from "./kit";

export type TimeSeries = {
  id: string;
  label: string;
  values: (number | null)[];
  styleIndex?: number;
  dash?: string;
};

type SeriesStyle = { stroke: string; dash?: string };

// All strokes use existing workspace theme tokens defined for light and dark.
const SERIES_STYLES: readonly SeriesStyle[] = [
  { stroke: "var(--accent)" },
  { stroke: "var(--warn)", dash: "6 3" },
  { stroke: "var(--danger)", dash: "2 2.5" },
  { stroke: "var(--ok)", dash: "7 2.5 2 2.5" },
  { stroke: "var(--env-prod)", dash: "10 3" },
  { stroke: "var(--env-dev)", dash: "3 3" },
];

const SVG_W = 480;
const SVG_H = 164;
/** The least room left of the plot; wider tick labels get more. */
const PAD_L = 56;
const TICK_CHAR_W = 7.2;
const PAD_R = 14;
const PAD_T = 14;
const PAD_B = 28;
const PLOT_H = SVG_H - PAD_T - PAD_B;

function niceCeiling(rawMax: number, floorMax = 1): number {
  const target = Math.max(floorMax, rawMax);
  if (!Number.isFinite(target) || target <= 0) return floorMax;
  const exp = Math.floor(Math.log10(target));
  const base = 10 ** exp;
  const frac = target / base;
  const step = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 2.5 ? 2.5 : frac <= 5 ? 5 : 10;
  return step * base;
}

/** Byte axes end on a binary step, so the middle tick is round too (1 GiB, 512 MiB, 0 B). */
function byteCeiling(rawMax: number): number {
  if (!Number.isFinite(rawMax) || rawMax <= 1024) return 1024;
  const step = 2 ** Math.ceil(Math.log2(rawMax));
  return rawMax <= step * 0.75 ? step * 0.75 : step;
}

function seriesSegments(points: readonly SamplePoint[]): { lines: SamplePoint[][]; singles: SamplePoint[] } {
  const lines: SamplePoint[][] = [];
  const singles: SamplePoint[] = [];
  let run: SamplePoint[] = [];
  const flush = () => {
    if (run.length >= 2) lines.push(run);
    else if (run.length === 1) singles.push(run[0]);
    run = [];
  };
  for (const p of points) {
    if (p.y === null || !Number.isFinite(p.y)) flush();
    else run.push(p);
  }
  flush();
  return { lines, singles };
}

export function TimeChart({
  id,
  title,
  times,
  series,
  formatValue,
  formatTick,
  direction,
  help,
  yAxisLabel,
  yCeilingHint,
  byteAxis = false,
  summarySeriesIndex = 0,
  note,
  emptyText = "Waiting for the first sample...",
}: {
  id: string;
  title: string;
  times: readonly number[];
  series: readonly TimeSeries[];
  formatValue: (value: number) => string;
  formatTick?: (value: number) => string;
  direction: string;
  help: ReactNode;
  yAxisLabel: string;
  /** Optional ceiling cap hint (for example 100 for percentage charts). */
  yCeilingHint?: number;
  /** The values are bytes: end the axis on a binary step. */
  byteAxis?: boolean;
  summarySeriesIndex?: number;
  emptyText?: string;
  note?: string;
}) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const [keyIndex, setKeyIndex] = useState<number | null>(null);
  const [announcement, setAnnouncement] = useState("");
  const tickFormat = formatTick || formatValue;

  const count = times.length;
  const safeIndex = (idx: number | null) => (idx !== null && idx >= 0 && idx < count ? idx : null);
  const activeIndex = safeIndex(hoverIndex) ?? safeIndex(keyIndex);

  const computed = useMemo(() => {
    let maxVal = 0;
    let hasValue = false;
    const prepared = series.map((s) => {
      const raw: SamplePoint[] = times.map((t, i) => {
        const v = i < s.values.length ? s.values[i] : null;
        const finite = typeof v === "number" && Number.isFinite(v) ? v : null;
        if (finite !== null) {
          hasValue = true;
          if (finite > maxVal) maxVal = finite;
        }
        return { x: t, y: finite, index: i };
      });
      const sampled = downsampleSeries(raw, 300);
      return { series: s, sampled, segments: seriesSegments(sampled) };
    });

    const ceil = byteAxis ? byteCeiling(maxVal) : yCeilingHint && maxVal > 0 && maxVal <= yCeilingHint
      ? Math.min(yCeilingHint, niceCeiling(maxVal, yCeilingHint === 100 ? 10 : 1))
      : niceCeiling(maxVal, yCeilingHint === 100 ? 10 : 1);

    // Start at elapsed zero, even when the first sample arrives several seconds
    // later. Round the domain up so ticks stay evenly spaced between samples.
    const elapsed = Math.max(1, times[count - 1] || 0);
    const targetStep = elapsed / 4;
    const steps = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];
    const xStep = steps.find((step) => step >= targetStep) ?? Math.ceil(targetStep / 3600) * 3600;
    const xMin = 0;
    const xMax = Math.ceil(elapsed / xStep) * xStep;
    const xSpan = xMax;
    const xTicks = Array.from({ length: Math.round(xMax / xStep) + 1 }, (_, i) => i * xStep);

    // A large latest number is meaningful only for a single series. Multi-line
    // cards put latest values in their legend and extrema under table headers.
    const primary = series[summarySeriesIndex] || series[0];
    const primaryNums = (primary?.values || []).filter((v): v is number => typeof v === "number" && Number.isFinite(v));
    const last = primary?.values[count - 1];
    const latest = typeof last === "number" && Number.isFinite(last) ? last : null;
    const lowest = primaryNums.length ? Math.min(...primaryNums) : null;
    const highest = primaryNums.length ? Math.max(...primaryNums) : null;

    return { prepared, ceil, hasValue, xMin, xMax, xSpan, xTicks, latest, lowest, highest };
  }, [series, times, count, yCeilingHint, byteAxis, summarySeriesIndex]);

  const yTicks = [0, computed.ceil / 2, computed.ceil].map((value) => ({ value, label: tickFormat(value) }));
  const padL = Math.max(PAD_L, Math.ceil(Math.max(...yTicks.map((tick) => tick.label.length)) * TICK_CHAR_W) + 10);
  const plotW = SVG_W - padL - PAD_R;
  const xPos = (t: number) => {
    return padL + ((t - computed.xMin) / computed.xSpan) * plotW;
  };
  const yPos = (v: number) => PAD_T + PLOT_H * (1 - Math.max(0, v) / computed.ceil);

  const readoutText = (idx: number): string => {
    const tLabel = formatClockDuration(times[idx]);
    const parts = series.map((s) => {
      const v = s.values[idx];
      return `${s.label} ${typeof v === "number" && Number.isFinite(v) ? formatValue(v) : "no value"}`;
    });
    return `${tLabel}: ${parts.join(", ")}`;
  };

  function handleMouseMove(e: MouseEvent<SVGSVGElement>) {
    if (count === 0 || !svgRef.current) return;
    const rect = svgRef.current.getBoundingClientRect();
    if (rect.width <= 0) return;
    const svgX = ((e.clientX - rect.left) / rect.width) * SVG_W;
    const clamped = Math.max(padL, Math.min(padL + plotW, svgX));
    if (count === 1) {
      setHoverIndex(0);
      return;
    }
    const targetT = computed.xMin + ((clamped - padL) / plotW) * computed.xSpan;
    let best = 0;
    let bestDist = Infinity;
    for (let i = 0; i < count; i++) {
      const d = Math.abs(times[i] - targetT);
      if (d < bestDist) { bestDist = d; best = i; }
    }
    setHoverIndex(best);
  }

  function handleKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (count === 0) return;
    const cur = safeIndex(keyIndex);
    let next: number | null = null;
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      next = cur === null ? count - 1 : Math.max(0, cur - 1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      next = cur === null ? 0 : Math.min(count - 1, cur + 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      next = 0;
    } else if (e.key === "End") {
      e.preventDefault();
      next = count - 1;
    } else if (e.key === "Escape") {
      if (cur !== null) {
        e.preventDefault();
        setKeyIndex(null);
        setAnnouncement("");
      }
      return;
    } else {
      return;
    }
    setHoverIndex(null);
    setKeyIndex(next);
    setAnnouncement(readoutText(next));
  }

  const xTicks = computed.xTicks;
  const titleId = `trend-${id}-title`;

  return (
    <article className="trend-card" data-trend-card={id} aria-labelledby={titleId}>
      <div className="trend-card-head">
        <div className="trend-card-title-row">
          <h4 id={titleId}>{title}</h4>
          <InfoPopover label={`How to read it: ${title}`}>
            <p className="trend-help-title"><strong>How to read it</strong></p>
            {help}
            <p>Hover or use arrow keys to inspect samples.</p>
          </InfoPopover>
        </div>
        {series.length === 1 && <span className="trend-card-latest" data-trend-latest>
          {computed.latest !== null ? formatValue(computed.latest) : "not available"}
        </span>}
      </div>

      <div className="trend-card-stats" data-trend-stats>
        {series.length === 1 && computed.lowest !== null && computed.highest !== null ? (
          <span>Lowest {formatValue(computed.lowest)} · Highest {formatValue(computed.highest)}</span>
        ) : !computed.hasValue ? (
          <span className="hint">{emptyText}</span>
        ) : null}
        <span className="hint trend-axis-unit">{yAxisLabel}</span>
      </div>

      {series.length > 0 && (
        <ul className="time-chart-legend" aria-label={`${title} legend`}>
          {series.map((s, idx) => {
            const st = SERIES_STYLES[(s.styleIndex ?? idx) % SERIES_STYLES.length];
            const latest = s.values[count - 1];
            return (
              <li key={s.id} className="time-chart-legend-item">
                <svg width={18} height={10} viewBox="0 0 18 10" aria-hidden="true">
                  <line
                    x1={1}
                    y1={5}
                    x2={17}
                    y2={5}
                    stroke={st.stroke}
                    strokeWidth={2}
                    strokeDasharray={s.dash ?? st.dash}
                    strokeLinecap="round"
                  />
                </svg>
                <span>{s.label}</span>
                {series.length > 1 && <span data-trend-latest data-series-latest={s.id}>
                  {typeof latest === "number" && Number.isFinite(latest) ? formatValue(latest) : "not available"}
                </span>}
              </li>
            );
          })}
        </ul>
      )}

      <div
        className="time-chart-frame"
        tabIndex={0}
        role="group"
        aria-label={`${title} over time. Use left and right arrow keys to inspect samples.`}
        onKeyDown={handleKeyDown}
        onBlur={() => setKeyIndex(null)}
      >
        <svg
          ref={svgRef}
          className="time-chart-svg"
          width={SVG_W}
          height={SVG_H}
          viewBox={`0 0 ${SVG_W} ${SVG_H}`}
          role="img"
          aria-label={`${title}: ${yAxisLabel} over Time (m:ss)`}
          onMouseMove={handleMouseMove}
          onMouseLeave={() => setHoverIndex(null)}
        >
          {/* Horizontal gridlines and y-axis ticks */}
          {yTicks.map((tick, idx) => {
            const y = yPos(tick.value);
            return (
              <g key={idx}>
                <line className="time-chart-grid" x1={padL} x2={padL + plotW} y1={y} y2={y} />
                <text className="time-chart-tick" x={padL - 6} y={y + 4} textAnchor="end">
                  {tick.label}
                </text>
              </g>
            );
          })}

          {/* Axes */}
          <line className="time-chart-axis" x1={padL} x2={padL} y1={PAD_T} y2={PAD_T + PLOT_H} />
          <line className="time-chart-axis" x1={padL} x2={padL + plotW} y1={PAD_T + PLOT_H} y2={PAD_T + PLOT_H} />

          {/* X-axis ticks (m:ss) */}
          {xTicks.map((t, idx) => {
            const x = xPos(t);
            const anchor = idx === 0 && xTicks.length > 1 ? "start" : idx === xTicks.length - 1 && xTicks.length > 1 ? "end" : "middle";
            return (
              <text key={`${idx}-${t}`} className="time-chart-tick" data-time-tick={t} x={x} y={SVG_H - 8} textAnchor={anchor}>
                {formatClockDuration(t)}
              </text>
            );
          })}
          {count === 0 && (
            <text className="time-chart-empty" x={padL + plotW / 2} y={PAD_T + PLOT_H / 2 + 4} textAnchor="middle">
              {emptyText}
            </text>
          )}

          {/* Data paths and isolated single points (gaps preserved for nulls) */}
          {computed.prepared.map(({ series: s, segments }, idx) => {
            const st = SERIES_STYLES[(s.styleIndex ?? idx) % SERIES_STYLES.length];
            return (
              <g key={s.id} data-series-line={s.id}>
                {segments.lines.map((seg, sIdx) => {
                  const d = seg.map((p, i) => `${i === 0 ? "M" : "L"}${xPos(p.x).toFixed(1)} ${yPos(p.y as number).toFixed(1)}`).join(" ");
                  return (
                    <path
                      key={sIdx}
                      className="time-chart-line"
                      d={d}
                      fill="none"
                      stroke={st.stroke}
                      strokeWidth={2}
                      strokeDasharray={s.dash ?? st.dash}
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  );
                })}
                {segments.singles.map((p) => (
                  <circle
                    key={p.index}
                    cx={xPos(p.x)}
                    cy={yPos(p.y as number)}
                    r={2.8}
                    fill={st.stroke}
                  />
                ))}
              </g>
            );
          })}

          {/* Hover / keyboard cursor */}
          {activeIndex !== null && (
            <g className="time-chart-cursor">
              <line
                className="time-chart-guide"
                x1={xPos(times[activeIndex])}
                x2={xPos(times[activeIndex])}
                y1={PAD_T}
                y2={PAD_T + PLOT_H}
              />
              {series.map((s, idx) => {
                const v = s.values[activeIndex];
                if (typeof v !== "number" || !Number.isFinite(v)) return null;
                const st = SERIES_STYLES[(s.styleIndex ?? idx) % SERIES_STYLES.length];
                return (
                  <circle
                    key={s.id}
                    cx={xPos(times[activeIndex])}
                    cy={yPos(v)}
                    r={3.5}
                    fill={st.stroke}
                    stroke="var(--surface)"
                    strokeWidth={1.5}
                  />
                );
              })}
            </g>
          )}
        </svg>
      </div>

      {/* Reserved height readout so hovering or moving keys causes zero layout shift */}
      <p className="time-chart-readout" data-chart-readout>
        {activeIndex !== null ? readoutText(activeIndex) : "Time (m:ss)"}
      </p>
      {/* Live region updated ONLY on keyboard sample moves */}
      <span className="visually-hidden" role="status" aria-live="polite" data-chart-live>
        {announcement}
      </span>

      <div className="trend-card-foot">
        {note && <p className="hint" data-chart-note>{note}</p>}
        <p className="hint time-chart-direction" data-direction>{direction}</p>
        <Disclosure title="Show as table" className="time-chart-table-disclosure">
          {count === 0 ? (
            <p className="hint">No samples yet.</p>
          ) : (
            <div className="time-chart-table-wrap">
              <table className="time-chart-table" aria-label={`${title} values`}>
                <thead>
                  <tr>
                    <th scope="col">Time (m:ss)</th>
                    {series.map((s) => (
                      <th key={s.id} scope="col">{s.label}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {times.map((t, i) => (
                    <tr key={i}>
                      <td>{formatClockDuration(t)}</td>
                      {series.map((s) => {
                        const v = s.values[i];
                        return (
                          <td key={s.id}>
                            {typeof v === "number" && Number.isFinite(v) ? formatValue(v) : "—"}
                          </td>
                        );
                      })}
                    </tr>
                  ))}
                </tbody>
                {series.length > 1 && <tfoot>
                  {(["Lowest", "Highest"] as const).map((label) => (
                    <tr key={label}>
                      <th scope="row">{label}</th>
                      {series.map((s) => {
                        const values = s.values.filter((v): v is number => typeof v === "number" && Number.isFinite(v));
                        const value = values.length ? (label === "Lowest" ? Math.min(...values) : Math.max(...values)) : null;
                        return <td key={s.id}>{value === null ? "—" : formatValue(value)}</td>;
                      })}
                    </tr>
                  ))}
                </tfoot>}
              </table>
            </div>
          )}
        </Disclosure>
      </div>
    </article>
  );
}
