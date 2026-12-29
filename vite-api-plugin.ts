import fs from 'fs';
import path from 'path';
import type { Plugin, ViteDevServer } from 'vite';

interface JsonlCache {
  filePath: string;
  size: number;
  mtimeMs: number;
  offset: number;
  totalCount: number | null;
  appendCount: number;
  initialized: boolean;
  counting: boolean;
  generation: number;
  pendingBytes: Buffer;
  malformed: number;
  error: string | null;
  tailRecords: any[];
  maxTailRetained: number;
}

const jsonlCache: JsonlCache = {
  filePath: '',
  size: -1,
  mtimeMs: -1,
  offset: 0,
  totalCount: null,
  appendCount: 0,
  initialized: false,
  counting: false,
  generation: 0,
  pendingBytes: Buffer.alloc(0),
  malformed: 0,
  error: null,
  tailRecords: [],
  maxTailRetained: 2500,
};

let apiProjectRoot = process.cwd();

function resolveDataPath(relPath: string, envKeys: string[] = [], projectRoot = apiProjectRoot): string {
  for (const key of envKeys) {
    const val = (process.env[key] || '').trim();
    if (val) return path.resolve(val);
  }
  if (relPath.includes('round_data')) {
    const explicitDir = (process.env.F35_DATA_DIR || '').trim();
    if (explicitDir) return path.join(path.resolve(explicitDir), path.basename(relPath));
    return path.resolve(projectRoot, relPath);
  }
  const statusRoot = (process.env.F35_STATUS_DIR || '').trim();
  return statusRoot
    ? path.resolve(statusRoot, path.basename(relPath))
    : path.resolve(projectRoot, relPath);
}

function readJsonSafe(filePath: string): Record<string, any> | null {
  if (!filePath || !fs.existsSync(filePath)) return null;
  try {
    const parsed = JSON.parse(fs.readFileSync(filePath, 'utf-8'));
    return parsed && typeof parsed === 'object' ? parsed : null;
  } catch {
    return null;
  }
}

