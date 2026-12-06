import express from "express";
import cors from "cors";
import fs from "fs";
import path from "path";

const app = express();
app.use(cors());
app.use(express.json({ limit: "1mb" }));

const TELEGRAM_BOT_TOKEN = process.env.TELEGRAM_BOT_TOKEN || "";
const TELEGRAM_CHAT_ID = process.env.TELEGRAM_CHAT_ID || "";
const TELEGRAM_MIN_SCORE = Number(process.env.TELEGRAM_MIN_SCORE || 72);

const MT5_BRIDGE_URL = (process.env.MT5_BRIDGE_URL || "").replace(/\/+$/, "");
const MT5_BRIDGE_TIMEOUT_MS = Number(process.env.MT5_BRIDGE_TIMEOUT_MS || 4500);

const API_CONFIG = {
  twelveDataApiKey: process.env.TWELVE_DATA_API_KEY || "",
  allowPaxgFallback: process.env.ALLOW_PAXG_FALLBACK === "true",
};

const DATA_DIR = path.resolve("./data");
const ALERTS_FILE = path.join(DATA_DIR, "tv-alerts.json");
const LEDGER_FILE = path.join(DATA_DIR, "signal-ledger.json");
const MAX_ALERTS = 300;
const MAX_LEDGER = 500;
const DEDUP_WINDOW_MS = 60_000;

if (!fs.existsSync(DATA_DIR)) {
  fs.mkdirSync(DATA_DIR, { recursive: true });
}

function readJsonArray(filePath) {
  try {
    if (!fs.existsSync(filePath)) return [];
    const parsed = JSON.parse(fs.readFileSync(filePath, "utf8"));
    return Array.isArray(parsed) ? parsed : [];
  } catch (err) {
    console.error(`Failed to read ${filePath}:`, err.message);
    return [];
  }
}

function writeJsonArray(filePath, list, maxItems) {
  try {
    fs.writeFileSync(
      filePath,
      JSON.stringify(list.slice(0, maxItems), null, 2),
      "utf8"
    );
  } catch (err) {
    console.error(`Failed to write ${filePath}:`, err.message);
  }
}

let recentTvAlerts = readJsonArray(ALERTS_FILE);
let signalLedger = readJsonArray(LEDGER_FILE);
let lastGoodSpotGold = null;

