import os
import json
import time
from datetime import datetime, timezone, timedelta
from strategy_engine import connect_angel, fetch_candles, evaluate_market
from ai_validator import validate_setup_with_ai
from telegram_notifier import send_telegram_message, format_trade_alert

IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "bot_state.json"
MAX_SIGNALS_PER_DAY = 999
COOLDOWN_MINUTES = 5


def load_state(today_str):
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)
            if state.get("date") == today_str:
                state.setdefault("morning_alert_sent", False)
                return state
        except Exception:
            pass
    return {
        "date": today_str,
        "morning_alert_sent": False,
        "signals_sent": 0,
        "last_signal_ts": None,
        "last_candle_ts": None,
    }


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def build_15m_from_5m(candles_5m):
    grouped = {}
    for c in candles_5m:
        ts = c[0]
        date_part = ts[:11]
        hour = int(ts[11:13])
        minute = int(ts[14:16])
        bucket_min = (minute // 15) * 15
        bucket_key = f"{date_part}{hour:02d}:{bucket_min:02d}:00+05:30"
        if bucket_key not in grouped:
            grouped[bucket_key] = [bucket_key, c[1], c[2], c[3], c[4], c[5]]
        else:
            grouped[bucket_key][2] = max(grouped[bucket_key][2], c[2])
            grouped[bucket_key][3] = min(grouped[bucket_key][3], c[3])
            grouped[bucket_key][4] = c[4]
            grouped[bucket_key][5] += c[5]
    return list(grouped.values())


def build_1d_from_5m(candles_5m):
    daily = {}
    for c in candles_5m:
        day = c[0][:10]
        if day not in daily:
            daily[day] = [f"{day}T09:15:00+05:30", c[1], c[2], c[3], c[4], c[5]]
        else:
            daily[day][2] = max(daily[day][2], c[2])
            daily[day][3] = min(daily[day][3], c[3])
            daily[day][4] = c[4]
            daily[day][5] += c[5]
    return list(daily.values())


def run_single_cloud_check():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    hm = now_ist.hour * 100 + now_ist.minute

    print(f"☁️ Cloud Scan Started at {now_ist.strftime('%Y-%m-%d %H:%M:%S')} IST")

    # Market hours check (9:30 AM to 3:05 PM IST)
    if hm < 930 or hm > 1505:
        print(f"⏸️ Outside market window ({now_ist.strftime('%H:%M')} IST). Exiting cleanly.")
        return

    state = load_state(today_str)

    if state["signals_sent"] >= MAX_SIGNALS_PER_DAY:
        print(f"🛑 Daily limit reached ({MAX_SIGNALS_PER_DAY}/{MAX_SIGNALS_PER_DAY}). Skipping scan.")
        return

    smartApi = connect_angel()
    time.sleep(3)

    c5 = []
    for attempt in range(3):
        try:
            c5 = fetch_candles(smartApi, "FIVE_MINUTE", days_back=2)
            if c5:
                break
        except Exception as e:
            if "exceeding access rate" in str(e).lower():
                time.sleep(8 * (attempt + 1))
            else:
                raise e

    if not c5:
        print("⚠️ No candle data returned.")
        return

    c15 = build_15m_from_5m(c5)
    c1d = build_1d_from_5m(c5)

    result = evaluate_market(c5, c15, c1d, check_time=False)
    snap = result.get("market_snapshot", {})
    candle_ts = snap.get("timestamp")
    spot = snap.get("spot_price", "N/A")
    pdh = snap.get("pdh", "N/A")
    pdl = snap.get("pdl", "N/A")

    # Send one-time morning startup confirmation alert after 9:30 AM IST
    if not state.get("morning_alert_sent", False):
        morning_msg = (
            f"🟢 <b>GOOD MORNING ADI — NIFTY AI BOT IS LIVE!</b>\n"
            f"🕒 <b>Started At:</b> {now_ist.strftime('%d %b %Y, %I:%M %p')} IST\n"
            f"📍 <b>NIFTY Spot:</b> {spot}\n"
            f"📈 <b>PDH:</b> {pdh} | 📉 <b>PDL:</b> {pdl}\n"
            f"🎯 <b>Mode:</b> 1-Step ITM Hybrid Scalper (9:30 AM – 3:00 PM)\n\n"
            f"✅ <i>Angel One live feed & Gemini AI filter active. Scanning every 5 mins...</i>"
        )
        if send_telegram_message(morning_msg):
            state["morning_alert_sent"] = True
            print("☀️ Morning startup confirmation sent to Telegram.")

    if candle_ts and candle_ts == state.get("last_candle_ts"):
        print(f"⏭️ Candle {candle_ts} already checked.")
        save_state(state)
        return

    state["last_candle_ts"] = candle_ts

    if result["status"] == "NO_TRADE":
        print(f"⚪ NO TRADE | Spot: {spot} | Reason: {result['reason']}")

    elif result["status"] == "POTENTIAL_SETUP":
        last_sig_iso = state.get("last_signal_ts")
        if last_sig_iso:
            last_sig_dt = datetime.fromisoformat(last_sig_iso)
            if (now_ist - last_sig_dt).total_seconds() / 60 < COOLDOWN_MINUTES:
                print(f"⏳ Setup found ({result['suggested_strike']}) but in cooldown.")
                save_state(state)
                return

        print(f"🟡 POTENTIAL SETUP: {result['suggested_strike']} @ {spot}")
        ai_verdict = validate_setup_with_ai(result)
        print(f"🤖 Gemini Decision: {ai_verdict.get('decision')} ({ai_verdict.get('confidence')})")

        if ai_verdict.get("decision") == "PASS":
            alert_msg = format_trade_alert(result, ai_verdict)
            if send_telegram_message(alert_msg):
                state["signals_sent"] += 1
                state["last_signal_ts"] = now_ist.isoformat()
                print(f"🚨 ALERT SENT! Count today: {state['signals_sent']}/{MAX_SIGNALS_PER_DAY}")

    save_state(state)


if __name__ == "__main__":
    run_single_cloud_check()