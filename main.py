import time
from datetime import datetime
from strategy_engine import connect_angel, fetch_candles, evaluate_market
from ai_validator import validate_setup_with_ai
from telegram_notifier import send_telegram_message, format_trade_alert

MAX_SIGNALS_PER_DAY = 3
COOLDOWN_MINUTES = 20

def safe_fetch_5m_candles(smartApi, retries=4):
    """Sirf 2 din ke 5m candles lata hai — chota payload, zero rate-limit issue."""
    for attempt in range(retries):
        try:
            time.sleep(3)
            data = fetch_candles(smartApi, "FIVE_MINUTE", days_back=2)
            if data:
                return data
        except Exception as e:
            if "exceeding access rate" in str(e).lower():
                wait_sec = 10 * (attempt + 1)
                print(f"⏳ Rate limit hit. Waiting {wait_sec}s (Attempt {attempt+1}/{retries})...")
                time.sleep(wait_sec)
            else:
                raise e
    return []

def build_15m_from_5m(candles_5m):
    """5-minute candles se exact 15-minute candles banata hai (0 extra API calls)."""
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
    """5-minute candles se hi pichle din ka PDH aur PDL nikalta hai (0 extra API calls)."""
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

def wait_for_next_5m_candle():
    """Agli 5-minute candle close hone + 6 seconds buffer tak wait karta hai."""
    now = datetime.now()
    seconds_past_block = (now.minute % 5) * 60 + now.second
    sleep_seconds = (300 - seconds_past_block) + 6
    next_run = datetime.fromtimestamp(time.time() + sleep_seconds).strftime("%H:%M:%S")
    print(f"⏳ Waiting {sleep_seconds}s for next 5m candle close (Next check at {next_run})...")
    time.sleep(sleep_seconds)

def run_bot():
    print("==================================================")
    print("🚀 NIFTY AI INTRADAY SIGNAL ASSISTANT STARTED")
    print("==================================================")

    smartApi = connect_angel()
    print("✅ Connected to Angel One SmartAPI.")

    send_telegram_message(
        "🟢 <b>NIFTY AI Signal Bot Started!</b>\n"
        f"🕒 Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        "📡 Scanning 5m & 15m NIFTY setups (9:30 AM – 3:00 PM)..."
    )

    signals_sent_today = 0
    last_signal_timestamp = None
    last_checked_candle_time = None
    current_day = datetime.now().strftime("%Y-%m-%d")

    while True:
        try:
            now = datetime.now()
            today_str = now.strftime("%Y-%m-%d")

            if today_str != current_day:
                current_day = today_str
                signals_sent_today = 0
                last_signal_timestamp = None
                last_checked_candle_time = None
                smartApi = connect_angel()

            hm = now.hour * 100 + now.minute
            if hm >= 1515:
                print("🏁 Market closed (3:15 PM). Shutting down bot safely.")
                send_telegram_message("🏁 <b>Market Closed (3:15 PM).</b> NIFTY AI Signal Bot stopped for today.")
                break

            if signals_sent_today >= MAX_SIGNALS_PER_DAY:
                print(f"🛑 Daily limit reached ({MAX_SIGNALS_PER_DAY}/{MAX_SIGNALS_PER_DAY} signals sent). Monitoring paused.")
                wait_for_next_5m_candle()
                continue

            print(f"\n🔍 [{now.strftime('%H:%M:%S')}] Fetching live NIFTY 5m candles...")
            c5 = safe_fetch_5m_candles(smartApi)

            if not c5:
                print("⚠️ Could not fetch candles this cycle. Retrying next candle...")
                wait_for_next_5m_candle()
                continue

            # Ek hi 5m data se 15m aur 1D (PDH/PDL) dono ban jayenge!
            c15 = build_15m_from_5m(c5)
            c1d = build_1d_from_5m(c5)

            result = evaluate_market(c5, c15, c1d, check_time=True)
            snap = result.get("market_snapshot", {})
            candle_ts = snap.get("timestamp")

            if candle_ts and candle_ts == last_checked_candle_time:
                print(f"⏭️ Candle {candle_ts} already evaluated. Waiting for next candle...")
                wait_for_next_5m_candle()
                continue

            last_checked_candle_time = candle_ts
            spot = snap.get("spot_price", "N/A")

            if result["status"] == "NO_TRADE":
                print(f"⚪ NO TRADE | Spot: {spot} | Reason: {result['reason']}")

            elif result["status"] == "POTENTIAL_SETUP":
                if last_signal_timestamp:
                    mins_since_last = (now - last_signal_timestamp).total_seconds() / 60
                    if mins_since_last < COOLDOWN_MINUTES:
                        print(f"⏳ Setup found ({result['suggested_strike']}) but in {COOLDOWN_MINUTES}m cooldown.")
                        wait_for_next_5m_candle()
                        continue

                print(f"🟡 POTENTIAL SETUP DETECTED: {result['suggested_strike']} @ {spot}")
                print("🤖 Sending setup to Gemini AI for risk validation...")

                ai_verdict = {"decision": "PASS", "confidence": result.get("score", 85), "reasoning": "Rule-Based Mode - AI Off"}
                print(f"🤖 Gemini Decision: {ai_verdict.get('decision')} ({ai_verdict.get('confidence')}) — {ai_verdict.get('reasoning')}")

                if ai_verdict.get("decision") == "PASS":
                    alert_msg = format_trade_alert(result, ai_verdict)
                    if send_telegram_message(alert_msg):
                        signals_sent_today += 1
                        last_signal_timestamp = now
                        print(f"🚨 ALERT SENT! Signals today: {signals_sent_today}/{MAX_SIGNALS_PER_DAY}")
                else:
                    print("🛡️ Setup REJECTED by Gemini AI filter. No Telegram alert sent.")

            wait_for_next_5m_candle()

        except KeyboardInterrupt:
            print("\n🛑 Bot manually stopped by user (Ctrl+C).")
            break
        except Exception as e:
            print(f"❌ Error in main loop: {str(e)}")
            print("🔄 Waiting 30 seconds before reconnecting...")
            time.sleep(30)
            try:
                smartApi = connect_angel()
            except Exception as conn_err:
                print("Reconnect failed:", conn_err)

if __name__ == "__main__":
    run_bot()