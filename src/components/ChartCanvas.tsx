import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  AxisMode,
  DrawingObject,
  DrawingToolMode,
  IndicatorConfig,
  RoundTick,
  YScaleMode,
} from '../types/chart';
import {
  computeBollingerBands,
  computeDirectionalVolumeSigns,
  computeMACD,
  computeSMA,
  computeWilderRSI,
  decimateMinMaxRange,
} from '../engine/indicators';

interface ChartCanvasProps {
  rows: RoundTick[];
  indicators: IndicatorConfig;
  axisMode: AxisMode;
  yScaleMode: YScaleMode;
  autoScale: boolean;
  onToggleAutoScale: (v: boolean) => void;
  toolMode: DrawingToolMode;
  magnetSnap: boolean;
  hideDrawings: boolean;
  lockDrawings: boolean;
  drawings: DrawingObject[];
  selectedDrawingId: string | null;
  onSelectDrawing: (id: string | null) => void;
  onAddDrawing: (d: DrawingObject) => void;
  onUpdateDrawing: (d: DrawingObject) => void;
  viewCount: number; // e.g. 300, 1000, 5000, -1 (All)
  viewVersion: number; // bump to snap view to latest right edge
  onNeedEarlierHistory: () => void;
  dark: boolean;
}

interface PaneRect {
  id: 'price' | 'rsi' | 'macd' | 'volume';
  top: number;
  height: number;
}

const RIGHT_AXIS_W = 74;
const BOTTOM_AXIS_H = 26;