async function fetchWithTimeout(url, timeoutMs = MT5_BRIDGE_TIMEOUT_MS) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { cache: "no-store", signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function fetchMt5BridgeJson(pathnameWithQuery) {
  if (!MT5_BRIDGE_URL) return null;
  const url = `${MT5_BRIDGE_URL}${pathnameWithQuery}`;
  const res = await fetchWithTimeout(url, MT5_BRIDGE_TIMEOUT_MS);
  if (!res.ok) {
    const errText = await res.text().catch(() => "");
    throw new Error(`MT5 bridge ${pathnameWithQuery} failed (${res.status}): ${errText}`);
  }
  return await res.json();
}

function getSessionInfo(date = new Date()) {
  const utcHour = date.getUTCHours();
  if (utcHour >= 12 && utcHour < 17) {
    return { session: "LONDON_NY_OVERLAP", active: true, bonus: 10 };
  }
  if (utcHour >= 7 && utcHour < 12) {
    return { session: "LONDON", active: true, bonus: 8 };
  }
  if (utcHour >= 17 && utcHour < 21) {
    return { session: "NEW_YORK", active: true, bonus: 8 };
  }
  return { session: "ASIAN_OFFPEAK", active: false, bonus: -6 };
}

function computeRecommendedLot(symbol, entry, sl, balance = 1000, riskPct = 2) {
  if (!entry || !sl) return null;
  const dist = Math.abs(Number(entry) - Number(sl));
  if (!Number.isFinite(dist) || dist <= 0) return null;

  const sym = String(symbol || "XAUUSD").toUpperCase();
  const contractSize = sym.includes("XAU") ? 100 : sym.includes("BTC") ? 1 : 100000;
  const riskUsd = Number(balance) * (Number(riskPct) / 100);
  const rawLot = riskUsd / (dist * contractSize);
  return Math.max(0.01, Number(rawLot.toFixed(2)));
}

function computeSignalQuality(payload) {
  let score = 35;
  const reasons = [];
  const side = String(payload.side || "").toUpperCase();
  const event = String(payload.event || "").toUpperCase();
  const tf = String(payload.timeframe || "15m").toUpperCase();
  const sessionCtx = getSessionInfo(new Date());

  if (side === "BUY" || side === "SELL") {
    score += 20;
    reasons.push(`Directional ${side}`);
  }
  if (["BOS", "CHOCH", "SWEEP", "FVG", "OB", "M1_READY", "ENGULF", "SPOT"].some((k) => event.includes(k))) {
    score += 20;
    reasons.push(`SMC/PA (${event})`);
  }
  if (["1H", "4H", "H1", "H4", "60", "240"].includes(tf)) {
    score += 10;
    reasons.push(`HTF Confluence (${tf})`);
  }

  let rr = null;
  if (payload.sl && payload.tp && payload.price) {
    const entry = Number(payload.price);
    const sl = Number(payload.sl);
    const tp = Number(payload.tp);
    const risk = Math.abs(entry - sl);
    const reward = Math.abs(tp - entry);
    if (risk > 0) {
      rr = Number((reward / risk).toFixed(2));
      if (rr >= 2.0) {
        score += 15;
        reasons.push(`Strong R:R 1:${rr}`);
      } else if (rr >= 1.5) {
        score += 10;
        reasons.push(`Valid R:R 1:${rr}`);
      } else {
        score -= 10;
        reasons.push(`Low R:R 1:${rr}`);
      }
    }
  }

  score += sessionCtx.bonus;
  reasons.push(`Session:${sessionCtx.session}`);

  const clamped = Math.max(0, Math.min(100, score));
  const recommendedLot = computeRecommendedLot(
    payload.symbol,
    payload.price,
    payload.sl,
    payload.balance || Number(process.env.DEFAULT_BALANCE || 1000),
    payload.riskPct || Number(process.env.DEFAULT_RISK_PCT || 2)
  );

  return {
    score: clamped,
    grade:
      clamped >= 80
        ? "A+ HIGH CONVICTION"
        : clamped >= 65
        ? "B QUALIFIED"
        : "C WATCH",
    session: sessionCtx.session,
    rr,
    recommendedLot,
    reasons,
  };
}

async function sendTelegramMessage(text) {
  if (!TELEGRAM_BOT_TOKEN || !TELEGRAM_CHAT_ID || !text) return false;
  try {
    const res = await fetch(
      `https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          chat_id: TELEGRAM_CHAT_ID,
          text,
          parse_mode: "HTML",
        }),
      }
    );
    if (!res.ok) {
      console.error("Telegram API error:", await res.text());
      return false;
    }
    return true;
  } catch (err) {
    console.error("Telegram send error:", err.message);
    return false;
  }
}

async function dispatchTelegramAlertOnce(item, livePrice = null) {
  if (!TELEGRAM_BOT_TOKEN || !TELEGRAM_CHAT_ID) return false;
  if (item.telegramNotifiedAt) return false;
  if ((item.qualityScore || 0) < TELEGRAM_MIN_SCORE) return false;

  const entry = Number(item.price);
  const zoneLow = Number(item.zoneLow ?? entry);
  const zoneHigh = Number(item.zoneHigh ?? entry);
  const preBuffer = Number(item.preBuffer ?? 0);
  const currentPx = typeof livePrice === "number" ? livePrice : entry;

  let stageLabel = "SIGNAL CONFIRMED";
  if (zoneLow !== zoneHigh) {
    const inZone = currentPx >= zoneLow && currentPx <= zoneHigh;
    const nearZone = preBuffer > 0 && currentPx >= zoneLow - preBuffer && currentPx <= zoneHigh + preBuffer;
    if (!inZone && !nearZone) return false;
    stageLabel = inZone ? "ENTRY ZONE ACTIVE" : "PRE-ENTRY APPROACHING";
  }

  const lines = [
    `⚡ <b>AURA TREND AI • ${stageLabel}</b>`,
    "━━━━━━━━━━━━━━━━━━━━",
    `📊 <b>Pair / TF:</b> ${item.symbol} (${item.timeframe}) — <b>${item.side}</b>`,
    `🏆 <b>Quality:</b> ${item.qualityGrade} (${item.qualityScore}/100)`,
    `📌 <b>Event:</b> ${item.event} | <b>Session:</b> ${item.session}`,
    `💰 <b>Entry / Live:</b> ${entry} (Now: ${currentPx})`,
    item.sl !== null && item.sl !== undefined ? `🛑 <b>SL:</b> ${item.sl}` : null,
    item.tp !== null && item.tp !== undefined ? `✅ <b>TP1:</b> ${item.tp}` : null,
    item.rr ? `📐 <b>R:R:</b> 1:${item.rr}` : null,
    item.recommendedLot ? `⚖️ <b>Suggested Lot:</b> ${item.recommendedLot}` : null,
    item.note ? `📝 <b>Note:</b> ${item.note}` : null,
  ].filter(Boolean);

  const ok = await sendTelegramMessage(lines.join("\n"));
  if (ok) {
    item.telegramNotifiedAt = new Date().toISOString();
    item.telegramStage = stageLabel;
  }
  return ok;
}

// =========================================================================
// SPOT GOLD REAL FEED ENDPOINT (NO SIMULATED DATA)
// =========================================================================
app.get("/api/spot-gold", async (req, res) => {
  const brokerOffset = Number(process.env.BROKER_GOLD_OFFSET || 0);

  try {
    // 1. Dedicated MT5 Bridge if configured
    if (MT5_BRIDGE_URL) {
      const m = await fetchMt5BridgeJson("/api/market?symbol=XAUUSD&timeframe=M1&limit=60&closed_only=true");
      const rawPrice = Number(m?.tickPrice ?? m?.closedPrice ?? m?.price);
      if (Number.isFinite(rawPrice) && rawPrice > 100) {
        const payload = {
          ok: true,
          symbol: "XAUUSD",
          brokerSymbol: m.symbol || "XAUUSD",
          isSpotDirect: true,
          source: "MT5_LIVE Bridge",
          lastClosedCandleTime: m.lastClosedCandleTime || null,
          price: +(rawPrice + brokerOffset).toFixed(2),
          closedPrice: m.closedPrice != null ? +(Number(m.closedPrice) + brokerOffset).toFixed(2) : null,
          bid: m.bid != null ? +(Number(m.bid) + brokerOffset).toFixed(2) : null,
          ask: m.ask != null ? +(Number(m.ask) + brokerOffset).toFixed(2) : null,
          spread: m.spreadPoints ?? null,
          brokerOffset,
          updatedAt: new Date().toISOString(),
        };
        lastGoodSpotGold = payload;
        return res.json(payload);
      }
    }

    // 2. Custom Direct Spot Feed URL
    if (process.env.SPOT_GOLD_FEED_URL) {
      const r = await fetchWithTimeout(process.env.SPOT_GOLD_FEED_URL);
      if (r.ok) {
        const j = await r.json();
        const rawPrice = Number(j.price ?? j.mid ?? j.bid ?? j.xauusd ?? j.close);
        if (Number.isFinite(rawPrice) && rawPrice > 100) {
          const payload = {
            ok: true,
            symbol: "XAUUSD",
            isSpotDirect: true,
            source: j.source || "Direct Spot Gold Feed",
            price: +(rawPrice + brokerOffset).toFixed(2),
            bid: j.bid ? +(Number(j.bid) + brokerOffset).toFixed(2) : null,
            ask: j.ask ? +(Number(j.ask) + brokerOffset).toFixed(2) : null,
            spread: j.spread ?? null,
            brokerOffset,
            updatedAt: new Date().toISOString(),
          };
          lastGoodSpotGold = payload;
          return res.json(payload);
        }
      }
    }

    // 3. Twelve Data Real Spot XAU/USD
    if (API_CONFIG.twelveDataApiKey) {
      const url = `https://api.twelvedata.com/price?symbol=${encodeURIComponent("XAU/USD")}&apikey=${encodeURIComponent(API_CONFIG.twelveDataApiKey)}`;
      const r = await fetchWithTimeout(url);
      if (r.ok) {
        const j = await r.json();
        const rawPrice = Number(j.price);
        if (Number.isFinite(rawPrice) && rawPrice > 100) {
          const payload = {
            ok: true,
            symbol: "XAUUSD",
            isSpotDirect: true,
            source: "TwelveData XAU/USD Spot",
            price: +(rawPrice + brokerOffset).toFixed(2),
            brokerOffset,
            updatedAt: new Date().toISOString(),
          };
          lastGoodSpotGold = payload;
          return res.json(payload);
        }
      }
    }

    // 4. Optional PAXGUSDT fallback ONLY if explicitly enabled via env
    if (API_CONFIG.allowPaxgFallback) {
      const bRes = await fetchWithTimeout("https://api.binance.com/api/v3/ticker/price?symbol=PAXGUSDT");
      if (bRes.ok) {
        const bJson = await bRes.json();
        const paxgPrice = Number(bJson.price);
        const payload = {
          ok: true,
          symbol: "XAUUSD",
          isSpotDirect: false,
          source: "PAXGUSDT Proxy (Fallback Enabled)",
          price: +(paxgPrice + brokerOffset).toFixed(2),
          brokerOffset,
          updatedAt: new Date().toISOString(),
        };
        lastGoodSpotGold = payload;
        return res.json(payload);
      }
    }

    throw new Error("Real XAU/USD spot feed unavailable (set MT5_BRIDGE_URL, SPOT_GOLD_FEED_URL, or TWELVE_DATA_API_KEY)");
  } catch (err) {
    if (lastGoodSpotGold) {
      return res.json({
        ...lastGoodSpotGold,
        cachedFallback: true,
        warning: err.message,
      });
    }
    return res.status(503).json({ ok: false, error: err.message });
  }
});