function parseJsonlLine(line: Buffer): any | null {
  if (!line.length) return null;
  try {
    const value = JSON.parse(line.toString('utf-8'));
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

function splitCompleteLines(input: Buffer, carry: Buffer): { lines: Buffer[]; pending: Buffer } {
  const combined = carry.length ? Buffer.concat([carry, input]) : input;
  const lines: Buffer[] = [];
  let start = 0;
  let newline = combined.indexOf(10, start);
  while (newline >= 0) {
    lines.push(combined.subarray(start, newline));
    start = newline + 1;
    newline = combined.indexOf(10, start);
  }
  return { lines, pending: Buffer.from(combined.subarray(start)) };
}

function readTailSeed(jsonlPath: string, size: number): any[] {
  const chunks: Buffer[] = [];
  const chunkSize = 256 * 1024;
  let cursor = size;
  let newlineCount = 0;
  const fd = fs.openSync(jsonlPath, 'r');
  try {
    while (cursor > 0 && newlineCount <= jsonlCache.maxTailRetained && size - cursor < 32 * 1024 * 1024) {
      const start = Math.max(0, cursor - chunkSize);
      const buf = Buffer.allocUnsafe(cursor - start);
      const bytesRead = fs.readSync(fd, buf, 0, buf.length, start);
      if (!bytesRead) break;
      const chunk = buf.subarray(0, bytesRead);
      chunks.unshift(chunk);
      newlineCount += chunk.reduce((sum, byte) => sum + (byte === 10 ? 1 : 0), 0);
      cursor = start;
    }
  } finally {
    fs.closeSync(fd);
  }
  let payload = Buffer.concat(chunks);
  if (cursor > 0) {
    const firstNl = payload.indexOf(10);
    payload = firstNl >= 0 ? payload.subarray(firstNl + 1) : Buffer.alloc(0);
  }
  const lines = payload.toString('utf-8').split('\n');
  if (lines[lines.length - 1] === '') lines.pop();
  const records: any[] = [];
  for (const line of lines.slice(-jsonlCache.maxTailRetained)) {
    const record = parseJsonlLine(Buffer.from(line.trim()));
    if (record) records.push(record);
  }
  return records;
}

async function countSnapshot(jsonlPath: string, size: number, generation: number): Promise<void> {
  let count = 0;
  let malformed = 0;
  let completed = true;
  let pending: Buffer = Buffer.alloc(0);
  let position = 0;
  const handle = await fs.promises.open(jsonlPath, 'r');
  try {
    while (position < size) {
      if (generation !== jsonlCache.generation) return;
      const length = Math.min(1024 * 1024, size - position);
      const buffer = Buffer.allocUnsafe(length);
      const { bytesRead } = await handle.read(buffer, 0, length, position);
      if (!bytesRead) break;
      position += bytesRead;
      const split = splitCompleteLines(buffer.subarray(0, bytesRead), pending);
      pending = split.pending;
      for (const line of split.lines) {
        if (!line.toString('utf-8').trim()) continue;
        if (parseJsonlLine(line)) count += 1;
        else malformed += 1;
      }
      await new Promise<void>(resolve => setImmediate(resolve));
    }
  } catch (error: any) {
    completed = false;
    if (generation === jsonlCache.generation) jsonlCache.error = String(error?.message || error);
  } finally {
    await handle.close();
  }
  if (generation === jsonlCache.generation) {
    jsonlCache.totalCount = completed ? count + jsonlCache.appendCount : null;
    jsonlCache.malformed += malformed;
    jsonlCache.counting = false;
  }
}

function resetJsonlCache(jsonlPath: string, size: number, mtimeMs: number): void {
  jsonlCache.generation += 1;
  jsonlCache.filePath = jsonlPath;
  jsonlCache.size = size;
  jsonlCache.mtimeMs = mtimeMs;
  jsonlCache.offset = size;
  jsonlCache.totalCount = null;
  jsonlCache.appendCount = 0;
  jsonlCache.initialized = true;
  jsonlCache.counting = true;
  jsonlCache.pendingBytes = Buffer.alloc(0);
  jsonlCache.malformed = 0;
  jsonlCache.error = null;
  try {
    jsonlCache.tailRecords = readTailSeed(jsonlPath, size);
    void countSnapshot(jsonlPath, size, jsonlCache.generation);
  } catch (error: any) {
    jsonlCache.counting = false;
    jsonlCache.error = String(error?.message || error);
  }
}

function readAppends(jsonlPath: string, size: number): void {
  if (size <= jsonlCache.offset) return;
  const bytesToRead = Math.min(size - jsonlCache.offset, 8 * 1024 * 1024);
  const buffer = Buffer.allocUnsafe(bytesToRead);
  const fd = fs.openSync(jsonlPath, 'r');
  let bytesRead = 0;
  try {
    bytesRead = fs.readSync(fd, buffer, 0, bytesToRead, jsonlCache.offset);
  } finally {
    fs.closeSync(fd);
  }
  const split = splitCompleteLines(buffer.subarray(0, bytesRead), jsonlCache.pendingBytes);
  jsonlCache.pendingBytes = split.pending;
  let added = 0;
  for (const line of split.lines) {
    if (!line.toString('utf-8').trim()) continue;
    const record = parseJsonlLine(line);
    if (!record) {
      jsonlCache.malformed += 1;
      continue;
    }
    jsonlCache.tailRecords.push(record);
    added += 1;
  }
  jsonlCache.offset += bytesRead;
  jsonlCache.appendCount += added;
  if (jsonlCache.totalCount !== null) jsonlCache.totalCount += added;
  if (jsonlCache.tailRecords.length > jsonlCache.maxTailRetained) {
    jsonlCache.tailRecords = jsonlCache.tailRecords.slice(-jsonlCache.maxTailRetained);
  }
}

function readRoundsIncremental(jsonlPath: string, limit?: number): { rounds: any[]; total: number | null; totalKnown: boolean; indexing: boolean; malformed: number; error: string | null } {
  if (!jsonlPath || !fs.existsSync(jsonlPath)) {
    return { rounds: [], total: 0, totalKnown: true, indexing: false, malformed: 0, error: null };
  }
  try {
    const st = fs.statSync(jsonlPath);
    if (!st.isFile()) return { rounds: [], total: 0, totalKnown: true, indexing: false, malformed: 0, error: 'Round data path is not a file' };
    const replaced = jsonlCache.filePath === jsonlPath && st.size === jsonlCache.offset && st.mtimeMs !== jsonlCache.mtimeMs;
    if (!jsonlCache.initialized || jsonlCache.filePath !== jsonlPath || st.size < jsonlCache.offset || replaced) {
      resetJsonlCache(jsonlPath, st.size, st.mtimeMs);
    } else if (st.size > jsonlCache.offset) {
      readAppends(jsonlPath, st.size);
      jsonlCache.size = st.size;
      jsonlCache.mtimeMs = st.mtimeMs;
    }
    const tail = limit && limit > 0
      ? jsonlCache.tailRecords.slice(-Math.min(limit, jsonlCache.tailRecords.length))
      : jsonlCache.tailRecords;
    return {
      rounds: tail,
      total: jsonlCache.totalCount,
      totalKnown: jsonlCache.totalCount !== null,
      indexing: jsonlCache.counting,
      malformed: jsonlCache.malformed,
      error: jsonlCache.error,
    };
  } catch (error: any) {
    return { rounds: [], total: 0, totalKnown: false, indexing: false, malformed: 0, error: String(error?.message || error) };
  }
}

function parseTimestampMs(ts: any): number | null {
  if (typeof ts === 'number' && Number.isFinite(ts)) {
    return ts > 1e12 ? ts : ts * 1000;
  }
  if (!ts || typeof ts !== 'string') return null;
  let s = ts.trim();
  // Handle YYYYMMDD_HHMMSS
  const m = s.match(/^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})$/);
  if (m) {
    s = `${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:${m[6]}`;
  }
  const ms = Date.parse(s);
  return Number.isFinite(ms) ? ms : null;
}