function formatCompact(n: number): string {
  if (!Number.isFinite(n)) return '—';
  if (Math.abs(n) >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (Math.abs(n) >= 1_000) return `${(n / 1_000).toFixed(2)}K`;
  return n.toFixed(0);
}

function formatAxisTime(ms: number): string {
  const d = new Date(ms);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return `${hh}:${mm}`;
}

function formatCrosshairTime(ms: number): string {
  const d = new Date(ms);
  const mo = d.toLocaleString('en-US', { month: 'short' });
  const day = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${day} ${mo} ${hh}:${mm}:${ss}`;
}

function distToSegment(
  px: number,
  py: number,
  x1: number,
  y1: number,
  x2: number,
  y2: number
): number {
  const dx = x2 - x1;
  const dy = y2 - y1;
  const lenSq = dx * dx + dy * dy;
  if (lenSq === 0) return Math.hypot(px - x1, py - y1);
  let t = ((px - x1) * dx + (py - y1) * dy) / lenSq;
  t = Math.max(0, Math.min(1, t));
  return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
}

export const ChartCanvas: React.FC<ChartCanvasProps> = ({
  rows,
  indicators,
  axisMode,
  yScaleMode,
  autoScale,
  onToggleAutoScale,
  toolMode,
  magnetSnap,
  hideDrawings,
  lockDrawings,
  drawings,
  selectedDrawingId,
  onSelectDrawing,
  onAddDrawing,
  onUpdateDrawing,
  viewCount,
  viewVersion,
  onNeedEarlierHistory,
  dark,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const [size, setSize] = useState({ width: 1000, height: 560 });

  // Visible index window [startIdx, endIdx) in `rows`
  const [viewRange, setViewRange] = useState<{ start: number; end: number }>({
    start: Math.max(0, rows.length - 300),
    end: rows.length,
  });
  const [manualYBounds, setManualYBounds] = useState<{ min: number; max: number } | null>(null);
  const [hoverPos, setHoverPos] = useState<{ x: number; y: number } | null>(null);
  const [draftAnchor, setDraftAnchor] = useState<{ roundIdx: number; yVal: number } | null>(null);
  const [measureBox, setMeasureBox] = useState<{
    x0: number;
    y0: number;
    x1: number;
    y1: number;
  } | null>(null);

  const dragRef = useRef<
    | { kind: 'pan'; startX: number; origStart: number; origEnd: number }
    | {
        kind: 'yscale';
        startY: number;
        origMin: number;
        origMax: number;
        anchorNorm: number;
      }
    | {
        kind: 'drawing';
        drawing: DrawingObject;
        handle: 'p0' | 'p1' | 'body';
        startMouseX: number;
        startMouseY: number;
      }
    | null
  >(null);

  // Follow live edge when pinned right, and preserve viewport anchor when earlier chunks prepend left
  const prevMetaRef = useRef<{ len: number; firstRound: number }>({
    len: rows.length,
    firstRound: rows[0]?.roundIdx ?? 0,
  });
  useEffect(() => {
    const prevMeta = prevMetaRef.current;
    const curFirstRound = rows[0]?.roundIdx ?? 0;
    prevMetaRef.current = { len: rows.length, firstRound: curFirstRound };

    setViewRange((prev) => {
      if (rows.length === 0) return { start: 0, end: 0 };
      const prepended =
        prevMeta.firstRound > 0 && curFirstRound > 0 && curFirstRound < prevMeta.firstRound
          ? prevMeta.len > 0
            ? rows.findIndex((r) => r.roundIdx === prevMeta.firstRound)
            : 0
          : 0;
      if (prepended > 0) {
        return {
          start: prev.start + prepended,
          end: Math.min(rows.length, prev.end + prepended),
        };
      }
      const wasAtEdge = prev.end >= prevMeta.len - 2 || prev.end === 0;
      const span = Math.max(20, prev.end - prev.start);
      if (wasAtEdge) {
        const end = rows.length;
        const start = Math.max(0, end - span);
        return { start, end };
      }
      return {
        start: Math.min(prev.start, Math.max(0, rows.length - 20)),
        end: Math.min(prev.end, rows.length),
      };
    });
  }, [rows]);

  // Snap viewport when quick-range button or preset changes
  useEffect(() => {
    if (rows.length === 0) return;
    const end = rows.length;
    const span = viewCount <= 0 ? end : Math.min(end, viewCount);
    setViewRange({ start: Math.max(0, end - span), end });
  }, [viewCount, viewVersion, rows.length]);

  useEffect(() => {
    if (autoScale) setManualYBounds(null);
  }, [autoScale]);

  // Resize observer
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const cr = entry.contentRect;
        if (cr.width > 100 && cr.height > 150) {
          setSize({ width: Math.floor(cr.width), height: Math.floor(cr.height) });
        }
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Precompute full-series indicators once when rows or indicator params change
  const computed = useMemo(() => {
    const crashes = rows.map((r) => r.crash);
    const volArr = rows.map((r) =>
      indicators.volumeMetric === 'players' ? r.players : r.totalBets
    );

    const ma = indicators.showMA ? computeSMA(crashes, indicators.maPeriod) : null;
    const bb = indicators.showBB
      ? computeBollingerBands(crashes, indicators.bbPeriod, indicators.bbStd)
      : null;
    const rsi = indicators.showRSI
      ? computeWilderRSI(crashes, indicators.rsiPeriod, indicators.rsiMaPeriod)
      : null;
    const macd = indicators.showMACD
      ? computeMACD(crashes, indicators.macdFast, indicators.macdSlow, indicators.macdSignal)
      : null;
    const volSigns = indicators.showVolume
      ? computeDirectionalVolumeSigns(volArr, indicators.volumeCompare)
      : null;
    const volMa =
      indicators.showVolume && indicators.showVolumeMA
        ? computeSMA(volArr, indicators.volumeMaPeriod)
        : null;

    return { crashes, volArr, ma, bb, rsi, macd, volSigns, volMa };
  }, [
    rows,
    indicators.showMA,
    indicators.maPeriod,
    indicators.showBB,
    indicators.bbPeriod,
    indicators.bbStd,
    indicators.showRSI,
    indicators.rsiPeriod,
    indicators.rsiMaPeriod,
    indicators.showMACD,
    indicators.macdFast,
    indicators.macdSlow,
    indicators.macdSignal,
    indicators.showVolume,
    indicators.volumeMetric,
    indicators.volumeCompare,
    indicators.showVolumeMA,
    indicators.volumeMaPeriod,
  ]);

  // Pane geometry layout
  const layout = useMemo(() => {
    const plotW = Math.max(120, size.width - RIGHT_AXIS_W);
    const totalH = Math.max(200, size.height - BOTTOM_AXIS_H);
    const subPanes: ('rsi' | 'macd' | 'volume')[] = [];
    if (indicators.showVolume) subPanes.push('volume');
    if (indicators.showRSI) subPanes.push('rsi');
    if (indicators.showMACD) subPanes.push('macd');

    const panes: PaneRect[] = [];
    if (subPanes.length === 0) {
      panes.push({ id: 'price', top: 0, height: totalH });
    } else {
      const priceRatio = subPanes.length === 1 ? 0.7 : subPanes.length === 2 ? 0.56 : 0.46;
      const priceH = Math.floor(totalH * priceRatio);
      const subH = Math.floor((totalH - priceH) / subPanes.length);
      panes.push({ id: 'price', top: 0, height: priceH });
      let y = priceH;
      for (const sp of subPanes) {
        panes.push({ id: sp, top: y, height: subH });
        y += subH;
      }
    }
    return { plotW, totalH, panes };
  }, [size.width, size.height, indicators.showRSI, indicators.showMACD, indicators.showVolume]);

  // Compute current price Y range over visible window
  const priceYBounds = useMemo(() => {
    if (manualYBounds) return manualYBounds;
    const s = Math.max(0, Math.floor(viewRange.start));
    const e = Math.min(rows.length, Math.ceil(viewRange.end));
    let minV = Infinity;
    let maxV = -Infinity;
    for (let i = s; i < e; i++) {
      const v = rows[i]?.crash ?? 1.0;
      if (v < minV) minV = v;
      if (v > maxV) maxV = v;
    }
    if (!Number.isFinite(minV) || !Number.isFinite(maxV)) {
      return { min: 0.9, max: 10.0 };
    }
    if (yScaleMode === 'log') {
      const lo = Math.max(0.85, minV * 0.88);
      const hi = Math.max(lo * 1.5, maxV * 1.18);
      return { min: lo, max: hi };
    }
    const pad = Math.max(0.5, (maxV - minV) * 0.12);
    return { min: Math.max(0, minV - pad * 0.35), max: maxV + pad };
  }, [rows, viewRange.start, viewRange.end, yScaleMode, manualYBounds]);

  // Coordinate mapping helpers
  const startRIdx = rows[Math.max(0, Math.floor(viewRange.start))]?.roundIdx ?? 1;
  const endRIdx = rows[Math.min(rows.length - 1, Math.ceil(viewRange.end) - 1)]?.roundIdx ?? startRIdx + 1;
  const startTsMs = rows[Math.max(0, Math.floor(viewRange.start))]?.timestampMs ?? Date.now();
  const endTsMs = rows[Math.min(rows.length - 1, Math.ceil(viewRange.end) - 1)]?.timestampMs ?? startTsMs + 1000;

  const indexToX = (idxFloat: number): number => {
    const span = Math.max(1, viewRange.end - viewRange.start);
    return ((idxFloat - viewRange.start) / span) * layout.plotW;
  };

  const findArrIdxForRound = (rIdx: number): number => {
    if (rows.length === 0) return 0;
    let lo = 0;
    let hi = rows.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (rows[mid].roundIdx < rIdx) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  };

  const roundIdxToX = (rIdx: number): number => {
    if (rows.length === 0) return 0;
    if (axisMode === 'index') {
      const firstR = rows[0].roundIdx;
      const lastR = rows[rows.length - 1].roundIdx;
      if (rIdx < firstR) return indexToX(rIdx - firstR);
      if (rIdx > lastR) return indexToX(rows.length - 1 + (rIdx - lastR));
      return indexToX(findArrIdxForRound(rIdx) + 0.5);
    }
    const arrIdx = findArrIdxForRound(rIdx);
    const ts = rows[arrIdx]?.timestampMs ?? startTsMs;
    const tsSpan = Math.max(1000, endTsMs - startTsMs);
    return ((ts - startTsMs) / tsSpan) * layout.plotW;
  };

  const arrIdxToX = (arrIdx: number): number => {
    if (axisMode === 'index') return indexToX(arrIdx + 0.5);
    const ts = rows[arrIdx]?.timestampMs ?? startTsMs;
    const tsSpan = Math.max(1000, endTsMs - startTsMs);
    return ((ts - startTsMs) / tsSpan) * layout.plotW;
  };

  const xToArrIdx = (px: number): number => {
    if (rows.length === 0) return 0;
    const frac = Math.max(0, Math.min(1, px / Math.max(1, layout.plotW)));
    if (axisMode === 'index') {
      const idx = Math.floor(viewRange.start + frac * (viewRange.end - viewRange.start));
      return Math.max(0, Math.min(rows.length - 1, idx));
    }
    const targetTs = startTsMs + frac * (endTsMs - startTsMs);
    // Binary search nearest timestamp inside visible range
    let lo = Math.max(0, Math.floor(viewRange.start));
    let hi = Math.min(rows.length - 1, Math.ceil(viewRange.end) - 1);
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (rows[mid].timestampMs < targetTs) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  };

  const priceToY = (val: number, pane: PaneRect): number => {
    const padTop = 26;
    const padBot = 14;
    const usable = Math.max(20, pane.height - padTop - padBot);
    if (yScaleMode === 'log') {
      const lMin = Math.log10(Math.max(0.1, priceYBounds.min));
      const lMax = Math.log10(Math.max(0.2, priceYBounds.max));
      const lVal = Math.log10(Math.max(0.1, val));
      const norm = (lVal - lMin) / Math.max(1e-6, lMax - lMin);
      return pane.top + padTop + usable * (1 - norm);
    }
    const norm = (val - priceYBounds.min) / Math.max(1e-6, priceYBounds.max - priceYBounds.min);
    return pane.top + padTop + usable * (1 - norm);
  };

  const yToPrice = (py: number, pane: PaneRect): number => {
    const padTop = 26;
    const padBot = 14;
    const usable = Math.max(20, pane.height - padTop - padBot);
    const norm = 1 - (py - pane.top - padTop) / usable;
    if (yScaleMode === 'log') {
      const lMin = Math.log10(Math.max(0.1, priceYBounds.min));
      const lMax = Math.log10(Math.max(0.2, priceYBounds.max));
      return Math.pow(10, lMin + norm * (lMax - lMin));
    }
    return priceYBounds.min + norm * (priceYBounds.max - priceYBounds.min);
  };

  // Hit-test drawing handles for selection & dragging
  const hitTestDrawing = (px: number, py: number, pricePane: PaneRect) => {
    if (hideDrawings || lockDrawings) return null;
    for (let i = drawings.length - 1; i >= 0; i--) {
      const d = drawings[i];
      if (d.type === 'trendline') {
        const x0 = roundIdxToX(d.x0);
        const y0 = priceToY(d.y0, pricePane);
        const x1 = roundIdxToX(d.x1);
        const y1 = priceToY(d.y1, pricePane);
        if (Math.hypot(px - x0, py - y0) <= 9) return { drawing: d, handle: 'p0' as const };
        if (Math.hypot(px - x1, py - y1) <= 9) return { drawing: d, handle: 'p1' as const };
        if (distToSegment(px, py, x0, y0, x1, y1) <= 7) return { drawing: d, handle: 'body' as const };
      } else if (d.type === 'sr_level') {
        const y = priceToY(d.y, pricePane);
        if (Math.abs(py - y) <= 7 && px <= layout.plotW) return { drawing: d, handle: 'body' as const };
      } else if (d.type === 'sr_zone') {
        const x0 = roundIdxToX(d.x0);
        const x1 = roundIdxToX(d.x1);
        const y0 = priceToY(d.y0, pricePane);
        const y1 = priceToY(d.y1, pricePane);
        const left = Math.min(x0, x1);
        const right = Math.max(x0, x1);
        const top = Math.min(y0, y1);
        const bot = Math.max(y0, y1);
        if (Math.hypot(px - x0, py - y0) <= 9) return { drawing: d, handle: 'p0' as const };
        if (Math.hypot(px - x1, py - y1) <= 9) return { drawing: d, handle: 'p1' as const };
        if (px >= left - 4 && px <= right + 4 && py >= top - 4 && py <= bot + 4) {
          return { drawing: d, handle: 'body' as const };
        }
      }
    }
    return null;
  };

  // Resize backing canvas bitmap only when dimensions actually change
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.floor(size.width * dpr);
    canvas.height = Math.floor(size.height * dpr);
  }, [size.width, size.height]);

  // Main high-DPI Canvas render effect
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const raf = requestAnimationFrame(() => {
      ctx.save();
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      const theme = dark
        ? {
            bg: '#121620',
            paneBg: '#161c2a',
            grid: 'rgba(226,232,240,0.06)',
            border: '#2d364a',
            text: '#e4e9f2',
            subtext: '#9aa7bd',
            accent: '#3b82f6',
            up: '#10b981',
            down: '#f05252',
            flat: '#9aa7bd',
            crosshair: '#9aa7bd',
            pillBg: '#202738',
            pillText: '#e4e9f2',
          }
        : {
            bg: '#fbfcfd',
            paneBg: '#f4f6f9',
            grid: 'rgba(22,32,50,0.065)',
            border: '#d5dde8',
            text: '#162032',
            subtext: '#526075',
            accent: '#2563eb',
            up: '#059669',
            down: '#dc2626',
            flat: '#64748b',
            crosshair: '#526075',
            pillBg: '#1e293b',
            pillText: '#f8fafc',
          };

      ctx.fillStyle = theme.bg;
      ctx.fillRect(0, 0, size.width, size.height);

      if (rows.length === 0) {
        ctx.fillStyle = theme.subtext;
        ctx.font = '500 13px "Plus Jakarta Sans", sans-serif';
        ctx.textAlign = 'center';
        ctx.fillText('Waiting for round telemetry...', layout.plotW / 2, layout.totalH / 2);
        ctx.restore();
        return;
      }

      const s = Math.max(0, Math.floor(viewRange.start));
      const e = Math.min(rows.length, Math.ceil(viewRange.end));
      const visCount = Math.max(1, e - s);
      const decimatedIdx = decimateMinMaxRange(
        computed.crashes,
        s,
        e,
        Math.min(2000, Math.max(600, Math.floor(layout.plotW * 1.5)))
      );

      const pricePane = layout.panes.find((p) => p.id === 'price')!;
      const volPane = layout.panes.find((p) => p.id === 'volume');
      const rsiPane = layout.panes.find((p) => p.id === 'rsi');
      const macdPane = layout.panes.find((p) => p.id === 'macd');

      const hoverArrIdx = hoverPos && hoverPos.x <= layout.plotW ? xToArrIdx(hoverPos.x) : e - 1;
      const hoverRow = rows[hoverArrIdx] ?? rows[e - 1];

      // Vertical X gridlines (deduplicated for small datasets)
      const nXTicks = Math.min(9, Math.max(2, Math.floor(layout.plotW / 130)));
      const xTickArrIndices: number[] = [];
      for (let t = 0; t < nXTicks; t++) {
        const idx = Math.min(
          e - 1,
          Math.max(s, Math.round(s + (t / Math.max(1, nXTicks - 1)) * (visCount - 1)))
        );
        if (!xTickArrIndices.includes(idx)) xTickArrIndices.push(idx);
      }

      ctx.strokeStyle = theme.grid;
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      for (const idx of xTickArrIndices) {
        const gx = Math.round(arrIdxToX(idx)) + 0.5;
        ctx.beginPath();
        ctx.moveTo(gx, 0);
        ctx.lineTo(gx, layout.totalH);
        ctx.stroke();
      }
      ctx.setLineDash([]);

      // Helper to draw right-axis pill badge
      const drawAxisPill = (yPx: number, label: string, bg: string, fg = '#ffffff') => {
        const h = 18;
        const clampedY = Math.max(h / 2 + 2, Math.min(layout.totalH - h / 2 - 2, yPx));
        ctx.fillStyle = bg;
        ctx.beginPath();
        ctx.roundRect(layout.plotW + 2, clampedY - h / 2, RIGHT_AXIS_W - 6, h, 3);
        ctx.fill();
        ctx.fillStyle = fg;
        ctx.font = '600 10.5px "JetBrains Mono", monospace';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(label, layout.plotW + RIGHT_AXIS_W / 2 - 1, clampedY + 0.5);
      };

      // ======================== PANE 1: PRICE ========================
      ctx.save();
      ctx.beginPath();
      ctx.rect(0, pricePane.top, layout.plotW, pricePane.height);
      ctx.clip();

      // Horizontal Price Grid
      const yTicks =
        yScaleMode === 'log'
          ? [1, 1.5, 2, 3, 5, 10, 20, 50, 100, 200, 500].filter(
              (v) => v >= priceYBounds.min * 0.95 && v <= priceYBounds.max * 1.05
            )
          : Array.from({ length: 6 }, (_, k) =>
              priceYBounds.min + (k / 5) * (priceYBounds.max - priceYBounds.min)
            );

      ctx.strokeStyle = theme.grid;
      ctx.setLineDash([3, 3]);
      for (const yv of yTicks) {
        const py = Math.round(priceToY(yv, pricePane)) + 0.5;
        ctx.beginPath();
        ctx.moveTo(0, py);
        ctx.lineTo(layout.plotW, py);
        ctx.stroke();
      }
      ctx.setLineDash([]);

      // Target Threshold dashed line
      const thrY = priceToY(indicators.threshold, pricePane);
      ctx.strokeStyle = 'rgba(242, 54, 69, 0.72)';
      ctx.lineWidth = 1.2;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(0, thrY);
      ctx.lineTo(layout.plotW, thrY);
      ctx.stroke();
      ctx.setLineDash([]);

      // Bollinger Bands
      if (computed.bb) {
        const { upper, lower } = computed.bb;
        ctx.beginPath();
        let started = false;
        for (const i of decimatedIdx) {
          const u = upper[i];
          if (u === null) continue;
          const x = arrIdxToX(i);
          const y = priceToY(u, pricePane);
          if (!started) {
            ctx.moveTo(x, y);
            started = true;
          } else ctx.lineTo(x, y);
        }
        for (let k = decimatedIdx.length - 1; k >= 0; k--) {
          const i = decimatedIdx[k];
          const l = lower[i];
          if (l === null) continue;
          ctx.lineTo(arrIdxToX(i), priceToY(l, pricePane));
        }
        ctx.closePath();
        ctx.fillStyle = 'rgba(8, 153, 129, 0.07)';
        ctx.fill();

        const drawBand = (arr: (number | null)[]) => {
          ctx.strokeStyle = 'rgba(8, 153, 129, 0.55)';
          ctx.lineWidth = 1;
          ctx.beginPath();
          let st = false;
          for (const i of decimatedIdx) {
            const v = arr[i];
            if (v === null) {
              st = false;
              continue;
            }
            const x = arrIdxToX(i);
            const y = priceToY(v, pricePane);
            if (!st) {
              ctx.moveTo(x, y);
              st = true;
            } else ctx.lineTo(x, y);
          }
          ctx.stroke();
        };
        drawBand(upper);
        drawBand(lower);
      }

      // Main Crash Multiplier Series (impulses + line/markers)
      if (visCount <= 420) {
        // High-detail TradingView-like directional vertical stems + crisp nodes
        const barW = Math.max(1.5, Math.min(6, (layout.plotW / visCount) * 0.45));
        for (let i = s; i < e; i++) {
          const r = rows[i];
          const x = arrIdxToX(i);
          const yTop = priceToY(r.crash, pricePane);
          const yBase = priceToY(1.0, pricePane);
          ctx.fillStyle = r.crash >= indicators.threshold ? theme.up : theme.down;
          ctx.globalAlpha = 0.85;
          ctx.fillRect(x - barW / 2, Math.min(yTop, yBase), barW, Math.max(2, Math.abs(yBase - yTop)));
        }
        ctx.globalAlpha = 1;
      } else {
        // Full-history decimated line preserving all spikes
        ctx.strokeStyle = theme.accent;
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        decimatedIdx.forEach((idx, k) => {
          const x = arrIdxToX(idx);
          const y = priceToY(rows[idx].crash, pricePane);
          if (k === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
      }

      // Moving Average Line
      if (computed.ma) {
        ctx.strokeStyle = '#f59e0b';
        ctx.lineWidth = 1.7;
        ctx.beginPath();
        let st = false;
        for (const i of decimatedIdx) {
          const v = computed.ma[i];
          if (v === null) {
            st = false;
            continue;
          }
          const x = arrIdxToX(i);
          const y = priceToY(v, pricePane);
          if (!st) {
            ctx.moveTo(x, y);
            st = true;
          } else ctx.lineTo(x, y);
        }
        ctx.stroke();
      }

      // Persisted Drawings (Trend lines, Horizontal S/R, S/R Zones)
      if (!hideDrawings) {
        for (const d of drawings) {
          const isSel = d.id === selectedDrawingId;
          if (d.type === 'trendline') {
            const x0 = roundIdxToX(d.x0);
            const y0 = priceToY(d.y0, pricePane);
            const x1 = roundIdxToX(d.x1);
            const y1 = priceToY(d.y1, pricePane);
            ctx.strokeStyle = d.color;
            ctx.lineWidth = isSel ? 2.6 : 1.8;
            ctx.beginPath();
            ctx.moveTo(x0, y0);
            ctx.lineTo(x1, y1);
            ctx.stroke();

            if (isSel) {
              for (const [hx, hy] of [
                [x0, y0],
                [x1, y1],
              ]) {
                ctx.fillStyle = '#ffffff';
                ctx.strokeStyle = d.color;
                ctx.lineWidth = 2;
                ctx.beginPath();
                ctx.arc(hx, hy, 5, 0, Math.PI * 2);
                ctx.fill();
                ctx.stroke();
              }
            }
          } else if (d.type === 'sr_level') {
            const y = priceToY(d.y, pricePane);
            ctx.strokeStyle = d.color;
            ctx.lineWidth = isSel ? 2.2 : 1.5;
            ctx.setLineDash([6, 4]);
            ctx.beginPath();
            ctx.moveTo(0, y);
            ctx.lineTo(layout.plotW, y);
            ctx.stroke();
            ctx.setLineDash([]);
            ctx.fillStyle = d.color;
            ctx.font = '600 10.5px "JetBrains Mono", monospace';
            ctx.textAlign = 'left';
            ctx.fillText(d.label, 10, y - 5);
          } else if (d.type === 'sr_zone') {
            const x0 = roundIdxToX(d.x0);
            const x1 = roundIdxToX(d.x1);
            const y0 = priceToY(d.y0, pricePane);
            const y1 = priceToY(d.y1, pricePane);
            const rx = Math.min(x0, x1);
            const ry = Math.min(y0, y1);
            const rw = Math.max(4, Math.abs(x1 - x0));
            const rh = Math.max(4, Math.abs(y1 - y0));
            ctx.fillStyle = d.kind === 'support' ? 'rgba(8,153,129,0.14)' : 'rgba(242,54,69,0.14)';
            ctx.fillRect(rx, ry, rw, rh);
            ctx.strokeStyle = d.color;
            ctx.lineWidth = isSel ? 2 : 1.1;
            ctx.strokeRect(rx, ry, rw, rh);
            ctx.fillStyle = d.color;
            ctx.font = '600 10.5px "Plus Jakarta Sans", sans-serif';
            ctx.textAlign = 'left';
            ctx.fillText(d.label, rx + 6, ry - 4);
            if (isSel) {
              for (const [hx, hy] of [
                [x0, y0],
                [x1, y1],
              ]) {
                ctx.fillStyle = '#ffffff';
                ctx.strokeStyle = d.color;
                ctx.lineWidth = 2;
                ctx.beginPath();
                ctx.arc(hx, hy, 5, 0, Math.PI * 2);
                ctx.fill();
                ctx.stroke();
              }
            }
          }
        }
      }

      // Live Draft Preview while drawing Trendline / S/R Zone
      if (draftAnchor && hoverPos && hoverPos.y <= pricePane.top + pricePane.height) {
        const x0 = roundIdxToX(draftAnchor.roundIdx);
        const y0 = priceToY(draftAnchor.yVal, pricePane);
        const x1 = hoverPos.x;
        const y1 = hoverPos.y;
        ctx.strokeStyle = theme.accent;
        ctx.lineWidth = 1.6;
        ctx.setLineDash([4, 4]);
        if (toolMode === 'trendline') {
          ctx.beginPath();
          ctx.moveTo(x0, y0);
          ctx.lineTo(x1, y1);
          ctx.stroke();
        } else if (toolMode === 'sr_zone') {
          ctx.fillStyle = 'rgba(41, 98, 255, 0.12)';
          ctx.fillRect(Math.min(x0, x1), Math.min(y0, y1), Math.abs(x1 - x0), Math.abs(y1 - y0));
          ctx.strokeRect(Math.min(x0, x1), Math.min(y0, y1), Math.abs(x1 - x0), Math.abs(y1 - y0));
        }
        ctx.setLineDash([]);
      }

      // Measure Tool Overlay
      if (measureBox) {
        const x0 = roundIdxToX(measureBox.x0);
        const x1 = roundIdxToX(measureBox.x1);
        const y0 = priceToY(measureBox.y0, pricePane);
        const y1 = priceToY(measureBox.y1, pricePane);
        const rx = Math.min(x0, x1);
        const ry = Math.min(y0, y1);
        const rw = Math.abs(x1 - x0);
        const rh = Math.abs(y1 - y0);
        const pct = ((measureBox.y1 - measureBox.y0) / Math.max(0.01, measureBox.y0)) * 100;
        const bars = Math.abs(measureBox.x1 - measureBox.x0);
        const isPos = measureBox.y1 >= measureBox.y0;
        ctx.fillStyle = isPos ? 'rgba(8, 153, 129, 0.16)' : 'rgba(242, 54, 69, 0.16)';
        ctx.fillRect(rx, ry, rw, rh);
        ctx.strokeStyle = isPos ? theme.up : theme.down;
        ctx.lineWidth = 1.2;
        ctx.strokeRect(rx, ry, rw, rh);
        const label = `${(measureBox.y1 - measureBox.y0 >= 0 ? '+' : '')}${(measureBox.y1 - measureBox.y0).toFixed(2)}x (${pct >= 0 ? '+' : ''}${pct.toFixed(1)}%) · ${bars} rounds`;
        ctx.fillStyle = theme.pillBg;
        const tw = ctx.measureText(label).width + 16;
        ctx.fillRect(rx + rw / 2 - tw / 2, ry + rh + 4, tw, 20);
        ctx.fillStyle = '#ffffff';
        ctx.font = '600 11px "JetBrains Mono", monospace';
        ctx.textAlign = 'center';
        ctx.fillText(label, rx + rw / 2, ry + rh + 14);
      }

      ctx.restore(); // unclip price pane

      // Price Y-Axis Labels & Live Pills
      ctx.fillStyle = theme.subtext;
      ctx.font = '500 10.5px "JetBrains Mono", monospace';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      for (const yv of yTicks) {
        const py = priceToY(yv, pricePane);
        if (py > pricePane.top + 12 && py < pricePane.top + pricePane.height - 10) {
          ctx.fillText(`${yv.toFixed(2)}x`, layout.plotW + 8, py);
        }
      }

      // Persisted horizontal S/R right-axis pills
      if (!hideDrawings) {
        for (const d of drawings) {
          if (d.type === 'sr_level') {
            const py = priceToY(d.y, pricePane);
            if (py >= pricePane.top && py <= pricePane.top + pricePane.height) {
              drawAxisPill(py, `${d.y.toFixed(2)}x`, d.color);
            }
          }
        }
      }

      // Target & Latest Crash Pill
      drawAxisPill(thrY, `T ${indicators.threshold.toFixed(2)}x`, 'rgba(242,54,69,0.85)');
      const lastRow = rows[rows.length - 1];
      if (lastRow) {
        const ly = priceToY(lastRow.crash, pricePane);
        if (ly >= pricePane.top && ly <= pricePane.top + pricePane.height) {
          drawAxisPill(
            ly,
            `${lastRow.crash.toFixed(2)}x`,
            lastRow.crash >= indicators.threshold ? theme.up : theme.down
          );
        }
      }

      // Top-left Live Readout Legend inside Price Pane
      const hoverMa = computed.ma?.[hoverArrIdx];
      ctx.font = '700 12px "Plus Jakarta Sans", sans-serif';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'top';
      ctx.fillStyle = theme.text;
      const headLabel = `AVIATOR · CRASH · #${hoverRow.roundIdx.toLocaleString()}`;
      ctx.fillText(headLabel, 12, pricePane.top + 8);
      const headW = ctx.measureText(headLabel).width;
      ctx.font = '600 11.5px "JetBrains Mono", monospace';
      ctx.fillStyle = hoverRow.crash >= indicators.threshold ? theme.up : theme.down;
      const crashTxt = `  Crash ${hoverRow.crash.toFixed(2)}x`;
      ctx.fillText(crashTxt, 12 + headW, pricePane.top + 8);
      const crashW = ctx.measureText(crashTxt).width;
      ctx.fillStyle = '#f59e0b';
      const maTxt = hoverMa !== null && hoverMa !== undefined ? `  MA(${indicators.maPeriod}) ${hoverMa.toFixed(2)}x` : '';
      ctx.fillText(maTxt, 12 + headW + crashW, pricePane.top + 8);

      // ======================== PANE 2: DIRECTIONAL VOLUME ========================
      if (volPane && computed.volSigns) {
        ctx.save();
        ctx.beginPath();
        ctx.rect(0, volPane.top, layout.plotW, volPane.height);
        ctx.clip();

        let maxVol = 1;
        for (let i = s; i < e; i++) {
          if (computed.volArr[i] > maxVol) maxVol = computed.volArr[i];
        }
        const padT = 22;
        const padB = 6;
        const uH = Math.max(12, volPane.height - padT - padB);
        const volToY = (v: number) => volPane.top + padT + uH * (1 - v / maxVol);

        const barW = Math.max(1, Math.min(8, (layout.plotW / visCount) * 0.72));
        for (const i of decimatedIdx) {
          const val = computed.volArr[i];
          const sign = computed.volSigns[i];
          const x = arrIdxToX(i);
          const y = volToY(val);
          const bottom = volPane.top + volPane.height - padB;
          ctx.fillStyle =
            sign > 0
              ? 'rgba(8, 153, 129, 0.72)'
              : sign < 0
              ? 'rgba(242, 54, 69, 0.72)'
              : 'rgba(120, 123, 134, 0.55)';
          ctx.fillRect(x - barW / 2, y, barW, Math.max(1.5, bottom - y));
        }

        if (computed.volMa) {
          ctx.strokeStyle = '#f59e0b';
          ctx.lineWidth = 1.4;
          ctx.beginPath();
          let st = false;
          for (const i of decimatedIdx) {
            const v = computed.volMa[i];
            if (v === null) {
              st = false;
              continue;
            }
            const x = arrIdxToX(i);
            const y = volToY(v);
            if (!st) {
              ctx.moveTo(x, y);
              st = true;
            } else ctx.lineTo(x, y);
          }
          ctx.stroke();
        }
        ctx.restore();

        // Separator & Legend
        ctx.strokeStyle = theme.border;
        ctx.beginPath();
        ctx.moveTo(0, volPane.top + 0.5);
        ctx.lineTo(size.width, volPane.top + 0.5);
        ctx.stroke();

        const metricName = indicators.volumeMetric === 'players' ? 'Players' : 'Bets Vol';
        const cmpLabel = indicators.volumeCompare === 'prev' ? 'vs i-1' : 'vs i+1';
        const hv = computed.volArr[hoverArrIdx] ?? 0;
        const hSign = computed.volSigns[hoverArrIdx] ?? 0;
        ctx.font = '600 11px "JetBrains Mono", monospace';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'top';
        ctx.fillStyle = theme.subtext;
        const vLbl = `${metricName} (${cmpLabel}) `;
        ctx.fillText(vLbl, 12, volPane.top + 6);
        ctx.fillStyle = hSign > 0 ? theme.up : hSign < 0 ? theme.down : theme.flat;
        ctx.fillText(formatCompact(hv), 12 + ctx.measureText(vLbl).width, volPane.top + 6);

        // Right-axis volume pill
        const curVol = computed.volArr[rows.length - 1] ?? 0;
        const curSign = computed.volSigns[rows.length - 1] ?? 0;
        drawAxisPill(
          volPane.top + volPane.height * 0.5,
          formatCompact(curVol),
          curSign > 0 ? theme.up : curSign < 0 ? theme.down : theme.flat
        );
      }

      // ======================== PANE 3: RSI ========================
      if (rsiPane && computed.rsi) {
        const { rsi, rsiMa } = computed.rsi;
        const padT = 22;
        const padB = 8;
        const uH = Math.max(12, rsiPane.height - padT - padB);
        const rsiToY = (v: number) => rsiPane.top + padT + uH * (1 - v / 100);

        ctx.save();
        ctx.beginPath();
        ctx.rect(0, rsiPane.top, layout.plotW, rsiPane.height);
        ctx.clip();

        // 30-70 band fill
        const y70 = rsiToY(70);
        const y30 = rsiToY(30);
        ctx.fillStyle = dark ? 'rgba(171, 71, 188, 0.10)' : 'rgba(126, 87, 194, 0.08)';
        ctx.fillRect(0, y70, layout.plotW, y30 - y70);

        ctx.strokeStyle = theme.subtext;
        ctx.lineWidth = 0.8;
        ctx.setLineDash([3, 3]);
        for (const lvl of [70, 50, 30]) {
          const ly = rsiToY(lvl);
          ctx.beginPath();
          ctx.moveTo(0, ly);
          ctx.lineTo(layout.plotW, ly);
          ctx.stroke();
        }
        ctx.setLineDash([]);

        // RSI Line (nulls skipped cleanly -> strict warm-up)
        ctx.strokeStyle = '#8e24aa';
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        let st = false;
        for (const i of decimatedIdx) {
          const v = rsi[i];
          if (v === null) {
            st = false;
            continue;
          }
          const x = arrIdxToX(i);
          const y = rsiToY(v);
          if (!st) {
            ctx.moveTo(x, y);
            st = true;
          } else ctx.lineTo(x, y);
        }
        ctx.stroke();

        // RSI MA Line
        ctx.strokeStyle = '#f59e0b';
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        st = false;
        for (const i of decimatedIdx) {
          const v = rsiMa[i];
          if (v === null) {
            st = false;
            continue;
          }
          const x = arrIdxToX(i);
          const y = rsiToY(v);
          if (!st) {
            ctx.moveTo(x, y);
            st = true;
          } else ctx.lineTo(x, y);
        }
        ctx.stroke();
        ctx.restore();

        ctx.strokeStyle = theme.border;
        ctx.beginPath();
        ctx.moveTo(0, rsiPane.top + 0.5);
        ctx.lineTo(size.width, rsiPane.top + 0.5);
        ctx.stroke();

        // Axis ticks & readout
        ctx.fillStyle = theme.subtext;
        ctx.font = '500 10px "JetBrains Mono", monospace';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        ctx.fillText('70.00', layout.plotW + 8, y70);
        ctx.fillText('30.00', layout.plotW + 8, y30);

        const hRsi = rsi[hoverArrIdx];
        const hRsiMa = rsiMa[hoverArrIdx];
        ctx.font = '600 11px "JetBrains Mono", monospace';
        ctx.textBaseline = 'top';
        ctx.fillStyle = theme.subtext;
        const rHead = `RSI(${indicators.rsiPeriod}) `;
        ctx.fillText(rHead, 12, rsiPane.top + 5);
        const rw1 = ctx.measureText(rHead).width;
        ctx.fillStyle = '#ab47bc';
        const rValTxt = hRsi !== null && hRsi !== undefined ? `${hRsi.toFixed(2)} ` : 'warm-up ';
        ctx.fillText(rValTxt, 12 + rw1, rsiPane.top + 5);
        ctx.fillStyle = '#f59e0b';
        if (hRsiMa !== null && hRsiMa !== undefined) {
          ctx.fillText(hRsiMa.toFixed(2), 12 + rw1 + ctx.measureText(rValTxt).width, rsiPane.top + 5);
        }

        const lastRsi = rsi[rows.length - 1];
        if (lastRsi !== null && lastRsi !== undefined) {
          drawAxisPill(rsiToY(lastRsi), lastRsi.toFixed(2), '#8e24aa');
        }
      }

      // ======================== PANE 4: MACD ========================
      if (macdPane && computed.macd) {
        const { macd, signal, hist } = computed.macd;
        let maxAbs = 0.05;
        for (let i = s; i < e; i++) {
          const m = macd[i];
          const sg = signal[i];
          const h = hist[i];
          if (m !== null) maxAbs = Math.max(maxAbs, Math.abs(m));
          if (sg !== null) maxAbs = Math.max(maxAbs, Math.abs(sg));
          if (h !== null) maxAbs = Math.max(maxAbs, Math.abs(h));
        }
        maxAbs *= 1.15;
        const padT = 22;
        const padB = 8;
        const uH = Math.max(12, macdPane.height - padT - padB);
        const macdToY = (v: number) => macdPane.top + padT + uH * (1 - (v + maxAbs) / (2 * maxAbs));
        const yZero = macdToY(0);

        ctx.save();
        ctx.beginPath();
        ctx.rect(0, macdPane.top, layout.plotW, macdPane.height);
        ctx.clip();

        ctx.strokeStyle = theme.grid;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(0, yZero);
        ctx.lineTo(layout.plotW, yZero);
        ctx.stroke();
        ctx.setLineDash([]);

        // Histogram bars
        const barW = Math.max(1, Math.min(7, (layout.plotW / visCount) * 0.65));
        for (const i of decimatedIdx) {
          const hv = hist[i];
          if (hv === null) continue;
          const x = arrIdxToX(i);
          const y = macdToY(hv);
          ctx.fillStyle = hv >= 0 ? 'rgba(8, 153, 129, 0.72)' : 'rgba(242, 54, 69, 0.72)';
          ctx.fillRect(x - barW / 2, Math.min(y, yZero), barW, Math.max(1, Math.abs(yZero - y)));
        }

        const drawMacdLine = (arr: (number | null)[], col: string) => {
          ctx.strokeStyle = col;
          ctx.lineWidth = 1.5;
          ctx.beginPath();
          let st = false;
          for (const i of decimatedIdx) {
            const v = arr[i];
            if (v === null) {
              st = false;
              continue;
            }
            const x = arrIdxToX(i);
            const y = macdToY(v);
            if (!st) {
              ctx.moveTo(x, y);
              st = true;
            } else ctx.lineTo(x, y);
          }
          ctx.stroke();
        };
        drawMacdLine(macd, '#2962ff');
        drawMacdLine(signal, '#ff6d00');
        ctx.restore();

        ctx.strokeStyle = theme.border;
        ctx.beginPath();
        ctx.moveTo(0, macdPane.top + 0.5);
        ctx.lineTo(size.width, macdPane.top + 0.5);
        ctx.stroke();

        ctx.fillStyle = theme.subtext;
        ctx.font = '500 10px "JetBrains Mono", monospace';
        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        ctx.fillText('0.000', layout.plotW + 8, yZero);

        const hm = macd[hoverArrIdx];
        const hs = signal[hoverArrIdx];
        const hh = hist[hoverArrIdx];
        ctx.font = '600 11px "JetBrains Mono", monospace';
        ctx.textBaseline = 'top';
        ctx.fillStyle = theme.subtext;
        const mLbl = `MACD(${indicators.macdFast},${indicators.macdSlow},${indicators.macdSignal}) `;
        ctx.fillText(mLbl, 12, macdPane.top + 5);
        let cx = 12 + ctx.measureText(mLbl).width;
        if (hh !== null && hh !== undefined) {
          ctx.fillStyle = hh >= 0 ? theme.up : theme.down;
          const t1 = `${hh.toFixed(3)} `;
          ctx.fillText(t1, cx, macdPane.top + 5);
          cx += ctx.measureText(t1).width;
        }
        if (hm !== null && hm !== undefined) {
          ctx.fillStyle = '#2962ff';
          const t2 = `${hm.toFixed(3)} `;
          ctx.fillText(t2, cx, macdPane.top + 5);
          cx += ctx.measureText(t2).width;
        }
        if (hs !== null && hs !== undefined) {
          ctx.fillStyle = '#ff6d00';
          ctx.fillText(hs.toFixed(3), cx, macdPane.top + 5);
        }

        const lastM = macd[rows.length - 1];
        if (lastM !== null && lastM !== undefined) {
          drawAxisPill(macdToY(lastM), lastM.toFixed(3), '#2962ff');
        }
      }

      // ======================== RIGHT & BOTTOM AXES ========================
      ctx.strokeStyle = theme.border;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(layout.plotW + 0.5, 0);
      ctx.lineTo(layout.plotW + 0.5, layout.totalH);
      ctx.moveTo(0, layout.totalH + 0.5);
      ctx.lineTo(size.width, layout.totalH + 0.5);
      ctx.stroke();

      ctx.fillStyle = theme.subtext;
      ctx.font = '500 10.5px "JetBrains Mono", monospace';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      for (const idx of xTickArrIndices) {
        const r = rows[idx];
        if (!r) continue;
        const gx = arrIdxToX(idx);
        const lbl =
          axisMode === 'index'
            ? `#${r.roundIdx} ${formatAxisTime(r.timestampMs)}`
            : formatAxisTime(r.timestampMs);
        ctx.fillText(lbl, Math.max(42, Math.min(layout.plotW - 42, gx)), layout.totalH + BOTTOM_AXIS_H / 2);
      }

      // ======================== SYNCHRONIZED CROSSHAIR ========================
      if (hoverPos && hoverPos.x >= 0 && hoverPos.x <= layout.plotW && hoverPos.y >= 0 && hoverPos.y <= layout.totalH) {
        const cx = Math.round(arrIdxToX(hoverArrIdx)) + 0.5;
        const cy = Math.round(hoverPos.y) + 0.5;
        ctx.strokeStyle = theme.crosshair;
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 4]);
        ctx.beginPath();
        ctx.moveTo(cx, 0);
        ctx.lineTo(cx, layout.totalH);
        ctx.moveTo(0, cy);
        ctx.lineTo(layout.plotW, cy);
        ctx.stroke();
        ctx.setLineDash([]);

        // Bottom X-axis crosshair pill
        const xTxt = `${formatCrosshairTime(hoverRow.timestampMs)} · #${hoverRow.roundIdx}`;
        ctx.font = '600 10.5px "JetBrains Mono", monospace';
        const pw = ctx.measureText(xTxt).width + 16;
        const px = Math.max(2, Math.min(layout.plotW - pw - 2, cx - pw / 2));
        ctx.fillStyle = theme.pillBg;
        ctx.beginPath();
        ctx.roundRect(px, layout.totalH + 3, pw, 20, 3);
        ctx.fill();
        ctx.fillStyle = theme.pillText;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(xTxt, px + pw / 2, layout.totalH + 13);

        // Right Y-axis crosshair pill for hovered pane
        if (hoverPos.y <= pricePane.top + pricePane.height) {
          const pVal = yToPrice(hoverPos.y, pricePane);
          drawAxisPill(hoverPos.y, `${pVal.toFixed(2)}x`, theme.pillBg, theme.pillText);
        } else if (rsiPane && hoverPos.y >= rsiPane.top && hoverPos.y <= rsiPane.top + rsiPane.height) {
          const rVal = 100 * (1 - (hoverPos.y - rsiPane.top - 22) / Math.max(12, rsiPane.height - 30));
          drawAxisPill(hoverPos.y, `${Math.max(0, Math.min(100, rVal)).toFixed(2)}`, theme.pillBg, theme.pillText);
        }
      }

      ctx.restore();
    });

    return () => cancelAnimationFrame(raf);
  }, [
    size,
    rows,
    viewRange,
    computed,
    indicators,
    axisMode,
    yScaleMode,
    priceYBounds,
    layout,
    hoverPos,
    drawings,
    selectedDrawingId,
    hideDrawings,
    draftAnchor,
    measureBox,
    toolMode,
    dark,
  ]);

  // Mouse handlers (2D cursor-anchored X & Y zoom)
  const scaleYBoundsAtNorm = (
    origMin: number,
    origMax: number,
    norm: number,
    factor: number
  ): { min: number; max: number } => {
    const safeNorm = Math.max(0.02, Math.min(0.98, norm));
    if (yScaleMode === 'log') {
      const lMin = Math.log10(Math.max(0.1, origMin));
      const lMax = Math.log10(Math.max(0.2, origMax));
      const lSpan = Math.max(0.04, lMax - lMin);
      const nextLSpan = Math.max(0.04, Math.min(4.8, lSpan * factor));
      const lAnchor = lMin + safeNorm * lSpan;
      let newLMin = lAnchor - safeNorm * nextLSpan;
      let newLMax = newLMin + nextLSpan;
      const minLog = Math.log10(0.5);
      if (newLMin < minLog) {
        newLMin = minLog;
        newLMax = Math.max(minLog + 0.04, lAnchor + (1 - safeNorm) * nextLSpan);
      }
      return { min: Math.pow(10, newLMin), max: Math.pow(10, newLMax) };
    }
    const span = Math.max(0.4, origMax - origMin);
    const nextSpan = Math.max(0.4, Math.min(50000, span * factor));
    const anchor = origMin + safeNorm * span;
    let newMin = anchor - safeNorm * nextSpan;
    let newMax = newMin + nextSpan;
    if (newMin < 0) {
      newMin = 0;
      newMax = Math.max(0.4, newMax);
    }
    return { min: newMin, max: newMax };
  };

  const handleWheel = (e: React.WheelEvent<HTMLCanvasElement>) => {
    e.preventDefault();
    if (rows.length === 0) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    const pricePane = layout.panes[0];
    const factor = e.deltaY > 0 ? 1.15 : 0.87;

    // Cursor-anchored Y-axis zoom when Shift/Alt held or wheeling over right Y-axis gutter
    if (
      (e.shiftKey || e.altKey || mx > layout.plotW) &&
      pricePane &&
      my <= pricePane.top + pricePane.height
    ) {
      const usable = Math.max(20, pricePane.height - 40);
      const norm = 1 - (my - pricePane.top - 26) / usable;
      onToggleAutoScale(false);
      setManualYBounds((prev) => {
        const base = prev ?? priceYBounds;
        return scaleYBoundsAtNorm(base.min, base.max, norm, factor);
      });
      return;
    }

    // Cursor-anchored X-axis zoom keeping the hovered round/timestamp stationary under mx
    const frac = Math.max(0, Math.min(1, mx / Math.max(1, layout.plotW)));

    setViewRange((prev) => {
      const span = Math.max(1, prev.end - prev.start);
      if (axisMode === 'time') {
        const sIdx = Math.max(0, Math.min(rows.length - 1, Math.floor(prev.start)));
        const eIdx = Math.max(sIdx, Math.min(rows.length - 1, Math.ceil(prev.end) - 1));
        const sTs = rows[sIdx].timestampMs;
        const eTs = Math.max(sTs + 1000, rows[eIdx].timestampMs);
        const totalTsSpan = Math.max(1000, rows[rows.length - 1].timestampMs - rows[0].timestampMs);
        const anchorTs = sTs + frac * (eTs - sTs);
        const nextTsSpan = Math.max(15000, Math.min(totalTsSpan, (eTs - sTs) * factor));
        let targetStartTs = anchorTs - frac * nextTsSpan;
        let targetEndTs = anchorTs + (1 - frac) * nextTsSpan;
        if (targetStartTs < rows[0].timestampMs) {
          targetStartTs = rows[0].timestampMs;
          targetEndTs = Math.min(rows[rows.length - 1].timestampMs, targetStartTs + nextTsSpan);
        }
        if (targetEndTs > rows[rows.length - 1].timestampMs) {
          targetEndTs = rows[rows.length - 1].timestampMs;
          targetStartTs = Math.max(rows[0].timestampMs, targetEndTs - nextTsSpan);
        }
        const findTsPos = (ts: number): number => {
          let lo = 0;
          let hi = rows.length - 1;
          while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (rows[mid].timestampMs < ts) lo = mid + 1;
            else hi = mid;
          }
          return lo;
        };
        let start = findTsPos(targetStartTs);
        let end = Math.max(start + 1, findTsPos(targetEndTs) + 1);
        if (end - start < 20) {
          const anchorIdx = findTsPos(anchorTs);
          start = Math.max(0, Math.round(anchorIdx - frac * 20));
          end = Math.min(rows.length, start + 20);
          start = Math.max(0, end - 20);
        }
        if (start <= 40) onNeedEarlierHistory();
        return { start, end };
      }

      const nextSpan = Math.max(20, Math.min(rows.length, span * factor));
      const anchor = prev.start + frac * span;
      let start = anchor - frac * nextSpan;
      let end = start + nextSpan;
      if (start < 0) {
        start = 0;
        end = Math.min(rows.length, nextSpan);
      }
      if (end > rows.length) {
        end = rows.length;
        start = Math.max(0, end - nextSpan);
      }
      if (start <= 40) onNeedEarlierHistory();
      return { start, end };
    });
  };

  const handleMouseDown = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    const pricePane = layout.panes[0];

    // Right Y-axis drag -> cursor-anchored manual Y zoom
    if (mx > layout.plotW && my <= pricePane.top + pricePane.height) {
      const usable = Math.max(20, pricePane.height - 40);
      const anchorNorm = 1 - (my - pricePane.top - 26) / usable;
      onToggleAutoScale(false);
      dragRef.current = {
        kind: 'yscale',
        startY: my,
        origMin: priceYBounds.min,
        origMax: priceYBounds.max,
        anchorNorm,
      };
      return;
    }

    if (mx > layout.plotW || my > layout.totalH) return;

    const arrIdx = xToArrIdx(mx);
    const hoveredTick = rows[arrIdx];
    const snappedY =
      magnetSnap && hoveredTick ? hoveredTick.crash : Math.max(1.0, yToPrice(my, pricePane));

    // Drawing placement tools
    if (toolMode === 'sr_level' && my <= pricePane.height) {
      const kind = snappedY >= indicators.threshold ? 'resistance' : 'support';
      onAddDrawing({
        id: `d_${Date.now().toString(36)}`,
        type: 'sr_level',
        y: Number(snappedY.toFixed(2)),
        kind,
        color: kind === 'resistance' ? '#f23645' : '#089981',
        label: `${kind === 'resistance' ? 'R' : 'S'} (${snappedY.toFixed(2)}x)`,
      });
      return;
    }

    if ((toolMode === 'trendline' || toolMode === 'sr_zone') && my <= pricePane.height && hoveredTick) {
      if (!draftAnchor) {
        setDraftAnchor({ roundIdx: hoveredTick.roundIdx, yVal: snappedY });
      } else {
        if (toolMode === 'trendline') {
          onAddDrawing({
            id: `d_${Date.now().toString(36)}`,
            type: 'trendline',
            x0: draftAnchor.roundIdx,
            y0: Number(draftAnchor.yVal.toFixed(2)),
            x1: hoveredTick.roundIdx,
            y1: Number(snappedY.toFixed(2)),
            color: '#2962ff',
            label: 'Trend Line',
          });
        } else {
          const low = Math.min(draftAnchor.yVal, snappedY);
          const high = Math.max(draftAnchor.yVal, snappedY);
          const kind = low < indicators.threshold ? 'support' : 'resistance';
          onAddDrawing({
            id: `d_${Date.now().toString(36)}`,
            type: 'sr_zone',
            x0: draftAnchor.roundIdx,
            x1: hoveredTick.roundIdx,
            y0: Number(low.toFixed(2)),
            y1: Number(high.toFixed(2)),
            kind,
            color: kind === 'support' ? '#089981' : '#f23645',
            label: `${kind === 'support' ? 'Support' : 'Resistance'} ${low.toFixed(2)}–${high.toFixed(2)}x`,
          });
        }
        setDraftAnchor(null);
      }
      return;
    }

    if (toolMode === 'measure' && my <= pricePane.height && hoveredTick) {
      if (!draftAnchor) {
        setMeasureBox(null);
        setDraftAnchor({ roundIdx: hoveredTick.roundIdx, yVal: snappedY });
      } else {
        setMeasureBox({
          x0: draftAnchor.roundIdx,
          y0: draftAnchor.yVal,
          x1: hoveredTick.roundIdx,
          y1: snappedY,
        });
        setDraftAnchor(null);
      }
      return;
    }

    // Check drawing selection / drag in crosshair mode
    const hit = hitTestDrawing(mx, my, pricePane);
    if (hit) {
      onSelectDrawing(hit.drawing.id);
      dragRef.current = {
        kind: 'drawing',
        drawing: hit.drawing,
        handle: hit.handle,
        startMouseX: mx,
        startMouseY: my,
      };
      return;
    }

    onSelectDrawing(null);
    dragRef.current = {
      kind: 'pan',
      startX: mx,
      origStart: viewRange.start,
      origEnd: viewRange.end,
    };
  };

  const handleMouseMove = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    setHoverPos({ x: mx, y: my });

    const drag = dragRef.current;
    if (!drag) return;

    const pricePane = layout.panes[0];

    if (drag.kind === 'pan') {
      const span = drag.origEnd - drag.origStart;
      const dx = mx - drag.startX;
      const deltaIdx = -(dx / Math.max(1, layout.plotW)) * span;
      let start = drag.origStart + deltaIdx;
      let end = drag.origEnd + deltaIdx;
      if (start < 0) {
        start = 0;
        end = span;
      }
      if (end > rows.length) {
        end = rows.length;
        start = Math.max(0, end - span);
      }
      if (start <= 40) onNeedEarlierHistory();
      setViewRange({ start, end });
    } else if (drag.kind === 'yscale') {
      const dy = my - drag.startY;
      const factor = Math.exp(dy * 0.005);
      setManualYBounds(
        scaleYBoundsAtNorm(drag.origMin, drag.origMax, drag.anchorNorm, factor)
      );
    } else if (drag.kind === 'drawing') {
      const d = drag.drawing;
      const curArrIdx = xToArrIdx(mx);
      const curTick = rows[curArrIdx];
      const curY = Math.max(1.0, Number(yToPrice(my, pricePane).toFixed(2)));
      if (!curTick) return;

      if (d.type === 'sr_level') {
        const kind = curY >= indicators.threshold ? 'resistance' : 'support';
        onUpdateDrawing({
          ...d,
          y: curY,
          kind,
          color: kind === 'resistance' ? '#f23645' : '#089981',
          label: `${kind === 'resistance' ? 'R' : 'S'} (${curY.toFixed(2)}x)`,
        });
      } else if (d.type === 'trendline') {
        if (drag.handle === 'p0') {
          onUpdateDrawing({ ...d, x0: curTick.roundIdx, y0: curY });
        } else if (drag.handle === 'p1') {
          onUpdateDrawing({ ...d, x1: curTick.roundIdx, y1: curY });
        } else {
          const prevIdx = xToArrIdx(drag.startMouseX);
          const prevY = yToPrice(drag.startMouseY, pricePane);
          const dIdx = curTick.roundIdx - (rows[prevIdx]?.roundIdx ?? curTick.roundIdx);
          const yRatio = curY / Math.max(0.01, prevY);
          const dVal = curY - prevY;
          onUpdateDrawing({
            ...d,
            x0: d.x0 + dIdx,
            x1: d.x1 + dIdx,
            y0: Math.max(1.0, Number((yScaleMode === 'log' ? d.y0 * yRatio : d.y0 + dVal).toFixed(2))),
            y1: Math.max(1.0, Number((yScaleMode === 'log' ? d.y1 * yRatio : d.y1 + dVal).toFixed(2))),
          });
        }
      } else if (d.type === 'sr_zone') {
        if (drag.handle === 'p0') {
          onUpdateDrawing({ ...d, x0: curTick.roundIdx, y0: curY });
        } else if (drag.handle === 'p1') {
          onUpdateDrawing({ ...d, x1: curTick.roundIdx, y1: curY });
        } else {
          const prevIdx = xToArrIdx(drag.startMouseX);
          const prevY = yToPrice(drag.startMouseY, pricePane);
          const dIdx = curTick.roundIdx - (rows[prevIdx]?.roundIdx ?? curTick.roundIdx);
          const yRatio = curY / Math.max(0.01, prevY);
          const dVal = curY - prevY;
          onUpdateDrawing({
            ...d,
            x0: d.x0 + dIdx,
            x1: d.x1 + dIdx,
            y0: Math.max(1.0, Number((yScaleMode === 'log' ? d.y0 * yRatio : d.y0 + dVal).toFixed(2))),
            y1: Math.max(1.0, Number((yScaleMode === 'log' ? d.y1 * yRatio : d.y1 + dVal).toFixed(2))),
          });
        }
      }
    }
  };

  const handleMouseUp = () => {
    dragRef.current = null;
  };

  const handleDoubleClick = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    if (mx > layout.plotW) {
      onToggleAutoScale(true);
      setManualYBounds(null);
    }
  };

  return (
    <div ref={containerRef} className="relative w-full h-full select-none overflow-hidden">
      <canvas
        ref={canvasRef}
        onWheel={handleWheel}
        onMouseDown={handleMouseDown}
        onMouseMove={handleMouseMove}
        onMouseUp={handleMouseUp}
        onMouseLeave={() => {
          dragRef.current = null;
          setHoverPos(null);
        }}
        onDoubleClick={handleDoubleClick}
        className={`block w-full h-full ${
          toolMode === 'crosshair' ? 'cursor-crosshair' : 'cursor-cell'
        }`}
      />
      {draftAnchor && (
        <div className="pointer-events-none absolute top-3 right-24 rounded border border-blue-500/40 bg-blue-600/90 px-2.5 py-1 text-xs font-medium text-white shadow-sm">
          Anchor 1 locked at {draftAnchor.yVal.toFixed(2)}x — click point 2
        </div>
      )}
    </div>
  );
};
