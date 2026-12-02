import os
import pyotp
from datetime import datetime, timedelta
from dotenv import load_dotenv
from SmartApi import SmartConnect

load_dotenv()

api_key = os.getenv("ANGEL_API_KEY")
client_id = os.getenv("ANGEL_CLIENT_ID")
mpin = os.getenv("ANGEL_MPIN")
totp_secret = os.getenv("ANGEL_TOTP_SECRET", "").strip().replace(" ", "")

def connect_angel():
    smartApi = SmartConnect(api_key=api_key)
    totp = pyotp.TOTP(totp_secret).now()
    data = smartApi.generateSession(client_id, mpin, totp)
    if not data.get("status"):
        raise Exception(f"Login Failed: {data}")
    return smartApi

def fetch_candles(smartApi, interval, days_back=5):
    to_date = datetime.now()
    from_date = to_date - timedelta(days=days_back)
    params = {
        "exchange": "NSE",
        "symboltoken": "99926000",  # NIFTY 50 Index Token
        "interval": interval,
        "fromdate": from_date.strftime("%Y-%m-%d 09:15"),
        "todate": to_date.strftime("%Y-%m-%d %H:%M")
    }
    response = smartApi.getCandleData(params)
    if response.get("status") and response.get("data"):
        return response["data"]
    return []

# 1. Pure Python EMA Calculation (Exact TradingView formula)
def calculate_ema(closes, period):
    if len(closes) < period:
        return None
    multiplier = 2 / (period + 1)
    ema = sum(closes[:period]) / period  # Pehla value SMA hota hai
    for price in closes[period:]:
        ema = (price - ema) * multiplier + ema
    return round(ema, 2)

# 2. Pure Python RSI 14 Calculation (Wilder's Smoothing - Exact Chart Match)
def calculate_rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains = []
    losses = []
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    return round(rsi, 2)

# 3. Intraday Anchored Typical Price (Spot VWAP Proxy)
def calculate_intraday_vwap_proxy(candles):
    # Aakhiri trading din ke candles filter karein
    last_date = candles[-1][0][:10]
    today_candles = [c for c in candles if c[0].startswith(last_date)]
    if not today_candles:
        return None
    typical_prices = [(c[2] + c[3] + c[4]) / 3 for c in today_candles]
    return round(sum(typical_prices) / len(typical_prices), 2)

if __name__ == "__main__":
    print("Connecting to Angel One...")
    smartApi = connect_angel()

    candles_5m = fetch_candles(smartApi, "FIVE_MINUTE", days_back=5)
    candles_15m = fetch_candles(smartApi, "FIFTEEN_MINUTE", days_back=7)

    if candles_5m and candles_15m:
        closes_5m = [c[4] for c in candles_5m]
        closes_15m = [c[4] for c in candles_15m]

        spot_price = closes_5m[-1]
        ema9_5m = calculate_ema(closes_5m, 9)
        ema21_5m = calculate_ema(closes_5m, 21)
        rsi_5m = calculate_rsi(closes_5m, 14)
        vwap_5m = calculate_intraday_vwap_proxy(candles_5m)

        ema9_15m = calculate_ema(closes_15m, 9)
        ema21_15m = calculate_ema(closes_15m, 21)
        rsi_15m = calculate_rsi(closes_15m, 14)

        print("\n=== NIFTY 50 LIVE INDICATORS ===")
        print(f"Last Candle Time : {candles_5m[-1][0][:16]}")
        print(f"NIFTY Close      : {spot_price}")
        print(f"\n--- 5-Minute Timeframe ---")
        print(f"EMA 9            : {ema9_5m}")
        print(f"EMA 21           : {ema21_5m}")
        print(f"RSI 14           : {rsi_5m}")
        print(f"Intraday VWAP    : {vwap_5m}")
        print(f"\n--- 15-Minute Timeframe (Trend) ---")
        print(f"EMA 9 (15m)      : {ema9_15m}")
        print(f"EMA 21 (15m)     : {ema21_15m}")
        print(f"RSI 14 (15m)     : {rsi_15m}")
    else:
        print("Candles fetch nahi ho paye.")