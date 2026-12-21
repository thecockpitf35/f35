export interface RoundRecord {
  round_number: number;
  timestamp: string;
  crash_multiplier: number;
  round_duration_seconds?: number;
  total_bets_placed?: number;
  bets_won?: number;
  bets_lost?: number;
  player_count_peak?: number;
}

export type QuadrantType =
  | 'Q1_NORMAL_COLD'
  | 'Q2_CONFIRMED_COLD_SHIFT'
  | 'Q3_NORMAL_HOT'
  | 'Q4_CONFIRMED_HOT_SHIFT';

export type GovernorPosture = 'BASELINE' | 'DEFENSIVE' | 'AGGRESSIVE';

export type SignalType = 'BET' | 'WAIT' | 'STOP';

export type SecondaryState =
  | 'IDLE'
  | 'WAITING_BET_1'
  | 'BET_1_PENDING'
  | 'SKIPPING_ROUND'
  | 'COMPOUNDING'
  | 'COMPOUNDING_PENDING'
  | 'COMPLETED'
  | 'FAILED';

export interface CockpitConfig {
  autoBetEnabled: boolean;
  dryRun: boolean;
  dryRunBalance: number;
  realBalance: number;
  reservedProfitsBanked: number;
  wagerableBalance: number;
  baseUnit: number;
  minStake: number;
  baseT: number;
  baseM: number;
  profitTarget: number;
  stopLoss: number;
  pureMartingale: boolean;
  nroDynamicTM: boolean;
  adjusterLocked: boolean;
  recoveryEnabled: boolean;
  panel1Enabled: boolean;
  panel2Enabled: boolean;
  secondaryTargetMode: string;
  secTargetMin: number;
  secTargetMax: number;
  secLossCooldownRounds: number;
  secConsecutiveHitsRequired: number;
  secRequalifyWindow: number;
  secRequalifyHits: number;
  profitRetainFraction: number;
  autoRollForward: boolean;
}

export interface EngineState {
  currentStreak: number;
  currentHotStreak: number;
  currentT: number;
  currentM: number;
  martingaleStep: number;
  martingaleStartStake: number;
  activeBetSequence: boolean;
  profit: number;
  grossLoss: number;
  lastSignal: SignalType;
  lastStake: number;
  lastReason: string;
  cooldownRemaining: number;
  inCooldown: boolean;
  quadrant: QuadrantType;
  quadrantStreak: number;
  action: string;
  stakeMult: number;
  signalStrength: number;
  etiShort: number;
  etiMedium: number;
  etiLong: number;
  etiPhase: 'COLD' | 'HOT' | 'EQUILIBRIUM';
  etiTrend: string;
  chisqPValue: number;
  chisqSig: boolean;
  p_hat: number;
  governorPosture: GovernorPosture;
  csgStreak: number;
  hsgStreak: number;
  secState: SecondaryState;
  secCurrentStake: number;
  secTargetMultiplier: number;
  secCompoundStep: number;
  secTargetRounds: number;
  pendingRecoveryStake: number;
  craAction?: string;
  craRiskLevel?: string;
  craMaxStake?: number;
  craReason?: string;
  sequenceContractM?: number | null;
  sequenceContractT?: number | null;
  hunterState?: string;
  hunterTier?: string;
  hunterScore?: number;
  hunterTarget?: number;
  hunterStake?: number;
  tailLockActive?: boolean;
  fusionScore?: number;
  fusionPhat?: number;
  spellSigma?: number;
  sgFrozen?: boolean;
  sgPending?: number;
}
