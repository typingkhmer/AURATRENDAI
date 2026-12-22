from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import MetaTrader5 as mt5
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

HOST = os.getenv("MT5_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.getenv("MT5_BRIDGE_PORT", "8765"))
DEFAULT_SYMBOL = os.getenv("MT5_SYMBOL", "XAUUSD")
MT5_PATH = os.getenv("MT5_TERMINAL_PATH", "").strip()
MT5_LOGIN = os.getenv("MT5_LOGIN", "").strip()
MT5_PASSWORD = os.getenv("MT5_PASSWORD", "").strip()
MT5_SERVER = os.getenv("MT5_SERVER", "").strip()

TIMEFRAME_MAP: Dict[str, int] = {
    "M1": mt5.TIMEFRAME_M1,
    "1M": mt5.TIMEFRAME_M1,
    "1MIN": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "5M": mt5.TIMEFRAME_M5,
    "5MIN": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "15M": mt5.TIMEFRAME_M15,
    "15MIN": mt5.TIMEFRAME_M15,
    "H1": mt5.TIMEFRAME_H1,
    "1H": mt5.TIMEFRAME_H1,
    "60MIN": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "4H": mt5.TIMEFRAME_H4,
    "240MIN": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
    "1D": mt5.TIMEFRAME_D1,
}

app = FastAPI(title="AURA MT5 Bridge", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
)


def ensure_mt5_ready() -> None:
    terminal_info = mt5.terminal_info()
    if terminal_info is None:
        init_kwargs: Dict[str, Any] = {}
        if MT5_PATH:
            init_kwargs["path"] = MT5_PATH
        if MT5_LOGIN.isdigit() and MT5_PASSWORD and MT5_SERVER:
            init_kwargs["login"] = int(MT5_LOGIN)
            init_kwargs["password"] = MT5_PASSWORD
            init_kwargs["server"] = MT5_SERVER

        if not mt5.initialize(**init_kwargs):
            code, msg = mt5.last_error()
            raise HTTPException(
                status_code=503,
                detail=f"MT5 initialize failed ({code}): {msg}",
            )


def resolve_symbol(requested: Optional[str]) -> str:
    symbol = (requested or DEFAULT_SYMBOL).strip().upper()
    if symbol in {"PAXGUSDT", "PAXG/USDT"}:
        raise HTTPException(
            status_code=400,
            detail="PAXGUSDT fallback is disabled. Use MT5 XAUUSD.",
        )

    ensure_mt5_ready()
    info = mt5.symbol_info(symbol)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Symbol not found in MT5: {symbol}")

    if not info.visible:
        if not mt5.symbol_select(symbol, True):
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select symbol in Market Watch: {symbol}",
            )
    return symbol


def parse_timeframe(tf: str) -> tuple[str, int]:
    key = (tf or "M5").strip().upper()
    if key not in TIMEFRAME_MAP:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported timeframe '{tf}'. Use M1, M5, M15, H1, H4, or D1.",
        )
    normalized = "M1" if key in {"1M", "1MIN"} else (
        "M5" if key in {"5M", "5MIN"} else (
            "M15" if key in {"15M", "15MIN"} else (
                "H1" if key in {"1H", "60MIN"} else (
                    "H4" if key in {"4H", "240MIN"} else (
                        "D1" if key == "1D" else key
                    )
                )
            )
        )
    )
    return normalized, TIMEFRAME_MAP[key]


def build_tick_payload(symbol: str) -> Dict[str, Any]:
    tick = mt5.symbol_info_tick(symbol)
    info = mt5.symbol_info(symbol)
    if tick is None or info is None:
        raise HTTPException(status_code=503, detail=f"No live tick available for {symbol}")

    bid = float(tick.bid)
    ask = float(tick.ask)
    point = float(info.point) if info.point else 0.01
    spread_points = round((ask - bid) / point, 1) if point > 0 else 0.0
    spread_price = round(ask - bid, info.digits)
    tick_dt = datetime.fromtimestamp(int(tick.time), tz=timezone.utc)
    now_dt = datetime.now(timezone.utc)
    age_sec = max(0.0, round((now_dt - tick_dt).total_seconds(), 2))

    return {
        "source": "MT5_REAL",
        "symbol": symbol,
        "digits": int(info.digits),
        "point": point,
        "bid": bid,
        "ask": ask,
        "mid": round((bid + ask) / 2.0, info.digits),
        "spread_price": spread_price,
        "spread_points": spread_points,
        "tick_time_utc": tick_dt.isoformat(),
        "tick_time_unix": int(tick.time),
        "age_sec": age_sec,
        "stale": age_sec > 15.0,
        "server_time_utc": now_dt.isoformat(),
    }


@app.get("/health")
def health() -> Dict[str, Any]:
    ensure_mt5_ready()
    acc = mt5.account_info()
    term = mt5.terminal_info()
    return {
        "ok": True,
        "source": "MT5_REAL",
        "connected": bool(term and term.connected),
        "server": acc.server if acc else None,
        "login": acc.login if acc else None,
        "trade_allowed": bool(term and term.trade_allowed),
    }


@app.get("/quote")
def quote(symbol: str = Query(default=DEFAULT_SYMBOL)) -> Dict[str, Any]:
    resolved = resolve_symbol(symbol)
    return build_tick_payload(resolved)


@app.get("/candles")
def candles(
    symbol: str = Query(default=DEFAULT_SYMBOL),
    timeframe: str = Query(default="M5"),
    count: int = Query(default=300, ge=10, le=2000),
) -> Dict[str, Any]:
    resolved = resolve_symbol(symbol)
    tf_label, tf_code = parse_timeframe(timeframe)

    rates = mt5.copy_rates_from_pos(resolved, tf_code, 0, count)
    if rates is None or len(rates) == 0:
        code, msg = mt5.last_error()
        raise HTTPException(
            status_code=503,
            detail=f"Failed to fetch MT5 candles for {resolved} {tf_label} ({code}): {msg}",
        )

    tick_payload = build_tick_payload(resolved)
    rows: List[Dict[str, Any]] = []
    for r in rates:
        ts = int(r["time"])
        rows.append(
            {
                "time": ts,
                "time_utc": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
                "open": float(r["open"]),
                "high": float(r["high"]),
                "low": float(r["low"]),
                "close": float(r["close"]),
                "volume": int(r["tick_volume"]),
                "spread": int(r["spread"]),
            }
        )

    return {
        "source": "MT5_REAL",
        "symbol": resolved,
        "timeframe": tf_label,
        "count": len(rows),
        "quote": tick_payload,
        "candles": rows,
    }


@app.on_event("shutdown")
def on_shutdown() -> None:
    mt5.shutdown()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