function normalizeAction(raw: any): string {
  const s = String(raw || 'WAIT').trim().toUpperCase();
  if (['BET', 'WIN', 'LOSS', 'STOP', 'WAIT', 'FAILED_CLICK'].includes(s)) return s;
  if (s === 'STANDBY') return 'WAIT';
  if (s === 'ALLOW' || s === 'ALLOW_REDUCED') return 'BET';
  return 'WAIT';
}

function readTailLock(signalState: Record<string, any> | null): Record<string, any> {
  let staleFallback: Record<string, any> | null = null;
  for (const rel of ['tail_lock_alert.json', path.join('analysis_report', 'tail_lock_alert.json')]) {
    const p = resolveDataPath(rel, ['F35_TAIL_LOCK_FILE']);
    if (!p || !fs.existsSync(p)) continue;
    try {
      const st = fs.statSync(p);
      const age = Math.max(0, (Date.now() - st.mtimeMs) / 1000);
      const parsed = readJsonSafe(p);
      if (!parsed) continue;
      const out: Record<string, any> = { ...parsed, file_age_s: Math.round(age * 100) / 100 };
      if (age > 45) {
        out.active = false;
        out.stale = true;
        if (!staleFallback) staleFallback = out;
        continue;
      }
      return out;
    } catch {
      // try next
    }
  }
  if (signalState && typeof signalState.tail_lock === 'object' && signalState.tail_lock) {
    return signalState.tail_lock;
  }
  return staleFallback || { active: false };
}

