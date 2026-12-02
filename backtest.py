import os
import time
import pyotp
from datetime import datetime, timedelta
from dotenv import load_dotenv
from SmartApi import SmartConnect
from strategy_engine import calculate_ema, calculate_rsi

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

def fetch_historical_candles(smartApi, interval, days_back):
    time.sleep(1.5)  # Angel One rate limit se bachne ke liye 1.5 sec pause
    to_date = datetime.now()
    from_date = to_date - timedelta(days=days_back)
    params = {
        "exchange": "NSE",
        "symboltoken": "99926000",  # NIFTY 50 Index
        "interval": interval,
        "fromdate": from_date.strftime("%Y-%m-%d 09:15"),
        "todate": to_date.strftime("%Y-%m-%d %H:%M")
    }
    response = smartApi.getCandleData(params)
    if response.get("status") and response.get("data"):
        return response["data"]
    print(f"Warning fetching {interval}:", response)
    return []

def run_backtest(days=30):
    print(f"Fetching last {days} days of NIFTY 5m, 15m, and 1D data (with rate-limit delay)...")
    smartApi = connect_angel()
    
    c5 = fetch_historical_candles(smartApi, "FIVE_MINUTE", days_back=days)
    c15 = fetch_historical_candles(smartApi, "FIFTEEN_MINUTE", days_back=days + 5)
    c1d = fetch_historical_candles(smartApi, "ONE_DAY", days_back=days + 10)

    if not c5 or not c15 or not c1d:
        print("Data fetch failed!")
        return

    daily_levels = {}
    for i in range(1, len(c1d)):
        date_key = c1d[i][0][:10]
        daily_levels[date_key] = (c1d[i-1][2], c1d[i-1][3])

    trades = []
    daily_trade_count = {}
    last_signal_time = None

    print(f"Simulating strategy across {len(c5)} candles...\n")

    for i in range(30, len(c5) - 1):
        curr = c5[i]
        ts_str = curr[0]
        date_str = ts_str[:10]
        hour = int(ts_str[11:13])
        minute = int(ts_str[14:16])
        hm = hour * 100 + minute

        if hm < 930 or hm > 1500:
            continue

        if daily_trade_count.get(date_str, 0) >= 3:
            continue

        if last_signal_time is not None and (i - last_signal_time) < 4:
            continue

        slice_5m = c5[:i+1]
        closes_5m = [x[4] for x in slice_5m]
        
        today_c5 = [x for x in slice_5m if x[0].startswith(date_str)]
        if len(today_c5) < 3:
            continue
        vwap_5m = round(sum((x[2] + x[3] + x[4]) / 3 for x in today_c5) / len(today_c5), 2)

        ema9_5m = calculate_ema(closes_5m, 9)
        ema21_5m = calculate_ema(closes_5m, 21)
        rsi_5m = calculate_rsi(closes_5m, 14)

        slice_15m = [x for x in c15 if x[0] <= ts_str]
        if len(slice_15m) < 25:
            continue
        closes_15m = [x[4] for x in slice_15m]
        ema9_15m = calculate_ema(closes_15m, 9)
        ema21_15m = calculate_ema(closes_15m, 21)
        rsi_15m = calculate_rsi(closes_15m, 14)

        pdh, pdl = daily_levels.get(date_str, (999999, 0))
        spot = curr[4]
        c_open, c_high, c_low = curr[1], curr[2], curr[3]
        prev_3 = c5[i-3:i]
        recent_high = max(x[2] for x in prev_3)
        recent_low = min(x[3] for x in prev_3)

        direction = None
        sl_level = None
        t1_level = None

        if (ema9_15m > ema21_15m and rsi_15m > 52 and
            spot > vwap_5m and ema9_5m > ema21_5m and
            spot > recent_high and spot > c_open and
            55 <= rsi_5m <= 72 and
            (spot > pdh or (pdh - spot) >= 25)):
            direction = "CE"
            sl_pts = max(20.0, min(40.0, round(spot - c_low, 2)))
            sl_level = spot - sl_pts
            t1_level = spot + (sl_pts * 1.5)

        elif (ema9_15m < ema21_15m and rsi_15m < 48 and
              spot < vwap_5m and ema9_5m < ema21_5m and
              spot < recent_low and spot < c_open and
              28 <= rsi_5m <= 45 and
              (spot < pdl or (spot - pdl) >= 25)):
            direction = "PE"
            sl_pts = max(20.0, min(40.0, round(c_high - spot, 2)))
            sl_level = spot + sl_pts
            t1_level = spot - (sl_pts * 1.5)

        if direction:
            outcome = "OPEN_EOD"
            pnl_pts = 0.0
            for j in range(i + 1, len(c5)):
                fut = c5[j]
                if not fut[0].startswith(date_str) or int(fut[0][11:13]) * 100 + int(fut[0][14:16]) >= 1520:
                    pnl_pts = (fut[4] - spot) if direction == "CE" else (spot - fut[4])
                    outcome = "EOD_EXIT"
                    break
                if direction == "CE":
                    if fut[3] <= sl_level:
                        outcome = "SL_HIT"
                        pnl_pts = sl_level - spot
                        break
                    elif fut[2] >= t1_level:
                        outcome = "TARGET_1_HIT"
                        pnl_pts = t1_level - spot
                        break
                else:
                    if fut[2] >= sl_level:
                        outcome = "SL_HIT"
                        pnl_pts = spot - sl_level
                        break
                    elif fut[3] <= t1_level:
                        outcome = "TARGET_1_HIT"
                        pnl_pts = spot - t1_level
                        break

            trades.append({
                "time": ts_str[:16],
                "dir": direction,
                "entry": spot,
                "outcome": outcome,
                "spot_pts": round(pnl_pts, 2)
            })
            daily_trade_count[date_str] = daily_trade_count.get(date_str, 0) + 1
            last_signal_time = i

    print("=== BACKTEST SUMMARY (LAST 30 DAYS — RULE ENGINE ONLY) ===")
    total = len(trades)
    if total == 0:
        print("Koi trade trigger nahi hua.")
        return

    wins = sum(1 for t in trades if t["spot_pts"] > 0)
    losses = sum(1 for t in trades if t["spot_pts"] <= 0)
    win_rate = round((wins / total) * 100, 2)
    net_spot_pts = round(sum(t["spot_pts"] for t in trades), 2)

    print(f"Total Signals   : {total}")
    print(f"Winning Trades  : {wins}")
    print(f"Losing Trades   : {losses}")
    print(f"Win Rate        : {win_rate}%")
    print(f"Net NIFTY Points: {net_spot_pts} pts (before AI filter & option slippage)\n")

    print("--- Last 10 Simulated Signals ---")
    for t in trades[-10:]:
        print(f"{t['time']} | {t['dir']} | Entry: {t['entry']} | {t['outcome']} | Net: {t['spot_pts']} pts")

if __name__ == "__main__":
    run_backtest(days=30)