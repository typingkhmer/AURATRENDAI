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
    MT5_AVAILABLE = False

HOST = os.getenv("MT5_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.getenv("MT5_BRIDGE_PORT", "8765"))
DEFAULT_SYMBOL = os.getenv("MT5_DEFAULT_SYMBOL", "XAUUSD")
DEFAULT_CANDLES = int(os.getenv("MT5_CANDLES_COUNT", "220"))
MT5_TERMINAL_PATH = os.getenv("MT5_TERMINAL_PATH", "").strip()

TIMEFRAME_SECONDS = {
    "1m": 60,
    "5m": 5 * 60,
    "15m": 15 * 60,
    "1H": 60 * 60,
    "4H": 4 * 60 * 60,
}

TIMEFRAME_MAP = {
    "1m": mt5.TIMEFRAME_M1 if MT5_AVAILABLE else 1,
    "5m": mt5.TIMEFRAME_M5 if MT5_AVAILABLE else 5,
    "15m": mt5.TIMEFRAME_M15 if MT5_AVAILABLE else 15,
    "1H": mt5.TIMEFRAME_H1 if MT5_AVAILABLE else 60,
    "4H": mt5.TIMEFRAME_H4 if MT5_AVAILABLE else 240,
}

MT5_LOCK = threading.Lock()
MT5_INITIALIZED = False


def resolve_broker_symbol(requested_symbol: str) -> str | None:
    clean = (requested_symbol or DEFAULT_SYMBOL).strip()
    upper = clean.upper()

    candidates = [clean, upper]
    if "XAU" in upper or "GOLD" in upper:
        candidates.extend([
            "XAUUSD", "XAUUSDm", "XAUUSD.pro", "XAUUSD.raw", "XAUUSD.ecn",
            "GOLD", "GOLDm", "GOLD.pro", "GOLD#"
        ])

    seen = set()
    for sym in candidates:
        if not sym or sym in seen:
            continue
        seen.add(sym)
        info = mt5.symbol_info(sym)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(sym, True)
            return sym

    all_syms = mt5.symbols_get()
    if all_syms:
        if "XAU" in upper or "GOLD" in upper:
            for s in all_syms:
                name_u = s.name.upper()
                if name_u.startswith("XAUUSD") or name_u.startswith("GOLD"):
                    if not s.visible:
                        mt5.symbol_select(s.name, True)
                    return s.name
        for s in all_syms:
            if upper in s.name.upper():
                if not s.visible:
                    mt5.symbol_select(s.name, True)
                return s.name
    return None


def ensure_mt5_connected(symbol: str = DEFAULT_SYMBOL) -> tuple[bool, str, str]:
    global MT5_INITIALIZED

    if not MT5_AVAILABLE:
        return False, "MetaTrader5 package not installed. Run: pip install MetaTrader5", symbol

    if MT5_INITIALIZED:
        term = mt5.terminal_info()
        if term is None or not term.connected:
            mt5.shutdown()
            MT5_INITIALIZED = False

    if not MT5_INITIALIZED:
        init_ok = mt5.initialize(path=MT5_TERMINAL_PATH) if MT5_TERMINAL_PATH else mt5.initialize()
        if not init_ok:
            err = mt5.last_error()
            return False, f"MT5 initialize failed: {err}", symbol
        MT5_INITIALIZED = True

    resolved = resolve_broker_symbol(symbol)
    if not resolved:
        return False, f"Symbol '{symbol}' not found in MT5 terminal", symbol

    return True, "", resolved


def get_mt5_payload(symbol: str = DEFAULT_SYMBOL, count: int = DEFAULT_CANDLES) -> dict:
    clean_symbol = (symbol or DEFAULT_SYMBOL).strip().upper()
    safe_count = max(20, min(int(count), 1000))

    with MT5_LOCK:
        ok, err_msg, broker_symbol = ensure_mt5_connected(clean_symbol)
        if not ok:
            return {"ok": False, "error": err_msg, "symbol": clean_symbol}

        tick = mt5.symbol_info_tick(broker_symbol)
        sym_info = mt5.symbol_info(broker_symbol)
        acc_info = mt5.account_info()

        if tick is None or sym_info is None or tick.bid <= 0 or tick.ask <= 0:
            err = mt5.last_error()
            return {
                "ok": False,
                "error": f"Failed to read live tick for {broker_symbol}: {err}",
                "symbol": clean_symbol,
            }

        candles_by_tf = {}
        for tf_label, tf_const in TIMEFRAME_MAP.items():
            tf_sec = TIMEFRAME_SECONDS[tf_label]
            rates = mt5.copy_rates_from_pos(broker_symbol, tf_const, 0, safe_count)
            if rates is not None and len(rates) > 0:
                candles_by_tf[tf_label] = [
                    {
                        "time": int(r["time"]) * 1000,
                        "closeTime": (int(r["time"]) + tf_sec) * 1000,
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                        "volume": float(r["tick_volume"]),
                        "isClosed": True,
                    }
                    for r in rates
                ]
                candles_by_tf[tf_label][-1]["isClosed"] = False
            else:
                candles_by_tf[tf_label] = []

        digits = int(sym_info.digits)
        point = float(sym_info.point) if sym_info.point else (10 ** -digits)
        bid_val = round(float(tick.bid), digits)
        ask_val = round(float(tick.ask), digits)
        mid_val = round((bid_val + ask_val) / 2, digits)
        last_val = round(float(tick.last), digits) if getattr(tick, "last", 0) and float(tick.last) > 0 else mid_val
        spread_val = round(ask_val - bid_val, digits)
        spread_points = round(spread_val / point, 1) if point > 0 else 0
        now_ms = int(time.time() * 1000)
        tick_time_ms = int(tick.time_msc) if getattr(tick, "time_msc", 0) else int(tick.time) * 1000

        normalized_symbol = "XAUUSD" if ("XAU" in broker_symbol.upper() or "GOLD" in broker_symbol.upper()) else broker_symbol

        return {
            "ok": True,
            "source": "MT5_REAL",
            "symbol": normalized_symbol,
            "mt5Symbol": broker_symbol,
            "broker": getattr(acc_info, "server", "MT5 Terminal") if acc_info else "MT5 Terminal",
            "login": getattr(acc_info, "login", None) if acc_info else None,
            "bid": bid_val,
            "ask": ask_val,
            "mid": mid_val,
            "price": mid_val,
            "last": last_val,
            "spread": spread_val,
            "spreadPoints": spread_points,
            "digits": digits,
            "tickTime": tick_time_ms,
            "timestamp": now_ms,
            "utcTime": datetime.now(timezone.utc).isoformat(),
            "candles": candles_by_tf,
        }


class AuraBridgeHandler(BaseHTTPRequestHandler):
    def _send_json(self, payload: dict, status_code: int = 200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send_json({"ok": True}, 200)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path in ("/market", "/api/market"):
            sym = query.get("symbol", [DEFAULT_SYMBOL])[0]
            raw_count = query.get("count", query.get("limit", [str(DEFAULT_CANDLES)]))[0]
            try:
                count = int(raw_count)
            except ValueError:
                count = DEFAULT_CANDLES

            payload = get_mt5_payload(sym, count)
            self._send_json(payload, 200 if payload.get("ok") else 503)

        elif path in ("/", "/health", "/api/health"):
            self._send_json(
                {
                    "ok": True,
                    "service": "AURA TREND AI - MT5 Python Bridge v2",
                    "status": "running",
                    "mt5Available": MT5_AVAILABLE,
                    "mt5Initialized": MT5_INITIALIZED,
                    "timeframes": list(TIMEFRAME_MAP.keys()),
                    "endpoint": "/market?symbol=XAUUSD",
                },
                200,
            )
        else:
            self._send_json({"ok": False, "error": "Not found"}, 404)

    def log_message(self, format, *args):
        return


def main():
    global MT5_INITIALIZED
    print(f"Starting AURA TREND AI MT5 Bridge v2 on http://{HOST}:{PORT}/market ...")

    if MT5_AVAILABLE:
        with MT5_LOCK:
            ok, msg, resolved = ensure_mt5_connected(DEFAULT_SYMBOL)
            if ok:
                print(f"MT5 connected & symbol '{resolved}' ready.")
            else:
                print(f"MT5 warning on startup: {msg}")
    else:
        print("Warning: MetaTrader5 library is not installed.")

    server = ThreadingHTTPServer((HOST, PORT), AuraBridgeHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping MT5 Bridge...")
    finally:
        server.server_close()
        with MT5_LOCK:
            if MT5_AVAILABLE and MT5_INITIALIZED:
                mt5.shutdown()
                MT5_INITIALIZED = False


if __name__ == "__main__":
    main()
