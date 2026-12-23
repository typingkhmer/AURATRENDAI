
import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    mt5 = None
    MT5_AVAILABLE = False


HOST = os.getenv("MT5_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.getenv("MT5_BRIDGE_PORT", "8765"))
DEFAULT_SYMBOL = os.getenv("MT5_SYMBOL", os.getenv("MT5_DEFAULT_SYMBOL", "XAUUSD")).strip()
DEFAULT_CANDLES = int(os.getenv("MT5_CANDLES_COUNT", "220"))
TERMINAL_PATH = os.getenv("MT5_TERMINAL_PATH", "").strip()

TIMEFRAMES = {
    "1m": ("M1", 60),
    "5m": ("M5", 300),
    "15m": ("M15", 900),
    "1H": ("H1", 3600),
    "4H": ("H4", 14400),
}
TF_ALIASES = {
    "M1": "1m", "1M": "1m", "1MIN": "1m",
    "M5": "5m", "5": "5m", "5MIN": "5m",
    "M15": "15m", "15": "15m", "15MIN": "15m",
    "H1": "1H", "1H": "1H", "60M": "1H",
    "H4": "4H", "4H": "4H", "240M": "4H",
}

LOCK = threading.RLock()
INITIALIZED = False


def normalize_timeframe(value):
    raw = str(value or "5m").strip()
    return TF_ALIASES.get(raw.upper(), raw if raw in TIMEFRAMES else "5m")


def mt5_timeframe_constant(label):
    names = {
        "1m": "TIMEFRAME_M1",
        "5m": "TIMEFRAME_M5",
        "15m": "TIMEFRAME_M15",
        "1H": "TIMEFRAME_H1",
        "4H": "TIMEFRAME_H4",
    }
    return getattr(mt5, names[label])


def resolve_symbol(requested):
    """Resolve only an exact symbol or one unambiguous gold match.

    Never select the first arbitrary symbol containing XAU/GOLD: some brokers
    expose multiple gold contracts (spot, futures, mini, or alternate suffixes).
    """
    wanted = (requested or DEFAULT_SYMBOL).strip() or "XAUUSD"

    # Explicit exact symbol always wins.
    info = mt5.symbol_info(wanted)
    if info is not None:
        if not info.visible and not mt5.symbol_select(wanted, True):
            return None
        return wanted

    is_gold = "XAU" in wanted.upper() or "GOLD" in wanted.upper()
    if not is_gold:
        return None

    all_symbols = mt5.symbols_get() or []
    matches = []
    for item in all_symbols:
        name = item.name
        upper = name.upper()
        if "XAU" in upper or "GOLD" in upper:
            matches.append(name)

    # If there is exactly one possible gold symbol, use it. If several exist,
    # stop and require MT5_SYMBOL to be set to the exact GTC Market Watch name.
    if len(matches) != 1:
        return None

    selected = matches[0]
    selected_info = mt5.symbol_info(selected)
    if selected_info is None:
        return None
    if not selected_info.visible and not mt5.symbol_select(selected, True):
        return None
    return selected


def ensure_connected(requested_symbol):
    global INITIALIZED

    if not MT5_AVAILABLE:
        return False, "MetaTrader5 Python package is missing. Install it with: py -m pip install MetaTrader5", None

    if INITIALIZED:
        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            mt5.shutdown()
            INITIALIZED = False

    if not INITIALIZED:
        ok = mt5.initialize(path=TERMINAL_PATH) if TERMINAL_PATH else mt5.initialize()
        if not ok:
            return False, f"MT5 initialize failed: {mt5.last_error()}", None
        INITIALIZED = True

    terminal = mt5.terminal_info()
    if terminal is None or not terminal.connected:
        return False, "MT5 terminal is not connected to the broker. Check MT5 connection.", None

    resolved = resolve_symbol(requested_symbol)
    if not resolved:
        wanted = (requested_symbol or DEFAULT_SYMBOL).strip()
        matches = []
        if "XAU" in wanted.upper() or "GOLD" in wanted.upper():
            matches = [item.name for item in (mt5.symbols_get() or [])
                       if "XAU" in item.name.upper() or "GOLD" in item.name.upper()]
        if len(matches) > 1:
            detail = ", ".join(matches[:20])
            message = (f"Multiple gold symbols found: {detail}. Set MT5_SYMBOL to the exact "
                       "GTC spot-gold symbol shown in Market Watch, then restart the bridge.")
        else:
            message = (f"Exact symbol '{wanted}' was not found. Open GTC MT5 Market Watch, "
                       "copy the exact spot-gold symbol (including suffix), set MT5_SYMBOL, "
                       "and restart the bridge.")
        return False, message, None

    return True, "", resolved


def candle_rows(symbol, timeframe, count):
    label = normalize_timeframe(timeframe)
    tf_name, seconds = TIMEFRAMES[label]
    rates = mt5.copy_rates_from_pos(symbol, mt5_timeframe_constant(label), 0, count)
    if rates is None:
        return [], f"MT5 candle request failed for {tf_name}: {mt5.last_error()}"

    rows = []
    for rate in sorted(rates, key=lambda item: int(item["time"])):
        open_seconds = int(rate["time"])
        rows.append({
            "time": open_seconds * 1000,
            "closeTime": (open_seconds + seconds) * 1000,
            "open": float(rate["open"]),
            "high": float(rate["high"]),
            "low": float(rate["low"]),
            "close": float(rate["close"]),
            "volume": float(rate["tick_volume"]),
            "tickVolume": int(rate["tick_volume"]),
            "spreadPoints": int(rate["spread"]),
            "isClosed": True,
        })

    # MT5 position 0 is the currently forming candle. Keep it, but mark it clearly.
    if rows:
        rows[-1]["isClosed"] = False

    return rows, None


def market_payload(requested_symbol=DEFAULT_SYMBOL, timeframe="5m", count=DEFAULT_CANDLES):
    label = normalize_timeframe(timeframe)
    safe_count = max(30, min(int(count), 1000))

    with LOCK:
        ok, error, broker_symbol = ensure_connected(requested_symbol)
        if not ok:
            return {"ok": False, "symbol": requested_symbol, "error": error}

        tick = mt5.symbol_info_tick(broker_symbol)
        info = mt5.symbol_info(broker_symbol)
        account = mt5.account_info()

        if tick is None or info is None:
            return {
                "ok": False,
                "symbol": requested_symbol,
                "mt5Symbol": broker_symbol,
                "error": f"Could not read MT5 symbol/tick data: {mt5.last_error()}",
            }

        bid = float(tick.bid)
        ask = float(tick.ask)
        if bid <= 0 or ask <= 0 or ask < bid:
            return {
                "ok": False,
                "symbol": requested_symbol,
                "mt5Symbol": broker_symbol,
                "error": "MT5 returned an invalid Bid/Ask quote. No synthetic price was substituted.",
            }

        candles, candle_error = candle_rows(broker_symbol, label, safe_count)
        if candle_error:
            return {
                "ok": False,
                "symbol": requested_symbol,
                "mt5Symbol": broker_symbol,
                "error": candle_error,
            }
        if len(candles) < 25:
            return {
                "ok": False,
                "symbol": requested_symbol,
                "mt5Symbol": broker_symbol,
                "error": f"Not enough {label} candles from MT5: received {len(candles)}, need at least 25.",
            }

        digits = int(info.digits)
        point = float(info.point) if info.point else 10 ** (-digits)
        spread = round(ask - bid, digits)
        tick_time_ms = int(tick.time_msc) if getattr(tick, "time_msc", 0) else int(tick.time) * 1000
        now_ms = int(time.time() * 1000)
        tick_age_ms = max(0, now_ms - tick_time_ms) if tick_time_ms else None

        # Return both formats: the array expected by AURA's JS fetcher and
        # the nested object for clients that need multiple timeframes.
        return {
            "ok": True,
            "symbol": "XAUUSD" if ("XAU" in broker_symbol.upper() or "GOLD" in broker_symbol.upper()) else broker_symbol,
            "mt5Symbol": broker_symbol,
            "broker": getattr(account, "server", None) if account else "MT5 Terminal",
            "timeframe": label,
            "count": len(candles),
            "bid": bid,
            "ask": ask,
            "mid": round((bid + ask) / 2, digits),
            "spread": spread,
            "spreadPoints": round(spread / point, 1) if point > 0 else 0,
            "digits": digits,
            "point": point,
            "tickTime": tick_time_ms,
            "tickAgeMs": tick_age_ms,
            "timestamp": now_ms,
            "utcTime": datetime.now(timezone.utc).isoformat(),
            "tick": {
                "bid": bid,
                "ask": ask,
                "last": float(getattr(tick, "last", 0.0) or 0.0),
                "time": tick_time_ms,
                "timestamp": tick_time_ms,
                "ageMs": tick_age_ms,
            },
            "candles": candles,
            "candlesByTf": {label: candles},
            "dataSource": "MetaTrader 5 terminal / connected broker",
        }


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "AURA-MT5-Bridge/4.0"

    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_json({"ok": True})

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)

        if parsed.path in ("/", "/health"):
            self.send_json({
                "ok": True,
                "service": "AURA TREND AI - MT5 Python Bridge v4",
                "status": "running",
                "mt5Available": MT5_AVAILABLE,
                "mt5Initialized": INITIALIZED,
                "defaultSymbol": DEFAULT_SYMBOL,
                "timeframes": list(TIMEFRAMES.keys()),
                "marketEndpoint": "/api/market?symbol=XAUUSD&tf=5m&count=220",
            })
            return

        # Support both routes so old and new AURA builds can connect.
        if parsed.path in ("/api/market", "/market"):
            symbol = query.get("symbol", [DEFAULT_SYMBOL])[0]
            timeframe = query.get("tf", query.get("timeframe", ["5m"]))[0]
            raw_count = query.get("count", [str(DEFAULT_CANDLES)])[0]
            try:
                count = int(raw_count)
            except (TypeError, ValueError):
                count = DEFAULT_CANDLES

            payload = market_payload(symbol, timeframe, count)
            self.send_json(payload, 200 if payload.get("ok") else 503)
            return

        self.send_json({"ok": False, "error": "Not found"}, 404)

    def log_message(self, fmt, *args):
        return


def main():
    global INITIALIZED
    print(f"AURA MT5 Bridge v4 starting at http://{HOST}:{PORT}")
    print(f"Configured symbol: {DEFAULT_SYMBOL}")

    if not MT5_AVAILABLE:
        print("ERROR: MetaTrader5 package is not installed.")
        print("Install with: py -m pip install MetaTrader5")
    else:
        with LOCK:
            ok, message, resolved = ensure_connected(DEFAULT_SYMBOL)
            if ok:
                print(f"Connected to MT5. Resolved broker symbol: {resolved}")
            else:
                print(f"MT5 connection notice: {message}")

    server = ThreadingHTTPServer((HOST, PORT), BridgeHandler)
    try:
        print("Health check: http://127.0.0.1:8765/health")
        print("Market data:  http://127.0.0.1:8765/api/market?symbol=XAUUSD&tf=5m")
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping AURA MT5 Bridge...")
    finally:
        server.server_close()
        with LOCK:
            if MT5_AVAILABLE and INITIALIZED:
                mt5.shutdown()
                INITIALIZED = False


if __name__ == "__main__":
    main()
