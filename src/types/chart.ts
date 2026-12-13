export interface RoundTick {
  roundIdx: number;
  timestampMs: number;
  timestampIso: string;
  crash: number;
  totalBets: number;
  players: number;
  sessionId: string;
}

export type VolumeMetricMode = 'totalBets' | 'players';
export type VolumeCompareMode = 'prev' | 'next';
export type AxisMode = 'index' | 'time';
export type YScaleMode = 'log' | 'linear';
export type DrawingToolMode = 'crosshair' | 'trendline' | 'sr_level' | 'sr_zone' | 'measure';

export type DrawingObject =
  | {
      id: string;
      type: 'trendline';
      x0: number; // roundIdx
      y0: number;
      x1: number; // roundIdx
      y1: number;
      color: string;
      label: string;
    }
  | {
      id: string;
      type: 'sr_level';
      y: number;
      kind: 'support' | 'resistance';
      color: string;
      label: string;
    }
  | {
      id: string;
      type: 'sr_zone';
      x0: number;
      x1: number;
      y0: number;
      y1: number;
      kind: 'support' | 'resistance';
      color: string;
      label: string;
    };

export interface IndicatorConfig {
  showMA: boolean;
  maPeriod: number;
  showBB: boolean;
  bbPeriod: number;
  bbStd: number;
  showRSI: boolean;
  rsiPeriod: number;
  rsiMaPeriod: number;
  showMACD: boolean;
  macdFast: number;
  macdSlow: number;
  macdSignal: number;
  showVolume: boolean;
  volumeMetric: VolumeMetricMode;
  volumeCompare: VolumeCompareMode;
  showVolumeMA: boolean;
  volumeMaPeriod: number;
  threshold: number;
}

export type FeedState = 'ONLINE' | 'BACKOFF' | 'STALE' | 'PAUSED';

export interface FeedHealth {
  state: FeedState;
  totalAvailableRows: number;
  loadedRows: number;
  chunkLoads: number;
  dedupDropped: number;
  reorderedCount: number;
  consecutiveErrors: number;
  backoffMs: number;
  lastIngestMs: number;
  lastError: string;
}
