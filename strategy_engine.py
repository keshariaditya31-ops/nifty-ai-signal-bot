import os
import json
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

def calculate_ema(closes, period):
    if len(closes) < period:
        return None
    multiplier = 2 / (period + 1)
    ema = sum(closes[:period]) / period
    for price in closes[period:]:
        ema = (price - ema) * multiplier + ema
    return round(ema, 2)

def calculate_rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)

def calculate_intraday_vwap_proxy(candles):
    last_date = candles[-1][0][:10]
    today_candles = [c for c in candles if c[0].startswith(last_date)]
    if not today_candles:
        return None
    typical_prices = [(c[2] + c[3] + c[4]) / 3 for c in today_candles]
    return round(sum(typical_prices) / len(typical_prices), 2)

def get_atm_strike(spot_price):
    return round(spot_price / 50) * 50

def evaluate_market(candles_5m, candles_15m, candles_1d, check_time=True):
    # Aakhiri completed candle lenge (agar market live hai toh -2 last closed candle hoti hai, warna -1)
    now = datetime.now()
    current_str = now.strftime("%Y-%m-%dT%H:%M")
    
    # Safe check: agar last candle abhi chal rahi hai toh usse pehle wali closed candle use karein
    if len(candles_5m) < 25 or len(candles_15m) < 25:
        return {"status": "NO_TRADE", "reason": "Insufficient candle history"}

    closed_5m = candles_5m[:-1] if now.minute % 5 != 0 and candles_5m[-1][0][:10] == now.strftime("%Y-%m-%d") else candles_5m
    closed_15m = candles_15m[:-1] if now.minute % 15 != 0 and candles_15m[-1][0][:10] == now.strftime("%Y-%m-%d") else candles_15m

    # Time Filter (9:30 AM to 3:00 PM)
    if check_time:
        current_hm = now.hour * 100 + now.minute
        if current_hm < 930 or current_hm > 1500:
            return {"status": "NO_TRADE", "reason": f"Outside safe trading hours ({now.strftime('%H:%M')})"}

    # Indicators calculate karein
    closes_5m = [c[4] for c in closed_5m]
    closes_15m = [c[4] for c in closed_15m]

    last_c = closed_5m[-1]  # [Timestamp, Open, High, Low, Close, Volume]
    prev_3_candles = closed_5m[-4:-1]

    spot = last_c[4]
    c_open, c_high, c_low = last_c[1], last_c[2], last_c[3]

    ema9_5m = calculate_ema(closes_5m, 9)
    ema21_5m = calculate_ema(closes_5m, 21)
    rsi_5m = calculate_rsi(closes_5m, 14)
    vwap_5m = calculate_intraday_vwap_proxy(closed_5m)

    ema9_15m = calculate_ema(closes_15m, 9)
    ema21_15m = calculate_ema(closes_15m, 21)
    rsi_15m = calculate_rsi(closes_15m, 14)

    # Previous Day High & Low
    today_str = now.strftime("%Y-%m-%d")
    prev_day = candles_1d[-2] if today_str in str(candles_1d[-1][0]) else candles_1d[-1]
    pdh, pdl = prev_day[2], prev_day[3]

    # Breakout / Breakdown levels (Pichli 3 candles ka High/Low)
    recent_high = max(c[2] for c in prev_3_candles)
    recent_low = min(c[3] for c in prev_3_candles)

    market_snapshot = {
        "timestamp": last_c[0][:16],
        "spot_price": spot,
        "pdh": pdh,
        "pdl": pdl,
        "5m": {"ema9": ema9_5m, "ema21": ema21_5m, "rsi14": rsi_5m, "vwap": vwap_5m},
        "15m": {"ema9": ema9_15m, "ema21": ema21_15m, "rsi14": rsi_15m},
        "recent_3_candle_high": recent_high,
        "recent_3_candle_low": recent_low
    }

    # --- BULLISH (CE) RULES CHECK ---
    bull_15m = (ema9_15m > ema21_15m) and (rsi_15m > 52)
    bull_5m_trend = (spot > vwap_5m) and (ema9_5m > ema21_5m)
    bull_breakout = (spot > recent_high) and (spot > c_open)
    bull_rsi = 55 <= rsi_5m <= 72
    bull_pdh_room = (spot > pdh) or ((pdh - spot) >= 25)

    if bull_15m and bull_5m_trend and bull_breakout and bull_rsi and bull_pdh_room:
        raw_sl = spot - c_low
        sl_points = max(20.0, min(40.0, round(raw_sl, 2)))
        sl_level = round(spot - sl_points, 2)
        t1_level = round(spot + (sl_points * 1.5), 2)
        t2_level = round(spot + (sl_points * 2.5), 2)
        strike = f"NIFTY {get_atm_strike(spot)} CE"

        return {
            "status": "POTENTIAL_SETUP",
            "direction": "CE (Bullish)",
            "suggested_strike": strike,
            "entry_spot": spot,
            "stop_loss_spot": sl_level,
            "target_1_spot": t1_level,
            "target_2_spot": t2_level,
            "risk_points": sl_points,
            "risk_reward": "1:1.5 / 1:2.5",
            "conditions_met": [
                "15m Trend Bullish (EMA9 > EMA21 & RSI > 52)",
                "5m Price above VWAP & EMA9 > EMA21",
                f"5m Breakout above {recent_high}",
                f"Healthy Momentum (RSI {rsi_5m})"
            ],
            "market_snapshot": market_snapshot
        }

    # --- BEARISH (PE) RULES CHECK ---
    bear_15m = (ema9_15m < ema21_15m) and (rsi_15m < 48)
    bear_5m_trend = (spot < vwap_5m) and (ema9_5m < ema21_5m)
    bear_breakdown = (spot < recent_low) and (spot < c_open)
    bear_rsi = 28 <= rsi_5m <= 45
    bear_pdl_room = (spot < pdl) or ((spot - pdl) >= 25)

    if bear_15m and bear_5m_trend and bear_breakdown and bear_rsi and bear_pdl_room:
        raw_sl = c_high - spot
        sl_points = max(20.0, min(40.0, round(raw_sl, 2)))
        sl_level = round(spot + sl_points, 2)
        t1_level = round(spot - (sl_points * 1.5), 2)
        t2_level = round(spot - (sl_points * 2.5), 2)
        strike = f"NIFTY {get_atm_strike(spot)} PE"

        return {
            "status": "POTENTIAL_SETUP",
            "direction": "PE (Bearish)",
            "suggested_strike": strike,
            "entry_spot": spot,
            "stop_loss_spot": sl_level,
            "target_1_spot": t1_level,
            "target_2_spot": t2_level,
            "risk_points": sl_points,
            "risk_reward": "1:1.5 / 1:2.5",
            "conditions_met": [
                "15m Trend Bearish (EMA9 < EMA21 & RSI < 48)",
                "5m Price below VWAP & EMA9 < EMA21",
                f"5m Breakdown below {recent_low}",
                f"Healthy Bearish Momentum (RSI {rsi_5m})"
            ],
            "market_snapshot": market_snapshot
        }

    # --- NO TRADE REASONS ---
    reasons = []
    if not (bull_15m or bear_15m):
        reasons.append(f"15m Trend unclear/sideways (RSI15m: {rsi_15m})")
    if not (bull_breakout or bear_breakdown):
        reasons.append("No confirmed 5m breakout/breakdown")
    if not (bull_rsi or bear_rsi):
        reasons.append(f"5m RSI out of entry zone ({rsi_5m})")

    return {
        "status": "NO_TRADE",
        "reason": " | ".join(reasons) if reasons else "Conflicting indicators",
        "market_snapshot": market_snapshot
    }

if __name__ == "__main__":
    print("Running Strategy Engine Check...")
    smartApi = connect_angel()
    c5 = fetch_candles(smartApi, "FIVE_MINUTE", days_back=5)
    c15 = fetch_candles(smartApi, "FIFTEEN_MINUTE", days_back=7)
    c1d = fetch_candles(smartApi, "ONE_DAY", days_back=7)

    # Test ke liye check_time=False rakha hai taaki kisi bhi waqt output dekh sakein
    result = evaluate_market(c5, c15, c1d, check_time=False)
    print(json.dumps(result, indent=2))