function buildTelemetryPayload() {
  const jsonlPath = resolveDataPath(path.join('round_data', 'all_rounds.jsonl'), ['F35_ROUNDS_FILE', 'AVIATOR_JSONL_PATH']);
  const statusPath = resolveDataPath('betting_status.json', ['F35_STATUS_FILE', 'F35_STATUS_PATH']);
  const signalPath = resolveDataPath('signal_state.json', ['F35_SIGNAL_FILE', 'F35_SIGNAL_PATH']);

  const bettingStatus = readJsonSafe(statusPath) || {};
  const signalState = readJsonSafe(signalPath) || {};
  const { rounds, total } = readRoundsIncremental(jsonlPath, 100);
  const totalRounds = total ?? 0;
  const lastRound = rounds.length > 0 ? rounds[rounds.length - 1] : null;

  const strat = (bettingStatus.strategy && typeof bettingStatus.strategy === 'object') ? bettingStatus.strategy : {};
  const cra = (bettingStatus.capital_risk_authority && typeof bettingStatus.capital_risk_authority === 'object') ? bettingStatus.capital_risk_authority : {};
  const balBlock = (bettingStatus.balance && typeof bettingStatus.balance === 'object') ? bettingStatus.balance : {};

  const hasLive = Object.keys(bettingStatus).length > 0 && (
    'dry_run_balance' in bettingStatus ||
    'real_balance' in bettingStatus ||
    'last_signal' in bettingStatus ||
    'strategy' in bettingStatus ||
    'last_updated' in bettingStatus ||
    'total_equity' in bettingStatus
  );

  const isDry = bettingStatus.dry_run ?? true;
  const balance = Number(
    isDry
      ? (bettingStatus.dry_run_balance ?? balBlock.current ?? bettingStatus.total_equity ?? 0)
      : (bettingStatus.real_balance ?? balBlock.current ?? bettingStatus.total_equity ?? 0)
  );
  const peak = Number(
    isDry
      ? (bettingStatus.dry_run_peak_balance ?? bettingStatus.peak_balance ?? balance)
      : (bettingStatus.peak_balance ?? balance)
  );
  const reserved = Number(bettingStatus.reserved_profits_banked ?? balBlock.reserved_profits_banked ?? 0);
  const wagerable = Number(bettingStatus.wagerable_balance ?? balBlock.wagerable ?? Math.max(0, balance - reserved));
  const p2Budget = Number(bettingStatus.p2_generation_budget ?? strat.p2_generation_budget ?? 0);
  const dailyWins = Number(bettingStatus.wins ?? 0);
  const dailyLosses = Number(bettingStatus.losses ?? 0);
  const totalWL = dailyWins + dailyLosses;
  const winRate = totalWL > 0 ? Math.round((dailyWins / totalWL) * 1000) / 10 : 0;
  const drawdown = peak > 0 ? Math.max(0, Math.round(((peak - balance) / peak) * 10000) / 100) : 0;

  let statusMtimeMs: number | null = null;
  let signalMtimeMs: number | null = null;
  try {
    if (fs.existsSync(statusPath)) statusMtimeMs = fs.statSync(statusPath).mtimeMs;
  } catch {}
  try {
    if (fs.existsSync(signalPath)) signalMtimeMs = fs.statSync(signalPath).mtimeMs;
  } catch {}

  const sigMs = parseTimestampMs(signalState.timestamp) ?? signalMtimeMs;
  const statusMs = parseTimestampMs(bettingStatus.last_updated ?? bettingStatus.timestamp) ?? statusMtimeMs;
  const signalAge = sigMs ? Math.round(Math.max(0, (Date.now() - sigMs) / 1000) * 10) / 10 : null;
  const statusAge = statusMtimeMs
    ? Math.round(Math.max(0, (Date.now() - statusMtimeMs) / 1000) * 10) / 10
    : (statusMs ? Math.round(Math.max(0, (Date.now() - statusMs) / 1000) * 10) / 10 : null);
  const signalStale = signalAge === null ? true : signalAge > 20;
  const statusStale = statusAge !== null && statusAge > 45;

  const p1 = (signalState.panel1 && typeof signalState.panel1 === 'object') ? signalState.panel1 : {};
  const p2 = (signalState.panel2 && typeof signalState.panel2 === 'object') ? signalState.panel2 : {};
  const lastSignal = normalizeAction(
    signalState.action || p1.action || bettingStatus.last_signal
  );
  const lastStake = Number(signalState.stake ?? p1.stake ?? bettingStatus.last_stake ?? 0);
  const lastReason = String(bettingStatus.last_reason || (signalState.action ? `signal_state: ${lastSignal}` : 'Waiting for engine signal'));

  const hunterRaw = (signalState.hunter && typeof signalState.hunter === 'object')
    ? signalState.hunter
    : ((bettingStatus.hunter && typeof bettingStatus.hunter === 'object') ? bettingStatus.hunter : {});

  const hunter = {
    action: normalizeAction(hunterRaw.action || hunterRaw.state || 'WAIT'),
    stake: Number(hunterRaw.stake ?? 0),
    target: Number(hunterRaw.target ?? 10.0),
    step: Number(hunterRaw.step ?? 0),
    tier: String(hunterRaw.tier || 'A'),
    score: Number(hunterRaw.score ?? 0),
    state: String(hunterRaw.state || hunterRaw.action || 'IDLE'),
    transition: String(hunterRaw.transition || ''),
    clock: String(hunterRaw.clock || ''),
    shadow: Boolean(hunterRaw.shadow ?? true),
    reason: String(hunterRaw.arm_reason || hunterRaw.reason || ''),
    budget_a: Number(hunterRaw.budget_a ?? 0),
    budget_b: Number(hunterRaw.budget_b ?? 0),
  };

  const tailLock = readTailLock(signalState);
  const fusion = (bettingStatus.fusion && typeof bettingStatus.fusion === 'object')
    ? bettingStatus.fusion
    : ((signalState.fusion && typeof signalState.fusion === 'object') ? signalState.fusion : {});
  const intelligence = (bettingStatus.intelligence && typeof bettingStatus.intelligence === 'object')
    ? bettingStatus.intelligence
    : ((signalState.intelligence && typeof signalState.intelligence === 'object') ? signalState.intelligence : {});
  const settlementGuard = (bettingStatus.settlement_guard && typeof bettingStatus.settlement_guard === 'object')
    ? bettingStatus.settlement_guard
    : {};

  const accountSummary = hasLive ? {
    balance,
    peak,
    daily_profit: Number(strat.profit ?? bettingStatus.session_profit ?? 0),
    daily_wins: dailyWins,
    daily_losses: dailyLosses,
    win_rate: winRate,
    drawdown,
    dry_run: Boolean(isDry),
    real_balance: Number(bettingStatus.real_balance ?? 0),
    dry_run_balance: Number(bettingStatus.dry_run_balance ?? 0),
    reserved_profits_banked: reserved,
    wagerable,
    p2_generation_budget: p2Budget,
    total_equity: Number(bettingStatus.total_equity ?? balance),
    last_signal: lastSignal,
    last_stake: lastStake,
    last_reason: lastReason,
    current_streak: Number(strat.current_streak ?? 0),
    current_T: Number(strat.current_T ?? strat.base_T ?? 0),
    current_M: Number(strat.current_M ?? strat.base_M ?? 0),
    martingale_step: Number(strat.martingale_step ?? p1.step ?? 0),
    sec_state: String(strat.sec_state ?? p2.action ?? 'IDLE'),
    cra_action: String(cra.action ?? 'ALLOW'),
    p1_action: normalizeAction(p1.action || lastSignal),
    p1_stake: Number(p1.stake ?? lastStake),
    p2_action: normalizeAction(p2.action || 'WAIT'),
    p2_stake: Number(p2.stake ?? strat.sec_current_stake ?? 0),
  } : null;

  return {
    ok: true,
    account: accountSummary,
    betting_status: bettingStatus,
    status: bettingStatus,
    signal: signalState,
    hunter,
    tail_lock: tailLock,
    fusion,
    intelligence,
    settlement_guard: settlementGuard,
    signal_stale: signalStale,
    signal_age_seconds: signalAge,
    status_stale: statusStale,
    status_age_seconds: statusAge,
    data_source: hasLive ? (statusStale ? 'live_stale' : 'live') : 'no_status_file',
    last_round: lastRound,
    total_rounds: totalRounds,
    total_rounds_recorded: totalRounds,
    dry_run: Boolean(isDry),
    auto_bet_enabled: Boolean(bettingStatus.auto_bet_enabled ?? false),
    timestamp: new Date().toISOString(),
  };
}