// =========================================================================
// UNIFIED MARKET & MTF ENDPOINTS (CONNECTS FRONTEND TO MT5 BRIDGE)
// =========================================================================
app.get("/api/market", async (req, res) => {
  const symbol = String(req.query.symbol || "XAUUSD").toUpperCase();
  const timeframe = String(req.query.timeframe || req.query.interval || "H1");
  const limit = Number(req.query.limit || 200);
  const closedOnly = String(req.query.closed_only ?? "true") !== "false";

  if (!MT5_BRIDGE_URL) {
    return res.status(503).json({
      ok: false,
      error: "MT5_BRIDGE_URL is not configured on backend server",
    });
  }

  try {
    const query = `/api/market?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}&limit=${encodeURIComponent(limit)}&closed_only=${closedOnly}`;
    const data = await fetchMt5BridgeJson(query);
    return res.json(data);
  } catch (err) {
    return res.status(502).json({
      ok: false,
      error: err.message,
      mt5BridgeConfigured: true,
    });
  }
});

app.get("/api/mtf", async (req, res) => {
  const symbol = String(req.query.symbol || "XAUUSD").toUpperCase();
  const timeframes = String(req.query.timeframes || "M15,H1,H4");
  const limit = Number(req.query.limit || 150);

  if (!MT5_BRIDGE_URL) {
    return res.status(503).json({
      ok: false,
      error: "MT5_BRIDGE_URL is not configured on backend server",
    });
  }

  try {
    const query = `/api/mtf?symbol=${encodeURIComponent(symbol)}&timeframes=${encodeURIComponent(timeframes)}&limit=${encodeURIComponent(limit)}`;
    const data = await fetchMt5BridgeJson(query);
    return res.json(data);
  } catch (err) {
    return res.status(502).json({
      ok: false,
      error: err.message,
      mt5BridgeConfigured: true,
    });
  }
});

