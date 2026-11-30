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
DEFAULT_CANDLES = int(os.getenv("MT5_CANDLES_COUNT", "180"))

TIMEFRAME_SECONDS = {
    "5m": 5 * 60,
    "15m": 15 * 60,
    "1H": 60 * 60,
    "4H": 4 * 60 * 60,
}

TIMEFRAME_MAP = {
    "5m": mt5.TIMEFRAME_M5 if MT5_AVAILABLE else 5,
    "15m": mt5.TIMEFRAME_M15 if MT5_AVAILABLE else 15,
    "1H": mt5.TIMEFRAME_H1 if MT5_AVAILABLE else 60,
    "4H": mt5.TIMEFRAME_H4 if MT5_AVAILABLE else 240,
}

MT5_LOCK = threading.Lock()
MT5_INITIALIZED = False


def init_mt5(symbol: str = DEFAULT_SYMBOL) -> tuple[bool, str]:
    global MT5_INITIALIZED

    if not MT5_AVAILABLE:
        return False, "MetaTrader5 package not installed. Run: pip install MetaTrader5"

    if not MT5_INITIALIZED:
        if not mt5.initialize():
            err = mt5.last_error()
            return False, f"MT5 initialize failed: {err}"
        MT5_INITIALIZED = True

    clean_symbol = (symbol or DEFAULT_SYMBOL).strip().upper()
    info = mt5.symbol_info(clean_symbol)
    if info is None:
        return False, f"Symbol '{clean_symbol}' not found in MT5"

    if not info.visible:
        if not mt5.symbol_select(clean_symbol, True):
            return False, f"Failed to select symbol '{clean_symbol}' in Market Watch"

    return True, ""


def get_mt5_payload(symbol: str = DEFAULT_SYMBOL, count: int = DEFAULT_CANDLES) -> dict:
    clean_symbol = (symbol or DEFAULT_SYMBOL).strip().upper()
    safe_count = max(10, min(int(count), 1000))

    with MT5_LOCK:
        ok, err_msg = init_mt5(clean_symbol)
        if not ok:
            return {"ok": False, "error": err_msg, "symbol": clean_symbol}

        tick = mt5.symbol_info_tick(clean_symbol)
        sym_info = mt5.symbol_info(clean_symbol)
        acc_info = mt5.account_info()

        if tick is None or sym_info is None:
            err = mt5.last_error()
            return {
                "ok": False,
                "error": f"Failed to read live tick/info for {clean_symbol}: {err}",
                "symbol": clean_symbol,
            }

        candles_by_tf = {}
        for tf_label, tf_const in TIMEFRAME_MAP.items():
            tf_sec = TIMEFRAME_SECONDS[tf_label]
            rates = mt5.copy_rates_from_pos(clean_symbol, tf_const, 0, safe_count)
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
                    }
                    for r in rates
                ]
            else:
                candles_by_tf[tf_label] = []

        digits = int(sym_info.digits)
        spread_val = round(float(tick.ask - tick.bid), digits)
        now_ms = int(time.time() * 1000)

        return {
            "ok": True,
            "symbol": "XAUUSD" if "XAU" in clean_symbol else clean_symbol,
            "mt5Symbol": clean_symbol,
            "broker": getattr(acc_info, "server", "MT5 Terminal") if acc_info else "MT5 Terminal",
            "login": getattr(acc_info, "login", None) if acc_info else None,
            "bid": float(tick.bid),
            "ask": float(tick.ask),
            "spread": spread_val,
            "digits": digits,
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

        if path == "/market":
            sym = query.get("symbol", [DEFAULT_SYMBOL])[0]
            raw_count = query.get("count", [str(DEFAULT_CANDLES)])[0]
            try:
                count = int(raw_count)
            except ValueError:
                count = DEFAULT_CANDLES

            payload = get_mt5_payload(sym, count)
            self._send_json(payload, 200 if payload.get("ok") else 503)

        elif path in ("/", "/health"):
            self._send_json(
                {
                    "ok": True,
                    "service": "AURA TREND AI - MT5 Python Bridge",
                    "status": "running",
                    "mt5Available": MT5_AVAILABLE,
                    "mt5Initialized": MT5_INITIALIZED,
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
    print(f"Starting AURA TREND AI MT5 Bridge on http://{HOST}:{PORT}/market ...")

    if MT5_AVAILABLE:
        with MT5_LOCK:
            ok, msg = init_mt5(DEFAULT_SYMBOL)
            if ok:
                print(f"MT5 connected & symbol {DEFAULT_SYMBOL} ready.")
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
