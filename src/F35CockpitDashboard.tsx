import React, { useState, useEffect, useRef } from 'react';
import {
  Volume2,
  VolumeX,
  Radio,
  Maximize2,
  Minimize2,
  RefreshCw,
  Clock,
  Target,
  AlertTriangle,
  CheckCircle2,
  Shield,
  Layers,
  TrendingUp,
  TrendingDown,
  Info,
  Send,
  ExternalLink
} from 'lucide-react';
import { F35TacticalRadar } from './components/F35TacticalRadar';
import {
  armAudio,
  isAudioEnabled,
  playLockTone,
  playWinTone,
  playLossTone,
  speakTacticalCommand,
  prewarmSpeechEngine
} from './audio';
const COCKPIT_BADGE_SRC = '/assets/aistudio/The_Cockpit_Armageddon_Trading_Badge_Updated_d97c5d81.png';

// Simulated default balance per specification
const SIMULATED_DEFAULT_BALANCE = 12500.0;

interface SignalEvent {
  panel: 1 | 2;
  action: 'BET' | 'CASHOUT' | 'STANDBY' | 'LOSS' | 'WIN';
  stake: number;
  targetMultiplier: number;
  step: number;
  timestamp: string;
  roundNumber?: number;
}

export function F35CockpitDashboard() {
  // Audio state
  const [audioArmed, setAudioArmed] = useState<boolean>(false);
  const [ttsEnabled, setTtsEnabled] = useState<boolean>(true);
  const [fullscreen, setFullscreen] = useState<boolean>(false);
  const [channelLink, setChannelLink] = useState<string>('https://t.me/f35_cockpit_signals');
  const [showChannelModal, setShowChannelModal] = useState<boolean>(false);

  // Independent simulated accounting
  const [simBalance, setSimBalance] = useState<number>(() => {
    const saved = localStorage.getItem('f35_sim_balance');
    return saved ? parseFloat(saved) : SIMULATED_DEFAULT_BALANCE;
  });
  const [sessionPeak, setSessionPeak] = useState<number>(SIMULATED_DEFAULT_BALANCE);
  const [sessionProfit, setSessionProfit] = useState<number>(0.0);
  const [sessionWins, setSessionWins] = useState<number>(0);
  const [sessionLosses, setSessionLosses] = useState<number>(0);
  const [lastMidnightResetDate, setLastMidnightResetDate] = useState<string>(() => {
    return new Date().toISOString().split('T')[0];
  });

  // Current Live Flight & Game Signals State
  const [currentMultiplier, setCurrentMultiplier] = useState<number>(1.0);
  const [currentRound, setCurrentRound] = useState<number>(1042);
  const [sourceConnected, setSourceConnected] = useState<boolean>(true);
  const [lastHeartbeat, setLastHeartbeat] = useState<string>('00:00:01s ago');
  const [feedStale, setFeedStale] = useState<boolean>(false);
  const [ackPlaced, setAckPlaced] = useState<boolean>(false);

  // Live CRA & Engine Telemetry Summary
  const [liveCra, setLiveCra] = useState<{
    action: string;
    riskLevel: string;
    maxStake: number | null;
    reason: string;
  }>({
    action: 'ALLOW',
    riskLevel: 'NORMAL',
    maxStake: null,
    reason: 'Nominal risk equilibrium',
  });
  const [liveMeta, setLiveMeta] = useState<{
    streak: number;
    T: number;
    M: number;
    dryRun: boolean;
    autoBet: boolean;
    totalRounds: number;
    realBalance: number;
  }>({
    streak: 0,
    T: 7,
    M: 8,
    dryRun: true,
    autoBet: true,
    totalRounds: 0,
    realBalance: 0,
  });
  const [hunterSummary, setHunterSummary] = useState<string>('');
  const [tailLockActive, setTailLockActive] = useState<boolean>(false);
  const [sgFrozen, setSgFrozen] = useState<boolean>(false);

  // Flight Panel 1: Primary AGM Signal
  const [p1State, setP1State] = useState<{
    status: 'STANDBY' | 'LOCKED' | 'DESTROYED' | 'ESCAPED';
    action: 'STANDBY' | 'BET NOW' | 'CASHOUT' | 'WAIT';
    stake: number;
    target: number;
    step: number;
    maxStep: number;
    message: string;
  }>({
    status: 'STANDBY',
    action: 'STANDBY',
    stake: 1.0,
    target: 2.0,
    step: 0,
    maxStep: 8,
    message: 'AWAITING LIVE ENGINE TELEMETRY SYNC...'
  });

  // Flight Panel 2: Secondary Compounding Sieve
  const [p2State, setP2State] = useState<{
    status: 'STANDBY' | 'LOCKED' | 'DESTROYED' | 'ESCAPED';
    action: 'STANDBY' | 'BET NOW' | 'CASHOUT' | 'WAIT';
    stake: number;
    target: number;
    step: number;
    maxStep: number;
    message: string;
  }>({
    status: 'STANDBY',
    action: 'STANDBY',
    stake: 1.0,
    target: 2.0,
    step: 0,
    maxStep: 4,
    message: 'SCANNING FOR CLUSTER ENTRY (≥2.0x CONVERGENCE)'
  });

  // Full-screen Big Screen Alert Banner
  const [flashAlert, setFlashAlert] = useState<{
    active: boolean;
    title: string;
    amount: string;
    target: string;
    panel: number;
    color: string;
  }>({
    active: false,
    title: 'BET NOW',
    amount: '2.00 KES',
    target: '2.00x',
    panel: 1,
    color: '#ffb800'
  });

  // Multiplier curve history for display
  const [multCurve, setMultCurve] = useState<number[]>([1.0, 1.08, 1.15, 1.25, 1.38, 1.48]);
  const curveRef = useRef<HTMLCanvasElement | null>(null);

  // Deduplication tracking to prevent duplicate debits
  const processedRoundsRef = useRef<Set<string>>(new Set());

  // 1. Midnight Reset Check: Session strictly from 00:00 to 23:59
  useEffect(() => {
    const timer = setInterval(() => {
      const now = new Date();
      const todayStr = now.toISOString().split('T')[0];
      if (todayStr !== lastMidnightResetDate) {
        // Midnight transition reached!
        setSimBalance(SIMULATED_DEFAULT_BALANCE);
        setSessionPeak(SIMULATED_DEFAULT_BALANCE);
        setSessionProfit(0.0);
        setSessionWins(0);
        setSessionLosses(0);
        setLastMidnightResetDate(todayStr);
        localStorage.setItem('f35_sim_balance', SIMULATED_DEFAULT_BALANCE.toString());
        triggerFlashAlert('SESSION REBOOT', '12,500.00 KES', 'MIDNIGHT CAPITAL RESET', 1, '#00d4ff');
        if (audioArmed) {
          playWinTone();
          if (ttsEnabled) speakTacticalCommand('Session reset. Simulated capital restored to twelve thousand five hundred.');
        }
      }
    }, 10000);
    return () => clearInterval(timer);
  }, [lastMidnightResetDate, audioArmed, ttsEnabled]);

  // 2. Draw Multiplier Trajectory Curve in HUD
  useEffect(() => {
    const canvas = curveRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);

    // Grid lines
    ctx.strokeStyle = '#00d4ff18';
    ctx.lineWidth = 1;
    ctx.setLineDash([3, 5]);
    for (let y = h - 20; y > 10; y -= 35) {
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    ctx.setLineDash([]);

    // 2.00x Target line
    const targetY = h - 75;
    ctx.strokeStyle = '#ffb80060';
    ctx.lineWidth = 1.5;
    ctx.setLineDash([6, 4]);
    ctx.beginPath();
    ctx.moveTo(0, targetY);
    ctx.lineTo(w, targetY);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = '#ffb800aa';
    ctx.font = '10px monospace';
    ctx.fillText('TARGET LOCK LINE: 2.00x', 10, targetY - 4);

    // Multiplier Ascent curve
    if (multCurve.length > 1) {
      ctx.beginPath();
      ctx.strokeStyle = currentMultiplier >= 2.0 ? '#00ff88' : '#00d4ff';
      ctx.lineWidth = 3;
      ctx.shadowColor = currentMultiplier >= 2.0 ? '#00ff88' : '#00d4ff';
      ctx.shadowBlur = 12;

      multCurve.forEach((val, idx) => {
        const x = (idx / (multCurve.length - 1)) * (w - 20) + 10;
        const normalized = Math.min(3.5, val);
        const y = h - 20 - ((normalized - 1.0) / 2.5) * (h - 40);
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.shadowBlur = 0;
    }
  }, [multCurve, currentMultiplier]);

  // Handle Fullscreen toggle
  const toggleFullscreen = () => {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen().then(() => setFullscreen(true)).catch(() => {});
    } else {
      document.exitFullscreen().then(() => setFullscreen(false)).catch(() => {});
    }
  };

  // Arm Audio & Tones
  const handleArmAudio = () => {
    prewarmSpeechEngine();
    const armed = armAudio();
    setAudioArmed(armed);
    if (armed) {
      playLockTone(1);
      if (ttsEnabled) speakTacticalCommand('Tactical audio active. Sensors online.', 1);
    }
  };

  const handleObserverAck = (panel: number) => {
    setAckPlaced(true);
    if (audioArmed && ttsEnabled) {
      speakTacticalCommand(`Order acknowledged. Manual copy placed.`);
    }
    fetch('/api/ack', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ round_number: currentRound, panel })
    }).catch(() => {});
    setTimeout(() => setAckPlaced(false), 5000);
  };

  // Trigger Flash Alert
  const triggerFlashAlert = (title: string, amount: string, target: string, panel: number, color: string) => {
    setFlashAlert({
      active: true,
      title,
      amount,
      target,
      panel,
      color
    });
    setTimeout(() => {
      setFlashAlert(prev => ({ ...prev, active: false }));
    }, 4000);
  };

  // Simulate or Receive Live Signal Action (Independent Observer Engine)
  const processSignalEvent = (event: SignalEvent) => {
    const rId = event.roundNumber ?? `${currentRound}_${event.timestamp}`;
    const eventKey = `${rId}_${event.panel}_${event.action}_${event.step}`;
    if (processedRoundsRef.current.has(eventKey)) return; // Deduplication protection
    processedRoundsRef.current.add(eventKey);
    if (processedRoundsRef.current.size > 2000) {
      const oldest = processedRoundsRef.current.values().next().value;
      if (oldest) processedRoundsRef.current.delete(oldest);
    }

    if (event.action === 'BET') {
      if (event.panel === 1) {
        setP1State(prev => {
          const effMax = prev.maxStep || liveMeta.M || 8;
          return {
            ...prev,
            status: 'LOCKED',
            action: 'BET NOW',
            stake: event.stake,
            target: event.targetMultiplier,
            step: event.step,
            maxStep: effMax,
            message: `TARGET ACQUIRED — STEP ${event.step}/${effMax} — PLACE ${event.stake.toFixed(2)} KES`
          };
        });
        triggerFlashAlert('BET NOW [PANEL 1]', `${event.stake.toFixed(2)} KES`, `CASHOUT @ ${event.targetMultiplier.toFixed(2)}x`, 1, '#ffb800');
        if (audioArmed) {
          playLockTone(event.step);
          if (ttsEnabled) speakTacticalCommand(`Panel one. Bet ${event.stake.toFixed(0)} shillings. Target ${event.targetMultiplier.toFixed(1)}.`);
        }
      } else {
        setP2State(prev => ({
          ...prev,
          status: 'LOCKED',
          action: 'BET NOW',
          stake: event.stake,
          target: event.targetMultiplier,
          step: event.step,
          message: `TAIL MOMENTUM LOCK — STEP ${event.step} — PLACE ${event.stake.toFixed(2)} KES`
        }));
        triggerFlashAlert('BET NOW [PANEL 2]', `${event.stake.toFixed(2)} KES`, `CASHOUT @ ${event.targetMultiplier.toFixed(2)}x`, 2, '#a855f7');
        if (audioArmed) {
          playLockTone(event.step);
          if (ttsEnabled) speakTacticalCommand(`Panel two. Bet ${event.stake.toFixed(0)} shillings. Target ${event.targetMultiplier.toFixed(1)}.`);
        }
      }
    } else if (event.action === 'WIN') {
      const netGain = event.stake * (event.targetMultiplier - 1.0);
      setSimBalance(prev => {
        const next = prev + netGain;
        localStorage.setItem('f35_sim_balance', next.toString());
        return next;
      });
      setSessionProfit(prev => prev + netGain);
      setSessionWins(prev => prev + 1);

      if (event.panel === 1) {
        setP1State(prev => ({
          ...prev,
          status: 'DESTROYED',
          action: 'CASHOUT',
          step: 0,
          message: `TARGET DESTROYED — CASHOUT @ ${event.targetMultiplier.toFixed(2)}x (+${netGain.toFixed(2)} KES)`
        }));
      } else {
        setP2State(prev => ({
          ...prev,
          status: 'DESTROYED',
          action: 'CASHOUT',
          step: 0,
          message: `TARGET DESTROYED — SECONDARY WIN (+${netGain.toFixed(2)} KES)`
        }));
      }

      triggerFlashAlert('TARGET DESTROYED', `+${netGain.toFixed(2)} KES`, `CASHOUT @ ${event.targetMultiplier.toFixed(2)}x`, event.panel, '#00ff88');
      if (audioArmed) {
        playWinTone();
        if (ttsEnabled) speakTacticalCommand(`Target destroyed. Cashout verified.`);
      }
    } else if (event.action === 'LOSS') {
      setSimBalance(prev => {
        const next = Math.max(0, prev - event.stake);
        localStorage.setItem('f35_sim_balance', next.toString());
        return next;
      });
      setSessionProfit(prev => prev - event.stake);
      setSessionLosses(prev => prev + 1);

      const nextStep = event.step + 1;
      const nextStake = event.stake * 2;
      const effMax = p1State.maxStep || liveMeta.M || 8;

      if (event.panel === 1) {
        setP1State(prev => ({
          ...prev,
          status: 'ESCAPED',
          action: 'WAIT',
          step: nextStep,
          stake: nextStake,
          message: `TARGET ESCAPED — MARTINGALE STEP ${nextStep}/${prev.maxStep || effMax} — NEXT BET: ${nextStake.toFixed(2)} KES`
        }));
      }

      triggerFlashAlert('TARGET ESCAPED', `STEP ${nextStep}/${effMax}`, `NEXT BET: ${nextStake.toFixed(2)} KES`, event.panel, '#ff3b3b');
      if (audioArmed) {
        playLossTone(nextStep);
        if (ttsEnabled) speakTacticalCommand(`Target escaped. Advance to step ${nextStep}. Next bet ${nextStake.toFixed(0)}.`);
      }
    }
  };

  // 3. Connect to Live Telemetry & Events API
  useEffect(() => {
    let isMounted = true;
    let eventSource: EventSource | null = null;

    const applyTelemetryPayload = (data: any) => {
      if (!isMounted || !data) return;

      setSourceConnected(true);
      if (data.signal_stale !== undefined || data.cache_stale !== undefined) {
        setFeedStale(Boolean(data.signal_stale || data.cache_stale));
      }
      if (data.signal_age_seconds !== null && data.signal_age_seconds !== undefined) {
        setLastHeartbeat(`${data.signal_age_seconds}s ago`);
      } else {
        setLastHeartbeat('live sync');
      }

      if (data.last_round) {
        setCurrentRound(Number(data.last_round.round_number || 0));
        setCurrentMultiplier(Number(data.last_round.crash_multiplier || 1.0));
        setMultCurve(prev => {
          if (prev[prev.length - 1] === data.last_round.crash_multiplier) return prev;
          const updated = [...prev, Number(data.last_round.crash_multiplier)];
          return updated.length > 20 ? updated.slice(-20) : updated;
        });
      }

      const bs = data.betting_status || data.status || null;
      const acct = data.account || null;
      const strat = bs?.strategy || null;
      const cra = bs?.capital_risk_authority || null;
      const hasBs = Boolean(bs && typeof bs === 'object' && Object.keys(bs).length > 0);

      if (hasBs || acct) {
        const isDry = bs?.dry_run ?? acct?.dry_run ?? true;
        const activeBal = isDry
          ? (bs?.dry_run_balance ?? acct?.balance)
          : (bs?.real_balance ?? acct?.balance);
        if (activeBal !== undefined && activeBal !== null && !Number.isNaN(Number(activeBal))) {
          setSimBalance(Number(activeBal));
        }

        const peakBal = bs?.peak_balance ?? bs?.dry_run_peak_balance ?? acct?.peak ?? activeBal;
        if (peakBal !== undefined && peakBal !== null && !Number.isNaN(Number(peakBal))) {
          setSessionPeak(Number(peakBal));
        }

        const profitVal = strat?.profit ?? acct?.daily_profit;
        if (profitVal !== undefined && profitVal !== null && !Number.isNaN(Number(profitVal))) {
          setSessionProfit(Number(profitVal));
        }

        if (acct?.daily_wins !== undefined) setSessionWins(Number(acct.daily_wins));
        if (acct?.daily_losses !== undefined) setSessionLosses(Number(acct.daily_losses));

        setLiveMeta({
          streak: Number(strat?.current_streak ?? 0),
          T: Number(strat?.current_T ?? strat?.base_T ?? 7),
          M: Number(strat?.current_M ?? strat?.base_M ?? 8),
          dryRun: Boolean(isDry),
          autoBet: Boolean(bs?.auto_bet_enabled ?? data.auto_bet_enabled ?? true),
          totalRounds: Number(data.total_rounds_recorded ?? data.total_rounds ?? 0),
          realBalance: Number(bs?.real_balance ?? acct?.real_balance ?? 0),
        });
      }

      if (cra) {
        setLiveCra({
          action: String(cra.action || 'ALLOW'),
          riskLevel: String(cra.risk_level || 'NORMAL'),
          maxStake: cra.max_stake !== undefined && cra.max_stake !== null ? Number(cra.max_stake) : null,
          reason: String(cra.reason || ''),
        });
      }

      const signalCurrent = Boolean(data.signal_fresh) && !Boolean(data.signal_stale);
      const sig = signalCurrent ? (data.signal || {}) : {};
      const p1 = sig.panel1 || (sig.panel === 1 ? sig : null);
      const p2 = sig.panel2 || (sig.panel === 2 ? sig : null);

      if (p1 && (p1.action === 'WIN' || p1.action === 'LOSS')) {
        processSignalEvent({
          panel: 1,
          action: p1.action,
          stake: Number(p1.stake || 1.0),
          targetMultiplier: Number(p1.target || 2.0),
          step: Number(p1.step || 1),
          roundNumber: p1.round_number || data.last_round?.round_number,
          timestamp: p1.timestamp || sig.timestamp || new Date().toISOString(),
        });
      } else if (signalCurrent && hasBs && bs.last_signal) {
        const rawSig = String(bs.last_signal).toUpperCase();
        const maxM = Number(strat?.current_M || strat?.base_M || 8);
        const curStep = Number(strat?.martingale_step || 0);
        const curStake = Number(bs.last_stake ?? strat?.martingale_start_stake ?? 1.0);
        const curReason = String(bs.last_reason || sig.reason || 'Monitoring pre-hit variance');

        if (rawSig === 'BET') {
          setP1State({
            status: 'LOCKED',
            action: 'BET NOW',
            stake: curStake,
            target: Number(p1?.target || 2.0),
            step: curStep + 1,
            maxStep: maxM,
            message: curReason,
          });
          processSignalEvent({
            panel: 1,
            action: 'BET',
            stake: curStake,
            targetMultiplier: Number(p1?.target || 2.0),
            step: curStep + 1,
            roundNumber: data.last_round?.round_number || p1?.round_number,
            timestamp: bs.last_updated || sig.timestamp || new Date().toISOString(),
          });
        } else if (rawSig === 'STOP') {
          setP1State({
            status: 'ESCAPED',
            action: 'WAIT',
            stake: 0.0,
            target: Number(p1?.target || 2.0),
            step: curStep,
            maxStep: maxM,
            message: curReason,
          });
        } else {
          setP1State({
            status: 'STANDBY',
            action: 'STANDBY',
            stake: curStake,
            target: Number(p1?.target || 2.0),
            step: curStep,
            maxStep: maxM,
            message: curReason,
          });
        }
      } else if (p1 && p1.action) {
        if (p1.action !== 'STANDBY') {
          processSignalEvent({
            panel: 1,
            action: p1.action,
            stake: Number(p1.stake || 1.0),
            targetMultiplier: Number(p1.target || 2.0),
            step: Number(p1.step || 1),
            roundNumber: p1.round_number || data.last_round?.round_number,
            timestamp: p1.timestamp || sig.timestamp || new Date().toISOString(),
          });
        } else {
          setP1State(prev => ({
            ...prev,
            status: 'STANDBY',
            action: 'STANDBY',
            stake: Number(p1.stake || prev.stake),
            step: Number(p1.step || 0),
            message: String(sig.reason || 'STANDBY — MONITORING COLD STREAK'),
          }));
        }
      }

      else if (!signalCurrent) {
        setP1State(prev => ({
          ...prev,
          status: 'STANDBY',
          action: 'STANDBY',
          stake: 0.0,
          message: 'Signal stale (' + String(data.signal_age_seconds ?? 'unknown') + 's); waiting for a fresh engine update.',
        }));
      }

      const sg = data.settlement_guard || bs?.settlement_guard || {};
      const tl = data.tail_lock || sig?.tail_lock || {};
      const h = data.hunter || sig?.hunter || bs?.hunter || {};
      const fus = data.fusion || bs?.fusion || sig?.fusion || {};

      setTailLockActive(Boolean(tl?.active));
      setSgFrozen(Boolean(sg?.frozen));
      if (h && typeof h === 'object' && (h.state || h.action)) {
        const hState = String(h.state || h.action || 'IDLE');
        const hTier = String(h.tier || 'A');
        const hScore = Number(h.score ?? 0);
        setHunterSummary(`${hState} T${hTier} (${hScore.toFixed(2)})`);
      } else {
        setHunterSummary('');
      }

      if (!signalCurrent) {
        setP2State(prev => ({
          ...prev,
          status: 'STANDBY',
          action: 'STANDBY',
          stake: 0.0,
          message: 'Signal stale (' + String(data.signal_age_seconds ?? 'unknown') + 's); waiting for a fresh engine update.',
        }));
      } else if (p2 && (p2.action === 'WIN' || p2.action === 'LOSS' || p2.action === 'BET')) {
        processSignalEvent({
          panel: 2,
          action: p2.action,
          stake: Number(p2.stake || 1.0),
          targetMultiplier: Number(p2.target || 2.0),
          step: Number(p2.step || 0),
          roundNumber: p2.round_number || data.last_round?.round_number,
          timestamp: p2.timestamp || sig.timestamp || new Date().toISOString(),
        });
      } else if (strat) {
        const secState = String(strat.sec_state || 'IDLE');
        const isSecActive = ['WAITING_BET_1', 'BET_1_PENDING', 'COMPOUNDING', 'COMPOUNDING_PENDING'].includes(secState);
        const tlTag = tl?.active ? `TAIL-LOCK (${Number(tl.min_p_tail ?? tl.p_hat ?? 0).toFixed(2)}) • ` : '';
        const fusTag = fus?.fusion_score !== undefined ? ` • FUS ${Number(fus.fusion_score).toFixed(2)}` : '';
        setP2State({
          status: isSecActive ? 'LOCKED' : 'STANDBY',
          action: isSecActive ? 'BET NOW' : 'STANDBY',
          stake: Number(strat.sec_current_stake ?? 1.0),
          target: Number(strat.sec_target_multiplier ?? 2.0),
          step: Number(strat.sec_compound_step ?? 0),
          maxStep: Number(strat.sec_target_rounds || 4),
          message: isSecActive
            ? `${tlTag}SECONDARY ${secState} — COMPOUND ${Number(strat.sec_compound_step ?? 0)}/${Number(strat.sec_target_rounds || 4)}${fusTag}`
            : `${tlTag}SIEVE STATE: ${secState} — SCANNING FOR CLUSTER ENTRY${fusTag}`,
        });
      }
    };

    let fallbackInterval: ReturnType<typeof setInterval> | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let reconnectDelay = 1500;
    let lastFocusPing = 0;

    const pingFocus = (visible: boolean, focused: boolean, force = false) => {
      const now = Date.now();
      if (!force && now - lastFocusPing < 1500) return;
      lastFocusPing = now;
      fetch('/api/focus', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service: 'cockpit', visible, focused, force }),
      }).catch(() => {});
    };

    const stopFallback = () => {
      if (fallbackInterval) {
        clearInterval(fallbackInterval);
        fallbackInterval = null;
      }
    };

    const fetchLiveState = async () => {
      if (!isMounted || document.hidden) return;
      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), 5000);
      try {
        const res = await fetch('/api/state', { signal: controller.signal });
        if (!res.ok) {
          if (isMounted) setSourceConnected(false);
          return;
        }
        const data = await res.json();
        applyTelemetryPayload(data);
      } catch {
        if (isMounted) setSourceConnected(false);
      } finally {
        clearTimeout(timeoutId);
      }
    };

    let lastSseSeq = 0;

    const startFallback = () => {
      if (fallbackInterval || !isMounted || document.hidden) return;
      fallbackInterval = setInterval(fetchLiveState, 2000);
    };

    const closeSse = () => {
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
    };

    const connectSse = () => {
      if (!isMounted || document.hidden || eventSource) return;
      try {
        eventSource = new EventSource('/api/events');
        eventSource.onopen = () => {
          reconnectDelay = 1500;
          stopFallback();
        };
        eventSource.onmessage = (e) => {
          try {
            const payload = JSON.parse(e.data);
            const rawSeq = Number(payload?.sse_seq ?? e.lastEventId ?? 0);
            if (Number.isFinite(rawSeq) && rawSeq > 0) {
              if (lastSseSeq > 0 && rawSeq > lastSseSeq + 1 && !payload?.sse_resync) {
                fetchLiveState();
              }
              lastSseSeq = Math.max(lastSseSeq, rawSeq);
            }
            if (payload?.ok === false) {
              setFeedStale(true);
              return;
            }
            applyTelemetryPayload(payload);
          } catch {
            if (isMounted) setFeedStale(true);
          }
        };
        eventSource.onerror = () => {
          if (eventSource) {
            eventSource.close();
            eventSource = null;
          }
          if (!isMounted || document.hidden) return;
          startFallback();
          if (!reconnectTimer) {
            const delay = reconnectDelay;
            reconnectDelay = Math.min(5000, Math.round(reconnectDelay * 1.5));
            reconnectTimer = setTimeout(() => {
              reconnectTimer = null;
              connectSse();
            }, delay);
          }
        };
      } catch {
        startFallback();
      }
    };

    const syncVisibilityState = (forcePing = false) => {
      const hidden = Boolean(document.hidden);
      const focused = !hidden && document.hasFocus();
      pingFocus(!hidden, focused, forcePing);
      if (hidden) {
        closeSse();
        stopFallback();
        return;
      }
      // Mark awaiting fresh check briefly on wake so outdated directives never look current.
      setLastHeartbeat('syncing...');
      fetchLiveState();
      connectSse();
    };

    const handleVisibilityChange = () => syncVisibilityState(true);
    const handleFocus = () => syncVisibilityState(true);
    const handleBlur = () => pingFocus(!document.hidden, false, true);

    syncVisibilityState(true);
    const focusHeartbeat = setInterval(() => {
      if (!document.hidden) {
        pingFocus(true, document.hasFocus(), false);
      }
    }, 4000);

    document.addEventListener('visibilitychange', handleVisibilityChange);
    window.addEventListener('focus', handleFocus);
    window.addEventListener('blur', handleBlur);

    return () => {
      isMounted = false;
      clearInterval(focusHeartbeat);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      window.removeEventListener('focus', handleFocus);
      window.removeEventListener('blur', handleBlur);
      stopFallback();
      closeSse();
    };
  }, []);

  // Calculate drawdown
  const drawdownPct = sessionPeak > 0 ? Math.max(0, ((sessionPeak - simBalance) / sessionPeak) * 100) : 0;
  const totalBets = sessionWins + sessionLosses;
  const winRate = totalBets > 0 ? (sessionWins / totalBets) * 100 : 0;

  return (
    <div className="relative min-h-screen bg-[#07070f] text-cyan-400 font-sans flex flex-col select-none overflow-x-hidden">
      {/* ── Visual Crosshair Overlay & HUD Scanlines ── */}
      <div className="pointer-events-none fixed inset-0 z-0 bg-[radial-gradient(ellipse_at_center,_var(--tw-gradient-stops))] from-cyan-950/15 via-[#07070f]/80 to-[#030308]" />
      <div className="pointer-events-none fixed inset-0 z-0 bg-[linear-gradient(rgba(0,212,255,0.02)_1px,transparent_1px),linear-gradient(90deg,rgba(0,212,255,0.02)_1px,transparent_1px)] bg-[size:32px_32px]" />

      {/* ── Top Flight Status Bar (Master Telemetry) ── */}
      <header className="relative z-10 border-b-2 border-slate-800 bg-[#0a0a14]/95 backdrop-blur px-4 py-2.5 flex flex-wrap items-center justify-between gap-3 shadow-2xl">
        <div className="flex items-center gap-3">
          {/* Logo Badge */}
          <div className="relative flex items-center justify-center w-12 h-12 rounded-full bg-slate-950 border-2 border-cyan-400/75 shadow-lg shadow-cyan-500/30 overflow-hidden group shrink-0">
            <img
              src={COCKPIT_BADGE_SRC}
              alt="The Cockpit Armageddon Trading Badge"
              className="w-full h-full object-cover transition-transform duration-500 group-hover:scale-110"
              onError={(e) => {
                (e.target as HTMLElement).style.display = 'none';
              }}
            />
          </div>

          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-base md:text-lg font-black tracking-widest text-white uppercase font-mono flex items-center gap-1.5">
                <span>F-35 COCKPIT</span>
                <span className="text-cyan-400">HUD</span>
              </h1>
              <span className={`px-2 py-0.5 rounded text-[10px] font-black border font-mono tracking-wider ${
                liveMeta.dryRun
                  ? 'bg-amber-950/90 text-amber-300 border-amber-700'
                  : 'bg-emerald-950/90 text-emerald-300 border-emerald-700'
              }`}>
                {liveMeta.dryRun ? 'DRY-RUN SIM' : 'LIVE MONEY'}
              </span>
              <span className={`flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-bold border font-mono ${
                sourceConnected
                  ? 'bg-emerald-950/80 text-emerald-400 border-emerald-800'
                  : 'bg-rose-950/80 text-rose-400 border-rose-800'
              }`}>
                <span className={`w-1.5 h-1.5 rounded-full ${sourceConnected ? 'bg-emerald-400 animate-ping' : 'bg-rose-400'}`} />
                {sourceConnected ? `ROUND #${currentRound}` : 'OFFLINE'}
              </span>
            </div>
            <p className="text-[11px] font-mono tracking-wider text-slate-400">
              STREAK {liveMeta.streak}/{liveMeta.T} • CRA: {liveCra.action} ({liveCra.riskLevel}) • LIVE BAL: {liveMeta.realBalance.toFixed(2)} KES{hunterSummary ? ` • HUNTER: ${hunterSummary}` : ''}{tailLockActive ? ' • TAIL-LOCK' : ''}{sgFrozen ? ' • SG-FROZEN' : ''}
            </p>
          </div>
        </div>

        {/* Master Instrument Bar: Live Telemetry Account */}
        <div className="flex items-center gap-3 flex-wrap">
          <div className="bg-[#0e0e1c] border border-cyan-900/60 rounded-xl px-4 py-1.5 flex items-center gap-4 text-xs font-mono shadow-inner">
            <div>
              <span className="text-[10px] text-slate-400 uppercase tracking-widest block font-bold">
                {liveMeta.dryRun ? 'Dry-Run Balance' : 'Live Balance'}
              </span>
              <span className="text-base font-black text-emerald-400 font-mono tracking-wide">
                KES {simBalance.toLocaleString('en-KE', { minimumFractionDigits: 2 })}
              </span>
            </div>
            <div className="h-7 w-px bg-slate-800" />
            <div>
              <span className="text-[10px] text-slate-400 uppercase tracking-widest block font-bold">
                Session P/L
              </span>
              <span className={`text-base font-black font-mono ${sessionProfit >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                {sessionProfit >= 0 ? '+' : ''}{sessionProfit.toFixed(2)} KES
              </span>
            </div>
            <div className="h-7 w-px bg-slate-800" />
            <div>
              <span className="text-[10px] text-slate-400 uppercase tracking-widest block font-bold">
                Telemetry Age
              </span>
              <span className="text-sm font-bold text-amber-400 font-mono flex items-center gap-1">
                <Clock className="w-3 h-3" />
                {lastHeartbeat}
              </span>
            </div>
          </div>

          {/* Audio Arm & Big Screen Controls */}
          <div className="flex items-center gap-2">
            <button
              onClick={handleArmAudio}
              className={`px-3 py-2 rounded-xl text-xs font-mono font-bold flex items-center gap-2 border transition ${
                audioArmed
                  ? 'bg-emerald-600/90 hover:bg-emerald-500 border-emerald-400 text-white shadow-lg shadow-emerald-600/30'
                  : 'bg-amber-950/80 hover:bg-amber-900 border-amber-600 text-amber-300 animate-pulse'
              }`}
            >
              {audioArmed ? <Volume2 className="w-4 h-4" /> : <VolumeX className="w-4 h-4" />}
              {audioArmed ? 'AUDIO ARMED' : 'ARM AUDIO ALERTS'}
            </button>

            <button
              onClick={() => setTtsEnabled(!ttsEnabled)}
              title="Voice Announcements"
              className={`p-2 rounded-xl border text-xs font-mono font-bold transition ${
                ttsEnabled ? 'bg-cyan-950 border-cyan-600 text-cyan-300' : 'bg-slate-900 border-slate-700 text-slate-500'
              }`}
            >
              VOICE
            </button>

            <button
              onClick={() => setShowChannelModal(true)}
              title="3rd Telegram Broadcast Channel Live Feed"
              className="px-3 py-2 rounded-xl text-xs font-mono font-bold flex items-center gap-1.5 border border-cyan-500/80 bg-cyan-950/80 hover:bg-cyan-900 text-cyan-300 shadow-md shadow-cyan-950 transition"
            >
              <Send className="w-3.5 h-3.5 text-cyan-400" />
              <span>LIVE TELEGRAM</span>
            </button>

            <button
              onClick={toggleFullscreen}
              title="Project to Big Screen"
              className="p-2 rounded-xl bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 transition"
            >
              {fullscreen ? <Minimize2 className="w-4 h-4" /> : <Maximize2 className="w-4 h-4" />}
            </button>
          </div>
        </div>
      </header>

      {/* ── Main Dual Windscreen Flight Deck (F-35 Cockpit) ── */}
      <main className="relative z-10 flex-1 p-3 md:p-5 flex flex-col gap-4 max-w-[1920px] w-full mx-auto">
        {/* Signal Feed Staleness Alert Banner (P0 Guard) */}
        {feedStale && (
          <div className="bg-rose-950/90 border-2 border-rose-500 rounded-xl p-3 flex items-center justify-between text-rose-200 text-xs font-mono font-bold animate-pulse shadow-lg shadow-rose-900/40">
            <div className="flex items-center gap-2">
              <AlertTriangle className="w-5 h-5 text-rose-400" />
              <span>⚠️ SIGNAL FEED STALE (&gt;15s) — DO NOT PLACE BETS UNTIL TELEMETRY RECONNECTS</span>
            </div>
            <span className="text-[10px] text-rose-400 border border-rose-800 px-2 py-0.5 rounded bg-black/40">
              LIVENESS SAFETY ACTIVE
            </span>
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 flex-1">
          {/* ════ PANEL 1: PRIMARY AGM WINDSCREEN ════ */}
          <section className={`relative rounded-2xl bg-[#0b0c16] border-2 transition-all duration-300 p-5 flex flex-col justify-between overflow-hidden shadow-2xl ${
            p1State.status === 'LOCKED'
              ? 'border-amber-500/80 shadow-[0_0_30px_rgba(255,184,0,0.15)] ring-1 ring-amber-500/40'
              : p1State.status === 'DESTROYED'
              ? 'border-emerald-500/80 shadow-[0_0_30px_rgba(0,255,136,0.15)]'
              : p1State.status === 'ESCAPED'
              ? 'border-rose-600 shadow-[0_0_30px_rgba(255,59,59,0.2)]'
              : 'border-slate-800'
          }`}>
            {/* Header Tag */}
            <div className="flex items-center justify-between border-b border-slate-800/80 pb-2.5">
              <div className="flex items-center gap-2">
                <span className="w-2.5 h-2.5 rounded-full bg-amber-400 animate-ping" />
                <h2 className="text-xs md:text-sm font-black tracking-widest text-slate-200 uppercase font-mono">
                  WINDSCREEN 01 // PRIMARY AGM MISSILE STRIKE
                </h2>
              </div>
              <div className="flex items-center gap-2 font-mono text-xs">
                <span className="text-slate-400">MARTINGALE:</span>
                <span className={`px-2 py-0.5 rounded font-black ${p1State.step > 1 ? 'bg-rose-950 text-rose-300 border border-rose-800 animate-pulse' : 'bg-slate-900 text-slate-300'}`}>
                  STEP {p1State.step} / {p1State.maxStep}
                </span>
              </div>
            </div>

            {/* Tactical Radar Display in Center of Windscreen */}
            <div className="relative my-3 flex items-center justify-center min-h-[260px] md:min-h-[300px]">
              <F35TacticalRadar
                currentMultiplier={currentMultiplier}
                targetMultiplier={p1State.target}
                isLocked={p1State.status === 'LOCKED'}
                status={p1State.status}
                panel={1}
                step={p1State.step}
              />

              {/* Big Centered Multiplier Reading */}
              <div className="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
                <span className="text-[10px] font-mono tracking-widest text-cyan-300 uppercase font-bold drop-shadow">
                  CURRENT MULTIPLIER
                </span>
                <span className={`text-6xl md:text-7xl font-black font-mono tracking-tighter ${
                  currentMultiplier >= p1State.target
                    ? 'text-emerald-400 drop-shadow-[0_0_35px_rgba(0,255,136,0.8)]'
                    : 'text-white drop-shadow-[0_0_25px_rgba(0,212,255,0.4)]'
                }`}>
                  {currentMultiplier.toFixed(2)}x
                </span>
              </div>
            </div>

            {/* Massive Betting Directive Box (Clearly Visible from Across the Room) */}
            <div className={`rounded-xl p-4 border text-center transition-all ${
              p1State.action === 'BET NOW'
                ? 'bg-amber-950/40 border-amber-500 shadow-lg shadow-amber-500/20'
                : p1State.action === 'CASHOUT'
                ? 'bg-emerald-950/40 border-emerald-500 shadow-lg shadow-emerald-500/20'
                : 'bg-slate-900/60 border-slate-800'
            }`}>
              <div className="flex items-center justify-center gap-2 mb-1">
                <Radio className={`w-4 h-4 ${p1State.action === 'BET NOW' ? 'text-amber-400 animate-pulse' : 'text-cyan-400'}`} />
                <span className="text-xs font-mono font-bold tracking-widest uppercase text-slate-300">
                  {p1State.action} DIRECTIVE
                </span>
              </div>

              <div className="flex flex-wrap items-center justify-around gap-2 my-2">
                <div>
                  <span className="text-[10px] font-mono text-slate-400 uppercase block font-bold">MANUAL STAKE AMOUNT</span>
                  <span className="text-3xl md:text-4xl font-black font-mono text-white tracking-wide">
                    KES {p1State.stake.toFixed(2)}
                  </span>
                </div>
                <div className="h-10 w-px bg-slate-800 hidden sm:block" />
                <div>
                  <span className="text-[10px] font-mono text-slate-400 uppercase block font-bold">AUTO CASH-OUT POINT</span>
                  <span className="text-3xl md:text-4xl font-black font-mono text-emerald-400 tracking-wide">
                    {p1State.target.toFixed(2)}x
                  </span>
                </div>
              </div>

              <div className="text-xs font-mono text-cyan-300 font-bold bg-black/40 py-1.5 px-3 rounded-lg border border-slate-800 mt-2">
                {p1State.message}
              </div>

              {/* Observer Signal Acknowledgment Button (P3 Upgrade) */}
              <div className="mt-3 pt-2 border-t border-slate-800/80 flex items-center justify-center">
                <button
                  onClick={() => handleObserverAck(1)}
                  disabled={feedStale}
                  className={`w-full py-2 px-4 rounded-xl font-mono text-xs font-bold uppercase tracking-wider flex items-center justify-center gap-2 border transition ${
                    ackPlaced
                      ? 'bg-emerald-600/90 border-emerald-400 text-white shadow-lg shadow-emerald-600/30'
                      : feedStale
                      ? 'bg-slate-900 border-slate-800 text-slate-600 cursor-not-allowed'
                      : 'bg-amber-950/80 hover:bg-amber-900 border-amber-500/80 text-amber-300 hover:shadow-lg hover:shadow-amber-500/20'
                  }`}
                >
                  <CheckCircle2 className={`w-4 h-4 ${ackPlaced ? 'text-white' : 'text-amber-400'}`} />
                  <span>{ackPlaced ? 'BET PLACED & LOGGED TO LEDGER' : 'I PLACED THIS BET (ACKNOWLEDGE)'}</span>
                </button>
              </div>
            </div>
          </section>

          {/* ════ PANEL 2: SECONDARY SIEVE WINDSCREEN ════ */}
          <section className={`relative rounded-2xl bg-[#0b0c16] border-2 transition-all duration-300 p-5 flex flex-col justify-between overflow-hidden shadow-2xl ${
            p2State.status === 'LOCKED'
              ? 'border-purple-500/80 shadow-[0_0_30px_rgba(168,85,247,0.15)] ring-1 ring-purple-500/40'
              : p2State.status === 'DESTROYED'
              ? 'border-emerald-500/80 shadow-[0_0_30px_rgba(0,255,136,0.15)]'
              : 'border-slate-800'
          }`}>
            {/* Header Tag */}
            <div className="flex items-center justify-between border-b border-slate-800/80 pb-2.5">
              <div className="flex items-center gap-2">
                <span className="w-2.5 h-2.5 rounded-full bg-purple-400" />
                <h2 className="text-xs md:text-sm font-black tracking-widest text-slate-200 uppercase font-mono">
                  WINDSCREEN 02 // SECONDARY COMPOUNDING SIEVE
                </h2>
              </div>
              <div className="flex items-center gap-2 font-mono text-xs">
                <span className="text-slate-400">SIEVE STATE:</span>
                <span className="px-2 py-0.5 rounded font-black bg-purple-950 text-purple-300 border border-purple-800">
                  {p2State.action}
                </span>
              </div>
            </div>

            {/* Tactical Radar Display for Panel 2 */}
            <div className="relative my-3 flex items-center justify-center min-h-[260px] md:min-h-[300px]">
              <F35TacticalRadar
                currentMultiplier={currentMultiplier}
                targetMultiplier={p2State.target}
                isLocked={p2State.status === 'LOCKED'}
                status={p2State.status}
                panel={2}
                step={p2State.step}
              />

              {/* Multiplier Trajectory HUD Curve Canvas */}
              <div className="absolute inset-x-2 bottom-2 top-2 pointer-events-none opacity-40">
                <canvas ref={curveRef} width={420} height={220} className="w-full h-full" />
              </div>

              {/* Multiplier Reading */}
              <div className="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
                <span className="text-[10px] font-mono tracking-widest text-purple-300 uppercase font-bold drop-shadow">
                  ASYMMETRIC TARGET
                </span>
                <span className="text-6xl md:text-7xl font-black font-mono tracking-tighter text-white drop-shadow-[0_0_25px_rgba(168,85,247,0.4)]">
                  {p2State.target.toFixed(2)}x
                </span>
              </div>
            </div>

            {/* Panel 2 Betting Directive Box */}
            <div className={`rounded-xl p-4 border text-center transition-all ${
              p2State.action === 'BET NOW'
                ? 'bg-purple-950/40 border-purple-500 shadow-lg shadow-purple-500/20'
                : 'bg-slate-900/60 border-slate-800'
            }`}>
              <div className="flex items-center justify-center gap-2 mb-1">
                <Target className="w-4 h-4 text-purple-400" />
                <span className="text-xs font-mono font-bold tracking-widest uppercase text-slate-300">
                  PANEL 2 DIRECTIVE
                </span>
              </div>

              <div className="flex flex-wrap items-center justify-around gap-2 my-2">
                <div>
                  <span className="text-[10px] font-mono text-slate-400 uppercase block font-bold">MANUAL STAKE AMOUNT</span>
                  <span className="text-3xl md:text-4xl font-black font-mono text-white tracking-wide">
                    KES {p2State.stake.toFixed(2)}
                  </span>
                </div>
                <div className="h-10 w-px bg-slate-800 hidden sm:block" />
                <div>
                  <span className="text-[10px] font-mono text-slate-400 uppercase block font-bold">AUTO CASH-OUT POINT</span>
                  <span className="text-3xl md:text-4xl font-black font-mono text-purple-400 tracking-wide">
                    {p2State.target.toFixed(2)}x
                  </span>
                </div>
              </div>

              <div className="text-xs font-mono text-purple-300 font-bold bg-black/40 py-1.5 px-3 rounded-lg border border-slate-800 mt-2">
                {p2State.message}
              </div>

              {/* Observer Signal Acknowledgment Button for Panel 2 */}
              <div className="mt-3 pt-2 border-t border-slate-800/80 flex items-center justify-center">
                <button
                  onClick={() => handleObserverAck(2)}
                  disabled={feedStale}
                  className={`w-full py-2 px-4 rounded-xl font-mono text-xs font-bold uppercase tracking-wider flex items-center justify-center gap-2 border transition ${
                    ackPlaced
                      ? 'bg-purple-600/90 border-purple-400 text-white shadow-lg shadow-purple-600/30'
                      : feedStale
                      ? 'bg-slate-900 border-slate-800 text-slate-600 cursor-not-allowed'
                      : 'bg-purple-950/80 hover:bg-purple-900 border-purple-500/80 text-purple-300 hover:shadow-lg hover:shadow-purple-500/20'
                  }`}
                >
                  <CheckCircle2 className={`w-4 h-4 ${ackPlaced ? 'text-white' : 'text-purple-400'}`} />
                  <span>{ackPlaced ? 'PANEL 2 BET LOGGED TO LEDGER' : 'I PLACED PANEL 2 BET'}</span>
                </button>
              </div>
            </div>
          </section>
        </div>

        {/* ── Lower Cockpit Instrument Cluster (6 Analog-Style Tactical Gauges) ── */}
        <section className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
          {/* Gauge 1: Session P/L */}
          <div className="bg-[#0c0d18] border border-slate-800 rounded-xl p-3 flex flex-col items-center justify-center text-center font-mono">
            <span className="text-[10px] text-slate-500 uppercase font-bold tracking-wider mb-1">
              SESSION P/L
            </span>
            <span className={`text-xl font-black ${sessionProfit >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
              {sessionProfit >= 0 ? '+' : ''}{sessionProfit.toFixed(2)}
            </span>
            <span className="text-[9px] text-slate-500 mt-1">SIMULATED NET</span>
          </div>

          {/* Gauge 2: Win Rate */}
          <div className="bg-[#0c0d18] border border-slate-800 rounded-xl p-3 flex flex-col items-center justify-center text-center font-mono">
            <span className="text-[10px] text-slate-500 uppercase font-bold tracking-wider mb-1">
              WIN RATE
            </span>
            <span className="text-xl font-black text-cyan-400">
              {winRate.toFixed(1)}%
            </span>
            <span className="text-[9px] text-slate-500 mt-1">{sessionWins}W / {sessionLosses}L</span>
          </div>

          {/* Gauge 3: Max Drawdown */}
          <div className="bg-[#0c0d18] border border-slate-800 rounded-xl p-3 flex flex-col items-center justify-center text-center font-mono">
            <span className="text-[10px] text-slate-500 uppercase font-bold tracking-wider mb-1">
              DRAWDOWN
            </span>
            <span className="text-xl font-black text-rose-400">
              {drawdownPct.toFixed(2)}%
            </span>
            <span className="text-[9px] text-slate-500 mt-1">PEAK: {sessionPeak.toFixed(0)}</span>
          </div>

          {/* Gauge 4: Next Bet Escalation */}
          <div className="bg-[#0c0d18] border border-slate-800 rounded-xl p-3 flex flex-col items-center justify-center text-center font-mono">
            <span className="text-[10px] text-slate-500 uppercase font-bold tracking-wider mb-1">
              NEXT STAKE
            </span>
            <span className="text-xl font-black text-amber-400">
              KES {p1State.stake.toFixed(2)}
            </span>
            <span className="text-[9px] text-slate-500 mt-1">STEP {p1State.step}/{p1State.maxStep}</span>
          </div>

          {/* Gauge 5: Cashout Target */}
          <div className="bg-[#0c0d18] border border-slate-800 rounded-xl p-3 flex flex-col items-center justify-center text-center font-mono">
            <span className="text-[10px] text-slate-500 uppercase font-bold tracking-wider mb-1">
              COLD STREAK
            </span>
            <span className="text-xl font-black text-emerald-400">
              {liveMeta.streak} / {liveMeta.T}
            </span>
            <span className="text-[9px] text-slate-500 mt-1">TARGET {p1State.target.toFixed(2)}x</span>
          </div>

          {/* Gauge 6: Capital Risk Authority */}
          <div className="bg-[#0c0d18] border border-slate-800 rounded-xl p-3 flex flex-col items-center justify-center text-center font-mono">
            <span className="text-[10px] text-slate-500 uppercase font-bold tracking-wider mb-1">
              RISK AUTHORITY
            </span>
            <span className={`text-base font-black ${
              liveCra.riskLevel === 'EXTREME' || liveCra.riskLevel === 'HIGH'
                ? 'text-rose-400'
                : liveCra.riskLevel === 'ELEVATED'
                ? 'text-amber-400'
                : 'text-emerald-400'
            }`}>
              {liveCra.action}
            </span>
            <span className="text-[9px] text-cyan-400 mt-1">
              {liveCra.riskLevel}{liveCra.maxStake !== null ? ` • MAX ${liveCra.maxStake.toFixed(0)} KES` : ''}
            </span>
          </div>
        </section>

        {/* ── Manual Action & Test Injection Bar (For Observers & Projection) ── */}
        <section className="bg-[#0a0a14] border border-slate-800 rounded-xl p-3 flex flex-wrap items-center justify-between gap-3 text-xs font-mono">
          <div className="flex items-center gap-2">
            <span className="text-slate-400 font-bold uppercase text-[10px]">COCKPIT TESTING CONTROLS:</span>
            <button
              onClick={() => processSignalEvent({ panel: 1, action: 'BET', stake: p1State.stake, targetMultiplier: 2.0, step: p1State.step, timestamp: new Date().toISOString() })}
              className="px-2.5 py-1 bg-amber-950 hover:bg-amber-900 border border-amber-600 text-amber-300 font-bold rounded"
            >
              TRIGGER BET NOW
            </button>
            <button
              onClick={() => processSignalEvent({ panel: 1, action: 'WIN', stake: p1State.stake, targetMultiplier: p1State.target, step: p1State.step, timestamp: new Date().toISOString() })}
              className="px-2.5 py-1 bg-emerald-950 hover:bg-emerald-900 border border-emerald-600 text-emerald-300 font-bold rounded"
            >
              SIMULATE WIN
            </button>
            <button
              onClick={() => processSignalEvent({ panel: 1, action: 'LOSS', stake: p1State.stake, targetMultiplier: p1State.target, step: p1State.step, timestamp: new Date().toISOString() })}
              className="px-2.5 py-1 bg-rose-950 hover:bg-rose-900 border border-rose-600 text-rose-300 font-bold rounded"
            >
              SIMULATE LOSS
            </button>
          </div>

          <div className="flex items-center gap-2">
            <button
              onClick={() => {
                setSimBalance(SIMULATED_DEFAULT_BALANCE);
                setSessionProfit(0.0);
                setSessionWins(0);
                setSessionLosses(0);
                setP1State(prev => ({ ...prev, step: 1, stake: 2.0, status: 'LOCKED', action: 'BET NOW' }));
                localStorage.setItem('f35_sim_balance', SIMULATED_DEFAULT_BALANCE.toString());
              }}
              className="flex items-center gap-1 px-3 py-1 bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-300 rounded"
            >
              <RefreshCw className="w-3 h-3" />
              RESET 12,500 BAL
            </button>
          </div>
        </section>
      </main>

      {/* ── Giant Full-Screen Visual Alert Overlay (For Observer Visibility) ── */}
      {flashAlert.active && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/85 backdrop-blur-md animate-in fade-in zoom-in-95 duration-200">
          <div
            className="w-11/12 max-w-4xl p-8 rounded-3xl border-4 text-center shadow-2xl relative overflow-hidden"
            style={{ borderColor: flashAlert.color, backgroundColor: '#090a14' }}
          >
            <div
              className="absolute -top-32 -left-32 w-64 h-64 rounded-full blur-3xl opacity-30 pointer-events-none"
              style={{ backgroundColor: flashAlert.color }}
            />
            <div
              className="absolute -bottom-32 -right-32 w-64 h-64 rounded-full blur-3xl opacity-30 pointer-events-none"
              style={{ backgroundColor: flashAlert.color }}
            />

            <img
              src={COCKPIT_BADGE_SRC}
              alt="The Cockpit Armageddon Trading Badge"
              className="w-16 h-16 rounded-full border-2 border-cyan-400/70 mx-auto mb-3 shadow-lg shadow-cyan-500/30 object-cover"
            />

            <span className="text-base md:text-xl font-mono uppercase tracking-widest font-black block mb-2" style={{ color: flashAlert.color }}>
              ⚡ TACTICAL INSTRUCTION BROADCAST ⚡
            </span>

            <h2 className="text-5xl md:text-8xl font-black font-mono tracking-tighter text-white uppercase drop-shadow-[0_0_30px_rgba(255,255,255,0.5)]">
              {flashAlert.title}
            </h2>

            <div className="my-6 p-4 rounded-2xl bg-black/60 border border-slate-800 flex flex-wrap items-center justify-center gap-8 font-mono">
              <div>
                <span className="text-xs text-slate-400 block font-bold">MANUAL BET STAKE</span>
                <span className="text-4xl md:text-6xl font-black text-white">{flashAlert.amount}</span>
              </div>
              <div className="h-16 w-px bg-slate-800 hidden sm:block" />
              <div>
                <span className="text-xs text-slate-400 block font-bold">EXECUTE CASHOUT</span>
                <span className="text-4xl md:text-6xl font-black text-emerald-400">{flashAlert.target}</span>
              </div>
            </div>

            <p className="text-sm font-mono text-cyan-300 font-bold uppercase tracking-wider">
              PANEL #{flashAlert.panel} // WE LOCK. WE STRIKE. IT NEVER ESCAPES.
            </p>
          </div>
        </div>
      )}

      {/* ── 3rd Telegram Broadcast Channel Modal Dialog ── */}
      {showChannelModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 backdrop-blur-sm p-4 animate-in fade-in">
          <div className="bg-[#0c0d1c] border-2 border-cyan-500/80 rounded-2xl max-w-lg w-full p-6 space-y-4 shadow-2xl relative font-mono">
            <div className="flex items-center justify-between border-b border-slate-800 pb-3">
              <div className="flex items-center gap-2.5">
                <img
                  src={COCKPIT_BADGE_SRC}
                  alt="The Cockpit Badge"
                  className="w-8 h-8 rounded-full border border-cyan-400/70 object-cover shrink-0"
                />
                <h3 className="text-base font-bold text-white uppercase tracking-wider">
                  3rd Telegram Broadcast Feed
                </h3>
              </div>
              <button
                onClick={() => setShowChannelModal(false)}
                className="text-slate-400 hover:text-white px-2 py-1 rounded bg-slate-900 border border-slate-800 text-xs"
              >
                ✕
              </button>
            </div>

            <div className="space-y-3 text-xs text-slate-300 leading-relaxed">
              <p>
                This module broadcasts live actionable signals directly to your 3rd Telegram channel in real time without interfering with betting execution:
              </p>

              <div className="p-3 bg-slate-950 rounded-xl border border-cyan-900/60 space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-slate-400">Target Channel Link:</span>
                  <span className="text-emerald-400 font-bold">{channelLink}</span>
                </div>
                <div className="flex items-center justify-between">
                  <span className="text-slate-400">Config Parameter:</span>
                  <span className="text-cyan-300">f35_cockpit_broadcast.channel_link</span>
                </div>
                <div className="flex items-center justify-between">
                  <span className="text-slate-400">Execution Boundary:</span>
                  <span className="text-amber-400 font-bold">100% Read-Only Isolated</span>
                </div>
              </div>

              <div className="space-y-1.5 text-[11px] text-slate-400">
                <p className="flex items-center gap-1.5">
                  <span className="text-emerald-400 font-bold">✔</span> Instant *BET NOW* stake & cashout broadcasts
                </p>
                <p className="flex items-center gap-1.5">
                  <span className="text-emerald-400 font-bold">✔</span> Real-time *TARGET DESTROYED* win confirmations
                </p>
                <p className="flex items-center gap-1.5">
                  <span className="text-amber-400 font-bold">✔</span> *TARGET ESCAPED* Martingale step escalation alerts
                </p>
                <p className="flex items-center gap-1.5">
                  <span className="text-cyan-400 font-bold">✔</span> Deep links directly to your big-screen cockpit dashboard
                </p>
              </div>

              <div>
                <label className="block text-[11px] text-slate-400 mb-1 font-bold">
                  Edit Channel Link in config_enhanced.yaml:
                </label>
                <input
                  type="text"
                  value={channelLink}
                  onChange={(e) => setChannelLink(e.target.value)}
                  className="w-full bg-slate-950 border border-slate-800 rounded-lg px-3 py-2 text-cyan-300 text-xs focus:outline-none focus:border-cyan-500"
                />
              </div>
            </div>

            <div className="flex items-center justify-between gap-3 pt-2 border-t border-slate-800">
              <a
                href={channelLink}
                target="_blank"
                rel="noreferrer"
                className="flex items-center gap-1.5 px-4 py-2 bg-cyan-600 hover:bg-cyan-500 text-white font-bold text-xs rounded-xl shadow-lg shadow-cyan-600/30 transition"
              >
                <ExternalLink className="w-3.5 h-3.5" />
                Open Channel in Telegram
              </a>
              <button
                onClick={() => setShowChannelModal(false)}
                className="px-4 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-bold rounded-xl transition"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
