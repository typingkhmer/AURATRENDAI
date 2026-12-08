
import os
import time
from datetime import datetime, timezone
from flask import Flask, jsonify, request
from flask_cors import CORS
import requests

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    MT5_AVAILABLE = False

app = Flask(__name__)
CORS(app)

# ដាក់ TwelveData API Key របស់អ្នកនៅទីនេះ ឬកំណត់ qua ENV TWELVEDATA_API_KEY
TWELVE_DATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY", "YOUR_TWELVEDATA_API_KEY_HERE")

TF_MAP_MT5 = {
    "1m": mt5.TIMEFRAME_M1 if MT5_AVAILABLE else 1,
    "5m": mt5.TIMEFRAME_M5 if MT5_AVAILABLE else 5,
    "15m": mt5.TIMEFRAME_M15 if MT5_AVAILABLE else 15,
    "1H": mt5.TIMEFRAME_H1 if MT5_AVAILABLE else 60,
    "4H": mt5.TIMEFRAME_H4 if MT5_AVAILABLE else 240,
    "1D": mt5.TIMEFRAME_D1 if MT5_AVAILABLE else 1440,
}

TF_MAP_TWELVE = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "1H": "1h",
    "4H": "4h",
    "1D": "1day",
}

SYMBOL_MAP_TWELVE = {
    "XAUUSD": "XAU/USD",
    "BTCUSD": "BTC/USD",
    "EURUSD": "EUR/USD",
    "GBPUSD": "GBP/USD",
    "US30": "DJI",
}

def fetch_from_mt5(symbol: str, tf: str):
    if not MT5_AVAILABLE:
        return None
    if not mt5.initialize():
        return None
    mt5_symbol = symbol
    info = mt5.symbol_info(mt5_symbol)
    if info is None:
        return None
    if not info.visible:
        mt5.symbol_select(mt5_symbol, True)

    tick = mt5.symbol_info_tick(mt5_symbol)
    rates = mt5.copy_rates_from_pos(mt5_symbol, TF_MAP_MT5.get(tf, mt5.TIMEFRAME_M5), 0, 180)
    if rates is None or len(rates) == 0:
        return None

    candles = []
    for r in rates:
        candles.append({
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": float(r["tick_volume"]),
        })

    return {
        "ok": True,
        "broker": "MetaTrader 5",
        "symbol": symbol,
        "timeframe": tf,
        "tick": {
            "bid": float(tick.bid) if tick else candles[-1]["close"],
            "ask": float(tick.ask) if tick else candles[-1]["close"],
        },
        "candles": candles,
    }

def fetch_from_twelvedata(symbol: str, tf: str):
    if not TWELVE_DATA_API_KEY or TWELVE_DATA_API_KEY == "YOUR_TWELVEDATA_API_KEY_HERE":
        return None
    td_symbol = SYMBOL_MAP_TWELVE.get(symbol, symbol)
    interval = TF_MAP_TWELVE.get(tf, "5min")
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": td_symbol,
        "interval": interval,
        "outputsize": 180,
        "apikey": TWELVE_DATA_API_KEY,
    }
    resp = requests.get(url, params=params, timeout=8)
    data = resp.json()
    if not isinstance(data, dict) or data.get("status") == "error" or "values" not in data:
        return None

    values = list(reversed(data["values"]))
    candles = []
    for item in values:
        dt = datetime.strptime(item["datetime"], "%Y-%m-%d %H:%M:%S" if len(item["datetime"]) > 10 else "%Y-%m-%d")
        ts = int(dt.replace(tzinfo=timezone.utc).timestamp())
        candles.append({
            "time": ts,
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
            "volume": float(item.get("volume") or 0),
        })

    last_close = candles[-1]["close"]
    spread = 0.25 if symbol == "XAUUSD" else 0.00015
    return {
        "ok": True,
        "broker": "TwelveData Bridge",
        "symbol": symbol,
        "timeframe": tf,
        "tick": {
            "bid": round(last_close - spread / 2, 5),
            "ask": round(last_close + spread / 2, 5),
        },
        "candles": candles,
    }

@app.route("/api/market", methods=["GET"])
def api_market():
    symbol = request.args.get("symbol", "XAUUSD").upper()
    tf = request.args.get("tf", "5m")

    mt5_payload = fetch_from_mt5(symbol, tf)
    if mt5_payload:
        return jsonify(mt5_payload)

    td_payload = fetch_from_twelvedata(symbol, tf)
    if td_payload:
        return jsonify(td_payload)

    return jsonify({
        "ok": False,
        "error": "No MT5 tick/bars or TwelveData key available",
        "symbol": symbol,
        "timeframe": tf,
    }), 503

if __name__ == "__main__":
    print("AURA MT5 Bridge running at http://127.0.0.1:8765")
    app.run(host="127.0.0.1", port=8765, debug=False)