app.get("/health", async (req, res) => {
  let mt5Bridge = null;
  if (MT5_BRIDGE_URL) {
    try {
      mt5Bridge = await fetchMt5BridgeJson("/health");
    } catch (err) {
      mt5Bridge = { ok: false, error: err.message };
    }
  }

  res.json({
    ok: true,
    mt5BridgeConfigured: Boolean(MT5_BRIDGE_URL),
    mt5Bridge,
    alertsStored: recentTvAlerts.length,
    ledgerSignalsStored: signalLedger.length,
    telegramConfigured: Boolean(TELEGRAM_BOT_TOKEN && TELEGRAM_CHAT_ID),
    hasSpotCache: Boolean(lastGoodSpotGold),
  });
});

// =========================================================================
// TRADINGVIEW / ENGINE WEBHOOK ENDPOINT
// =========================================================================
app.post("/api/tv-webhook", async (req, res) => {
  const secret = req.headers["x-tv-secret"] || req.body?.secret;
  if (process.env.TV_WEBHOOK_SECRET && secret !== process.env.TV_WEBHOOK_SECRET) {
    return res.status(401).json({ ok: false, error: "Unauthorized webhook secret" });
  }

  const body = req.body || {};
  const price = Number(body.price ?? body.close);
  if (!Number.isFinite(price) || price <= 0) {
    return res.status(400).json({ ok: false, error: "Missing or invalid price" });
  }

  const symbol = String(body.symbol || "XAUUSD").toUpperCase();
  const timeframe = String(body.timeframe || "15m");
  const side = String(body.side || "ALERT").toUpperCase();
  const event = String(body.event || "TV_WEBHOOK_SIGNAL");

  const nowMs = Date.now();
  const duplicate = recentTvAlerts.find((a) => {
    const prevMs = Date.parse(a.receivedAt || "");
    return (
      a.symbol === symbol &&
      a.timeframe === timeframe &&
      a.side === side &&
      a.event === event &&
      Number.isFinite(prevMs) &&
      nowMs - prevMs < DEDUP_WINDOW_MS
    );
  });

  if (duplicate) {
    return res.status(200).json({ ok: true, deduplicated: true, id: duplicate.id });
  }

  const slVal = body.sl !== undefined && body.sl !== null && body.sl !== "" && Number.isFinite(Number(body.sl)) ? Number(body.sl) : null;
  const tpVal = body.tp !== undefined && body.tp !== null && body.tp !== "" && Number.isFinite(Number(body.tp)) ? Number(body.tp) : null;

  const quality = computeSignalQuality({
    ...body,
    symbol,
    timeframe,
    side,
    event,
    price,
    sl: slVal,
    tp: tpVal,
  });

  const item = {
    id: `TV-${nowMs}-${Math.floor(Math.random() * 900 + 100)}`,
    receivedAt: new Date(nowMs).toISOString(),
    symbol,
    timeframe,
    side,
    event,
    price,
    zoneLow: body.zoneLow !== undefined ? Number(body.zoneLow) : price,
    zoneHigh: body.zoneHigh !== undefined ? Number(body.zoneHigh) : price,
    preBuffer: body.preBuffer !== undefined ? Number(body.preBuffer) : 0,
    sl: slVal,
    tp: tpVal,
    rr: quality.rr,
    session: quality.session,
    recommendedLot: quality.recommendedLot,
    qualityScore: quality.score,
    qualityGrade: quality.grade,
    qualityReasons: quality.reasons,
    outcome: null,
    pnlPct: null,
    telegramNotifiedAt: null,
    note: String(body.note || ""),
  };

  recentTvAlerts.unshift(item);
  if (recentTvAlerts.length > MAX_ALERTS) recentTvAlerts.pop();

  const livePrice = typeof lastGoodSpotGold?.price === "number" ? lastGoodSpotGold.price : price;
  await dispatchTelegramAlertOnce(item, livePrice);
  writeJsonArray(ALERTS_FILE, recentTvAlerts, MAX_ALERTS);

  res.status(200).json({ ok: true, id: item.id, quality, telegramSent: Boolean(item.telegramNotifiedAt) });
});

