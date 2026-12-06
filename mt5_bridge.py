import os
import json
import time
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    mt5 = None
    MT5_AVAILABLE = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("aura-mt5-bridge")

app = FastAPI(title="AURA TREND AI - MetaTrader 5 Bridge", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

TIMEFRAME_MAP = {
    "M1": mt5.TIMEFRAME_M1 if MT5_AVAILABLE else 1,
    "M5": mt5.TIMEFRAME_M5 if MT5_AVAILABLE else 5,
    "M15": mt5.TIMEFRAME_M15 if MT5_AVAILABLE else 15,
    "M30": mt5.TIMEFRAME_M30 if MT5_AVAILABLE else 30,
    "H1": mt5.TIMEFRAME_H1 if MT5_AVAILABLE else 16385,
    "H4": mt5.TIMEFRAME_H4 if MT5_AVAILABLE else 16388,
    "D1": mt5.TIMEFRAME_D1 if MT5_AVAILABLE else 16408,
    "1min": mt5.TIMEFRAME_M1 if MT5_AVAILABLE else 1,
    "5min": mt5.TIMEFRAME_M5 if MT5_AVAILABLE else 5,
    "15min": mt5.TIMEFRAME_M15 if MT5_AVAILABLE else 15,
    "30min": mt5.TIMEFRAME_M30 if MT5_AVAILABLE else 30,
    "1h": mt5.TIMEFRAME_H1 if MT5_AVAILABLE else 16385,
    "4h": mt5.TIMEFRAME_H4 if MT5_AVAILABLE else 16388,
    "1day": mt5.TIMEFRAME_D1 if MT5_AVAILABLE else 16408,
}

CANONICAL_TF = {
    "M1": "M1", "1min": "M1",
    "M5": "M5", "5min": "M5",
    "M15": "M15", "15min": "M15",
    "M30": "M30", "30min": "M30",
    "H1": "H1", "1h": "H1",
    "H4": "H4", "4h": "H4",
    "D1": "D1", "1day": "D1",
}

SYMBOL_ALIASES = {
    "XAUUSD": ["XAUUSD", "XAUUSD.pro", "XAUUSDm", "GOLD", "XAU/USD"],
    "EURUSD": ["EURUSD", "EURUSD.pro", "EURUSDm", "EUR/USD"],
    "GBPUSD": ["GBPUSD", "GBPUSD.pro", "GBPUSDm", "GBP/USD"],
    "USDJPY": ["USDJPY", "USDJPY.pro", "USDJPYm", "USD/JPY"],
    "BTCUSD": ["BTCUSD", "BTCUSD.pro", "BTCUSDm", "BTC/USD"],
}

MT5_LOGIN = os.getenv("MT5_LOGIN")
MT5_PASSWORD = os.getenv("MT5_PASSWORD")
MT5_SERVER = os.getenv("MT5_SERVER")
MT5_PATH = os.getenv("MT5_PATH")
BRIDGE_PORT = int(os.getenv("MT5_BRIDGE_PORT", "8000"))
BRIDGE_HOST = os.getenv("MT5_BRIDGE_HOST", "0.0.0.0")


def ensure_mt5_connected() -> bool:
    if not MT5_AVAILABLE:
        return False

    term_info = mt5.terminal_info()
    if term_info is not None and term_info.connected:
        return True

    init_kwargs: Dict[str, Any] = {}
    if MT5_PATH:
        init_kwargs["path"] = MT5_PATH
    if MT5_LOGIN and MT5_PASSWORD and MT5_SERVER:
        init_kwargs["login"] = int(MT5_LOGIN)
        init_kwargs["password"] = MT5_PASSWORD
        init_kwargs["server"] = MT5_SERVER

    if not mt5.initialize(**init_kwargs):
        logger.warning("MT5 initialize failed: %s", mt5.last_error())
        return False

    term_info = mt5.terminal_info()
    return bool(term_info is not None)


def resolve_symbol(requested_symbol: str) -> Optional[str]:
    if not MT5_AVAILABLE or not ensure_mt5_connected():
        return None

    clean = requested_symbol.upper().replace("/", "").strip()
    candidates = [requested_symbol] + SYMBOL_ALIASES.get(clean, [clean])

    for cand in candidates:
        info = mt5.symbol_info(cand)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(cand, True)
            return cand

    all_symbols = mt5.symbols_get()
    if all_symbols:
        for s in all_symbols:
            name_upper = s.name.upper()
            if clean in name_upper:
                if not s.visible:
                    mt5.symbol_select(s.name, True)
                return s.name
    return None


def compute_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def compute_rsi_wilder(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta.clip(upper=0.0))

    avg_gain = pd.Series(np.nan, index=close.index, dtype=float)
    avg_loss = pd.Series(np.nan, index=close.index, dtype=float)

    if len(close) > period:
        first_gain = gain.iloc[1:period + 1].mean()
        first_loss = loss.iloc[1:period + 1].mean()
        avg_gain.iloc[period] = first_gain
        avg_loss.iloc[period] = first_loss

        for i in range(period + 1, len(close)):
            avg_gain.iloc[i] = (avg_gain.iloc[i - 1] * (period - 1) + gain.iloc[i]) / period
            avg_loss.iloc[i] = (avg_loss.iloc[i - 1] * (period - 1) + loss.iloc[i]) / period

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = np.where((avg_loss == 0.0) & (avg_gain > 0.0), 100.0, rsi)
    rsi = np.where((avg_gain == 0.0) & (avg_loss == 0.0), 50.0, rsi)
    return pd.Series(rsi, index=close.index, dtype=float)


def compute_macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> Dict[str, pd.Series]:
    ema_fast = compute_ema(close, fast)
    ema_slow = compute_ema(close, slow)
    macd_line = ema_fast - ema_slow
    signal_line = compute_ema(macd_line, signal)
    histogram = macd_line - signal_line
    return {
        "macd": macd_line,
        "signal": signal_line,
        "histogram": histogram,
    }


def compute_atr_wilder(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - prev_close).abs()
    tr3 = (df["low"] - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

    atr = pd.Series(np.nan, index=df.index, dtype=float)
    if len(df) > period:
        atr.iloc[period] = tr.iloc[1:period + 1].mean()
        for i in range(period + 1, len(df)):
            atr.iloc[i] = (atr.iloc[i - 1] * (period - 1) + tr.iloc[i]) / period
    return atr


def detect_structure_and_smc(df: pd.DataFrame, lookback: int = 5) -> Dict[str, Any]:
    if len(df) < max(30, lookback * 4):
        return {
            "bias": "NEUTRAL",
            "last_event": "NONE",
            "swing_high": None,
            "swing_low": None,
            "order_blocks": [],
            "fair_value_gaps": [],
        }

    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    opens = df["open"].to_numpy(dtype=float)

    swing_highs = []
    swing_lows = []

    for i in range(lookback, len(df) - lookback):
        win_h = highs[i - lookback:i + lookback + 1]
        win_l = lows[i - lookback:i + lookback + 1]
        if highs[i] == np.max(win_h):
            swing_highs.append((i, float(highs[i])))
        if lows[i] == np.min(win_l):
            swing_lows.append((i, float(lows[i])))

    last_sh = swing_highs[-1][1] if swing_highs else None
    last_sl = swing_lows[-1][1] if swing_lows else None
    prev_sh = swing_highs[-2][1] if len(swing_highs) >= 2 else last_sh
    prev_sl = swing_lows[-2][1] if len(swing_lows) >= 2 else last_sl

    last_close = float(closes[-1])
    prev_close = float(closes[-2])
    bias = "NEUTRAL"
    last_event = "RANGE"

    if last_sh is not None and last_sl is not None:
        if last_close > last_sh and prev_close <= last_sh:
            bias = "BULLISH"
            last_event = "BOS_BULLISH"
        elif last_close < last_sl and prev_close >= last_sl:
            bias = "BEARISH"
            last_event = "BOS_BEARISH"
        elif prev_sh is not None and last_sh > prev_sh and prev_sl is not None and last_sl > prev_sl:
            bias = "BULLISH"
            last_event = "UPTREND_STRUCTURE"
        elif prev_sh is not None and last_sh < prev_sh and prev_sl is not None and last_sl < prev_sl:
            bias = "BEARISH"
            last_event = "DOWNTREND_STRUCTURE"

    order_blocks: List[Dict[str, Any]] = []
    for i in range(max(1, len(df) - 25), len(df) - 2):
        # Bullish OB: bearish candle followed by strong bullish impulse
        if closes[i] < opens[i]:
            move_up = (closes[i + 1] - opens[i + 1]) + max(0.0, closes[i + 2] - opens[i + 2])
            if move_up > (opens[i] - closes[i]) * 1.5 and closes[i + 1] > highs[i]:
                order_blocks.append({
                    "type": "BULLISH_OB",
                    "low": float(lows[i]),
                    "high": float(highs[i]),
                    "mitigated": bool(np.min(lows[i + 1:]) < lows[i]),
                })
        # Bearish OB: bullish candle followed by strong bearish impulse
        if closes[i] > opens[i]:
            move_down = (opens[i + 1] - closes[i + 1]) + max(0.0, opens[i + 2] - closes[i + 2])
            if move_down > (closes[i] - opens[i]) * 1.5 and closes[i + 1] < lows[i]:
                order_blocks.append({
                    "type": "BEARISH_OB",
                    "low": float(lows[i]),
                    "high": float(highs[i]),
                    "mitigated": bool(np.max(highs[i + 1:]) > highs[i]),
                })

    fvgs: List[Dict[str, Any]] = []
    for i in range(max(2, len(df) - 20), len(df)):
        # Bullish FVG: candle[i-2].high < candle[i].low
        if lows[i] > highs[i - 2]:
            fvgs.append({
                "type": "BULLISH_FVG",
                "bottom": float(highs[i - 2]),
                "top": float(lows[i]),
                "filled": bool(i + 1 < len(df) and np.min(lows[i + 1:]) <= highs[i - 2]),
            })
        # Bearish FVG: candle[i-2].low > candle[i].high
        if highs[i] < lows[i - 2]:
            fvgs.append({
                "type": "BEARISH_FVG",
                "bottom": float(highs[i]),
                "top": float(lows[i - 2]),
                "filled": bool(i + 1 < len(df) and np.max(highs[i + 1:]) >= lows[i - 2]),
            })

    return {
        "bias": bias,
        "last_event": last_event,
        "swing_high": last_sh,
        "swing_low": last_sl,
        "order_blocks": order_blocks[-4:],
        "fair_value_gaps": fvgs[-4:],
    }


def fetch_closed_rates(mt5_symbol: str, tf_code: int, count: int = 300) -> pd.DataFrame:
    # Request count + 2 so we can drop the currently forming live bar [:-1]
    rates = mt5.copy_rates_from_pos(mt5_symbol, tf_code, 0, count + 2)
    if rates is None or len(rates) < 3:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to retrieve historical bars from MT5 for {mt5_symbol}: {mt5.last_error()}",
        )

    df = pd.DataFrame(rates)
    # Exclude the unclosed live candle at the end to prevent repainting/incomplete bar bias
    closed_df = df.iloc[:-1].tail(count).copy().reset_index(drop=True)
    closed_df["timestamp"] = pd.to_datetime(closed_df["time"], unit="s", utc=True).dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return closed_df


def build_market_payload(symbol_input: str, interval_input: str, limit: int = 200, closed_only: bool = True) -> Dict[str, Any]:
    if not ensure_mt5_connected():
        raise HTTPException(
            status_code=503,
            detail="MetaTrader 5 terminal is not connected. Verify MT5 desktop is running and logged in.",
        )

    tf_key = interval_input.strip()
    if tf_key not in TIMEFRAME_MAP:
        raise HTTPException(status_code=400, detail=f"Unsupported timeframe interval: {interval_input}")

    mt5_symbol = resolve_symbol(symbol_input)
    if not mt5_symbol:
        raise HTTPException(status_code=404, detail=f"Symbol not found in MT5 Market Watch: {symbol_input}")

    tf_code = TIMEFRAME_MAP[tf_key]
    canonical_tf = CANONICAL_TF[tf_key]
    safe_limit = max(60, min(int(limit), 1000))

    df = fetch_closed_rates(mt5_symbol, tf_code, count=safe_limit)
    tick = mt5.symbol_info_tick(mt5_symbol)
    sym_info = mt5.symbol_info(mt5_symbol)

    close_s = df["close"].astype(float)
    ema_20 = compute_ema(close_s, 20)
    ema_50 = compute_ema(close_s, 50)
    ema_200 = compute_ema(close_s, 200)
    rsi_14 = compute_rsi_wilder(close_s, 14)
    macd_data = compute_macd(close_s, 12, 26, 9)
    atr_14 = compute_atr_wilder(df, 14)
    smc = detect_structure_and_smc(df, lookback=5)

    candles: List[Dict[str, Any]] = []
    for idx, row in df.iterrows():
        candles.append({
            "time": int(row["time"]),
            "timestamp": row["timestamp"],
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": int(row["tick_volume"]) if "tick_volume" in row else int(row.get("real_volume", 0)),
            "closed": True,
            "ema20": round(float(ema_20.iloc[idx]), 5) if pd.notna(ema_20.iloc[idx]) else None,
            "ema50": round(float(ema_50.iloc[idx]), 5) if pd.notna(ema_50.iloc[idx]) else None,
            "ema200": round(float(ema_200.iloc[idx]), 5) if pd.notna(ema_200.iloc[idx]) else None,
            "rsi14": round(float(rsi_14.iloc[idx]), 2) if pd.notna(rsi_14.iloc[idx]) else None,
            "macd": round(float(macd_data["macd"].iloc[idx]), 5) if pd.notna(macd_data["macd"].iloc[idx]) else None,
            "macdSignal": round(float(macd_data["signal"].iloc[idx]), 5) if pd.notna(macd_data["signal"].iloc[idx]) else None,
            "macdHist": round(float(macd_data["histogram"].iloc[idx]), 5) if pd.notna(macd_data["histogram"].iloc[idx]) else None,
            "atr14": round(float(atr_14.iloc[idx]), 5) if pd.notna(atr_14.iloc[idx]) else None,
        })

    last_closed = candles[-1]
    latest_tick_price = None
    bid = None
    ask = None
    spread_points = None

    if tick is not None:
        bid = float(tick.bid)
        ask = float(tick.ask)
        latest_tick_price = round((bid + ask) / 2.0, 5)
        if sym_info is not None and sym_info.point:
            spread_points = round((ask - bid) / sym_info.point, 1)

    active_price = last_closed["close"] if closed_only or latest_tick_price is None else latest_tick_price

    indicators_latest = {
        "ema20": last_closed["ema20"],
        "ema50": last_closed["ema50"],
        "ema200": last_closed["ema200"],
        "rsi14": last_closed["rsi14"],
        "macd": last_closed["macd"],
        "macdSignal": last_closed["macdSignal"],
        "macdHist": last_closed["macdHist"],
        "atr14": last_closed["atr14"],
    }

    return {
        "ok": True,
        "source": "MT5_LIVE",
        "requestedSymbol": symbol_input.upper(),
        "symbol": mt5_symbol,
        "timeframe": canonical_tf,
        "interval": tf_key,
        "closedOnly": bool(closed_only),
        "lastClosedCandleTime": last_closed["timestamp"],
        "price": active_price,
        "closedPrice": last_closed["close"],
        "tickPrice": latest_tick_price,
        "bid": bid,
        "ask": ask,
        "spreadPoints": spread_points,
        "digits": int(sym_info.digits) if sym_info is not None else 2,
        "indicators": indicators_latest,
        "smc": smc,
        "candles": candles,
        "serverTimeUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@app.get("/health")
def health() -> Dict[str, Any]:
    connected = ensure_mt5_connected()
    term = mt5.terminal_info()._asdict() if (MT5_AVAILABLE and connected and mt5.terminal_info() is not None) else None
    acc = mt5.account_info()._asdict() if (MT5_AVAILABLE and connected and mt5.account_info() is not None) else None
    return {
        "ok": True,
        "service": "AURA TREND AI MT5 Bridge",
        "mt5Available": MT5_AVAILABLE,
        "mt5Connected": connected,
        "terminal": {
            "name": term.get("name"),
            "company": term.get("company"),
            "connected": term.get("connected"),
        } if term else None,
        "account": {
            "login": acc.get("login"),
            "server": acc.get("server"),
            "currency": acc.get("currency"),
        } if acc else None,
        "timestampUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@app.get("/api/market")
def api_market(
    symbol: str = Query("XAUUSD"),
    timeframe: Optional[str] = Query(None),
    interval: Optional[str] = Query(None),
    limit: int = Query(200),
    closed_only: bool = Query(True),
) -> Dict[str, Any]:
    chosen_tf = timeframe or interval or "H1"
    return build_market_payload(
        symbol_input=symbol,
        interval_input=chosen_tf,
        limit=limit,
        closed_only=closed_only,
    )


@app.get("/api/mtf")
def api_mtf(
    symbol: str = Query("XAUUSD"),
    timeframes: str = Query("M15,H1,H4"),
    limit: int = Query(150),
) -> Dict[str, Any]:
    tf_list = [t.strip() for t in timeframes.split(",") if t.strip()]
    results: Dict[str, Any] = {}
    for tf in tf_list:
        payload = build_market_payload(
            symbol_input=symbol,
            interval_input=tf,
            limit=limit,
            closed_only=True,
        )
        results[payload["timeframe"]] = {
            "symbol": payload["symbol"],
            "timeframe": payload["timeframe"],
            "lastClosedCandleTime": payload["lastClosedCandleTime"],
            "closedPrice": payload["closedPrice"],
            "indicators": payload["indicators"],
            "smc": payload["smc"],
        }
    return {
        "ok": True,
        "source": "MT5_LIVE",
        "symbol": symbol.upper(),
        "timeframes": results,
        "serverTimeUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


if __name__ == "__main__":
    logger.info("Starting AURA TREND AI MT5 Bridge on %s:%s", BRIDGE_HOST, BRIDGE_PORT)
    uvicorn.run("mt5_bridge:app", host=BRIDGE_HOST, port=BRIDGE_PORT, reload=False)
Analyzing