export function aviatorApiPlugin(projectRoot = process.cwd()): Plugin {
  apiProjectRoot = path.resolve(projectRoot);
  return {
    name: 'aviator-api-server',
    configureServer(server: ViteDevServer) {
      server.middlewares.use(async (req, res, next) => {
        const rawUrl = req.url || '';
        const [pathname, queryStr = ''] = rawUrl.split('?');

        if (req.method === 'OPTIONS') {
          res.statusCode = 204;
          res.end();
          return;
        }

        const jsonlPath = resolveDataPath(path.join('round_data', 'all_rounds.jsonl'), ['F35_ROUNDS_FILE', 'AVIATOR_JSONL_PATH']);
        const statusPath = resolveDataPath('betting_status.json', ['F35_STATUS_FILE', 'F35_STATUS_PATH']);
        const signalPath = resolveDataPath('signal_state.json', ['F35_SIGNAL_FILE', 'F35_SIGNAL_PATH']);
        const configPath = path.resolve(apiProjectRoot, process.env.F35_CONFIG_FILE || 'config_enhanced.yaml');
        const acksPath = path.resolve(apiProjectRoot, 'dashboard_acks.jsonl');

        // 1. GET /api/rounds
        if (pathname === '/api/rounds' && req.method === 'GET') {
          const params = new URLSearchParams(queryStr);
          const limitRaw = params.get('limit');
          const limit = limitRaw ? Math.max(1, Math.min(5000, Number(limitRaw) || 250)) : undefined;
          const snapshot = readRoundsIncremental(jsonlPath, limit);
          res.setHeader('Content-Type', 'application/json');
          res.statusCode = 200;
          res.end(JSON.stringify({
            rounds: snapshot.rounds,
            total: snapshot.total,
            totalKnown: snapshot.totalKnown,
            indexing: snapshot.indexing,
            malformedRecords: snapshot.malformed,
            dataError: snapshot.error,
            liveFeedActive: fs.existsSync(jsonlPath),
            jsonlPath,
            timestamp: new Date().toISOString(),
          }));
          return;
        }

        // 2. GET /api/state
        if (pathname === '/api/state' && req.method === 'GET') {
          const payload = buildTelemetryPayload();
          res.setHeader('Content-Type', 'application/json');
          res.statusCode = 200;
          res.end(JSON.stringify(payload));
          return;
        }

        // 3. GET /api/debug
        if (pathname === '/api/debug' && req.method === 'GET') {
          const payload = buildTelemetryPayload();
          res.setHeader('Content-Type', 'application/json');
          res.statusCode = 200;
          res.end(JSON.stringify({
            cwd: process.cwd(),
            jsonl_file: jsonlPath,
            status_file: statusPath,
            status_exists: fs.existsSync(statusPath),
            signal_file: signalPath,
            signal_exists: fs.existsSync(signalPath),
            status_age_seconds: payload.status_age_seconds,
            signal_age_seconds: payload.signal_age_seconds,
            data_source: payload.data_source,
            tail_lock_active: Boolean(payload.tail_lock?.active),
            hunter_state: payload.hunter?.state,
            total_rounds: payload.total_rounds,
          }));
          return;
        }

        // 4. POST /api/toggle_mode (Switch between DRY RUN and LIVE MONEY)
        if (pathname === '/api/toggle_mode' && req.method === 'POST') {
          let bodyStr = '';
          req.on('data', chunk => { bodyStr += chunk; });
          req.on('end', () => {
            try {
              const body = bodyStr ? JSON.parse(bodyStr) : {};
              const currentStatus = readJsonSafe(statusPath) || {};
              const newDryRun = body.dry_run !== undefined ? Boolean(body.dry_run) : !currentStatus.dry_run;
              if (!newDryRun && process.env.F35_ALLOW_LIVE_MODE !== 'true') {
                res.statusCode = 403;
                res.end(JSON.stringify({ error: 'Live mode switching is disabled. Set F35_ALLOW_LIVE_MODE=true in the local environment to opt in.' }));
                return;
              }

              currentStatus.dry_run = newDryRun;
              currentStatus.last_updated = new Date().toISOString();
              fs.writeFileSync(statusPath, JSON.stringify(currentStatus, null, 4), 'utf-8');

              if (fs.existsSync(configPath)) {
                try {
                  let yamlContent = fs.readFileSync(configPath, 'utf-8');
                  yamlContent = yamlContent.replace(/dry_run:\s*(true|false)/, `dry_run: ${newDryRun}`);
                  fs.writeFileSync(configPath, yamlContent, 'utf-8');
                } catch {}
              }

              res.setHeader('Content-Type', 'application/json');
              res.statusCode = 200;
              res.end(JSON.stringify({
                success: true,
                dry_run: newDryRun,
                mode: newDryRun ? 'DRY_RUN_SIMULATION' : 'LIVE_MONEY_MODE',
                message: newDryRun ? 'Operating mode set to DRY RUN SIMULATION' : 'Operating mode set to LIVE MONEY',
              }));
            } catch (err: any) {
              res.statusCode = 500;
              res.end(JSON.stringify({ error: err.message }));
            }
          });
          return;
        }

        // 5. POST /api/rounds (Ingest new crash round)
        if (pathname === '/api/rounds' && req.method === 'POST') {
          let bodyStr = '';
          req.on('data', chunk => { bodyStr += chunk; });
          req.on('end', () => {
            try {
              const body = JSON.parse(bodyStr);
              if (process.env.F35_ALLOW_TEST_ROUND_INGEST !== 'true') {
                res.statusCode = 403;
                res.end(JSON.stringify({ error: 'Manual test-round ingestion is disabled. Set F35_ALLOW_TEST_ROUND_INGEST=true only for local simulation.' }));
                return;
              }
              const { rounds, total } = readRoundsIncremental(jsonlPath, 5);
              const nextRoundNo = body.round_number || (rounds.length > 0 && rounds[rounds.length - 1].round_number ? rounds[rounds.length - 1].round_number + 1 : (total ?? 0) + 1);
              const crash = parseFloat(body.crash_multiplier || body.crash || 1.0);
              const nowStr = new Date().toISOString().replace(/[-:]/g, '').slice(0, 15);

              const newRound = {
                round_number: nextRoundNo,
                timestamp: nowStr,
                crash_multiplier: crash,
                round_duration_seconds: body.round_duration_seconds || parseFloat((crash * 1.5).toFixed(1)),
                total_bets_placed: body.total_bets_placed || Math.floor(1350 + Math.random() * 250),
                bets_won: body.bets_won || (crash >= 2.0 ? Math.floor(600 + Math.random() * 250) : Math.floor(120 + Math.random() * 150)),
                bets_lost: body.bets_lost || (crash < 2.0 ? Math.floor(950 + Math.random() * 200) : Math.floor(350 + Math.random() * 150)),
              };

              fs.mkdirSync(path.dirname(jsonlPath), { recursive: true });
              fs.appendFileSync(jsonlPath, JSON.stringify(newRound) + '\n', 'utf-8');

              const nextSignal = {
                action: crash >= 2.0 ? 'WIN' : 'LOSS',
                panel: 1,
                round_number: nextRoundNo,
                multiplier: crash,
                stake: 2.0,
                target: 2.0,
                timestamp: new Date().toISOString(),
              };
              fs.writeFileSync(signalPath, JSON.stringify(nextSignal, null, 2), 'utf-8');

              res.setHeader('Content-Type', 'application/json');
              res.statusCode = 200;
              res.end(JSON.stringify({ success: true, round: newRound }));
            } catch (err: any) {
              res.statusCode = 400;
              res.end(JSON.stringify({ error: err.message }));
            }
          });
          return;
        }

        // 6. POST /api/ack (Persist observer acknowledgement)
        if (pathname === '/api/ack' && req.method === 'POST') {
          let bodyStr = '';
          req.on('data', chunk => { bodyStr += chunk; });
          req.on('end', () => {
            try {
              const body = bodyStr ? JSON.parse(bodyStr) : {};
              const ackRecord = {
                round_number: body.round_number ?? 0,
                panel: body.panel ?? 1,
                ack_timestamp: new Date().toISOString(),
                observer_ip: req.socket?.remoteAddress || 'localhost',
              };
              fs.appendFileSync(acksPath, JSON.stringify(ackRecord) + '\n', 'utf-8');
              res.setHeader('Content-Type', 'application/json');
              res.statusCode = 200;
              res.end(JSON.stringify({ status: 'acknowledged', ...ackRecord }));
            } catch (err: any) {
              res.statusCode = 400;
              res.end(JSON.stringify({ status: 'error', message: err.message }));
            }
          });
          return;
        }

        // 7. GET /api/events (SSE Stream)
        if (pathname === '/api/events' && req.method === 'GET') {
          res.setHeader('Content-Type', 'text/event-stream');
          res.setHeader('Cache-Control', 'no-cache');
          res.setHeader('Connection', 'keep-alive');

          let isAlive = true;

          const sendUpdate = () => {
            if (!isAlive || res.writableEnded || res.destroyed) return;
            try {
              const payload = buildTelemetryPayload();
              res.write(`data: ${JSON.stringify(payload)}\n\n`);
            } catch {}
          };

          // Push as soon as a source file changes; otherwise refresh every 2s for data ages.
          const watched = [jsonlPath, statusPath, signalPath];
          const fileKey = () =>
            watched
              .map((p) => {
                try {
                  const st = fs.statSync(p);
                  return `${st.ino}:${st.mtimeMs}:${st.size}`;
                } catch {
                  return '-';
                }
              })
              .join('|');

          let lastKey = fileKey();
          let lastSent = Date.now();
          sendUpdate();
          const timer = setInterval(() => {
            if (!isAlive || res.writableEnded || res.destroyed) {
              clearInterval(timer);
              return;
            }
            const key = fileKey();
            const now = Date.now();
            if (key !== lastKey || now - lastSent >= 2000) {
              lastKey = key;
              lastSent = now;
              sendUpdate();
            }
          }, 200);

          const cleanup = () => {
            isAlive = false;
            clearInterval(timer);
          };
          req.on('close', cleanup);
          res.on('close', cleanup);

          return;
        }

        next();
      });
    },
  };
}
