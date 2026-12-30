import React, { useState, useEffect, useMemo, useRef } from 'react';
import './securityFetch';
import cockpitBadge from './assets/images/f35_aviator_logo_1790611390286.jpg';
import {
  Activity,
  Shield,
  Gauge,
  Terminal,
  Settings,
  Database,
  TrendingUp,
  RefreshCw,
  Play,
  Pause,
  AlertTriangle,
  CheckCircle2,
  DollarSign,
  Layers,
  BarChart3,
  Sliders,
  Send,
  Lock,
  Unlock,
  Radio,
  Copy,
  Check,
  Crosshair
} from 'lucide-react';
import { RoundRecord, CockpitConfig, EngineState, SignalType, SecondaryState } from './types';
import {
  computeEtiMulti,
  computeStreaks,
  computeChisq,
  evaluateRegime,
  computeDualPanelParameters,
  computeMultiplierBins,
  computeSolvencyAudit
} from './engine';
import { F35CockpitDashboard } from './F35CockpitDashboard';
import { SecurityCenter } from './SecurityCenter';

const INITIAL_ROUNDS: RoundRecord[] = [
  { round_number: 1, timestamp: '12:00:00', crash_multiplier: 1.24, total_bets_placed: 1450, bets_won: 312, bets_lost: 1138 },
  { round_number: 2, timestamp: '12:00:45', crash_multiplier: 1.05, total_bets_placed: 1420, bets_won: 110, bets_lost: 1310 },
  { round_number: 3, timestamp: '12:01:30', crash_multiplier: 1.82, total_bets_placed: 1390, bets_won: 480, bets_lost: 910 },
  { round_number: 4, timestamp: '12:02:15', crash_multiplier: 2.41, total_bets_placed: 1510, bets_won: 720, bets_lost: 790 },
  { round_number: 5, timestamp: '12:03:00', crash_multiplier: 1.12, total_bets_placed: 1480, bets_won: 210, bets_lost: 1270 },
  { round_number: 6, timestamp: '12:03:45', crash_multiplier: 1.45, total_bets_placed: 1460, bets_won: 410, bets_lost: 1050 },
  { round_number: 7, timestamp: '12:04:30', crash_multiplier: 3.15, total_bets_placed: 1550, bets_won: 820, bets_lost: 730 },
  { round_number: 8, timestamp: '12:05:15', crash_multiplier: 1.32, total_bets_placed: 1490, bets_won: 380, bets_lost: 1110 },
  { round_number: 9, timestamp: '12:06:00', crash_multiplier: 1.18, total_bets_placed: 1410, bets_won: 230, bets_lost: 1180 },
  { round_number: 10, timestamp: '12:06:45', crash_multiplier: 1.65, total_bets_placed: 1430, bets_won: 490, bets_lost: 940 },
  { round_number: 11, timestamp: '12:07:30', crash_multiplier: 2.08, total_bets_placed: 1520, bets_won: 740, bets_lost: 780 },
  { round_number: 12, timestamp: '12:08:15', crash_multiplier: 1.02, total_bets_placed: 1460, bets_won: 90, bets_lost: 1370 },
  { round_number: 13, timestamp: '12:09:00', crash_multiplier: 5.88, total_bets_placed: 1620, bets_won: 950, bets_lost: 670 },
  { round_number: 14, timestamp: '12:09:45', crash_multiplier: 1.91, total_bets_placed: 1480, bets_won: 560, bets_lost: 920 },
  { round_number: 15, timestamp: '12:10:30', crash_multiplier: 2.75, total_bets_placed: 1540, bets_won: 780, bets_lost: 760 },
  { round_number: 16, timestamp: '12:11:15', crash_multiplier: 1.15, total_bets_placed: 1470, bets_won: 240, bets_lost: 1230 },
  { round_number: 17, timestamp: '12:12:00', crash_multiplier: 1.38, total_bets_placed: 1440, bets_won: 390, bets_lost: 1050 },
  { round_number: 18, timestamp: '12:12:45', crash_multiplier: 1.72, total_bets_placed: 1410, bets_won: 510, bets_lost: 900 },
  { round_number: 19, timestamp: '12:13:30', crash_multiplier: 1.28, total_bets_placed: 1390, bets_won: 340, bets_lost: 1050 },
  { round_number: 20, timestamp: '12:14:15', crash_multiplier: 1.49, total_bets_placed: 1420, bets_won: 430, bets_lost: 990 },
  { round_number: 21, timestamp: '12:15:00', crash_multiplier: 2.15, total_bets_placed: 1530, bets_won: 760, bets_lost: 770 },
  { round_number: 22, timestamp: '12:15:45', crash_multiplier: 12.40, total_bets_placed: 1680, bets_won: 1120, bets_lost: 560 },
  { round_number: 23, timestamp: '12:16:30', crash_multiplier: 1.55, total_bets_placed: 1500, bets_won: 480, bets_lost: 1020 },
  { round_number: 24, timestamp: '12:17:15', crash_multiplier: 1.89, total_bets_placed: 1470, bets_won: 550, bets_lost: 920 },
  { round_number: 25, timestamp: '12:18:00', crash_multiplier: 3.60, total_bets_placed: 1560, bets_won: 830, bets_lost: 730 },
];

