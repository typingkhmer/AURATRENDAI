
រូប PY
mt5_bridge
import os
import time
import threading
from datetime import datetime, timezone
from collections import defaultdict
from flask import Flask, request, jsonify
from flask_cors import CORS

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    mt5 = None
    MT5_AVAILABLE = False

app = Flask(__name__)

# Security: Restrict CORS & Optional API Token
ALLOWED_ORIGINS = os.getenv("AURA_ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5500,http://127.0.0.1:5500,https://typingkhmer.github.io,https://auratrendai.onrender.com").split(",")
CORS(app, resources={r"/api/*": {"origins": [o.strip() for o in ALLOWED_ORIGINS if o.strip()]}})

BRIDGE_API_TOKEN = os.getenv("MT5_BRIDGE_TOKEN", "").strip()
API_VERSION = "3.0.0-GTC-XAUUSD"
MAX_TICK_AGE_SEC = int(os.getenv("MAX_TICK_AGE_SEC", "15"))

mt5_lock = threading.Lock()
rate_limit_store = defaultdict(list)

TF_MAP = {
    "1m": (mt5.TIMEFRAME_M1 if MT5_AVAILABLE else 1, 60),
    "5m": (mt5.TIMEFRAME_M5 if MT5_AVAILABLE else 5, 300),
    "15m": (mt5.TIMEFRAME_M15 if MT5_AVAILABLE else 15, 900),
    "1H": (mt5.TIMEFRAME_H1 if MT5_AVAILABLE else 60, 3600),
    "4H": (mt5.TIMEFRAME_H4 if MT5_AVAILABLE else 240, 14400),
}

def check_rate_limit(ip: str, limit: int = 120, window: int = 60) -> bool:
    now = time.time()
    reqs = [t for t in rate_limit_store[ip] if now - t < window]
    if len(reqs) >= limit:
        rate_limit_store[ip] = reqs
        return False
    reqs.append(now)
    rate_limit_store[ip] = reqs
    return True

def verify_auth() -> bool:
    if not BRIDGE_API_TOKEN:
        return True
    auth_header = request.headers.get("Authorization", "")
    token_param = request.args.get("token", "")
    return auth_header == f"Bearer {BRIDGE_API_TOKEN}" or token_param == BRIDGE_API_TOKEN

def ensure_mt5_connected() -> tuple[bool, str]:
    if not MT5_AVAILABLE:
        return False, "MetaTrader5 Python package not installed"
    term_info = mt5.terminal_info()
    if term_info is not None and term_info.connected:
        return True, "CONNECTED"
    for attempt in range(3):
        if mt5.initialize():
            t_info = mt5.terminal_info()
            if t_info is not None and t_info.connected:
                return True, "RECONNECTED"
        time.sleep(0.4 * (attempt + 1))
    err = mt5.last_error()
    return False, f"MT5 terminal disconnected: {err}"

def resolve_gtc_gold_symbol() -> str | None:
    candidates = ["XAUUSD", "XAUUSDm", "XAUUSD.gtc", "XAUUSD.pro", "XAUUSD.raw", "GOLD"]
    for sym in candidates:
        info = mt5.symbol_info(sym)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(sym, True)
            return sym
    all_syms = mt5.symbols_get()
    if all_syms:
        for s in all_syms:
            if "XAUUSD" in s.name.upper():
                mt5.symbol_select(s.name, True)
                return s.name
    return None

def format_candles(rates, tf_sec: int, server_time_ms: int, digits: int):
    if rates is None or len(rates) == 0:
        return [], None
    out = []
    last_closed_time = None
    total = len(rates)
    for idx, r in enumerate(rates):
        open_ms = int(r["time"]) * 1000
        close_ms = open_ms + (tf_sec * 1000)
        # Strictly verify closed status against broker server time and bar index
        is_closed = (idx < total - 1) and (server_time_ms >= close_ms)
        if is_closed:
            last_closed_time = open_ms
        out.append({
            "time": open_ms,
            "openTime": open_ms,
            "closeTime": close_ms,
            "isClosed": is_closed,
            "open": round(float(r["open"]), digits),
            "high": round(float(r["high"]), digits),
            "low": round(float(r["low"]), digits),
            "close": round(float(r["close"]), digits),
            "volume": int(r["tick_volume"]),
            "spread": int(r["spread"])
        })
    return out, last_closed_time

@app.before_request
def security_guard():
    ip = request.remote_addr or "unknown"
    if not check_rate_limit(ip):
        return jsonify({"ok": False, "error": "RATE_LIMIT_EXCEEDED"}), 429
    if not verify_auth():
        return jsonify({"ok": False, "error": "UNAUTHORIZED"}), 401

@app.route("/health", methods=["GET"])
@app.route("/api/health", methods=["GET"])
def health():
    with mt5_lock:
        connected, status_msg = ensure_mt5_connected()
        sym = resolve_gtc_gold_symbol() if connected else None
        term = mt5.terminal_info() if connected else None
        return jsonify({
            "ok": connected and sym is not None,
            "apiVersion": API_VERSION,
            "mt5Connected": connected,
            "status": status_msg,
            "broker": term.company if term else None,
            "brokerSymbol": sym,
            "timestamp": int(time.time() * 1000)
        })

