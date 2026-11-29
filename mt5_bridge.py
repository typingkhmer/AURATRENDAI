
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    MT5_AVAILABLE = False

HOST = "127.0.0.1"
PORT = 8765
DEFAULT_SYMBOL = "XAUUSD"

TIMEFRAME_MAP = {
    "5m": mt5.TIMEFRAME_M5 if MT5_AVAILABLE else 5,
    "15m": mt5.TIMEFRAME_M15 if MT5_AVAILABLE else 15,
    "1H": mt5.TIMEFRAME_H1 if MT5_AVAILABLE else 60,
    "4H": mt5.TIMEFRAME_H4 if MT5_AVAILABLE else 240,
}


def init_mt5(symbol: str = DEFAULT_SYMBOL) -> bool:
    if not MT5_AVAILABLE:
        return False
    if not mt5.initialize():
        return False
    info = mt5.symbol_info(symbol)
    if info is None:
        return False
    if not info.visible:
        mt5.symbol_select(symbol, True)
    return True


def get_mt5_payload(symbol: str = DEFAULT_SYMBOL) -> dict:
    if not MT5_AVAILABLE:
        return {
            "ok": False,
            "error": "MetaTrader5 package not installed. Run: pip install MetaTrader5"
        }
    if not init_mt5(symbol):
        return {
            "ok": False,
            "error": f"MT5 not initialized or symbol {symbol} not found in Market Watch"
        }

    tick = mt5.symbol_info_tick(symbol)
    sym_info = mt5.symbol_info(symbol)
    if tick is None or sym_info is None:
        return {"ok": False, "error": "Failed to read live tick from MT5"}

    candles_by_tf = {}
    for tf_label, tf_const in TIMEFRAME_MAP.items():
        rates = mt5.copy_rates_from_pos(symbol, tf_const, 0, 180)
        if rates is not None and len(rates) > 0:
            candles_by_tf[tf_label] = [
                {
                    "time": int(r["time"]) * 1000,
                    "closeTime": int(r["time"]) * 1000 + 60000,
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": float(r["tick_volume"]),
                }
                for r in rates
            ]

    return {
        "ok": True,
        "symbol": "XAUUSD",
        "mt5Symbol": symbol,
        "broker": getattr(mt5.account_info(), "server", "MT5 Terminal"),
        "bid": float(tick.bid),
        "ask": float(tick.ask),
        "spread": round(float(tick.ask - tick.bid), sym_info.digits),
        "digits": int(sym_info.digits),
        "timestamp": int(time.time() * 1000),
        "utcTime": datetime.now(timezone.utc).isoformat(),
        "candles": candles_by_tf,
    }


class AuraBridgeHandler(BaseHTTPRequestHandler):
    def _set_headers(self, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_OPTIONS(self):
        self._set_headers(200)

    def do_GET(self):
        if self.path.startswith("/market"):
            sym = DEFAULT_SYMBOL
            if "symbol=" in self.path:
                try:
                    sym = self.path.split("symbol=")[1].split("&")[0].strip() or DEFAULT_SYMBOL
                except Exception:
                    sym = DEFAULT_SYMBOL
            payload = get_mt5_payload(sym)
            self._set_headers(200)
            self.wfile.write(json.dumps(payload).encode("utf-8"))
        else:
            self._set_headers(200)
            self.wfile.write(json.dumps({
                "service": "AURA TREND AI - MT5 Python Bridge",
                "status": "running",
                "endpoint": "/market?symbol=XAUUSD"
            }).encode("utf-8"))

    def log_message(self, format, *args):
        return


def main():
    print(f"Starting AURA TREND AI MT5 Bridge on http://{HOST}:{PORT}/market ...")
    if MT5_AVAILABLE:
        init_mt5(DEFAULT_SYMBOL)
    server = ThreadingHTTPServer((HOST, PORT), AuraBridgeHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping MT5 Bridge...")
    finally:
        server.server_close()
        if MT5_AVAILABLE:
            mt5.shutdown()


if __name__ == "__main__":
    main()