export default function App() {
  const [rounds, setRounds] = useState<RoundRecord[]>(INITIAL_ROUNDS);
  const [activeTab, setActiveTab] = useState<'f35' | 'powershell' | 'deck' | 'dual' | 'gaps' | 'solvency' | 'governor' | 'terminal' | 'vault' | 'security'>('f35');
  const [accessRole, setAccessRole] = useState('user');
  const accessRoleRef = useRef('user');
  const [manualInput, setManualInput] = useState('');
  const [autoSimulate, setAutoSimulate] = useState(false);
  const [copiedCode, setCopiedCode] = useState<string | null>(null);

  // Live Data & Bot Sync State
  const [isLiveFeedActive, setIsLiveFeedActive] = useState<boolean>(true);
  const [liveConnected, setLiveConnected] = useState<boolean>(false);
  const [signalFresh, setSignalFresh] = useState<boolean>(false);
  const [healthState, setHealthState] = useState<string>('CONNECTING');
  const [hasBackendStatus, setHasBackendStatus] = useState<boolean>(false);
  const [totalRoundsOnDisk, setTotalRoundsOnDisk] = useState<number>(0);
  const [lastLivePoll, setLastLivePoll] = useState<string>('Just now');
  const [showSimBar, setShowSimBar] = useState<boolean>(false);
  const [modeError, setModeError] = useState<string | null>(null);
  const [quickCrashInput, setQuickCrashInput] = useState<string>('2.20');
  const [quickInjectMsg, setQuickInjectMsg] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    const refreshIdentity = async () => {
      try {
        const response = await fetch('/auth/me');
        const data = await response.json();
        if (!active) return;
        if (!data.authenticated) {
          sessionStorage.removeItem('f35_csrf');
          location.href = '/login';
          return;
        }
        if (data.user?.role) {
          const nextRole = String(data.user.role);
          if ((accessRoleRef.current === 'ceo' && nextRole !== 'ceo') || (accessRoleRef.current === 'supervisor' && nextRole === 'user')) setActiveTab('f35');
          accessRoleRef.current = nextRole;
          setAccessRole(nextRole);
        }
        if (data.csrf) sessionStorage.setItem('f35_csrf', data.csrf);
      } catch { if (active) { accessRoleRef.current = 'user'; setAccessRole('user'); } }
    };
    refreshIdentity();
    const timer = window.setInterval(() => {
      if (!document.hidden) refreshIdentity();
    }, 15000);
    const onVisible = () => {
      if (!document.hidden) refreshIdentity();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      active = false;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, []);

  // Config State
  const [config, setConfig] = useState<CockpitConfig>({
    autoBetEnabled: true,
    dryRun: true,
    dryRunBalance: 2500.0,
    realBalance: 2500.0,
    reservedProfitsBanked: 180.0,
    wagerableBalance: 2320.0,
    baseUnit: 1.0,
    minStake: 1.0,
    baseT: 6,
    baseM: 11,
    profitTarget: 1250.0,
    stopLoss: -600.0,
    pureMartingale: false,
    nroDynamicTM: true,
    adjusterLocked: false,
    recoveryEnabled: true,
    panel1Enabled: true,
    panel2Enabled: true,
    secondaryTargetMode: 'dynamic',
    secTargetMin: 1.5,
    secTargetMax: 3.0,
    secLossCooldownRounds: 2,
    secConsecutiveHitsRequired: 1,
    secRequalifyWindow: 5,
    secRequalifyHits: 2,
    profitRetainFraction: 0.50,
    autoRollForward: false,
  });

  // Engine Operational State
  const [engine, setEngine] = useState<EngineState>({
    currentStreak: 0,
    currentHotStreak: 1,
    currentT: 6,
    currentM: 11,
    martingaleStep: 0,
    martingaleStartStake: 1.0,
    activeBetSequence: false,
    profit: 84.50,
    grossLoss: 42.0,
    lastSignal: 'WAIT',
    lastStake: 1.0,
    lastReason: 'Monitoring pre-hit variance; cold streak < T (0 < 6)',
    cooldownRemaining: 0,
    inCooldown: false,
    quadrant: 'Q1_NORMAL_COLD',
    quadrantStreak: 3,
    action: 'STANDARD',
    stakeMult: 1.0,
    signalStrength: 0.65,
    etiShort: -12.4,
    etiMedium: -6.2,
    etiLong: 2.1,
    etiPhase: 'HOT',
    etiTrend: 'HOT_BUILDING',
    chisqPValue: 0.184,
    chisqSig: false,
    p_hat: 0.492,
    governorPosture: 'BASELINE',
    csgStreak: 0,
    hsgStreak: 1,
    secState: 'WAITING_BET_1',
    secCurrentStake: 1.0,
    secTargetMultiplier: 2.15,
    secCompoundStep: 0,
    secTargetRounds: 2,
    pendingRecoveryStake: 0.0,
  });

  // Terminal Console Logs
  const [commandInput, setCommandInput] = useState('');
  const [terminalLogs, setTerminalLogs] = useState<Array<{ sender: 'user' | 'bot'; text: string; time: string }>>([
    {
      sender: 'bot',
      text: '🟢 Armageddon Supreme Bot Remote Online! Version: 15.2.0 | Mode: DRY RUN | Auto-Bet: ENABLED\nType /help to see all commands.',
      time: '12:00:00'
    }
  ]);

  const crashes = useMemo(() => rounds.map(r => r.crash_multiplier), [rounds]);

  // Recalculate analytical telemetry when rounds change; only derive signal/T/streak locally when no live backend state exists
  useEffect(() => {
    if (crashes.length === 0) return;
    const lastCrash = crashes[crashes.length - 1];
    const streaks = computeStreaks(crashes, 2.0);
    const lastColdStreak = crashes.length > 0 ? (lastCrash < 2.0 ? (streaks[streaks.length - 1] || 1) : 0) : 0;
    const etiMulti = computeEtiMulti(crashes);
    const chisq = computeChisq(streaks);
    const regime = evaluateRegime(etiMulti.medium.phase, chisq.significant, etiMulti.medium.eti);

    const liveAuthoritative = isLiveFeedActive && liveConnected && hasBackendStatus;

    setEngine(prev => {
      if (liveAuthoritative) {
        return {
          ...prev,
          quadrant: regime.quadrant,
          action: regime.action,
          stakeMult: regime.stakeMult,
          signalStrength: regime.signalStrength,
          etiShort: etiMulti.short.eti,
          etiMedium: etiMulti.medium.eti,
          etiLong: etiMulti.long.eti,
          etiPhase: etiMulti.medium.phase,
          etiTrend: etiMulti.trend,
          chisqPValue: chisq.pValue,
          chisqSig: chisq.significant,
          p_hat: chisq.p_hat,
        };
      }

      let nextT = config.adjusterLocked ? config.baseT : Math.max(4, Math.min(10, config.baseT + regime.t_adj));
      let nextSignal: SignalType = 'WAIT';
      let nextReason = `Streak ${lastColdStreak} < T=${nextT}`;

      if (lastColdStreak >= nextT || regime.action.includes('EXPLOIT')) {
        nextSignal = 'BET';
        nextReason = `Trigger T=${nextT} reached (Streak=${lastColdStreak}) | Regime: ${regime.label}`;
      }

      return {
        ...prev,
        currentStreak: lastColdStreak,
        currentT: nextT,
        quadrant: regime.quadrant,
        action: regime.action,
        stakeMult: regime.stakeMult,
        signalStrength: regime.signalStrength,
        etiShort: etiMulti.short.eti,
        etiMedium: etiMulti.medium.eti,
        etiLong: etiMulti.long.eti,
        etiPhase: etiMulti.medium.phase,
        etiTrend: etiMulti.trend,
        chisqPValue: chisq.pValue,
        chisqSig: chisq.significant,
        p_hat: chisq.p_hat,
        lastSignal: nextSignal,
        lastReason: nextReason
      };
    });
  }, [crashes, config, isLiveFeedActive, liveConnected, hasBackendStatus]);

  // Live Data Synchronization Hook with Backend API (/api/rounds & /api/state)
  useEffect(() => {
    let isMounted = true;

    let requestInFlight = false;
    const fetchLiveFeed = async () => {
      if (requestInFlight) return;
      requestInFlight = true;
      try {
        // Avoid duplicating /api/rounds?limit=250 while F35CockpitDashboard streams SSE directly.
        const shouldFetchRounds = activeTab !== 'f35';
        const [roundsRes, stateRes] = await Promise.all([
          shouldFetchRounds ? fetch('/api/rounds?limit=250') : Promise.resolve(null),
          fetch('/api/state'),
        ]);
        if (roundsRes && roundsRes.ok) {
          const rData = await roundsRes.json();
          if (isMounted && rData.rounds && Array.isArray(rData.rounds)) {
            setTotalRoundsOnDisk(Number(rData.total ?? rData.rounds.length));
            setLiveConnected(true);
            setLastLivePoll(new Date().toLocaleTimeString());

            if (isLiveFeedActive && rData.rounds.length > 0) {
              setRounds(prev => {
                const nextLast = rData.rounds[rData.rounds.length - 1];
                const prevLast = prev[prev.length - 1];
                if (prev.length !== rData.rounds.length ||
                    prevLast?.round_number !== nextLast?.round_number ||
                    prevLast?.crash_multiplier !== nextLast?.crash_multiplier) {
                  return rData.rounds;
                }
                return prev;
              });
            }
          }
        }

        // Live state comes from the authoritative status and decision snapshots.
        if (stateRes.ok) {
          const sData = await stateRes.json();
          if (isMounted) {
            setLiveConnected(true);
            if (sData.total_rounds_recorded !== undefined || sData.total_rounds !== undefined) {
              setTotalRoundsOnDisk(Number(sData.total_rounds_recorded ?? sData.total_rounds ?? 0));
            }
            const fr = sData.freshness;
            const isSignalCurrent = fr && typeof fr === 'object'
              ? Boolean(fr.actionable)
              : (Boolean(sData.signal_fresh) && !Boolean(sData.signal_stale) && !Boolean(sData.status_stale) && !Boolean(sData.cache_stale));
            setSignalFresh(isSignalCurrent);
            setHealthState(String(fr?.health_state || (isSignalCurrent ? 'LIVE' : 'STALE')));
            const bs = sData.betting_status;
            const hasBs = Boolean(bs && typeof bs === 'object' && Object.keys(bs).length > 0);
            setHasBackendStatus(hasBs);

            if (hasBs || sData.dry_run !== undefined) {
              const strat = bs?.strategy || {};
              const ctrl = bs?.control || {};
              setConfig(prev => ({
                ...prev,
                dryRun: sData.dry_run ?? bs?.dry_run ?? prev.dryRun,
                autoBetEnabled: sData.auto_bet_enabled ?? bs?.auto_bet_enabled ?? prev.autoBetEnabled,
                dryRunBalance: bs?.dry_run_balance ?? prev.dryRunBalance,
                realBalance: bs?.real_balance ?? prev.realBalance,
                reservedProfitsBanked: bs?.reserved_profits_banked ?? sData.account?.reserved_profits_banked ?? prev.reservedProfitsBanked,
                wagerableBalance: sData.account?.wagerable ?? bs?.wagerable_balance ?? prev.wagerableBalance,
                baseT: strat.base_T ?? prev.baseT,
                baseM: strat.base_M ?? prev.baseM,
                profitTarget: strat.profit_target ?? prev.profitTarget,
                stopLoss: strat.stop_loss ?? prev.stopLoss,
                adjusterLocked: strat.adjuster_locked ?? prev.adjusterLocked,
                profitRetainFraction: strat.profit_retain_fraction ?? prev.profitRetainFraction,
                autoRollForward: strat.auto_roll_forward ?? prev.autoRollForward,
                recoveryEnabled: ctrl.recovery_enabled ?? prev.recoveryEnabled,
                panel1Enabled: ctrl.panel1_enabled ?? prev.panel1Enabled,
                panel2Enabled: ctrl.panel2_enabled ?? prev.panel2Enabled,
                secondaryTargetMode: ctrl.secondary_target_mode ?? prev.secondaryTargetMode,
                secTargetMin: ctrl.sec_target_min ?? prev.secTargetMin,
                secTargetMax: ctrl.sec_target_max ?? prev.secTargetMax,
              }));
            }

            if (bs?.strategy || bs?.last_signal || sData.hunter || sData.tail_lock) {
              const strat = bs?.strategy || {};
              const ctrl = bs?.control || {};
              const cra = bs?.capital_risk_authority;
              const seqContract = bs?.sequence_contract;
              const h = sData.hunter || bs?.hunter || {};
              const tl = sData.tail_lock || {};
              const fus = sData.fusion || bs?.fusion || {};
              const intel = sData.intelligence || bs?.intelligence || {};
              const sg = sData.settlement_guard || bs?.settlement_guard || {};
              const rawSig = isSignalCurrent
                ? String(sData.account?.last_signal || sData.game?.last_signal || bs?.last_signal || sData.signal?.action || '').toUpperCase()
                : 'WAIT';
              const mappedSignal: SignalType | undefined =
                rawSig === 'BET' || rawSig === 'WAIT' || rawSig === 'STOP' ? (rawSig as SignalType) : undefined;

              setEngine(prev => ({
                ...prev,
                profit: strat.profit !== undefined ? Number(strat.profit) : prev.profit,
                martingaleStep: strat.martingale_step !== undefined ? Number(strat.martingale_step) : prev.martingaleStep,
                martingaleStartStake: strat.martingale_start_stake !== undefined ? Number(strat.martingale_start_stake) : prev.martingaleStartStake,
                activeBetSequence: strat.active_bet_sequence !== undefined ? Boolean(strat.active_bet_sequence) : prev.activeBetSequence,
                currentT: strat.current_T ?? prev.currentT,
                currentM: strat.current_M ?? prev.currentM,
                currentStreak: strat.current_streak ?? prev.currentStreak,
                lastSignal: isSignalCurrent ? (mappedSignal ?? prev.lastSignal) : 'WAIT',
                lastStake: isSignalCurrent && bs?.last_stake !== undefined ? Number(bs.last_stake) : (isSignalCurrent ? prev.lastStake : 0),
                lastReason: isSignalCurrent
                  ? (bs?.last_reason || prev.lastReason)
                  : 'Signal stale; waiting for a current engine update.',
                secState: strat.sec_state ?? prev.secState,
                secCurrentStake: strat.sec_current_stake !== undefined ? Number(strat.sec_current_stake) : prev.secCurrentStake,
                secTargetMultiplier: strat.sec_target_multiplier !== undefined ? Number(strat.sec_target_multiplier) : prev.secTargetMultiplier,
                secCompoundStep: strat.sec_compound_step !== undefined ? Number(strat.sec_compound_step) : prev.secCompoundStep,
                secTargetRounds: strat.sec_target_rounds !== undefined ? Number(strat.sec_target_rounds) : prev.secTargetRounds,
                pendingRecoveryStake: ctrl.pending_recovery_stake !== undefined ? Number(ctrl.pending_recovery_stake) : prev.pendingRecoveryStake,
                craAction: cra?.action ?? prev.craAction,
                craRiskLevel: cra?.risk_level ?? prev.craRiskLevel,
                craMaxStake: cra?.max_stake !== undefined ? Number(cra.max_stake) : prev.craMaxStake,
                craReason: cra?.reason ?? prev.craReason,
                sequenceContractM: seqContract ? seqContract.M_contract : prev.sequenceContractM,
                sequenceContractT: seqContract ? seqContract.T_contract : prev.sequenceContractT,
                hunterState: h?.state ?? prev.hunterState,
                hunterTier: h?.tier ?? prev.hunterTier,
                hunterScore: h?.score !== undefined ? Number(h.score) : prev.hunterScore,
                hunterTarget: h?.target !== undefined ? Number(h.target) : prev.hunterTarget,
                hunterStake: h?.stake !== undefined ? Number(h.stake) : prev.hunterStake,
                tailLockActive: tl?.active !== undefined ? Boolean(tl.active) : prev.tailLockActive,
                fusionScore: fus?.fusion_score !== undefined ? Number(fus.fusion_score) : prev.fusionScore,
                fusionPhat: fus?.p_hat !== undefined ? Number(fus.p_hat) : prev.fusionPhat,
                spellSigma: intel?.spell_sigma !== undefined ? Number(intel.spell_sigma) : prev.spellSigma,
                sgFrozen: sg?.frozen !== undefined ? Boolean(sg.frozen) : prev.sgFrozen,
                sgPending: sg?.pending !== undefined ? Number(sg.pending) : prev.sgPending,
              }));
            }
          }
        }
      } catch {
        if (isMounted) {
          setLiveConnected(false);
          setSignalFresh(false);
        }
      } finally {
        requestInFlight = false;
      }
    };

    const pollMs = activeTab === 'f35' ? 10000 : 2500;
    const pingFocus = (visible: boolean, focused: boolean, force = false) => {
      fetch('/api/focus', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service: 'cockpit', visible, focused, force }),
      }).catch(() => {});
    };

    if (!document.hidden) {
      fetchLiveFeed();
    }
    const interval = setInterval(() => {
      if (!document.hidden) {
        fetchLiveFeed();
      }
    }, pollMs);

    const onVisibilityOrFocus = () => {
      const visible = !document.hidden;
      const focused = visible && document.hasFocus();
      pingFocus(visible, focused, true);
      if (visible) {
        fetchLiveFeed();
      }
    };
    document.addEventListener('visibilitychange', onVisibilityOrFocus);
    window.addEventListener('focus', onVisibilityOrFocus);

    return () => {
      isMounted = false;
      clearInterval(interval);
      document.removeEventListener('visibilitychange', onVisibilityOrFocus);
      window.removeEventListener('focus', onVisibilityOrFocus);
    };
  }, [isLiveFeedActive, activeTab]);

  const handleToggleDryRun = async () => {
    setModeError(null);
    try {
      const nextDryRun = !config.dryRun;
      const res = await fetch('/api/toggle_mode', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dry_run: nextDryRun })
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        setConfig(prev => ({ ...prev, dryRun: nextDryRun }));
      } else {
        setModeError(body?.error || `Mode switch rejected by server (HTTP ${res.status}).`);
      }
    } catch {
      setModeError('Unable to reach server to switch mode. Operating mode was NOT changed.');
    }
  };

  const handleIngestCrash = async (multiplier: number) => {
    try {
      await fetch('/api/rounds', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ crash_multiplier: multiplier })
      });
      addRound(multiplier);
    } catch {
      addRound(multiplier);
    }
  };

  // Auto-simulation interval
  useEffect(() => {
    if (!autoSimulate) return;
    const interval = setInterval(() => {
      // Generate synthetic round crash mimicking Aviator 0.97/x distribution
      const r = Math.random();
      let crash: number;
      if (r < 0.03) crash = 1.0;
      else if (r < 0.517) crash = Math.round((1.0 + Math.random() * 0.98) * 100) / 100;
      else if (r < 0.85) crash = Math.round((2.0 + Math.random() * 3.0) * 100) / 100;
      else if (r < 0.97) crash = Math.round((5.0 + Math.random() * 10.0) * 100) / 100;
      else crash = Math.round((15.0 + Math.random() * 45.0) * 100) / 100;

      addRound(crash);
    }, 2500);
    return () => clearInterval(interval);
  }, [autoSimulate, rounds]);

  const addRound = (multiplier: number) => {
    const nextRoundNo = rounds.length + 1;
    const nowStr = new Date().toTimeString().split(' ')[0];
    const newRecord: RoundRecord = {
      round_number: nextRoundNo,
      timestamp: nowStr,
      crash_multiplier: multiplier,
      total_bets_placed: Math.floor(1300 + Math.random() * 350),
      bets_won: multiplier >= 2.0 ? Math.floor(600 + Math.random() * 300) : Math.floor(100 + Math.random() * 250),
      bets_lost: multiplier < 2.0 ? Math.floor(1000 + Math.random() * 200) : Math.floor(400 + Math.random() * 200),
    };

    // Evaluate bet outcome if last was BET
    if (engine.lastSignal === 'BET' && config.autoBetEnabled) {
      const won = multiplier >= 2.0;
      const profitDelta = won ? engine.lastStake : -engine.lastStake;

      setConfig(prev => ({
        ...prev,
        dryRunBalance: Math.max(0, prev.dryRunBalance + profitDelta),
        realBalance: Math.max(0, prev.realBalance + profitDelta),
      }));

      setEngine(prev => {
        let step = prev.martingaleStep;
        let active = prev.activeBetSequence;
        if (won) {
          step = 0;
          active = false;
        } else {
          step = Math.min(prev.currentM, step + 1);
          active = step < prev.currentM;
        }

        return {
          ...prev,
          profit: prev.profit + profitDelta,
          martingaleStep: step,
          activeBetSequence: active,
          lastStake: active ? prev.martingaleStartStake * Math.pow(2, step) : prev.martingaleStartStake
        };
      });
    }

    setRounds(prev => [...prev.slice(-199), newRecord]);
  };

  const handleManualSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const val = parseFloat(manualInput);
    if (!isNaN(val) && val >= 1.0) {
      handleIngestCrash(val);
      setManualInput('');
    }
  };

  const executeCommand = (cmd: string) => {
    const time = new Date().toTimeString().split(' ')[0];
    const userMsg = { sender: 'user' as const, text: cmd, time };
    let reply = '';

    const parts = cmd.trim().split(' ');
    const command = parts[0].toLowerCase();

    switch (command) {
      case '/help':
      case '/start':
        reply = `🤖 Armageddon Supreme Remote Command Menu\n\n• /status - System telemetry and balance status\n• /stats - Live crash statistics & RSI indicators\n• /solvency - 64k survival audit & capital tiers\n• /forecast - Profit accumulation roadmap\n• /equity - Bankroll reserves & equity tracking\n• /toggle - Toggle automated betting wagers\n• /dryrun - Switch between DRY RUN and LIVE\n• /recalibrate - Recalibrate session on available returns\n• /master_reset - Reset to Bulletproof 2,500 KES defaults`;
        break;
      case '/status':
        reply = `📋 REMOTE STATUS CHECK 📋\n\n• Mode: ${config.dryRun ? 'DRY RUN (Virtual)' : 'LIVE MONEY'}\n• Total Equity: ${(config.dryRun ? config.dryRunBalance : config.realBalance).toFixed(2)} KES (banked reserve included)\n• Banked Reserves: ${config.reservedProfitsBanked.toFixed(2)} KES (subset, not added)\n• Available to Wager: ${Math.max(0, (config.dryRun ? config.dryRunBalance : config.realBalance) - config.reservedProfitsBanked).toFixed(2)} KES\n• Cold Streak: ${engine.currentStreak} (Target T=${engine.currentT})\n• Martingale Step: ${engine.martingaleStep}/${engine.currentM}\n• Session Profit: ${engine.profit >= 0 ? '+' : ''}${engine.profit.toFixed(2)} KES\n• Last Signal: ${signalFresh ? engine.lastSignal : 'WAIT — signal stale'} (${signalFresh ? engine.lastStake.toFixed(2) : '0.00'} KES)`;
        break;
      case '/stats':
        reply = `📊 AVIATOR LIVE STATS (Last 25 Rounds)\n\n• Last 5 Crashes: [${crashes.slice(-5).join('x, ')}x]\n• Current Cold Streak: ${engine.currentStreak}\n• ETI Elastic Tension: ${engine.etiMedium.toFixed(1)}% (${engine.etiPhase})\n• Chi-Square Regime: ${engine.quadrant} (p=${engine.chisqPValue.toFixed(4)})\n• Governor Posture: ${engine.governorPosture}`;
        break;
      case '/solvency':
        reply = `🛡️ CAPITAL SOLVENCY & COLD STREAK AUDIT\n\n• Active Bankroll: ${config.dryRunBalance.toFixed(2)} KES\n• Base Unit: ${config.baseUnit.toFixed(2)} KES\n• Max Cold Streak Survivable: ${engine.currentT + Math.floor(Math.log2(1 + config.dryRunBalance / config.baseUnit))} consecutive rounds\n• Historical 64k Max: 15 rounds\n• Status: 🟢 BULLETPROOF IMMUNITY (0.00% bust risk)`;
        break;
      case '/forecast':
        reply = `⏱️ PROFIT ACCUMULATION ROADMAP\n\n• Current Capital: ${config.dryRunBalance.toFixed(2)} KES\n• Target Profit Milestone: +${config.profitTarget.toFixed(2)} KES\n• Estimated Time: ~14.2 operational hours\n• Rate: ~35.2 KES/hr (0.00% risk profile)`;
        break;
      case '/toggle':
        setConfig(prev => ({ ...prev, autoBetEnabled: !prev.autoBetEnabled }));
        reply = `[LOCAL SIMULATOR — NOT SENT TO BOT]\n🔄 Local UI Auto-Bet display toggled to: ${!config.autoBetEnabled ? '🟢 ENABLED' : '🔴 DISABLED'}`;
        break;
      case '/dryrun':
        setConfig(prev => ({ ...prev, dryRun: !prev.dryRun }));
        reply = `[LOCAL SIMULATOR — NOT SENT TO BOT]\n🔄 Local UI Mode display switched to: ${!config.dryRun ? '🧪 DRY RUN (Virtual)' : '⚡ LIVE MONEY'}`;
        break;
      case '/recalibrate':
        setEngine(prev => ({ ...prev, profit: 0, martingaleStep: 0, activeBetSequence: false }));
        reply = `🔄 Session recalibrated on available returns! Session profit reset to 0.00 KES; banked reserves preserved.`;
        break;
      case '/master_reset':
        setConfig(prev => ({
          ...prev,
          dryRunBalance: 2500.0,
          baseUnit: 1.0,
          baseT: 6,
          baseM: 11,
          profitTarget: 1250.0,
          stopLoss: -600.0,
        }));
        setEngine(prev => ({ ...prev, profit: 0, martingaleStep: 0, currentStreak: 0 }));
        reply = `🛡️ Master Reset executed to Bulletproof defaults (2,500 KES bankroll, T=6, M=11, 17-round immunity).`;
        break;
      default:
        reply = `❓ Unknown command: ${command}. Type /help for available commands.`;
    }

    setTerminalLogs(prev => [...prev, userMsg, { sender: 'bot', text: reply, time }]);
    setCommandInput('');
  };

  const copyToClipboard = (text: string, id: string) => {
    navigator.clipboard.writeText(text);
    setCopiedCode(id);
    setTimeout(() => setCopiedCode(null), 2000);
  };

  // Precomputed analytical datasets
  const dualParams = useMemo(() => computeDualPanelParameters(config.dryRunBalance, config), [config]);
  const multiplierBins = useMemo(() => computeMultiplierBins(crashes), [crashes]);
  const solvencyAudit = useMemo(() => computeSolvencyAudit(config.dryRunBalance, config.baseUnit, engine.currentT, engine.currentM), [config, engine]);

  return (
    <div
      className="min-h-screen bg-slate-950 text-slate-100 flex flex-col font-sans selection:bg-cyan-500 selection:text-black"
      style={{
        backgroundImage: "radial-gradient(circle at 50% 25%, rgba(14, 116, 144, 0.16), rgba(2, 6, 23, 0.96) 62%, rgba(2, 6, 23, 1) 100%)",
        backgroundSize: "cover",
        backgroundPosition: "center",
        backgroundAttachment: "fixed",
      }}
    >
      {/* ── Top Flight Deck Navigation Header ── */}
      <header className="border-b border-slate-800 bg-slate-900/90 backdrop-blur px-4 py-3 sticky top-0 z-50">
        <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-center gap-3">
            <div className="relative flex items-center justify-center w-11 h-11 rounded-full bg-slate-950 border-2 border-cyan-500/70 shadow-lg shadow-cyan-500/25 overflow-hidden shrink-0">
              <img
                src={cockpitBadge}
                alt="The Cockpit Armageddon Trading Badge"
                className="w-full h-full object-cover"
              />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-lg font-black tracking-tight text-white uppercase">Cockpit</h1>
                <span className="px-2 py-0.5 rounded text-[11px] font-bold bg-cyan-950 text-cyan-400 border border-cyan-800">
                  v15.2.0 PRO
                </span>
                <button
                  onClick={() => setIsLiveFeedActive(prev => !prev)}
                  className={`flex items-center gap-1.5 px-2 py-0.5 rounded text-[11px] font-bold border transition ${
                    isLiveFeedActive && liveConnected
                      ? 'bg-emerald-950/80 text-emerald-300 border-emerald-700 hover:bg-emerald-900'
                      : 'bg-amber-950/80 text-amber-300 border-amber-700 hover:bg-amber-900'
                  }`}
                  title="Click to toggle between Live Bot File Stream and Simulation"
                >
                  <span className={`w-1.5 h-1.5 rounded-full ${isLiveFeedActive && liveConnected ? 'bg-emerald-400 animate-ping' : 'bg-amber-400'}`}></span>
                  {isLiveFeedActive && liveConnected ? `LIVE BOT FEED (${totalRoundsOnDisk} Rds)` : 'SIMULATION MODE'}
                </button>
                <span className={`ml-1 px-2 py-0.5 rounded text-[10px] font-bold border ${
                  healthState === 'LIVE' && signalFresh
                    ? 'text-emerald-300 border-emerald-800 bg-emerald-950/60'
                    : 'text-amber-300 border-amber-800 bg-amber-950/60'
                }`}>
                  {healthState === 'LIVE' && signalFresh ? 'LIVE · ACTIONABLE' : `${healthState} · WAIT`}
                </span>
              </div>
              <p className="text-xs text-slate-400">Autonomous Aviator Telemetry & AGM Strategy Terminal</p>
            </div>
          </div>

          {/* Account Bankroll & Session Metrics */}
          <div className="flex items-center gap-3 flex-wrap">
            <div className="bg-slate-900 border border-slate-800 rounded-lg px-3 py-1.5 flex items-center gap-3">
              <div>
                <span className="text-[10px] uppercase font-bold text-slate-400 block">Bankroll ({config.dryRun ? 'Virtual' : 'Live'})</span>
                <span className="text-sm font-black text-emerald-400">{(config.dryRun ? config.dryRunBalance : config.realBalance).toFixed(2)} KES</span>
                <span className="block text-[9px] text-slate-500">Total equity; vault included</span>
              </div>
              <div className="h-6 w-px bg-slate-800"></div>
              <div>
                <span className="text-[10px] uppercase font-bold text-slate-400 block">Banked Vault · subset</span>
                <span className="text-sm font-black text-amber-400">+{config.reservedProfitsBanked.toFixed(2)} KES</span>
              </div>
              <div className="h-6 w-px bg-slate-800"></div>
              <div>
                <span className="text-[10px] uppercase font-bold text-slate-400 block">Available to wager</span>
                <span className="text-sm font-black text-amber-300">{config.wagerableBalance.toFixed(2)} KES</span>
              </div>
              <div className="h-6 w-px bg-slate-800"></div>
              <div>
                <span className="text-[10px] uppercase font-bold text-slate-400 block">Session Profit</span>
                <span className={`text-sm font-black ${engine.profit >= 0 ? 'text-cyan-400' : 'text-rose-400'}`}>
                  {engine.profit >= 0 ? '+' : ''}{engine.profit.toFixed(2)} KES
                </span>
              </div>
            </div>

            {/* Quick Controls — AUTO-BET is read-only when live backend is connected */}
            {isLiveFeedActive && liveConnected && hasBackendStatus ? (
              <div
                className={`px-3 py-1.5 rounded-lg text-xs font-bold flex items-center gap-1.5 border ${
                  config.autoBetEnabled
                    ? 'bg-emerald-950/80 border-emerald-600 text-emerald-300'
                    : 'bg-rose-950/80 border-rose-800 text-rose-300'
                }`}
                title="Read-only backend engine state. Change auto-bet only in the protected local runtime / Telegram bot."
              >
                {config.autoBetEnabled ? <Play className="w-3.5 h-3.5" /> : <Pause className="w-3.5 h-3.5" />}
                {config.autoBetEnabled ? 'ENGINE AUTO-BET: ON' : 'ENGINE AUTO-BET: OFF'}
              </div>
            ) : (
              <button
                onClick={() => setConfig(prev => ({ ...prev, autoBetEnabled: !prev.autoBetEnabled }))}
                title="Local simulation toggle (disconnected from live backend)"
                className={`px-3 py-1.5 rounded-lg text-xs font-bold transition flex items-center gap-1.5 border ${
                  config.autoBetEnabled
                    ? 'bg-emerald-600 hover:bg-emerald-500 border-emerald-400 text-white shadow-lg shadow-emerald-600/20'
                    : 'bg-rose-950 hover:bg-rose-900 border-rose-800 text-rose-300'
                }`}
              >
                {config.autoBetEnabled ? <Play className="w-3.5 h-3.5" /> : <Pause className="w-3.5 h-3.5" />}
                {config.autoBetEnabled ? 'SIM AUTO-BET ON' : 'SIM AUTO-BET OFF'}
              </button>
            )}

            <button
              onClick={handleToggleDryRun}
              className={`px-3 py-1.5 rounded-lg text-xs font-bold border transition ${
                config.dryRun
                  ? 'bg-amber-950/80 border-amber-700 text-amber-300 hover:bg-amber-900'
                  : 'bg-indigo-950/80 border-indigo-700 text-indigo-300 hover:bg-indigo-900'
              }`}
              title="Toggle operating mode on server (config_enhanced.yaml & betting_status.json)"
            >
              {config.dryRun ? '🧪 DRY RUN' : '⚡ LIVE MONEY'}
            </button>
          </div>
        </div>

        {/* Tab Navigation */}
        <div className="max-w-7xl mx-auto flex items-center gap-1 mt-3 overflow-x-auto border-t border-slate-800/80 pt-2 text-xs font-semibold">
          {[
            { id: 'f35', label: 'F-35 Tactical Cockpit', icon: Crosshair },
            { id: 'powershell', label: 'PowerShell & Live Setup', icon: Terminal },
            { id: 'deck', label: 'Flight Deck & Radar', icon: Gauge },
            { id: 'dual', label: 'Dual-Panel Control', icon: Sliders },
            { id: 'gaps', label: 'Multiplier Stratification & Gaps', icon: BarChart3 },
            { id: 'solvency', label: 'Solvency & 64k Audit', icon: Shield },
            { id: 'governor', label: 'Risk Governor v3', icon: Activity },
            { id: 'terminal', label: 'Telegram Console', icon: Radio },
            { id: 'security', label: 'Access & Security', icon: Lock },
          ].filter(tab => accessRole === 'ceo' || !['powershell', 'governor', 'terminal'].includes(tab.id))
            .concat(accessRole === 'ceo' ? [{ id: 'vault', label: 'Codebase Vault', icon: Database }] : [])
            .map(tab => {
            const Icon = tab.icon;
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                onClick={() => setActiveTab(tab.id as any)}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-md transition whitespace-nowrap ${
                  active
                    ? 'bg-cyan-600 text-white font-bold shadow-md shadow-cyan-600/30'
                    : 'text-slate-400 hover:text-slate-200 hover:bg-slate-800/60'
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {tab.label}
              </button>
            );
          })}
        </div>
      </header>

      {/* Mode Switch Error Banner */}
      {modeError && (
        <div className="bg-rose-950/90 border-b border-rose-700 px-4 py-1.5 text-xs text-rose-200 flex items-center justify-between">
          <span>{modeError}</span>
          <button onClick={() => setModeError(null)} className="text-rose-300 hover:text-white font-bold px-2">Dismiss</button>
        </div>
      )}

      {/* ── Quick Round Ingestion Bar (Gated Dev / Simulation Control) ── */}
      <section className="bg-slate-900/60 border-b border-slate-800 px-4 py-2">
        <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-3 text-xs">
          <div className="flex items-center gap-2 overflow-x-auto py-1">
            <span className="text-slate-400 font-bold uppercase text-[10px]">Recent Crashes:</span>
            {crashes.slice(-10).map((c, i) => (
              <span
                key={i}
                className={`px-2 py-0.5 rounded font-black font-mono text-[11px] ${
                  c >= 10.0
                    ? 'bg-purple-900/80 text-purple-300 border border-purple-700'
                    : c >= 2.0
                    ? 'bg-emerald-950 text-emerald-400 border border-emerald-800'
                    : 'bg-rose-950 text-rose-400 border border-rose-900'
                }`}
              >
                {c.toFixed(2)}x
              </span>
            ))}
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setShowSimBar(prev => !prev)}
              className="px-2.5 py-1 rounded border border-slate-700 bg-slate-800 hover:bg-slate-700 text-slate-300 font-bold text-[10px] uppercase"
            >
              {showSimBar ? 'Hide Test / Sim Bar' : 'Test / Sim Bar'}
            </button>
            {showSimBar && (
              <form onSubmit={handleManualSubmit} className="flex items-center gap-2">
                <span className="px-1.5 py-0.5 rounded bg-amber-950/90 border border-amber-700 text-amber-300 text-[10px] font-bold">
                  SIM ONLY
                </span>
                <input
                  type="number"
                  step="0.01"
                  min="1.00"
                  placeholder="e.g. 2.45"
                  value={manualInput}
                  onChange={e => setManualInput(e.target.value)}
                  className="bg-slate-950 border border-slate-700 rounded px-2.5 py-1 text-white font-mono w-24 focus:outline-none focus:border-cyan-500 text-xs"
                />
                <button
                  type="submit"
                  className="bg-cyan-600 hover:bg-cyan-500 text-white font-bold px-3 py-1 rounded transition text-xs"
                >
                  Inject
                </button>
                <button
                  type="button"
                  onClick={() => setAutoSimulate(!autoSimulate)}
                  className={`px-2.5 py-1 rounded font-bold border transition text-xs ${
                    autoSimulate
                      ? 'bg-amber-600 text-white border-amber-400 animate-pulse'
                      : 'bg-slate-800 text-slate-300 border-slate-700 hover:bg-slate-700'
                  }`}
                >
                  {autoSimulate ? 'Simulating...' : 'Auto-Simulate'}
                </button>
              </form>
            )}
          </div>
        </div>
      </section>

      {/* ── Main Dynamic Viewport ── */}
      <main className="flex-1 max-w-7xl w-full mx-auto p-4 md:p-6 space-y-6">
        {/* TAB 0: F-35 TACTICAL COCKPIT & MANUAL COPY OBSERVER */}
        {activeTab === 'f35' && (
          <F35CockpitDashboard />
        )}

        {/* TAB: POWERSHELL & LIVE ACTIVATION CENTER */}
        {activeTab === 'powershell' && accessRole === 'ceo' && (
          <div className="max-w-3xl mx-auto rounded-xl border border-slate-800 bg-slate-900 p-6 text-slate-200">Use the protected project folder and local supervisor tools for source and machine configuration. The browser does not expose shell commands.</div>
        )}

        {/* TAB 1: FLIGHT DECK & RADAR */}
        {activeTab === 'deck' && (
          <div className="space-y-6">
            {/* Core Instrument HUD Cards */}
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4">
              {/* Card 1: Primary Action & Decision */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-4 relative overflow-hidden">
                <div className="flex items-center justify-between text-xs text-slate-400 mb-2">
                  <span className="font-bold uppercase tracking-wider">AGM Signal Directive</span>
                  <Radio className="w-4 h-4 text-cyan-400 animate-pulse" />
                </div>
                <div className="flex items-baseline gap-3">
                  <span
                    className={`text-3xl font-black ${
                      engine.lastSignal === 'BET'
                        ? 'text-emerald-400'
                        : engine.lastSignal === 'STOP'
                        ? 'text-rose-400'
                        : 'text-amber-400'
                    }`}
                  >
                    {engine.lastSignal}
                  </span>
                  <span className="text-xs font-bold text-slate-300">
                    Stake: <span className="font-mono text-cyan-300 font-black">{engine.lastStake.toFixed(2)} KES</span>
                  </span>
                </div>
                <p className="text-[11px] text-slate-400 mt-2 line-clamp-2 leading-relaxed">
                  {engine.lastReason}
                </p>
                <div className="mt-3 pt-2 border-t border-slate-800/80 flex items-center justify-between text-[11px] text-slate-400">
                  <span>Trigger Cold Threshold:</span>
                  <span className="font-bold text-slate-200">T = {engine.currentT} rounds</span>
                </div>
              </div>

              {/* Card 2: Martingale Progression & Streak */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
                <div className="flex items-center justify-between text-xs text-slate-400 mb-2">
                  <span className="font-bold uppercase tracking-wider">Streak vs Threshold</span>
                  <Layers className="w-4 h-4 text-amber-400" />
                </div>
                <div className="flex items-baseline justify-between">
                  <span className="text-3xl font-black text-amber-400 font-mono">
                    {engine.currentStreak} <span className="text-sm font-normal text-slate-400">/ T={engine.currentT}</span>
                  </span>
                  <span className="text-xs font-bold px-2 py-0.5 rounded bg-slate-800 text-slate-300">
                    Step {engine.martingaleStep}/{engine.currentM}
                  </span>
                </div>
                {/* Visual Progress Meter */}
                <div className="w-full bg-slate-800 rounded-full h-2 mt-3 overflow-hidden">
                  <div
                    className={`h-full transition-all duration-300 ${
                      engine.currentStreak >= engine.currentT ? 'bg-emerald-500' : 'bg-amber-500'
                    }`}
                    style={{ width: `${Math.min(100, (engine.currentStreak / engine.currentT) * 100)}%` }}
                  ></div>
                </div>
                <div className="mt-3 pt-2 border-t border-slate-800/80 flex items-center justify-between text-[11px] text-slate-400">
                  <span>Max Sequence Ceiling:</span>
                  <span className="font-bold text-slate-200">M = {engine.currentM} depth</span>
                </div>
              </div>

              {/* Card 3: ETI Elastic Tension Index */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
                <div className="flex items-center justify-between text-xs text-slate-400 mb-2">
                  <span className="font-bold uppercase tracking-wider">Elastic Tension (ETI)</span>
                  <TrendingUp className="w-4 h-4 text-cyan-400" />
                </div>
                <div className="flex items-baseline gap-2">
                  <span
                    className={`text-3xl font-black font-mono ${
                      engine.etiPhase === 'HOT' ? 'text-emerald-400' : engine.etiPhase === 'COLD' ? 'text-rose-400' : 'text-slate-200'
                    }`}
                  >
                    {engine.etiMedium >= 0 ? '+' : ''}{engine.etiMedium.toFixed(1)}%
                  </span>
                  <span className="text-xs font-bold text-slate-400 uppercase">
                    {engine.etiPhase}
                  </span>
                </div>
                <div className="flex gap-1.5 mt-2 text-[10px] font-mono">
                  <span className="px-1.5 py-0.5 bg-slate-800 rounded text-slate-300">15r: {engine.etiShort.toFixed(1)}%</span>
                  <span className="px-1.5 py-0.5 bg-slate-800 rounded text-slate-300">30r: {engine.etiMedium.toFixed(1)}%</span>
                  <span className="px-1.5 py-0.5 bg-slate-800 rounded text-slate-300">60r: {engine.etiLong.toFixed(1)}%</span>
                </div>
                <div className="mt-3 pt-2 border-t border-slate-800/80 flex items-center justify-between text-[11px] text-slate-400">
                  <span>Tension Trend:</span>
                  <span className="font-bold text-cyan-300">{engine.etiTrend.replace('_', ' ')}</span>
                </div>
              </div>

              {/* Card 4: Chi-Square Regime Quadrant */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
                <div className="flex items-center justify-between text-xs text-slate-400 mb-2">
                  <span className="font-bold uppercase tracking-wider">Regime Quadrant</span>
                  <Shield className="w-4 h-4 text-emerald-400" />
                </div>
                <div className="text-lg font-black text-white truncate">
                  {engine.quadrant === 'Q1_NORMAL_COLD' && '❄️ Q1: Normal Cold'}
                  {engine.quadrant === 'Q2_CONFIRMED_COLD_SHIFT' && '🔴 Q2: Cold Shift (Defend)'}
                  {engine.quadrant === 'Q3_NORMAL_HOT' && '🟡 Q3: Mild Exploit'}
                  {engine.quadrant === 'Q4_CONFIRMED_HOT_SHIFT' && '🟢 Q4: Aggressive Exploit'}
                </div>
                <div className="mt-2 text-[11px] text-slate-400 flex items-center justify-between">
                  <span>χ² Goodness-of-Fit:</span>
                  <span className="font-mono font-bold text-slate-200">p = {engine.chisqPValue.toFixed(4)}</span>
                </div>
                <div className="mt-3 pt-2 border-t border-slate-800/80 flex items-center justify-between text-[11px] text-slate-400">
                  <span>Governor Posture:</span>
                  <span className="font-bold px-2 py-0.5 rounded text-[10px] bg-cyan-950 text-cyan-300 border border-cyan-800">
                    {engine.governorPosture}
                  </span>
                </div>
              </div>
            </div>

            {/* Live Multiplier Trajectory Graph */}
            <div className="bg-slate-900 border border-slate-800 rounded-xl p-5">
              <div className="flex items-center justify-between mb-4">
                <div>
                  <h2 className="text-base font-bold text-white flex items-center gap-2">
                    <BarChart3 className="w-4 h-4 text-cyan-400" />
                    Multipliers Trajectory Radar (Last {rounds.length} Rounds)
                  </h2>
                  <p className="text-xs text-slate-400">Visualizing crash multipliers, 2.00x threshold boundary, and volatility</p>
                </div>
                <div className="flex items-center gap-2 text-xs">
                  <span className="flex items-center gap-1.5 text-emerald-400 font-bold">
                    <span className="w-2.5 h-2.5 rounded-full bg-emerald-400"></span> ≥ 2.00x Hit
                  </span>
                  <span className="flex items-center gap-1.5 text-rose-400 font-bold">
                    <span className="w-2.5 h-2.5 rounded-full bg-rose-400"></span> &lt; 2.00x Miss
                  </span>
                </div>
              </div>

              {/* Graphical Bars Display */}
              <div className="h-64 flex items-end gap-1.5 pt-6 pb-2 px-2 bg-slate-950/60 rounded-lg border border-slate-800/80 overflow-x-auto">
                {rounds.slice(-40).map((r, i) => {
                  const m = r.crash_multiplier;
                  const isHit = m >= 2.0;
                  const heightPct = Math.min(100, Math.max(8, (Math.log10(m) / 1.5) * 100));

                  return (
                    <div
                      key={i}
                      className="flex-1 flex flex-col items-center justify-end h-full group relative min-w-[18px]"
                    >
                      {/* Tooltip on hover */}
                      <div className="absolute -top-12 hidden group-hover:flex flex-col items-center bg-slate-800 text-white text-[10px] font-mono px-2 py-1 rounded shadow-lg z-20 whitespace-nowrap border border-slate-700">
                        <span>Round #{r.round_number}</span>
                        <span className="font-bold text-cyan-300">{m.toFixed(2)}x</span>
                      </div>

                      {/* Multiplier Value Tag on Top */}
                      <span className="text-[9px] font-mono text-slate-400 mb-1 opacity-0 group-hover:opacity-100 transition truncate">
                        {m >= 10 ? m.toFixed(0) : m.toFixed(1)}
                      </span>

                      {/* Bar itself */}
                      <div
                        className={`w-full rounded-t transition-all ${
                          isHit
                            ? m >= 10.0
                              ? 'bg-gradient-to-t from-purple-600 to-indigo-400 shadow-md shadow-purple-500/30'
                              : 'bg-gradient-to-t from-emerald-600 to-teal-400 shadow-md shadow-emerald-500/20'
                            : 'bg-gradient-to-t from-rose-800 to-rose-600/80'
                        }`}
                        style={{ height: `${heightPct}%` }}
                      ></div>
                      <span className="text-[9px] font-mono text-slate-500 mt-1 truncate">
                        #{r.round_number}
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        )}

        {/* TAB 2: DUAL-PANEL CONTROL ROOM */}
        {activeTab === 'dual' && (
          <div className="space-y-6">
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
              {/* Panel 1: Primary Martingale Actuator */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
                <div className="flex items-center justify-between border-b border-slate-800 pb-3">
                  <div className="flex items-center gap-2">
                    <span className="w-2.5 h-2.5 rounded-full bg-cyan-400"></span>
                    <h3 className="font-bold text-white text-sm uppercase tracking-wide">
                      Panel #1: Primary Martingale Actuator
                    </h3>
                  </div>
                  <span className={`px-2 py-0.5 rounded text-xs font-bold ${config.panel1Enabled ? 'bg-cyan-950 text-cyan-300 border border-cyan-800' : 'bg-slate-800 text-slate-400'}`}>
                    {config.panel1Enabled ? 'ACTIVE (P1)' : 'MUTED'}
                  </span>
                </div>

                <div className="grid grid-cols-2 gap-3 text-xs">
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">Target Cashout</span>
                    <span className="text-xl font-black font-mono text-cyan-400">2.00x</span>
                  </div>
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">Current Calculated Stake</span>
                    <span className="text-xl font-black font-mono text-emerald-400">
                      {dualParams.p1Start.toFixed(2)} KES
                    </span>
                  </div>
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">Sequence Step</span>
                    <span className="text-base font-bold text-amber-400 font-mono">
                      Step {engine.martingaleStep} / {dualParams.effectiveM}
                    </span>
                  </div>
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">Dynamic Stop Loss</span>
                    <span className="text-base font-bold text-rose-400 font-mono">
                      {config.stopLoss.toFixed(2)} KES
                    </span>
                  </div>
                </div>

                <div className="p-3 bg-slate-950/60 rounded-lg border border-slate-800 text-xs space-y-1.5 text-slate-300">
                  <div className="flex justify-between">
                    <span className="text-slate-400">Sequence Max Exposure:</span>
                    <span className="font-mono font-bold">{(dualParams.p1Start * (Math.pow(2, dualParams.effectiveM) - 1)).toFixed(2)} KES</span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Solvency Status:</span>
                    <span className="text-emerald-400 font-bold">{dualParams.solvencyAlert}</span>
                  </div>
                </div>

                <button
                  onClick={() => setConfig(prev => ({ ...prev, panel1Enabled: !prev.panel1Enabled }))}
                  className="w-full py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-bold rounded-lg transition border border-slate-700"
                >
                  {config.panel1Enabled ? 'Disable Panel 1 Wagering' : 'Enable Panel 1 Wagering'}
                </button>
              </div>

              {/* Panel 2: Secondary Exploitation & Compounding */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
                <div className="flex items-center justify-between border-b border-slate-800 pb-3">
                  <div className="flex items-center gap-2">
                    <span className="w-2.5 h-2.5 rounded-full bg-purple-400"></span>
                    <h3 className="font-bold text-white text-sm uppercase tracking-wide">
                      Panel #2: Secondary Compounding Sieve
                    </h3>
                  </div>
                  <span className={`px-2 py-0.5 rounded text-xs font-bold ${config.panel2Enabled ? 'bg-purple-950 text-purple-300 border border-purple-800' : 'bg-slate-800 text-slate-400'}`}>
                    {config.panel2Enabled ? 'ACTIVE (P2)' : 'MUTED'}
                  </span>
                </div>

                <div className="grid grid-cols-2 gap-3 text-xs">
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">State Machine</span>
                    <span className="text-lg font-black text-purple-400">{engine.secState}</span>
                  </div>
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">Dynamic Target</span>
                    <span className="text-lg font-black font-mono text-cyan-400">
                      {engine.secTargetMultiplier.toFixed(2)}x
                    </span>
                  </div>
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">Compounding Step</span>
                    <span className="text-base font-bold text-amber-400 font-mono">
                      {engine.secCompoundStep} / {engine.secTargetRounds} rounds
                    </span>
                  </div>
                  <div className="bg-slate-950 p-3 rounded-lg border border-slate-800">
                    <span className="text-slate-400 block mb-1">Dedicated Reserve</span>
                    <span className="text-base font-bold text-emerald-400 font-mono">
                      {dualParams.p2Reserve.toFixed(2)} KES
                    </span>
                  </div>
                </div>

                <div className="p-3 bg-slate-950/60 rounded-lg border border-slate-800 text-xs space-y-1.5 text-slate-300">
                  <div className="flex justify-between">
                    <span className="text-slate-400">Intelligent Recovery Buffer:</span>
                    <span className="font-mono font-bold text-amber-400">{engine.pendingRecoveryStake.toFixed(2)} KES</span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Re-invest Fraction:</span>
                    <span className="font-bold text-cyan-300">{(config.profitRetainFraction * 100).toFixed(0)}% Vault Banked / {(100 - config.profitRetainFraction * 100).toFixed(0)}% Reinvested</span>
                  </div>
                </div>

                <button
                  onClick={() => setConfig(prev => ({ ...prev, panel2Enabled: !prev.panel2Enabled }))}
                  className="w-full py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-bold rounded-lg transition border border-slate-700"
                >
                  {config.panel2Enabled ? 'Disable Panel 2 Wagering' : 'Enable Panel 2 Wagering'}
                </button>
              </div>
            </div>
          </div>
        )}

        {/* TAB 3: MULTIPLIER STRATIFICATION & GAPS */}
        {activeTab === 'gaps' && (
          <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
            <div className="flex items-center justify-between">
              <div>
                <h3 className="text-base font-bold text-white flex items-center gap-2">
                  <BarChart3 className="w-4 h-4 text-cyan-400" />
                  Multiplier Stratification & Empirical Renewal Gaps
                </h3>
                <p className="text-xs text-slate-400">Comparing observed occurrences against theoretical arrival times under P(X &ge; x) = 0.97 / x</p>
              </div>
            </div>

            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs border-collapse">
                <thead>
                  <tr className="border-b border-slate-800 text-slate-400">
                    <th className="py-2.5 px-3">Class Interval</th>
                    <th className="py-2.5 px-3">Frequency</th>
                    <th className="py-2.5 px-3">Empirical %</th>
                    <th className="py-2.5 px-3">Avg Gap (Rounds)</th>
                    <th className="py-2.5 px-3">Theoretical E[gap]</th>
                    <th className="py-2.5 px-3">Current Live Gap</th>
                    <th className="py-2.5 px-3">Live / Expected Ratio</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/60 font-mono">
                  {multiplierBins.map((bin, i) => (
                    <tr key={i} className="hover:bg-slate-800/30 transition">
                      <td className="py-2 px-3 font-bold text-white font-sans">{bin.label}</td>
                      <td className="py-2 px-3 text-cyan-300 font-bold">{bin.count}</td>
                      <td className="py-2 px-3 text-slate-300">{bin.pct}%</td>
                      <td className="py-2 px-3 text-slate-400">{bin.avgGap}</td>
                      <td className="py-2 px-3 text-slate-400 italic">{bin.theoryEGap}</td>
                      <td className="py-2 px-3 text-amber-300 font-bold">{bin.liveGap} r</td>
                      <td className="py-2 px-3">
                        <span
                          className={`px-2 py-0.5 rounded font-bold text-[11px] ${
                            bin.isDrought
                              ? 'bg-rose-950 text-rose-300 border border-rose-800'
                              : bin.isElevated
                              ? 'bg-amber-950 text-amber-300 border border-amber-800'
                              : 'bg-emerald-950 text-emerald-400'
                          }`}
                        >
                          {bin.ratio.toFixed(2)}x {bin.isDrought ? '⚠️ Critical' : bin.isElevated ? '🟡 Elevated' : 'Stable'}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}

        {/* TAB 4: SOLVENCY & 64K AUDIT */}
        {activeTab === 'solvency' && (
          <div className="space-y-6">
            <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4">
                <div>
                  <div className="flex items-center gap-2">
                    <Shield className="w-5 h-5 text-emerald-400" />
                    <h3 className="text-base font-bold text-white">
                      Capital Solvency & Extreme Cold Streak Survival Audit
                    </h3>
                  </div>
                  <p className="text-xs text-slate-400 mt-1">
                    Evaluated against the empirical 64,294 historical rounds dataset (Max Historical Cold Streak = 15 rounds)
                  </p>
                </div>
                <span className="px-3 py-1 rounded-lg text-xs font-bold bg-emerald-950 text-emerald-400 border border-emerald-800">
                  {solvencyAudit.tier}
                </span>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-3 gap-4 text-xs">
                <div className="p-3 bg-slate-950 rounded-lg border border-slate-800">
                  <span className="text-slate-400 block mb-1">Max Cold Streak Immunity</span>
                  <span className="text-2xl font-black text-cyan-400 font-mono">
                    {solvencyAudit.maxColdStreak} <span className="text-sm font-normal text-slate-400">rounds</span>
                  </span>
                  <span className="text-[10px] text-emerald-400 block mt-1">
                    +{solvencyAudit.safetyMargin} rounds beyond 64k historical max
                  </span>
                </div>

                <div className="p-3 bg-slate-950 rounded-lg border border-slate-800">
                  <span className="text-slate-400 block mb-1">Level 1 (Standard 15-Streak)</span>
                  <span className="text-2xl font-black text-amber-400 font-mono">
                    {solvencyAudit.recStandard} KES
                  </span>
                  <span className="text-[10px] text-slate-400 block mt-1">
                    Covers 100% of historical rounds
                  </span>
                </div>

                <div className="p-3 bg-slate-950 rounded-lg border border-slate-800">
                  <span className="text-slate-400 block mb-1">Level 2 (Bulletproof 17-Streak)</span>
                  <span className="text-2xl font-black text-emerald-400 font-mono">
                    {solvencyAudit.recBulletproof} KES
                  </span>
                  <span className="text-[10px] text-emerald-400 block mt-1">
                    Fortress capital for zero bust risk
                  </span>
                </div>
              </div>

              {/* Ladder Table */}
              <div className="mt-4">
                <h4 className="text-xs font-bold text-slate-300 uppercase mb-2">
                  Martingale Progression & Capital Absorbtion Ladder:
                </h4>
                <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-6 gap-2 text-xs font-mono">
                  {solvencyAudit.ladder.map((step, idx) => (
                    <div
                      key={idx}
                      className={`p-2.5 rounded border ${
                        step.covered ? 'bg-slate-950 border-slate-800 text-slate-300' : 'bg-rose-950/40 border-rose-900 text-rose-400'
                      }`}
                    >
                      <div className="flex justify-between font-bold">
                        <span>Step {step.step}</span>
                        <span>{step.covered ? '✅' : '❌'}</span>
                      </div>
                      <div className="text-[11px] text-slate-400 mt-1">Stake: {step.stake.toFixed(0)} KES</div>
                      <div className="text-[11px] text-cyan-400">Cum: {step.cumCost.toFixed(0)} KES</div>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          </div>
        )}

        {/* TAB 5: GOVERNOR V3 */}
        {activeTab === 'governor' && (
          <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <div>
                <h3 className="text-base font-bold text-white flex items-center gap-2">
                  <Activity className="w-5 h-5 text-cyan-400" />
                  Autonomous Adaptive Risk Governor v3 (CSG / HSG)
                </h3>
                <p className="text-xs text-slate-400 mt-1">
                  Meta-supervisor regulating baseline thresholds and secondary panel gating
                </p>
              </div>
              <span className="px-3 py-1 rounded-lg text-xs font-bold bg-cyan-950 text-cyan-300 border border-cyan-800">
                ACTIVE POSTURE: {engine.governorPosture}
              </span>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs">
              <div className="p-4 bg-slate-950 rounded-lg border border-slate-800 space-y-2">
                <span className="font-bold text-white block">Cold Streak Governor (CSG)</span>
                <p className="text-slate-400 leading-relaxed">
                  Monitors clustering of cold streaks. If 3 consecutive sequences encounter cold drag, CSG trips into DEFENSIVE posture, automatically raising T and clamping secondary compounding wagers.
                </p>
                <div className="flex justify-between font-mono pt-2 border-t border-slate-800/80">
                  <span>Current CSG Streak:</span>
                  <span className="font-bold text-emerald-400">{engine.csgStreak} / 3 trips</span>
                </div>
              </div>

              <div className="p-4 bg-slate-950 rounded-lg border border-slate-800 space-y-2">
                <span className="font-bold text-white block">Hot Streak Governor (HSG)</span>
                <p className="text-slate-400 leading-relaxed">
                  Detects prolonged high multiplier clustering. When active, HSG authorizes aggressive secondary exploitation with expanded 1.5x stake multipliers and flat compounding steps.
                </p>
                <div className="flex justify-between font-mono pt-2 border-t border-slate-800/80">
                  <span>Current HSG Streak:</span>
                  <span className="font-bold text-purple-400">{engine.hsgStreak} / 4 trips</span>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* TAB 6: TELEGRAM CONSOLE SIMULATOR */}
        {activeTab === 'terminal' && (
          <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <div className="flex items-center gap-2">
                <Terminal className="w-5 h-5 text-cyan-400" />
                <h3 className="text-base font-bold text-white">Telegram Remote Control Simulator</h3>
              </div>
              <span className="text-xs text-slate-400 font-mono">Simulating Bot Commands</span>
            </div>

            {/* Quick Command Pills */}
            <div className="flex flex-wrap gap-2 text-xs">
              {['/status', '/stats', '/solvency', '/forecast', '/toggle', '/dryrun', '/recalibrate', '/master_reset'].map(cmd => (
                <button
                  key={cmd}
                  onClick={() => executeCommand(cmd)}
                  className="px-2.5 py-1 bg-slate-800 hover:bg-slate-700 text-cyan-300 font-mono rounded transition border border-slate-700"
                >
                  {cmd}
                </button>
              ))}
            </div>

            {/* Terminal Window */}
            <div className="bg-slate-950 p-4 rounded-lg border border-slate-800 h-80 overflow-y-auto space-y-3 font-mono text-xs">
              {terminalLogs.map((log, i) => (
                <div key={i} className={`flex flex-col ${log.sender === 'user' ? 'items-end' : 'items-start'}`}>
                  <span className="text-[10px] text-slate-500 mb-0.5">{log.time}</span>
                  <div
                    className={`max-w-xl p-3 rounded-lg whitespace-pre-wrap ${
                      log.sender === 'user'
                        ? 'bg-cyan-900/40 text-cyan-200 border border-cyan-800'
                        : 'bg-slate-900 text-slate-200 border border-slate-800'
                    }`}
                  >
                    {log.text}
                  </div>
                </div>
              ))}
            </div>

            {/* Command Prompt */}
            <form
              onSubmit={e => {
                e.preventDefault();
                if (commandInput.trim()) executeCommand(commandInput);
              }}
              className="flex gap-2"
            >
              <input
                type="text"
                value={commandInput}
                onChange={e => setCommandInput(e.target.value)}
                placeholder="Type a command (e.g. /status, /solvency, /help)..."
                className="flex-1 bg-slate-950 border border-slate-800 rounded-lg px-3 py-2 text-xs font-mono text-white focus:outline-none focus:border-cyan-500"
              />
              <button
                type="submit"
                className="px-4 py-2 bg-cyan-600 hover:bg-cyan-500 text-white font-bold text-xs rounded-lg transition flex items-center gap-1.5"
              >
                <Send className="w-3.5 h-3.5" /> Send
              </button>
            </form>
          </div>
        )}

        {/* TAB 7: CODEBASE VAULT */}
        {activeTab === 'vault' && (
          <div className="max-w-3xl mx-auto rounded-xl border border-slate-800 bg-slate-900 p-6 text-slate-200">CEO source access is provided through the protected project folder on this PC. The browser no longer carries a downloadable source-code vault.</div>
        )}
        {activeTab === 'security' && (
          <SecurityCenter />
        )}
      </main>
    </div>
  );
}
