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
import cockpitBadge from './assets/images/f35_aviator_logo_1790611390286.jpg';
const COCKPIT_BADGE_SRC = cockpitBadge;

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

type HealthState = 'CONNECTING' | 'LIVE' | 'DEGRADED' | 'STALE' | 'OFFLINE' | 'RECOVERING';

interface PanelAckState {
  status: 'idle' | 'saving' | 'confirmed' | 'error';
  message: string;
  ackId?: string;
  decisionId?: string;
  actualStakeInput: string;
}

interface DecisionEvidenceView {
  strategyName: string;
  tmSummary: string;
  nroSummary: string;
  fusionScore: number | null;
  fusionShadow: boolean;
  hunterShadow: boolean;
  p2Authority: string;
  restrictions: string[];
  disagreements: string[];
  executionMode: string;
  integrityHash: string;
  integrityConsistent: boolean;
  autoBetEnabled: boolean;
  authStage: string;
}

export function F35CockpitDashboard() {
  // Audio state
  const [audioArmed, setAudioArmed] = useState<boolean>(false);
  const [ttsEnabled, setTtsEnabled] = useState<boolean>(true);
  const [fullscreen, setFullscreen] = useState<boolean>(false);
  const [channelLink, setChannelLink] = useState<string>('https://t.me/f35_cockpit_signals');
  const [showChannelModal, setShowChannelModal] = useState<boolean>(false);
  const [showTestControls, setShowTestControls] = useState<boolean>(false);

  // Simulated fallback accounting (never mutated by local simulation when live backend is connected)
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

  // Authoritative Telemetry, Freshness & Round Identification State
  const [currentMultiplier, setCurrentMultiplier] = useState<number>(1.0);
  const [currentRound, setCurrentRound] = useState<number>(0);
  const [completedRound, setCompletedRound] = useState<number>(0);
  const [targetRound, setTargetRound] = useState<number>(0);
  const [decisionId, setDecisionId] = useState<string>('');
  const [sourceConnected, setSourceConnected] = useState<boolean>(false);
  const [lastHeartbeat, setLastHeartbeat] = useState<string>('connecting...');
  const [feedStale, setFeedStale] = useState<boolean>(true);
  const [healthState, setHealthState] = useState<HealthState>('CONNECTING');
  const [lifecycleState, setLifecycleState] = useState<string>('WAIT_BLOCKED');
  const [actionable, setActionable] = useState<boolean>(false);
  const [blockingReasons, setBlockingReasons] = useState<string[]>(['Waiting for authoritative engine decision snapshot.']);
  const [warnings, setWarnings] = useState<string[]>([]);
  const [staleThresholdSec, setStaleThresholdSec] = useState<number>(20);
  const [crashToPublishMs, setCrashToPublishMs] = useState<number | null>(null);
  const [pubToDisplayMs, setPubToDisplayMs] = useState<number | null>(null);
  const [evidence, setEvidence] = useState<DecisionEvidenceView>({
    strategyName: '—',
    tmSummary: '—',
    nroSummary: '—',
    fusionScore: null,
    fusionShadow: true,
    hunterShadow: true,
    p2Authority: 'STANDBY',
    restrictions: [],
    disagreements: [],
    executionMode: 'DRY_RUN_VIRTUAL',
    integrityHash: '',
    integrityConsistent: false,
    autoBetEnabled: false,
    authStage: 'BLOCKED',
  });

  // Independent Panel 1 & Panel 2 Operator Acknowledgements (confirmed ONLY after HTTP 200)
  const [p1Ack, setP1Ack] = useState<PanelAckState>({ status: 'idle', message: '', actualStakeInput: '' });
  const [p2Ack, setP2Ack] = useState<PanelAckState>({ status: 'idle', message: '', actualStakeInput: '' });

  // Live CRA & Engine Telemetry Summary
  const [liveCra, setLiveCra] = useState<{
    action: string;
    riskLevel: string;
    maxStake: number | null;
    reason: string;
  }>({
    action: '—',
    riskLevel: '—',
    maxStake: null,
    reason: 'Awaiting telemetry sync',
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
    autoBet: false,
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
    action: 'WAIT',
    stake: 0.0,
    target: 2.0,
    step: 0,
    maxStep: 8,
    message: 'AWAITING AUTHORITATIVE ENGINE TELEMETRY SYNC...'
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
    action: 'WAIT',
    stake: 0.0,
    target: 2.0,
    step: 0,
    maxStep: 4,
    message: 'AWAITING AUTHORITATIVE ENGINE TELEMETRY SYNC...'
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
    title: 'WAIT',
    amount: '0.00 KES',
    target: '2.00x',
    panel: 1,
    color: '#ffb800'
  });

  // Multiplier curve history for display (populated exclusively from received rounds)
  const [multCurve, setMultCurve] = useState<number[]>([]);
  const curveRef = useRef<HTMLCanvasElement | null>(null);

  // Deduplication & closure-safe refs
  const processedRoundsRef = useRef<Set<string>>(new Set());
  const currentRoundRef = useRef<number>(0);
  const p1MaxStepRef = useRef<number>(8);
  const liveAuthoritativeRef = useRef<boolean>(false);
  const audioArmedRef = useRef<boolean>(false);
  const ttsEnabledRef = useRef<boolean>(true);
  const lastDecisionIdRef = useRef<string>('');

  useEffect(() => { currentRoundRef.current = currentRound; }, [currentRound]);
  useEffect(() => { p1MaxStepRef.current = p1State.maxStep || liveMeta.M || 8; }, [p1State.maxStep, liveMeta.M]);
  useEffect(() => { audioArmedRef.current = audioArmed; }, [audioArmed]);
  useEffect(() => { ttsEnabledRef.current = ttsEnabled; }, [ttsEnabled]);

  // 1. Midnight Reset Check (local simulation only when no live backend telemetry is authoritative)
  useEffect(() => {
    const timer = setInterval(() => {
      if (liveAuthoritativeRef.current) return;
      const now = new Date();
      const todayStr = now.toISOString().split('T')[0];
      if (todayStr !== lastMidnightResetDate) {
        setSimBalance(SIMULATED_DEFAULT_BALANCE);
        setSessionPeak(SIMULATED_DEFAULT_BALANCE);
        setSessionProfit(0.0);
        setSessionWins(0);
        setSessionLosses(0);
        setLastMidnightResetDate(todayStr);
        localStorage.setItem('f35_sim_balance', SIMULATED_DEFAULT_BALANCE.toString());
        triggerFlashAlert('SESSION REBOOT', '12,500.00 KES', 'MIDNIGHT CAPITAL RESET', 1, '#00d4ff');
        if (audioArmedRef.current) {
          playWinTone();
          if (ttsEnabledRef.current) speakTacticalCommand('Session reset. Simulated capital restored to twelve thousand five hundred.');
        }
      }
    }, 10000);
    return () => clearInterval(timer);
  }, [lastMidnightResetDate]);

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

  const handleObserverAck = async (panel: 1 | 2) => {
    const setAck = panel === 1 ? setP1Ack : setP2Ack;
    const ackState = panel === 1 ? p1Ack : p2Ack;
    const pState = panel === 1 ? p1State : p2State;

    if (!actionable || pState.action !== 'BET NOW') {
      setAck(prev => ({
        ...prev,
        status: 'error',
        message: `Panel ${panel} is not actionable (${healthState} / ${pState.action}).`,
      }));
      return;
    }
    if (!decisionId || targetRound <= 0) {
      setAck(prev => ({
        ...prev,
        status: 'error',
        message: 'Missing authoritative decision_id or target_round.',
      }));
      return;
    }

    const parsedActual = ackState.actualStakeInput.trim() === '' ? null : Number(ackState.actualStakeInput);
    if (parsedActual !== null && (!Number.isFinite(parsedActual) || parsedActual < 0)) {
      setAck(prev => ({
        ...prev,
        status: 'error',
        message: 'Actual stake must be a non-negative number.',
      }));
      return;
    }

    setAck(prev => ({ ...prev, status: 'saving', message: 'Persisting operator acknowledgement...' }));
    try {
      const res = await fetch('/api/ack', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          decision_id: decisionId,
          target_round: targetRound,
          round_number: targetRound,
          panel,
          approved_stake: pState.stake,
          actual_stake: parsedActual,
          target_multiplier: pState.target,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok || body?.status !== 'acknowledged') {
        const errMsg = body?.error || `Acknowledgement rejected (HTTP ${res.status}).`;
        setAck(prev => ({ ...prev, status: 'error', message: errMsg }));
        return;
      }
      setAck(prev => ({
        ...prev,
        status: 'confirmed',
        ackId: String(body.ack_id || ''),
        decisionId: String(body.decision_id || decisionId),
        message: `Ack ${body.ack_id || 'saved'} — operator reported (unverified).`,
      }));
      if (audioArmedRef.current && ttsEnabledRef.current) {
        speakTacticalCommand(`Panel ${panel} operator acknowledgement recorded.`);
      }
    } catch {
      setAck(prev => ({
        ...prev,
        status: 'error',
        message: 'Network error persisting acknowledgement. Not recorded.',
      }));
    }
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

  // Process Signal Action (ref-safe; never mutates live accounting when backend telemetry is authoritative)
  const processSignalEvent = (event: SignalEvent, fromLocalSim = false) => {
    const rId = event.roundNumber ?? `${currentRoundRef.current}_${event.timestamp}`;
    const eventKey = `${rId}_${event.panel}_${event.action}_${event.step}`;
    if (processedRoundsRef.current.has(eventKey)) return;
    processedRoundsRef.current.add(eventKey);
    if (processedRoundsRef.current.size > 2000) {
      const oldest = processedRoundsRef.current.values().next().value;
      if (oldest) processedRoundsRef.current.delete(oldest);
    }

    const mutateSimAccounting = fromLocalSim || !liveAuthoritativeRef.current;

    if (event.action === 'BET') {
      const effMax = p1MaxStepRef.current || 8;
      if (event.panel === 1) {
        setP1State(prev => {
          const maxS = prev.maxStep || effMax;
          return {
            ...prev,
            status: 'LOCKED',
            action: 'BET NOW',
            stake: event.stake,
            target: event.targetMultiplier,
            step: event.step,
            maxStep: maxS,
            message: `${fromLocalSim ? '[SIM] ' : ''}TARGET ACQUIRED — STEP ${event.step}/${maxS} — PLACE ${event.stake.toFixed(2)} KES`
          };
        });
        triggerFlashAlert('BET NOW [PANEL 1]', `${event.stake.toFixed(2)} KES`, `CASHOUT @ ${event.targetMultiplier.toFixed(2)}x`, 1, '#ffb800');
        if (audioArmedRef.current) {
          playLockTone(event.step);
          if (ttsEnabledRef.current) speakTacticalCommand(`Panel one. Bet ${event.stake.toFixed(0)} shillings. Target ${event.targetMultiplier.toFixed(1)}.`);
        }
      } else {
        setP2State(prev => ({
          ...prev,
          status: 'LOCKED',
          action: 'BET NOW',
          stake: event.stake,
          target: event.targetMultiplier,
          step: event.step,
          message: `${fromLocalSim ? '[SIM] ' : ''}TAIL MOMENTUM LOCK — STEP ${event.step} — PLACE ${event.stake.toFixed(2)} KES`
        }));
        triggerFlashAlert('BET NOW [PANEL 2]', `${event.stake.toFixed(2)} KES`, `CASHOUT @ ${event.targetMultiplier.toFixed(2)}x`, 2, '#a855f7');
        if (audioArmedRef.current) {
          playLockTone(event.step);
          if (ttsEnabledRef.current) speakTacticalCommand(`Panel two. Bet ${event.stake.toFixed(0)} shillings. Target ${event.targetMultiplier.toFixed(1)}.`);
        }
      }
    } else if (event.action === 'WIN') {
      const netGain = event.stake * (event.targetMultiplier - 1.0);
      if (mutateSimAccounting) {
        setSimBalance(prev => {
          const next = prev + netGain;
          localStorage.setItem('f35_sim_balance', next.toString());
          return next;
        });
        setSessionProfit(prev => prev + netGain);
        setSessionWins(prev => prev + 1);
      }

      if (event.panel === 1) {
        setP1State(prev => ({
          ...prev,
          status: 'DESTROYED',
          action: 'CASHOUT',
          step: 0,
          message: `${fromLocalSim ? '[SIM] ' : ''}TARGET DESTROYED — CASHOUT @ ${event.targetMultiplier.toFixed(2)}x (+${netGain.toFixed(2)} KES)`
        }));
      } else {
        setP2State(prev => ({
          ...prev,
          status: 'DESTROYED',
          action: 'CASHOUT',
          step: 0,
          message: `${fromLocalSim ? '[SIM] ' : ''}TARGET DESTROYED — SECONDARY WIN (+${netGain.toFixed(2)} KES)`
        }));
      }

      triggerFlashAlert('TARGET DESTROYED', `+${netGain.toFixed(2)} KES`, `CASHOUT @ ${event.targetMultiplier.toFixed(2)}x`, event.panel, '#00ff88');
      if (audioArmedRef.current) {
        playWinTone();
        if (ttsEnabledRef.current) speakTacticalCommand(`Target destroyed. Cashout verified.`);
      }
    } else if (event.action === 'LOSS') {
      if (mutateSimAccounting) {
        setSimBalance(prev => {
          const next = Math.max(0, prev - event.stake);
          localStorage.setItem('f35_sim_balance', next.toString());
          return next;
        });
        setSessionProfit(prev => prev - event.stake);
        setSessionLosses(prev => prev + 1);
      }

      const nextStep = event.step + 1;
      const nextStake = event.stake * 2;
      const effMax = p1MaxStepRef.current || 8;

      if (event.panel === 1) {
        setP1State(prev => ({
          ...prev,
          status: 'ESCAPED',
          action: 'WAIT',
          step: nextStep,
          stake: nextStake,
          message: `${fromLocalSim ? '[SIM] ' : ''}TARGET ESCAPED — STEP ${nextStep}/${prev.maxStep || effMax} — NEXT BET: ${nextStake.toFixed(2)} KES`
        }));
      }

      triggerFlashAlert('TARGET ESCAPED', `STEP ${nextStep}/${effMax}`, `NEXT BET: ${nextStake.toFixed(2)} KES`, event.panel, '#ff3b3b');
      if (audioArmedRef.current) {
        playLossTone(nextStep);
        if (ttsEnabledRef.current) speakTacticalCommand(`Target escaped. Advance to step ${nextStep}. Next bet ${nextStake.toFixed(0)}.`);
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

      const bs = data.betting_status || data.status || null;
      const acct = data.account || null;
      const strat = bs?.strategy || null;
      const cra = bs?.capital_risk_authority || null;
      const hasBs = Boolean(bs && typeof bs === 'object' && Object.keys(bs).length > 0);
      const dec = (data.decision && typeof data.decision === 'object') ? data.decision : (bs?.decision || null);
      const fr = (data.freshness && typeof data.freshness === 'object') ? data.freshness : null;
      const decVal = (data.decision_validation && typeof data.decision_validation === 'object') ? data.decision_validation : null;

      liveAuthoritativeRef.current = Boolean(hasBs || dec);

      const threshold = Number(fr?.thresholds?.signal_stale_seconds ?? 20);
      if (Number.isFinite(threshold) && threshold > 0) {
        setStaleThresholdSec(threshold);
      }

      const rawHealth = String(fr?.health_state || (data.cache_stale || data.signal_stale || data.status_stale ? 'STALE' : (hasBs ? 'LIVE' : 'CONNECTING'))).toUpperCase();
      const normalizedHealth: HealthState = (
        ['CONNECTING', 'LIVE', 'DEGRADED', 'STALE', 'OFFLINE', 'RECOVERING'].includes(rawHealth)
          ? rawHealth
          : 'DEGRADED'
      ) as HealthState;
      setHealthState(normalizedHealth);

      const nextLifecycle = String(fr?.lifecycle_state || dec?.lifecycle_state || 'WAIT_BLOCKED');
      setLifecycleState(nextLifecycle);

      const isActionable = fr !== null
        ? Boolean(fr.actionable)
        : Boolean(
            data.data_source === 'live' &&
            !data.signal_stale &&
            !data.status_stale &&
            !data.cache_stale &&
            Boolean(data.signal_fresh) &&
            Boolean(dec) &&
            nextLifecycle === 'DECISION_READY'
          );
      setActionable(isActionable);
      setFeedStale(!isActionable && normalizedHealth !== 'LIVE');

      const nextBlocking: string[] = Array.isArray(fr?.blocking_reasons)
        ? fr.blocking_reasons.map((r: any) => String(r))
        : (!isActionable ? ['Telemetry not actionable — WAIT enforced by fail-safe policy.'] : []);
      setBlockingReasons(nextBlocking);
      setWarnings(Array.isArray(fr?.warnings) ? fr.warnings.map((w: any) => String(w)) : []);

      if (data.signal_age_seconds !== null && data.signal_age_seconds !== undefined) {
        setLastHeartbeat(`${Number(data.signal_age_seconds).toFixed(1)}s ago`);
      } else {
        setLastHeartbeat('live sync');
      }

      // Explicit Completed Round vs Authoritative Target Round (never frontend-computed!)
      const compR = Number(dec?.completed_round_number ?? data.completed_round_number ?? data.last_round?.round_number ?? 0);
      const targR = Number(dec?.target_round_number ?? data.target_round_number ?? 0);
      if (compR > 0) setCompletedRound(compR);
      setTargetRound(targR > 0 ? targR : 0);

      const decId = String(dec?.decision_id || '');
      if (decId !== lastDecisionIdRef.current) {
        lastDecisionIdRef.current = decId;
        setDecisionId(decId);
        // Reset independent operator acknowledgements whenever the decision changes.
        setP1Ack(prev => ({ status: 'idle', message: '', actualStakeInput: prev.status === 'confirmed' ? '' : prev.actualStakeInput }));
        setP2Ack(prev => ({ status: 'idle', message: '', actualStakeInput: prev.status === 'confirmed' ? '' : prev.actualStakeInput }));
      }

      // Measure crash-to-publish and publish-to-display latency
      const c2p = dec?.crash_to_publish_ms;
      setCrashToPublishMs(typeof c2p === 'number' && Number.isFinite(c2p) ? c2p : null);
      const pubIso = dec?.published_at_utc || dec?.created_at_utc;
      if (pubIso) {
        const pubMs = Date.parse(String(pubIso));
        if (Number.isFinite(pubMs)) {
          const delta = Math.max(0, Date.now() - pubMs);
          setPubToDisplayMs(delta <= 600_000 ? Math.round(delta) : null);
        }
      } else {
        setPubToDisplayMs(null);
      }

      if (data.last_round) {
        setCurrentRound(Number(data.last_round.round_number || compR || 0));
        setCurrentMultiplier(Number(data.last_round.crash_multiplier || 1.0));
        setMultCurve(prev => {
          const nextMult = Number(data.last_round.crash_multiplier || 0);
          if (nextMult <= 0 || prev[prev.length - 1] === nextMult) return prev;
          const updated = [...prev, nextMult];
          return updated.length > 20 ? updated.slice(-20) : updated;
        });
      } else if (compR > 0) {
        setCurrentRound(compR);
      }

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
          autoBet: Boolean(bs?.auto_bet_enabled ?? data.auto_bet_enabled ?? false),
          totalRounds: Number(data.total_rounds_recorded ?? data.total_rounds ?? 0),
          realBalance: Number(bs?.real_balance ?? acct?.real_balance ?? 0),
        });
      }

      if (cra) {
        setLiveCra({
          action: String(cra.action || '—'),
          riskLevel: String(cra.risk_level || '—'),
          maxStake: cra.max_stake !== undefined && cra.max_stake !== null ? Number(cra.max_stake) : null,
          reason: String(cra.reason || ''),
        });
      }

      const sg = data.settlement_guard || bs?.settlement_guard || {};
      const tl = data.tail_lock || data.signal?.tail_lock || {};
      const h = data.hunter || dec?.hunter || data.signal?.hunter || bs?.hunter || {};
      const fus = data.fusion || bs?.fusion || data.signal?.fusion || {};
      const decEv = dec?.decision_evidence || {};
      const tmPol = dec?.tm_policy || {};
      const shadowObj = dec?.shadow_status || {};

      setTailLockActive(Boolean(tl?.active));
      setSgFrozen(Boolean(sg?.frozen));
      if (h && typeof h === 'object' && (h.state || h.action)) {
        const hState = String(h.state || h.action || 'IDLE');
        const hTier = String(h.tier || 'A');
        const hScore = Number(h.score ?? 0);
        setHunterSummary(`${hState} T${hTier} (${hScore.toFixed(2)})${h.shadow !== false ? ' [SHADOW]' : ''}`);
      } else {
        setHunterSummary('');
      }

      const restrictionsList: string[] = Array.isArray(dec?.risk_restrictions)
        ? dec.risk_restrictions.map((r: any) => String(r))
        : [];
      const disagreementsList: string[] = Array.isArray(decEv?.disagreements)
        ? decEv.disagreements.map((d: any) => String(d))
        : [];
      const seqM = tmPol?.sequence_contract_M ?? bs?.sequence_contract?.M_contract;
      const curT = tmPol?.current_T ?? strat?.current_T ?? strat?.base_T;
      const curM = tmPol?.current_M ?? strat?.current_M ?? strat?.base_M;
      const nroRaw = decEv?.nro_status ?? strat?.nro_status ?? bs?.nro_status;
      setEvidence({
        strategyName: String(dec?.strategy_recommendation?.strategy || decEv?.strategy || (hasBs ? 'Primary AGM' : '—')),
        tmSummary: curT !== undefined && curM !== undefined
          ? `T=${curT} / M=${curM}${seqM !== undefined ? ` (Contract M=${seqM})` : ''}`
          : '—',
        nroSummary: nroRaw ? String(typeof nroRaw === 'object' ? (nroRaw.mode || nroRaw.state || 'ACTIVE') : nroRaw) : '—',
        fusionScore: fus?.fusion_score !== undefined && fus?.fusion_score !== null ? Number(fus.fusion_score) : null,
        fusionShadow: Boolean(shadowObj?.fusion_shadow_only ?? (fus?.operating_mode !== 'LIVE')),
        hunterShadow: Boolean(shadowObj?.hunter_shadow_only ?? (h?.shadow !== false)),
        p2Authority: String(dec?.panel2?.authorized ? 'AUTHORIZED' : (dec?.panel2?.shadow_only ? 'SHADOW ONLY' : (strat?.sec_state || 'STANDBY'))),
        restrictions: restrictionsList,
        disagreements: disagreementsList,
        executionMode: String(dec?.execution_mode || ((bs?.dry_run ?? acct?.dry_run ?? true) ? 'DRY_RUN_VIRTUAL' : 'LIVE_REAL')),
        integrityHash: String(dec?.integrity_hash || ''),
        integrityConsistent: Boolean(decVal ? decVal.consistent : Boolean(dec?.integrity_hash)),
        autoBetEnabled: Boolean(dec?.auto_bet_enabled ?? bs?.auto_bet_enabled ?? data.auto_bet_enabled ?? false),
        authStage: String(dec?.authorization_stage || 'BLOCKED'),
      });

      // Authoritative Panel 1 & Panel 2 directives (fail-safe: force WAIT whenever !isActionable)
      const effP1 = String(fr?.effective_p1_action || (isActionable ? (dec?.panel1?.action || data.signal?.panel1?.action || 'WAIT') : 'WAIT')).toUpperCase();
      const effP2 = String(fr?.effective_p2_action || (isActionable ? (dec?.panel2?.action || data.signal?.panel2?.action || 'WAIT') : 'WAIT')).toUpperCase();
      const p1Dec = dec?.panel1 || data.signal?.panel1 || {};
      const p2Dec = dec?.panel2 || data.signal?.panel2 || {};
      const maxM = Number(p1Dec.max_step || strat?.current_M || strat?.base_M || 8);

      if (!isActionable) {
        const blockText = nextBlocking[0] || `Health ${normalizedHealth} — waiting for valid authoritative decision.`;
        setP1State(prev => ({
          ...prev,
          status: 'STANDBY',
          action: 'WAIT',
          stake: 0.0,
          target: Number(p1Dec.target_multiplier ?? p1Dec.target ?? prev.target ?? 2.0),
          step: Number(p1Dec.step ?? strat?.martingale_step ?? 0),
          maxStep: maxM,
          message: `WAIT (${normalizedHealth}): ${blockText}`,
        }));
        setP2State(prev => ({
          ...prev,
          status: 'STANDBY',
          action: 'WAIT',
          stake: 0.0,
          target: Number(p2Dec.target_multiplier ?? p2Dec.target ?? prev.target ?? 2.0),
          step: Number(p2Dec.step ?? strat?.sec_compound_step ?? 0),
          maxStep: Number(p2Dec.max_step || strat?.sec_target_rounds || 4),
          message: `WAIT (${normalizedHealth}): ${blockText}`,
        }));
        return;
      }

      // Actionable & LIVE authoritative state
      if (effP1 === 'BET') {
        const stake1 = Number(p1Dec.approved_stake ?? p1Dec.stake ?? 0);
        const targ1 = Number(p1Dec.target_multiplier ?? p1Dec.target ?? 2.0);
        const step1 = Number(p1Dec.step ?? strat?.martingale_step ?? 1);
        const reason1 = String(p1Dec.reason || dec?.final_reason || 'Authoritative Panel 1 BET directive');
        setP1State({
          status: 'LOCKED',
          action: 'BET NOW',
          stake: stake1,
          target: targ1,
          step: step1,
          maxStep: maxM,
          message: reason1,
        });
        processSignalEvent({
          panel: 1,
          action: 'BET',
          stake: stake1,
          targetMultiplier: targ1,
          step: step1,
          roundNumber: targR || compR,
          timestamp: dec?.created_at_utc || new Date().toISOString(),
        });
      } else if (effP1 === 'WIN' || effP1 === 'LOSS') {
        processSignalEvent({
          panel: 1,
          action: effP1 as 'WIN' | 'LOSS',
          stake: Number(p1Dec.approved_stake ?? p1Dec.stake ?? 0),
          targetMultiplier: Number(p1Dec.target_multiplier ?? p1Dec.target ?? 2.0),
          step: Number(p1Dec.step ?? 1),
          roundNumber: compR || targR,
          timestamp: dec?.created_at_utc || new Date().toISOString(),
        });
      } else {
        const p1Blocks: string[] = Array.isArray(p1Dec.blocking_reasons) && p1Dec.blocking_reasons.length > 0
          ? p1Dec.blocking_reasons.map((b: any) => String(b))
          : (Array.isArray(fr?.p1_blocking_reasons) ? fr.p1_blocking_reasons.map((b: any) => String(b)) : []);
        const p1WaitMsg = p1Blocks.length > 0
          ? `BLOCKED (${p1Blocks.join(', ')}) — Panel 1 WAIT enforced.`
          : String(p1Dec.reason || dec?.final_reason || 'Monitoring — no authorized Panel 1 entry.');
        setP1State({
          status: effP1 === 'STOP' ? 'ESCAPED' : 'STANDBY',
          action: 'WAIT',
          stake: 0.0,
          target: Number(p1Dec.target_multiplier ?? p1Dec.target ?? 2.0),
          step: Number(p1Dec.step ?? strat?.martingale_step ?? 0),
          maxStep: maxM,
          message: p1WaitMsg,
        });
      }

      const tlTag = tl?.active ? `TAIL-LOCK (${Number(tl.min_p_tail ?? tl.p_hat ?? 0).toFixed(2)}) • ` : '';
      const fusTag = fus?.fusion_score !== undefined ? ` • FUS ${Number(fus.fusion_score).toFixed(2)}${shadowObj?.fusion_shadow_only !== false ? ' (SHADOW)' : ''}` : '';
      if (effP2 === 'BET') {
        const stake2 = Number(p2Dec.approved_stake ?? p2Dec.stake ?? 0);
        const targ2 = Number(p2Dec.target_multiplier ?? p2Dec.target ?? 2.0);
        const step2 = Number(p2Dec.step ?? strat?.sec_compound_step ?? 0);
        setP2State({
          status: 'LOCKED',
          action: 'BET NOW',
          stake: stake2,
          target: targ2,
          step: step2,
          maxStep: Number(p2Dec.max_step || strat?.sec_target_rounds || 4),
          message: `${tlTag}${String(p2Dec.reason || 'Authoritative Panel 2 BET directive')}${fusTag}`,
        });
        processSignalEvent({
          panel: 2,
          action: 'BET',
          stake: stake2,
          targetMultiplier: targ2,
          step: step2,
          roundNumber: targR || compR,
          timestamp: dec?.created_at_utc || new Date().toISOString(),
        });
      } else if (effP2 === 'WIN' || effP2 === 'LOSS') {
        processSignalEvent({
          panel: 2,
          action: effP2 as 'WIN' | 'LOSS',
          stake: Number(p2Dec.approved_stake ?? p2Dec.stake ?? 0),
          targetMultiplier: Number(p2Dec.target_multiplier ?? p2Dec.target ?? 2.0),
          step: Number(p2Dec.step ?? 0),
          roundNumber: compR || targR,
          timestamp: dec?.created_at_utc || new Date().toISOString(),
        });
      } else {
        const secState = String(p2Dec.state || strat?.sec_state || 'IDLE');
        const p2Blocks: string[] = Array.isArray(p2Dec.blocking_reasons) && p2Dec.blocking_reasons.length > 0
          ? p2Dec.blocking_reasons.map((b: any) => String(b))
          : (Array.isArray(fr?.p2_blocking_reasons) ? fr.p2_blocking_reasons.map((b: any) => String(b)) : []);
        const p2WaitMsg = p2Blocks.length > 0
          ? `BLOCKED (${p2Blocks.join(', ')}) — Panel 2 WAIT enforced.`
          : `${tlTag}SIEVE STATE: ${secState}${p2Dec.shadow_only ? ' [SHADOW ONLY]' : ''}${fusTag}`;
        setP2State({
          status: 'STANDBY',
          action: 'WAIT',
          stake: 0.0,
          target: Number(p2Dec.target_multiplier ?? strat?.sec_target_multiplier ?? 2.0),
          step: Number(p2Dec.step ?? strat?.sec_compound_step ?? 0),
          maxStep: Number(p2Dec.max_step || strat?.sec_target_rounds || 4),
          message: p2WaitMsg,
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
          if (isMounted) {
            setSourceConnected(false);
            setHealthState('OFFLINE');
            setActionable(false);
            setFeedStale(true);
            setBlockingReasons([`Backend telemetry HTTP ${res.status}.`]);
          }
          return;
        }
        const data = await res.json();
        applyTelemetryPayload(data);
      } catch {
        if (isMounted) {
          setSourceConnected(false);
          setHealthState('OFFLINE');
          setActionable(false);
          setFeedStale(true);
          setBlockingReasons(['Backend telemetry unreachable (offline).']);
        }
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
                healthState === 'LIVE'
                  ? 'bg-emerald-950/80 text-emerald-400 border-emerald-800'
                  : healthState === 'CONNECTING' || healthState === 'RECOVERING'
                  ? 'bg-cyan-950/80 text-cyan-300 border-cyan-800'
                  : healthState === 'STALE' || healthState === 'DEGRADED'
                  ? 'bg-amber-950/80 text-amber-300 border-amber-700'
                  : 'bg-rose-950/80 text-rose-400 border-rose-800'
              }`}>
                <span className={`w-1.5 h-1.5 rounded-full ${
                  healthState === 'LIVE' ? 'bg-emerald-400 animate-ping'
                    : healthState === 'OFFLINE' ? 'bg-rose-400'
                    : 'bg-amber-400'
                }`} />
                {healthState}
              </span>
              <span className="px-2 py-0.5 rounded text-[10px] font-bold border border-slate-700 bg-slate-900 text-slate-300 font-mono">
                {lifecycleState}
              </span>
            </div>
            <p className="text-[11px] font-mono tracking-wider text-slate-400">
              COMPLETED #{completedRound > 0 ? completedRound : '—'} → TARGET #{targetRound > 0 ? targetRound : '—'}
              {decisionId ? ` • ID ${decisionId}` : ''}
              {crashToPublishMs !== null ? ` • C→P ${crashToPublishMs.toFixed(0)}ms` : ''}
              {pubToDisplayMs !== null ? ` • P→UI ${pubToDisplayMs}ms` : ''}
            </p>
            <p className="text-[10px] font-mono tracking-wider text-slate-500">
              STREAK {liveMeta.streak}/{liveMeta.T} • CRA: {liveCra.action} ({liveCra.riskLevel}){hunterSummary ? ` • HUNTER: ${hunterSummary}` : ''}{tailLockActive ? ' • TAIL-LOCK' : ''}{sgFrozen ? ' • SG-FROZEN' : ''}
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
        {/* Centralised Health / Non-Actionable Safety Banner (P0 Guard) */}
        {(!actionable || feedStale) && (
          <div className={`rounded-xl p-3 flex flex-wrap items-center justify-between gap-2 text-xs font-mono font-bold border-2 shadow-lg ${
            healthState === 'CONNECTING' || healthState === 'RECOVERING'
              ? 'bg-cyan-950/70 border-cyan-500/80 text-cyan-200'
              : 'bg-rose-950/90 border-rose-500 text-rose-200 shadow-rose-900/40'
          }`}>
            <div className="flex items-center gap-2">
              <AlertTriangle className="w-5 h-5 shrink-0 text-amber-400" />
              <span>
                {healthState} · WAIT ENFORCED (signal limit {staleThresholdSec}s) — {blockingReasons[0] || 'Awaiting valid authoritative decision snapshot.'}
              </span>
            </div>
            <span className="text-[10px] border border-current/40 px-2 py-0.5 rounded bg-black/40">
              FAIL-SAFE ACTIVE · ACKS DISABLED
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

              {/* Independent Panel 1 Operator Acknowledgement */}
              <div className="mt-3 pt-2 border-t border-slate-800/80 space-y-2">
                {actionable && p1State.action === 'BET NOW' && (
                  <div className="flex items-center justify-center gap-2 text-[11px] font-mono">
                    <label className="text-slate-400">Actual stake (optional):</label>
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      placeholder={p1State.stake.toFixed(2)}
                      value={p1Ack.actualStakeInput}
                      onChange={(e) => setP1Ack(prev => ({ ...prev, actualStakeInput: e.target.value }))}
                      className="w-28 bg-slate-950 border border-slate-700 rounded px-2 py-1 text-white font-mono text-xs focus:outline-none focus:border-amber-500"
                    />
                  </div>
                )}
                <button
                  onClick={() => handleObserverAck(1)}
                  disabled={!actionable || p1State.action !== 'BET NOW' || p1Ack.status === 'saving' || p1Ack.status === 'confirmed'}
                  className={`w-full py-2 px-4 rounded-xl font-mono text-xs font-bold uppercase tracking-wider flex items-center justify-center gap-2 border transition ${
                    p1Ack.status === 'confirmed'
                      ? 'bg-emerald-600/90 border-emerald-400 text-white shadow-lg shadow-emerald-600/30'
                      : (!actionable || p1State.action !== 'BET NOW')
                      ? 'bg-slate-900 border-slate-800 text-slate-600 cursor-not-allowed'
                      : 'bg-amber-950/80 hover:bg-amber-900 border-amber-500/80 text-amber-300 hover:shadow-lg hover:shadow-amber-500/20'
                  }`}
                >
                  <CheckCircle2 className={`w-4 h-4 ${p1Ack.status === 'confirmed' ? 'text-white' : 'text-amber-400'}`} />
                  <span>
                    {p1Ack.status === 'saving'
                      ? 'SAVING OPERATOR ACK...'
                      : p1Ack.status === 'confirmed'
                      ? 'OPERATOR ACK RECORDED (UNVERIFIED)'
                      : 'ACK PANEL 1 MANUAL PLACEMENT'}
                  </span>
                </button>
                {p1Ack.message && (
                  <p className={`text-[10px] font-mono ${p1Ack.status === 'error' ? 'text-rose-400' : 'text-emerald-300'}`}>
                    {p1Ack.message}
                  </p>
                )}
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

              {/* Independent Panel 2 Operator Acknowledgement */}
              <div className="mt-3 pt-2 border-t border-slate-800/80 space-y-2">
                {actionable && p2State.action === 'BET NOW' && (
                  <div className="flex items-center justify-center gap-2 text-[11px] font-mono">
                    <label className="text-slate-400">Actual stake (optional):</label>
                    <input
                      type="number"
                      min="0"
                      step="0.01"
                      placeholder={p2State.stake.toFixed(2)}
                      value={p2Ack.actualStakeInput}
                      onChange={(e) => setP2Ack(prev => ({ ...prev, actualStakeInput: e.target.value }))}
                      className="w-28 bg-slate-950 border border-slate-700 rounded px-2 py-1 text-white font-mono text-xs focus:outline-none focus:border-purple-500"
                    />
                  </div>
                )}
                <button
                  onClick={() => handleObserverAck(2)}
                  disabled={!actionable || p2State.action !== 'BET NOW' || p2Ack.status === 'saving' || p2Ack.status === 'confirmed'}
                  className={`w-full py-2 px-4 rounded-xl font-mono text-xs font-bold uppercase tracking-wider flex items-center justify-center gap-2 border transition ${
                    p2Ack.status === 'confirmed'
                      ? 'bg-purple-600/90 border-purple-400 text-white shadow-lg shadow-purple-600/30'
                      : (!actionable || p2State.action !== 'BET NOW')
                      ? 'bg-slate-900 border-slate-800 text-slate-600 cursor-not-allowed'
                      : 'bg-purple-950/80 hover:bg-purple-900 border-purple-500/80 text-purple-300 hover:shadow-lg hover:shadow-purple-500/20'
                  }`}
                >
                  <CheckCircle2 className={`w-4 h-4 ${p2Ack.status === 'confirmed' ? 'text-white' : 'text-purple-400'}`} />
                  <span>
                    {p2Ack.status === 'saving'
                      ? 'SAVING OPERATOR ACK...'
                      : p2Ack.status === 'confirmed'
                      ? 'PANEL 2 ACK RECORDED (UNVERIFIED)'
                      : 'ACK PANEL 2 MANUAL PLACEMENT'}
                  </span>
                </button>
                {p2Ack.message && (
                  <p className={`text-[10px] font-mono ${p2Ack.status === 'error' ? 'text-rose-400' : 'text-emerald-300'}`}>
                    {p2Ack.message}
                  </p>
                )}
              </div>
            </div>
          </section>
        </div>

        {/* ── Authoritative Decision Evidence Panel (Real Engine Outputs Only) ── */}
        <section className="bg-[#0b0d18] border border-cyan-900/50 rounded-xl p-3.5 font-mono text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800/80 pb-2 mb-2.5">
            <div className="flex items-center gap-2">
              <Info className="w-4 h-4 text-cyan-400" />
              <span className="font-bold uppercase tracking-wider text-slate-200">Decision Evidence & Safety Audit</span>
              <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold border ${
                evidence.integrityConsistent
                  ? 'bg-emerald-950/80 text-emerald-300 border-emerald-800'
                  : 'bg-amber-950/80 text-amber-300 border-amber-800'
              }`}>
                {evidence.integrityHash ? `HASH ${evidence.integrityHash} · ${evidence.integrityConsistent ? 'OK' : 'CHECK'}` : 'NO SNAPSHOT'}
              </span>
            </div>
            <div className="text-[10px] text-slate-400 flex flex-wrap items-center gap-3">
              <span>STAGE: <strong className="text-cyan-300">{evidence.authStage}</strong></span>
              <span>MODE: <strong className="text-amber-300">{evidence.executionMode}</strong></span>
              <span>AUTO-BET: <strong className={evidence.autoBetEnabled ? 'text-emerald-300' : 'text-slate-300'}>{evidence.autoBetEnabled ? 'ENABLED' : 'OFF'}</strong></span>
            </div>
          </div>
          <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-2.5 text-[11px]">
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <span className="block text-[9px] text-slate-500 uppercase font-bold">Strategy</span>
              <span className="text-slate-200 font-bold truncate block">{evidence.strategyName}</span>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <span className="block text-[9px] text-slate-500 uppercase font-bold">T / M Policy</span>
              <span className="text-cyan-300 font-bold block">{evidence.tmSummary}</span>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <span className="block text-[9px] text-slate-500 uppercase font-bold">NRO Status</span>
              <span className="text-slate-200 font-bold block">{evidence.nroSummary}</span>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <span className="block text-[9px] text-slate-500 uppercase font-bold">Fusion Engine</span>
              <span className="text-purple-300 font-bold block">
                {evidence.fusionScore !== null ? evidence.fusionScore.toFixed(2) : '—'} {evidence.fusionShadow ? '(SHADOW)' : ''}
              </span>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <span className="block text-[9px] text-slate-500 uppercase font-bold">P2 Authority</span>
              <span className="text-slate-200 font-bold block">{evidence.p2Authority}</span>
            </div>
            <div className="bg-slate-950/80 border border-slate-800 rounded-lg p-2">
              <span className="block text-[9px] text-slate-500 uppercase font-bold">Safety Blocks</span>
              <span className={`font-bold block truncate ${evidence.restrictions.length > 0 || sgFrozen ? 'text-rose-400' : 'text-emerald-400'}`}>
                {sgFrozen ? 'SG_FROZEN' : (evidence.restrictions.length > 0 ? evidence.restrictions.join(', ') : 'NONE')}
              </span>
            </div>
          </div>
          {(evidence.disagreements.length > 0 || warnings.length > 0) && (
            <div className="mt-2 pt-2 border-t border-slate-800/70 flex flex-wrap gap-3 text-[10px]">
              {evidence.disagreements.length > 0 && (
                <span className="text-amber-300">Disagreements: {evidence.disagreements.join(' | ')}</span>
              )}
              {warnings.length > 0 && (
                <span className="text-slate-400">Warnings: {warnings.join(' | ')}</span>
              )}
            </div>
          )}
        </section>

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

        {/* ── Gated Local Dev / Test Controls (hidden by default on live operator cockpit) ── */}
        <section className="bg-[#0a0a14] border border-slate-800 rounded-xl p-3 text-xs font-mono">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] font-bold uppercase text-slate-500">
              Developer Simulation Controls {showTestControls ? '— LOCAL UI ONLY (NO ENGINE EFFECT)' : ''}
            </span>
            <button
              onClick={() => setShowTestControls(prev => !prev)}
              className="px-2.5 py-1 rounded border border-slate-700 bg-slate-900 hover:bg-slate-800 text-slate-300 text-[10px] font-bold"
            >
              {showTestControls ? 'Hide Dev / Test Controls' : 'Show Dev / Test Controls'}
            </button>
          </div>
          {showTestControls && (
            <div className="mt-3 pt-2.5 border-t border-slate-800/80 flex flex-wrap items-center justify-between gap-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="px-2 py-0.5 rounded bg-amber-950/80 border border-amber-700 text-amber-300 text-[10px] font-bold">
                  SIMULATION ONLY
                </span>
                <button
                  onClick={() => processSignalEvent({ panel: 1, action: 'BET', stake: Math.max(1, p1State.stake), targetMultiplier: 2.0, step: p1State.step || 1, timestamp: new Date().toISOString() }, true)}
                  className="px-2.5 py-1 bg-amber-950 hover:bg-amber-900 border border-amber-600 text-amber-300 font-bold rounded"
                >
                  SIM BET ALERT
                </button>
                <button
                  onClick={() => processSignalEvent({ panel: 1, action: 'WIN', stake: Math.max(1, p1State.stake), targetMultiplier: p1State.target, step: p1State.step || 1, timestamp: new Date().toISOString() }, true)}
                  className="px-2.5 py-1 bg-emerald-950 hover:bg-emerald-900 border border-emerald-600 text-emerald-300 font-bold rounded"
                >
                  SIMULATE WIN
                </button>
                <button
                  onClick={() => processSignalEvent({ panel: 1, action: 'LOSS', stake: Math.max(1, p1State.stake), targetMultiplier: p1State.target, step: p1State.step || 1, timestamp: new Date().toISOString() }, true)}
                  className="px-2.5 py-1 bg-rose-950 hover:bg-rose-900 border border-rose-600 text-rose-300 font-bold rounded"
                >
                  SIMULATE LOSS
                </button>
              </div>
              <button
                onClick={() => {
                  setSimBalance(SIMULATED_DEFAULT_BALANCE);
                  setSessionProfit(0.0);
                  setSessionWins(0);
                  setSessionLosses(0);
                  setP1State(prev => ({ ...prev, step: 0, stake: 0.0, status: 'STANDBY', action: 'WAIT', message: '[SIM] Reset local display state.' }));
                  localStorage.setItem('f35_sim_balance', SIMULATED_DEFAULT_BALANCE.toString());
                }}
                className="flex items-center gap-1 px-3 py-1 bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-300 rounded"
              >
                <RefreshCw className="w-3 h-3" />
                RESET SIM 12,500 BAL
              </button>
            </div>
          )}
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