app.get("/api/tv-alerts", (req, res) => {
  const symbol = req.query.symbol ? String(req.query.symbol).toUpperCase() : null;
  const minScore = req.query.minScore ? Number(req.query.minScore) : 0;
  const filtered = recentTvAlerts.filter((a) => {
    const symOk = !symbol || a.symbol === symbol;
    const scoreOk = !Number.isFinite(minScore) || (a.qualityScore || 0) >= minScore;
    return symOk && scoreOk;
  });
  res.json({
    ok: true,
    totalStored: recentTvAlerts.length,
    alerts: filtered.slice(0, 50),
  });
});

app.post("/api/tv-alerts/:id/outcome", (req, res) => {
  const { id } = req.params;
  const outcome = String(req.body?.outcome || "").toUpperCase();
  if (!["WIN", "LOSS", "BE"].includes(outcome)) {
    return res.status(400).json({ ok: false, error: "Outcome must be WIN, LOSS, or BE" });
  }

  const target = recentTvAlerts.find((a) => a.id === id);
  if (!target) {
    return res.status(404).json({ ok: false, error: "Alert ID not found" });
  }

  target.outcome = outcome;
  if (req.body?.pnlPct !== undefined && Number.isFinite(Number(req.body.pnlPct))) {
    target.pnlPct = Number(req.body.pnlPct);
  }
  target.closedAt = new Date().toISOString();
  writeJsonArray(ALERTS_FILE, recentTvAlerts, MAX_ALERTS);

  res.json({ ok: true, alert: target });
});

// =========================================================================
// PERMANENT SIGNAL LEDGER SYNC ENDPOINT (FOR FRONTEND ENGINE)
// =========================================================================
app.get("/api/signals", (req, res) => {
  const symbol = req.query.symbol ? String(req.query.symbol).toUpperCase() : null;
  const items = symbol ? signalLedger.filter((s) => s.symbol === symbol) : signalLedger;
  res.json({ ok: true, total: items.length, signals: items.slice(0, 100) });
});