@app.route("/api/market", methods=["GET"])
@app.route("/market", methods=["GET"])
def get_market_data():
    req_symbol = request.args.get("symbol", "XAUUSD").upper()
    if req_symbol != "XAUUSD":
        return jsonify({
            "ok": False,
            "error": "ONLY_XAUUSD_SUPPORTED",
            "message": "AURA TREND AI is configured exclusively for GTC MT5 XAUUSD."
        }), 400

    with mt5_lock:
        connected, status_msg = ensure_mt5_connected()
        if not connected:
            return jsonify({"ok": False, "status": "DATA_UNAVAILABLE", "error": status_msg}), 503

        broker_symbol = resolve_gtc_gold_symbol()
        if not broker_symbol:
            return jsonify({"ok": False, "status": "SYMBOL_NOT_FOUND", "error": "XAUUSD not found in GTC MT5 Market Watch"}), 404

        sym_info = mt5.symbol_info(broker_symbol)
        tick = mt5.symbol_info_tick(broker_symbol)
        term = mt5.terminal_info()

        if sym_info is None or tick is None:
            return jsonify({"ok": False, "status": "DATA_UNAVAILABLE", "error": "Failed to read MT5 symbol info or tick"}), 503

        now_ms = int(time.time() * 1000)
        tick_time_ms = int(tick.time_msc) if getattr(tick, "time_msc", 0) > 0 else int(tick.time) * 1000
        tick_age_sec = round(max(0.0, (now_ms - tick_time_ms) / 1000.0), 2)

        digits = int(sym_info.digits)
        bid = round(float(tick.bid), digits)
        ask = round(float(tick.ask), digits)
        if bid <= 0 or ask <= 0 or ask < bid:
            return jsonify({"ok": False, "status": "INVALID_TICK", "error": "Invalid Bid/Ask values from MT5"}), 503

        spread = round(ask - bid, digits)
        spread_points = round(spread / float(sym_info.point), 1) if sym_info.point > 0 else 0
        mid_price = round((bid + ask) / 2.0, digits)

        # Fetch all 5 required timeframes in a single atomic response
        candles_obj = {}
        last_closed_map = {}
        gap_warnings = []

        for tf_key, (mt5_tf, tf_sec) in TF_MAP.items():
            rates = mt5.copy_rates_from_pos(broker_symbol, mt5_tf, 0, 220)
            formatted, last_closed_ts = format_candles(rates, tf_sec, tick_time_ms, digits)
            candles_obj[tf_key] = formatted
            last_closed_map[tf_key] = last_closed_ts
            if len(formatted) >= 2:
                diff_sec = (formatted[-1]["openTime"] - formatted[-2]["openTime"]) / 1000.0
                if diff_sec > tf_sec * 3 and tf_key in ("1m", "5m", "15m"):
                    gap_warnings.append(f"{tf_key} gap ({int(diff_sec)}s)")

        is_stale = tick_age_sec > MAX_TICK_AGE_SEC
        trade_mode = int(sym_info.trade_mode)
        trading_enabled = trade_mode != mt5.SYMBOL_TRADE_MODE_DISABLED

        return jsonify({
            "ok": True,
            "apiVersion": API_VERSION,
            "symbol": "XAUUSD",
            "brokerSymbol": broker_symbol,
            "broker": term.company if term else "GTC MT5",
            "status": "DATA_STALE" if is_stale else ("MARKET_CLOSED" if not trading_enabled else "LIVE"),
            "isStale": is_stale,
            "tradingEnabled": trading_enabled,
            "bid": bid,
            "ask": ask,
            "price": mid_price,
            "spread": spread,
            "spreadPoints": spread_points,
            "tickTime": tick_time_ms,
            "serverTime": tick_time_ms,
            "tickAgeSec": tick_age_sec,
            "lastClosedCandleTime": last_closed_map,
            "gapWarnings": gap_warnings,
            "tick": {
                "bid": bid,
                "ask": ask,
                "spread": spread,
                "spreadPoints": spread_points,
                "time": tick_time_ms,
                "ageSec": tick_age_sec
            },
            "specs": {
                "digits": digits,
                "point": float(sym_info.point),
                "tradeTickSize": float(sym_info.trade_tick_size),
                "tradeTickValue": float(sym_info.trade_tick_value),
                "contractSize": float(sym_info.trade_contract_size),
                "volumeMin": float(sym_info.volume_min),
                "volumeMax": float(sym_info.volume_max),
                "volumeStep": float(sym_info.volume_step),
                "stopsLevel": int(sym_info.trade_stops_level),
                "freezeLevel": int(sym_info.trade_freeze_level)
            },
            "candles": candles_obj
        })

if __name__ == "__main__":
    host = os.getenv("MT5_BRIDGE_HOST", "127.0.0.1")
    port = int(os.getenv("MT5_BRIDGE_PORT", "8765"))
    print(f"[AURA MT5 BRIDGE {API_VERSION}] Running on http://{host}:{port} (GTC XAUUSD ONLY)")
    app.run(host=host, port=port, debug=False, threaded=True)
