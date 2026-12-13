
const express = require('express');
const cors = require('cors');
const helmet = require('helmet');
const rateLimit = require('express-rate-limit');
const fs = require('fs');
const fsp = require('fs/promises');
const path = require('path');
const crypto = require('crypto');

const app = express();
const PORT = parseInt(process.env.PORT || '3000', 10);

// Configuration & Security Secrets
const MT5_BRIDGE_URL = (process.env.MT5_BRIDGE_URL || 'http://127.0.0.1:8765').replace(/\/$/, '');
const MT5_BRIDGE_TOKEN = (process.env.MT5_BRIDGE_TOKEN || '').trim();
const API_ADMIN_TOKEN = (process.env.AURA_API_TOKEN || '').trim();
const WEBHOOK_SECRET = (process.env.WEBHOOK_SECRET || '').trim();
const TELEGRAM_BOT_TOKEN = (process.env.TELEGRAM_BOT_TOKEN || '').trim();
const TELEGRAM_CHAT_ID = (process.env.TELEGRAM_CHAT_ID || '').trim();

const ALLOWED_ORIGINS = (process.env.ALLOWED_ORIGINS || 'http://localhost:3000,http://127.0.0.1:3000,http://localhost:5500,http://127.0.0.1:5500,https://typingkhmer.github.io,https://auratrendai.onrender.com')
  .split(',')
  .map(s => s.trim())
  .filter(Boolean);

app.use(helmet({ contentSecurityPolicy: false }));
app.use(cors({
  origin: (origin, cb) => {
    if (!origin || ALLOWED_ORIGINS.includes(origin) || ALLOWED_ORIGINS.includes('*')) return cb(null, true);
    return cb(new Error('CORS blocked for origin: ' + origin));
  }
}));
app.use(express.json({ limit: '512kb' }));

const apiLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 180,
  standardHeaders: true,
  legacyHeaders: false,
  message: { ok: false, error: 'TOO_MANY_REQUESTS' }
});
app.use('/api/', apiLimiter);

// Serve static frontend if present in same folder
app.use(express.static(__dirname));

// =========================================================================
// TRANSACTIONAL FILE-LOCKED DATABASE (ATOMIC WRITE + DEDUPLICATION)
// =========================================================================
const DATA_DIR = path.join(__dirname, 'data');
const DB_FILE = path.join(DATA_DIR, 'aura-ledger-db.json');

if (!fs.existsSync(DATA_DIR)) {
  fs.mkdirSync(DATA_DIR, { recursive: true });
}

let dbQueue = Promise.resolve();
let recentRequestHashes = new Map();

function withDbTransaction(fn) {
  const run = async () => {
    let db = { signals: [], alerts: [], latestMarket: null, latestAnalysis: null, updatedAt: new Date().toISOString() };
    try {
      if (fs.existsSync(DB_FILE)) {
        const raw = await fsp.readFile(DB_FILE, 'utf8');
        const parsed = JSON.parse(raw);
        if (parsed && Array.isArray(parsed.signals)) db = parsed;
      }
    } catch (e) {
      console.error('[DB READ ERROR]', e.message);
    }

    const result = await fn(db);
    db.updatedAt = new Date().toISOString();

    const tmpFile = `${DB_FILE}.${crypto.randomBytes(4).toString('hex')}.tmp`;
    await fsp.writeFile(tmpFile, JSON.stringify(db, null, 2), 'utf8');
    await fsp.rename(tmpFile, DB_FILE);
    return result;
  };
  dbQueue = dbQueue.then(run, run);
  return dbQueue;
}