app.post("/api/signals", async (req, res) => {
  const rec = req.body;
  if (!rec || !rec.auraId || !rec.symbol) {
    return res.status(400).json({ ok: false, error: "Invalid signal record (missing auraId or symbol)" });
  }

  const existingIdx = signalLedger.findIndex((s) => s.auraId === rec.auraId);
  if (existingIdx >= 0) {
    signalLedger[existingIdx] = { ...signalLedger[existingIdx], ...rec, updatedAt: new Date().toISOString() };
  } else {
    signalLedger.unshift({ ...rec, syncedAt: new Date().toISOString() });
    if (signalLedger.length > MAX_LEDGER) signalLedger.pop();

    await dispatchTelegramAlertOnce(
      {
        symbol: rec.symbol,
        timeframe: rec.timeframe || "M1",
        side: rec.dir,
        event: rec.setupName || "AURA_CONFIRMED",
        price: rec.entry,
        sl: rec.sl,
        tp: rec.tp,
        rr: rec.rr,
        qualityScore: rec.score100 || 80,
        qualityGrade: (rec.score100 || 80) >= 80 ? "A+ HIGH CONVICTION" : "B QUALIFIED",
        session: getSessionInfo().session,
        note: rec.notesKh || "",
      },
      rec.entry
    );
  }

  writeJsonArray(LEDGER_FILE, signalLedger, MAX_LEDGER);
  res.json({ ok: true, auraId: rec.auraId, totalStored: signalLedger.length });
});

// =========================================================================
// PERFORMANCE & SESSION ANALYTICS
// =========================================================================
app.get("/api/stats", (req, res) => {
  const symbolFilter = req.query.symbol ? String(req.query.symbol).toUpperCase() : null;
  const list = symbolFilter ? recentTvAlerts.filter((a) => a.symbol === symbolFilter) : recentTvAlerts;

  const bySession = {
    LONDON_NY_OVERLAP: { total: 0, wins: 0, losses: 0, winRate: null },
    LONDON: { total: 0, wins: 0, losses: 0, winRate: null },
    NEW_YORK: { total: 0, wins: 0, losses: 0, winRate: null },
    ASIAN_OFFPEAK: { total: 0, wins: 0, losses: 0, winRate: null },
  };

  const byGrade = { "A+ HIGH CONVICTION": 0, "B QUALIFIED": 0, "C WATCH": 0 };
  const bySymbol = {};
  let totalWins = 0;
  let totalLosses = 0;
  let scoreSum = 0;

  for (const a of list) {
    const sess = a.session || getSessionInfo(new Date(a.receivedAt || Date.now())).session;
    if (!bySession[sess]) bySession[sess] = { total: 0, wins: 0, losses: 0, winRate: null };
    bySession[sess].total++;

    if (a.outcome === "WIN") {
      totalWins++;
      bySession[sess].wins++;
    } else if (a.outcome === "LOSS") {
      totalLosses++;
      bySession[sess].losses++;
    }

    const grade = a.qualityGrade || "C WATCH";
    byGrade[grade] = (byGrade[grade] || 0) + 1;

    const sym = a.symbol || "UNKNOWN";
    bySymbol[sym] = (bySymbol[sym] || 0) + 1;
    scoreSum += Number(a.qualityScore || 0);
  }

  for (const key of Object.keys(bySession)) {
    const decided = bySession[key].wins + bySession[key].losses;
    bySession[key].winRate = decided > 0 ? Number(((bySession[key].wins / decided) * 100).toFixed(1)) : null;
  }

  const totalDecided = totalWins + totalLosses;
  res.json({
    ok: true,
    filter: symbolFilter || "ALL",
    totalAlerts: list.length,
    averageQualityScore: list.length > 0 ? Number((scoreSum / list.length).toFixed(1)) : 0,
    outcomes: {
      wins: totalWins,
      losses: totalLosses,
      pending: list.length - totalDecided,
      winRate: totalDecided > 0 ? Number(((totalWins / totalDecided) * 100).toFixed(1)) : null,
    },
    bySession,
    byGrade,
    bySymbol,
  });
});

const PORT = process.env.PORT || 3000;
app.listen(PORT, () => {
  console.log(`AURA TV Webhook, Spot Gold & Ledger Server v2.1 listening on port ${PORT}`);
});
Analyzing