function requireWriteAuth(req, res, next) {
  if (!API_ADMIN_TOKEN) return next();
  const auth = req.headers.authorization || '';
  const xToken = req.headers['x-api-token'] || '';
  if (auth === `Bearer ${API_ADMIN_TOKEN}` || xToken === API_ADMIN_TOKEN) {
    return next();
  }
  return res.status(401).json({ ok: false, error: 'UNAUTHORIZED_WRITE_OPERATION' });
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

async function sendTelegramAlert(htmlMessage) {
  if (!TELEGRAM_BOT_TOKEN || !TELEGRAM_CHAT_ID) return;
  try {
    await fetch(`https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chat_id: TELEGRAM_CHAT_ID,
        text: htmlMessage,
        parse_mode: 'HTML',
        disable_web_page_preview: true
      })
    });
  } catch (e) {
    console.error('[TELEGRAM ERROR]', e.message);
  }
}

// =========================================================================
// LOT SIZE CALCULATOR USING REAL GTC MT5 BROKER SPECS (NO FORCED 0.01)
// =========================================================================
function calculateBrokerSafeLotSize({ balance, riskPct, entry, sl, specs }) {
  const bal = Number(balance);
  const rPct = Number(riskPct);
  const ent = Number(entry);
  const stop = Number(sl);

  if (!specs || !bal || bal <= 0 || !rPct || rPct <= 0 || !ent || !stop || ent === stop) {
    return { valid: false, reason: 'INVALID_INPUT_OR_MISSING_MT5_SPECS', lot: 0 };
  }

  const tickSize = Number(specs.tradeTickSize) || Number(specs.point) || 0.01;
  const tickValue = Number(specs.tradeTickValue) || 1;
  const volMin = Number(specs.volumeMin) || 0.01;
  const volMax = Number(specs.volumeMax) || 100;
  const volStep = Number(specs.volumeStep) || 0.01;
  const stopsLevel = Number(specs.stopsLevel) || 0;
  const point = Number(specs.point) || 0.01;

  const stopDist = Math.abs(ent - stop);
  const minStopDist = stopsLevel * point;
  if (minStopDist > 0 && stopDist < minStopDist) {
    return {
      valid: false,
      reason: `STOP_DISTANCE_TOO_SMALL (Min ${minStopDist.toFixed(specs.digits || 2)})`,
      lot: 0
    };
  }

  const maxRiskUsd = bal * (rPct / 100);
  const ticksAtRisk = stopDist / tickSize;
  const lossPerOneLot = ticksAtRisk * tickValue;

  if (lossPerOneLot <= 0) {
    return { valid: false, reason: 'INVALID_TICK_VALUE', lot: 0 };
  }

  const rawLot = maxRiskUsd / lossPerOneLot;
  if (rawLot < volMin) {
    const minLotRiskUsd = +(volMin * lossPerOneLot).toFixed(2);
    return {
      valid: false,
      reason: `RISK_EXCEEDED_AT_MIN_LOT (Min ${volMin} lot risks $${minLotRiskUsd} > max $${maxRiskUsd.toFixed(2)})`,
      lot: 0,
      minLotRiskUsd,
      maxRiskUsd: +maxRiskUsd.toFixed(2)
    };
  }

  const steppedLot = Math.min(volMax, Math.floor(rawLot / volStep) * volStep);
  const decimals = (String(volStep).split('.')[1] || '').length;
  const finalLot = +steppedLot.toFixed(decimals);
  const actualRiskUsd = +(finalLot * lossPerOneLot).toFixed(2);

  return {
    valid: true,
    lot: finalLot,
    actualRiskUsd,
    maxRiskUsd: +maxRiskUsd.toFixed(2),
    contractSize: specs.contractSize
  };
}

// =========================================================================
// GTC MT5 BRIDGE PROXY & DATA VALIDATION (ZERO PAXGUSDT FALLBACK)
// =========================================================================
async function fetchValidatedGtcMt5Market() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 3000);
  try {
    const headers = {};
    if (MT5_BRIDGE_TOKEN) headers['Authorization'] = `Bearer ${MT5_BRIDGE_TOKEN}`;
    const res = await fetch(`${MT5_BRIDGE_URL}/api/market?symbol=XAUUSD`, {
      headers,
      signal: controller.signal
    });
    clearTimeout(timer);
    if (!res.ok) {
      return { ok: false, status: 'DATA_UNAVAILABLE', error: `MT5 Bridge HTTP ${res.status}` };
    }
    const data = await res.json();
    if (!data || !data.ok || data.symbol !== 'XAUUSD') {
      return { ok: false, status: 'DATA_UNAVAILABLE', error: data?.error || 'Invalid MT5 payload' };
    }
    if (data.isStale) {
      return { ok: false, status: 'DATA_STALE', error: `Tick stale (${data.tickAgeSec}s)`, data };
    }
    return { ok: true, status: 'LIVE', data };
  } catch (err) {
    clearTimeout(timer);
    return { ok: false, status: 'DATA_UNAVAILABLE', error: 'GTC MT5 Bridge unreachable' };
  }
}

// =========================================================================
// PERFORMANCE ANALYTICS (REAL CLOSED OUTCOMES ONLY)
// =========================================================================
function computeRealPerformanceStats(signals) {
  const closed = signals.filter(s => ['WIN', 'LOSS'].includes(s.outcome));
  const wins = closed.filter(s => s.outcome === 'WIN');
  const losses = closed.filter(s => s.outcome === 'LOSS');
  const pending = signals.filter(s => ['PENDING', 'ACTIVE'].includes(s.outcome));
  const expired = signals.filter(s => s.outcome === 'EXPIRED');

  const tp1Hits = signals.filter(s => s.tp1Hit).length;
  const tp2Hits = signals.filter(s => s.tp2Hit).length;
  const tp3Hits = signals.filter(s => s.tp3Hit).length;
  const slHits = losses.length;

  const decidedCount = closed.length;
  const winRate = decidedCount > 0 ? +((wins.length / decidedCount) * 100).toFixed(2) : null;
  const tp1Rate = decidedCount > 0 ? +((tp1Hits / decidedCount) * 100).toFixed(2) : null;
  const tp2Rate = decidedCount > 0 ? +((tp2Hits / decidedCount) * 100).toFixed(2) : null;
  const tp3Rate = decidedCount > 0 ? +((tp3Hits / decidedCount) * 100).toFixed(2) : null;
  const slRate = decidedCount > 0 ? +((slHits / decidedCount) * 100).toFixed(2) : null;

  let grossWinR = 0;
  let grossLossR = 0;
  let equityCurve = 0;
  let peak = 0;
  let maxDrawdownR = 0;
  let maxConsecLosses = 0;
  let curConsecLosses = 0;

  const bySession = {};
  const bySetup = {};
  const byTimeframe = {};
  const byMonth = {};

  const chronological = [...closed].sort((a, b) => (a.createdTs || 0) - (b.createdTs || 0));
  for (const s of chronological) {
    const rMult = Number(s.realizedR) || (s.outcome === 'WIN' ? (parseFloat(String(s.rr || '1:2').split(':')[1]) || 1.5) : -1);
    if (s.outcome === 'WIN') {
      grossWinR += Math.max(0, rMult);
      curConsecLosses = 0;
    } else {
      grossLossR += Math.abs(rMult || 1);
      curConsecLosses++;
      if (curConsecLosses > maxConsecLosses) maxConsecLosses = curConsecLosses;
    }

    equityCurve += rMult;
    if (equityCurve > peak) peak = equityCurve;
    const dd = peak - equityCurve;
    if (dd > maxDrawdownR) maxDrawdownR = dd;

    const bucketUpdate = (map, key) => {
      const k = key || 'UNKNOWN';
      if (!map[k]) map[k] = { trades: 0, wins: 0, losses: 0, netR: 0 };
      map[k].trades++;
      if (s.outcome === 'WIN') map[k].wins++;
      else map[k].losses++;
      map[k].netR = +(map[k].netR + rMult).toFixed(2);
    };

    bucketUpdate(bySession, s.session);
    bucketUpdate(bySetup, s.setupType || s.setupName);
    bucketUpdate(byTimeframe, s.timeframe);
    const monthKey = (s.createdAtIso || new Date(s.createdTs || Date.now()).toISOString()).slice(0, 7);
    bucketUpdate(byMonth, monthKey);
  }

  const profitFactor = grossLossR > 0 ? +(grossWinR / grossLossR).toFixed(2) : (grossWinR > 0 ? 'INF' : null);
  const avgR = decidedCount > 0 ? +(equityCurve / decidedCount).toFixed(2) : null;

  return {
    totalSignals: signals.length,
    decidedTrades: decidedCount,
    wins: wins.length,
    losses: losses.length,
    pendingOrActive: pending.length,
    expiredOrInvalidated: expired.length,
    winRatePct: winRate,
    tp1HitRatePct: tp1Rate,
    tp2HitRatePct: tp2Rate,
    tp3HitRatePct: tp3Rate,
    slHitRatePct: slRate,
    averageRMultiple: avgR,
    profitFactor,
    expectancyR: avgR,
    maxDrawdownR: +maxDrawdownR.toFixed(2),
    maxConsecutiveLosses: maxConsecLosses,
    bySession,
    bySetup,
    byTimeframe,
    byMonth
  };
}

// =========================================================================
// REQUIRED DASHBOARD & ENGINE API ROUTES
// =========================================================================
app.get('/health', async (req, res) => {
  const mt5Status = await fetchValidatedGtcMt5Market();
  res.json({
    ok: true,
    service: 'AURA TREND AI Backend',
    symbol: 'XAUUSD',
    paxgFallbackEnabled: false,
    mt5Status: mt5Status.status,
    timestamp: new Date().toISOString()
  });
});

app.get('/api/health/detail', async (req, res) => {
  const mt5Status = await fetchValidatedGtcMt5Market();
  await withDbTransaction(async (db) => {
    res.json({
      ok: true,
      mt5Bridge: {
        connected: mt5Status.ok,
        status: mt5Status.status,
        broker: mt5Status.data?.broker || null,
        brokerSymbol: mt5Status.data?.brokerSymbol || null,
        tickAgeSec: mt5Status.data?.tickAgeSec ?? null
      },
      database: {
        signalsCount: db.signals.length,
        updatedAt: db.updatedAt
      },
      security: {
        writeAuthEnabled: Boolean(API_ADMIN_TOKEN),
        webhookSecretEnabled: Boolean(WEBHOOK_SECRET),
        paxgFallbackRemoved: true
      }
    });
  });
});

app.get('/api/spot-gold', async (req, res) => {
  const mt5Status = await fetchValidatedGtcMt5Market();
  if (!mt5Status.ok) {
    return res.status(503).json({
      ok: false,
      status: mt5Status.status,
      error: mt5Status.error,
      message: 'GTC MT5 XAUUSD feed unavailable. PAXGUSDT fallback is permanently disabled.'
    });
  }
  return res.json(mt5Status.data);
});

app.get('/api/market-status', async (req, res) => {
  const mt5Status = await fetchValidatedGtcMt5Market();
  res.json({
    ok: mt5Status.ok,
    status: mt5Status.status,
    symbol: 'XAUUSD',
    brokerSymbol: mt5Status.data?.brokerSymbol || null,
    bid: mt5Status.data?.bid ?? null,
    ask: mt5Status.data?.ask ?? null,
    spread: mt5Status.data?.spread ?? null,
    tickAgeSec: mt5Status.data?.tickAgeSec ?? null,
    specs: mt5Status.data?.specs || null,
    error: mt5Status.error || null
  });
});

app.post('/api/lot-size', async (req, res) => {
  const mt5Status = await fetchValidatedGtcMt5Market();
  const specs = req.body.specs || mt5Status.data?.specs;
  const calc = calculateBrokerSafeLotSize({
    balance: req.body.balance,
    riskPct: req.body.riskPct,
    entry: req.body.entry,
    sl: req.body.sl,
    specs
  });
  res.status(calc.valid ? 200 : 400).json({ ok: calc.valid, ...calc });
});

app.get('/api/analysis', async (req, res) => {
  await withDbTransaction(async (db) => {
    res.json({ ok: true, analysis: db.latestAnalysis || null });
  });
});

app.post('/api/analysis', requireWriteAuth, async (req, res) => {
  await withDbTransaction(async (db) => {
    db.latestAnalysis = { ...req.body, savedAt: new Date().toISOString() };
    res.json({ ok: true, analysis: db.latestAnalysis });
  });
});

app.get('/api/active-signal', async (req, res) => {
  await withDbTransaction(async (db) => {
    const active = db.signals.find(s => ['PENDING', 'ACTIVE'].includes(s.outcome)) || null;
    res.json({ ok: true, activeSignal: active });
  });
});

app.get('/api/signal-history', async (req, res) => {
  await withDbTransaction(async (db) => {
    res.json({ ok: true, total: db.signals.length, signals: db.signals });
  });
});

app.get('/api/signals', async (req, res) => {
  await withDbTransaction(async (db) => {
    res.json({ ok: true, total: db.signals.length, signals: db.signals });
  });
});

app.post('/api/signals', requireWriteAuth, async (req, res) => {
  const payload = req.body || {};
  if (payload.symbol && payload.symbol !== 'XAUUSD') {
    return res.status(400).json({ ok: false, error: 'ONLY_XAUUSD_ALLOWED' });
  }
  if (!payload.auraId || !['BUY', 'SELL'].includes(payload.dir) || !payload.entry || !payload.sl || !payload.tp) {
    return res.status(400).json({ ok: false, error: 'INVALID_SIGNAL_FIELDS' });
  }

  // Deduplication guard
  const reqHash = `${payload.auraId}-${payload.dir}-${payload.entry}-${payload.sl}`;
  const now = Date.now();
  if (recentRequestHashes.has(reqHash) && (now - recentRequestHashes.get(reqHash)) < 15000) {
    return res.status(409).json({ ok: false, error: 'DUPLICATE_REQUEST' });
  }
  recentRequestHashes.set(reqHash, now);

  await withDbTransaction(async (db) => {
    const existing = db.signals.find(s => s.auraId === payload.auraId);
    if (existing) {
      return res.json({ ok: true, duplicate: true, signal: existing });
    }

    // Enforce single active signal rule on XAUUSD
    const running = db.signals.find(s => s.symbol === 'XAUUSD' && ['PENDING', 'ACTIVE'].includes(s.outcome));
    if (running) {
      return res.status(409).json({
        ok: false,
        error: 'ACTIVE_SIGNAL_ALREADY_RUNNING',
        activeSignalId: running.auraId
      });
    }

    const record = {
      auraId: String(payload.auraId),
      symbol: 'XAUUSD',
      timeframe: String(payload.timeframe || '5m'),
      dir: payload.dir,
      setupName: String(payload.setupName || 'Institutional Setup'),
      setupType: String(payload.setupType || payload.setupName || 'SMC'),
      session: String(payload.session || 'UNKNOWN'),
      entry: Number(payload.entry),
      sl: Number(payload.sl),
      tp: Number(payload.tp),
      tp1: Number(payload.tp1 || payload.tp),
      tp2: payload.tp2 ? Number(payload.tp2) : null,
      tp3: payload.tp3 ? Number(payload.tp3) : null,
      rr: String(payload.rr || '1:2.0'),
      score100: Number(payload.score100 || 0),
      dataSource: 'GTC MT5 XAUUSD',
      outcome: payload.outcome || 'PENDING',
      statusLabel: payload.statusLabel || 'PENDING ENTRY ZONE',
      tp1Hit: false,
      tp2Hit: false,
      tp3Hit: false,
      realizedR: 0,
      realizedPct: 0,
      createdAt: payload.createdAt || new Date().toISOString(),
      createdAtIso: new Date().toISOString(),
      createdTs: Date.now(),
      entryTime: payload.entryTime || null,
      tpHitTime: null,
      slHitTime: null,
      closedAt: null,
      notesKh: String(payload.notesKh || '')
    };

    db.signals.unshift(record);
    await sendTelegramAlert(
      `<b>⚡ AURA TREND AI — ${escapeHtml(record.auraId)}</b>\n` +
      `Symbol: <b>XAUUSD</b> (${escapeHtml(record.timeframe)})\n` +
      `Direction: <b>${escapeHtml(record.dir)}</b> | Score: <b>${record.score100}/100</b>\n` +
      `Entry: <code>${record.entry}</code>\n` +
      `SL: <code>${record.sl}</code> | TP1: <code>${record.tp1}</code>`
    );

    res.status(201).json({ ok: true, signal: record });
  });
});

app.post('/api/signal-update', requireWriteAuth, async (req, res) => {
  const { auraId, statusLabel, outcome, entryTime, tp1Hit, tp2Hit, tp3Hit, sl } = req.body || {};
  if (!auraId) return res.status(400).json({ ok: false, error: 'MISSING_AURA_ID' });

  await withDbTransaction(async (db) => {
    const sig = db.signals.find(s => s.auraId === auraId);
    if (!sig) return res.status(404).json({ ok: false, error: 'SIGNAL_NOT_FOUND' });
    if (['WIN', 'LOSS', 'EXPIRED'].includes(sig.outcome)) {
      return res.status(409).json({ ok: false, error: 'SIGNAL_ALREADY_FINALIZED' });
    }
    if (statusLabel) sig.statusLabel = String(statusLabel);
    if (outcome && ['PENDING', 'ACTIVE'].includes(outcome)) sig.outcome = outcome;
    if (entryTime && !sig.entryTime) sig.entryTime = String(entryTime);
    if (typeof tp1Hit === 'boolean') sig.tp1Hit = tp1Hit;
    if (typeof tp2Hit === 'boolean') sig.tp2Hit = tp2Hit;
    if (typeof tp3Hit === 'boolean') sig.tp3Hit = tp3Hit;
    if (typeof sl === 'number') sig.sl = sl;
    res.json({ ok: true, signal: sig });
  });
});

app.post('/api/signal-outcome', requireWriteAuth, async (req, res) => {
  const { auraId, outcome, statusLabel, realizedPct, realizedR, tp1Hit, tp2Hit, tp3Hit } = req.body || {};
  if (!auraId || !['WIN', 'LOSS', 'EXPIRED', 'AMBIGUOUS'].includes(outcome)) {
    return res.status(400).json({ ok: false, error: 'INVALID_OUTCOME_PAYLOAD' });
  }

  await withDbTransaction(async (db) => {
    const sig = db.signals.find(s => s.auraId === auraId);
    if (!sig) return res.status(404).json({ ok: false, error: 'SIGNAL_NOT_FOUND' });
    if (['WIN', 'LOSS', 'EXPIRED', 'AMBIGUOUS'].includes(sig.outcome)) {
      return res.status(409).json({ ok: false, error: 'SIGNAL_OUTCOME_IMMUTABLE' });
    }

    const nowIso = new Date().toISOString();
    sig.outcome = outcome;
    sig.statusLabel = String(statusLabel || outcome);
    sig.realizedPct = Number(realizedPct || 0);
    sig.realizedR = Number(realizedR || (outcome === 'WIN' ? 1.5 : (outcome === 'LOSS' ? -1 : 0)));
    if (typeof tp1Hit === 'boolean') sig.tp1Hit = tp1Hit;
    if (typeof tp2Hit === 'boolean') sig.tp2Hit = tp2Hit;
    if (typeof tp3Hit === 'boolean') sig.tp3Hit = tp3Hit;
    if (outcome === 'WIN') sig.tpHitTime = nowIso;
    if (outcome === 'LOSS') sig.slHitTime = nowIso;
    sig.closedAt = nowIso;

    res.json({ ok: true, signal: sig });
  });
});

app.get('/api/performance', async (req, res) => {
  await withDbTransaction(async (db) => {
    res.json({ ok: true, performance: computeRealPerformanceStats(db.signals) });
  });
});

app.get('/api/stats', async (req, res) => {
  await withDbTransaction(async (db) => {
    res.json({ ok: true, stats: computeRealPerformanceStats(db.signals) });
  });
});

app.get('/api/news', (req, res) => {
  res.json({
    ok: true,
    currency: 'USD',
    blackoutWindowMinutes: 30,
    highImpactKeywords: ['CPI', 'NFP', 'FOMC', 'PCE', 'FEDERAL FUNDS RATE', 'POWELL'],
    events: []
  });
});

app.post('/api/tv-webhook', async (req, res) => {
  if (WEBHOOK_SECRET && req.headers['x-webhook-secret'] !== WEBHOOK_SECRET && req.body?.secret !== WEBHOOK_SECRET) {
    return res.status(401).json({ ok: false, error: 'INVALID_WEBHOOK_SECRET' });
  }
  const { symbol, timeframe, direction, entry, sl, tp1, signalId } = req.body || {};
  if (String(symbol || '').toUpperCase() !== 'XAUUSD') {
    return res.status(400).json({ ok: false, error: 'ONLY_XAUUSD_WEBHOOKS_ACCEPTED' });
  }
  if (!['BUY', 'SELL'].includes(String(direction || '').toUpperCase()) || !entry || !sl || !tp1) {
    return res.status(400).json({ ok: false, error: 'MISSING_REQUIRED_PRICE_LEVELS' });
  }

  await withDbTransaction(async (db) => {
    const alertRec = {
      id: signalId || `WH-${Date.now()}`,
      symbol: 'XAUUSD',
      timeframe: timeframe || '5m',
      direction: direction.toUpperCase(),
      entry: Number(entry),
      sl: Number(sl),
      tp1: Number(tp1),
      receivedAt: new Date().toISOString()
    };
    db.alerts.unshift(alertRec);
    res.json({ ok: true, alert: alertRec });
  });
});

app.listen(PORT, () => {
  console.log(`[AURA TREND AI SERVER v3.0] Listening on port ${PORT} (GTC MT5 XAUUSD ONLY)`);
});
