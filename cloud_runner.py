import os
import json
from datetime import datetime, timezone, timedelta
from strategy_engine import connect_angel, evaluate_nifty_setup
from ai_validator import validate_signal_with_gemini
from telegram_notifier import send_telegram_message

STATE_FILE = "bot_state.json"
IST = timezone(timedelta(hours=5, minutes=30))


def load_state(today_str):
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                return data
        except Exception:
            pass
    return {
        "date": today_str,
        "morning_alert_sent": False,
        "last_signal_time": None,
        "last_hourly_report_slot": None,
        "trades": [],
        "hourly_no_trade_reasons": [],
    }


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def evaluate_trade_outcome(trade, current_spot):
    side = trade["side"]
    entry = trade["entry"]
    sl = trade["sl"]
    t1 = trade["t1"]
    t2 = trade["t2"]
    t3 = trade["t3"]

    if side == "CE":
        if current_spot >= t3:
            return "✅ T3 Runner Hit (+80 pts | 1:4)"
        if current_spot >= t2:
            return "✅ T2 Hit (+40 pts | 1:2)"
        if current_spot >= t1:
            return "✅ T1 Hit (+25 pts | 1:1.25)"
        if current_spot <= sl:
            return "❌ SL Hit (-20 pts)"
        diff = round(current_spot - entry, 1)
        return f"⏳ Running ({diff:+} pts)"
    else:
        if current_spot <= t3:
            return "✅ T3 Runner Hit (+80 pts | 1:4)"
        if current_spot <= t2:
            return "✅ T2 Hit (+40 pts | 1:2)"
        if current_spot <= t1:
            return "✅ T1 Hit (+25 pts | 1:1.25)"
        if current_spot >= sl:
            return "❌ SL Hit (-20 pts)"
        diff = round(entry - current_spot, 1)
        return f"⏳ Running ({diff:+} pts)"


def run_single_cloud_check():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    time_str = now_ist.strftime("%H:%M:%S IST")
    print(f"Cloud Scan Started at {today_str} {time_str}")

    if now_ist.weekday() >= 5:
        print("Weekend — Market closed.")
        return

    current_hhmm = now_ist.hour * 100 + now_ist.minute
    if current_hhmm < 900 or current_hhmm > 1535:
        print("Outside active window (9:00 AM - 3:30 PM IST).")
        return

    state = load_state(today_str)
    smart_api = connect_angel()
    setup = evaluate_nifty_setup(smart_api)

    spot = setup.get("spot", 0)
    pdh = setup.get("pdh", 0)
    pdl = setup.get("pdl", 0)

    # 1. 9:00 AM Good Morning & Pre-Market Alert
    if not state.get("morning_alert_sent", False):
        phase = "Pre-Market Analysis (Live entries at 9:15 AM)" if current_hhmm < 915 else "Live Market Active"
        morning_msg = (
            f"🟢 <b>GOOD MORNING ADI — NIFTY AI BOT IS LIVE!</b>\n"
            f"📅 Date: {today_str} | ⏰ {now_ist.strftime('%I:%M %p')} IST\n"
            f"📡 Status: <b>{phase}</b>\n"
            f"📊 NIFTY Spot: <b>{spot}</b>\n"
            f"🔺 PDH: {pdh} | 🔻 PDL: {pdl}\n"
            f"🎯 Targets: T1 (+25) | T2 (+40) | T3 Runner (+80 / 1:4)\n"
            f"📊 Hourly Audit Reports: 10 AM to 3:30 PM IST"
        )
        if send_telegram_message(morning_msg):
            state["morning_alert_sent"] = True
            save_state(state)

    # 2. Pre-Market Window (9:00 AM - 9:14 AM): Analyze Only, No Order Signal
    if current_hhmm < 915:
        reason = setup.get("reason", "Pre-market observation")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: Pre-market ({reason})")
        save_state(state)
        print("Pre-market analysis logged. Waiting for 9:15 AM open.")
        return

    # 3. Live Market Scan (9:15 AM - 3:30 PM)
    if setup.get("status") != "POTENTIAL_SETUP":
        reason = setup.get("reason", "Sideways / No indicator alignment")
        print(f"Scan Result: NO_TRADE ({reason})")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {reason}")
    else:
        last_ts = state.get("last_signal_time")
        cooldown_ok = True
        if last_ts:
            elapsed = (now_ist - datetime.fromisoformat(last_ts)).total_seconds()
            if elapsed < 300:
                cooldown_ok = False
                print(f"Cooldown active ({int(elapsed)}s elapsed).")

        if cooldown_ok:
            ai_result = validate_signal_with_gemini(setup)
            print(f"AI Verdict: {ai_result}")

            if ai_result.get("decision") == "PASS":
                side = setup.get("side")
                strike = setup.get("strike")
                sl = setup.get("sl")
                t1 = setup.get("target_1")
                t2 = setup.get("target_2")
                t3 = round(spot + 80, 2) if side == "CE" else round(spot - 80, 2)
                pattern = setup.get("pattern", "Hybrid Scalp")
                confidence = ai_result.get("confidence", "High")
                ai_reason = ai_result.get("reason", "Clean momentum alignment")

                emoji = "🚀" if side == "CE" else "🔻"
                trade_msg = (
                    f"{emoji} <b>NIFTY {side} SIGNAL — {strike}</b>\n"
                    f"⏰ Time: {now_ist.strftime('%I:%M %p')} IST | Pattern: <b>{pattern}</b>\n"
                    f"📍 Spot Entry: <b>{spot}</b>\n"
                    f"🛑 Spot SL: <b>{sl}</b> (-20 pts)\n"
                    f"🎯 Target 1: <b>{t1}</b> (+25 pts | 1:1.25 — Book 50%)\n"
                    f"🎯 Target 2: <b>{t2}</b> (+40 pts | 1:2.0 — Trail SL to Cost)\n"
                    f"🏆 Target 3: <b>{t3}</b> (+80 pts | 1:4.0 Runner)\n"
                    f"🤖 AI Confidence: <b>{confidence}</b> — {ai_reason}"
                )

                if send_telegram_message(trade_msg):
                    state["last_signal_time"] = now_ist.isoformat()
                    state["trades"].append({
                        "time": now_ist.strftime("%I:%M %p"),
                        "hour_bucket": now_ist.hour,
                        "side": side,
                        "strike": strike,
                        "entry": spot,
                        "sl": sl,
                        "t1": t1,
                        "t2": t2,
                        "t3": t3,
                    })
                    print("Trade alert sent to Telegram!")
            else:
                ai_rej = ai_result.get("reason", "Filtered by Gemini AI")
                state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: AI Rejected ({ai_rej})")

    # 4. Hourly Performance & Reason Report (at :00-:07 of 10 AM..3 PM, and 3:30 PM Closing)
    is_hourly_mark = (10 <= now_ist.hour <= 15 and now_ist.minute <= 7)
    is_closing_mark = (now_ist.hour == 15 and 30 <= now_ist.minute <= 35)
    slot_key = f"{now_ist.hour}:30" if is_closing_mark else f"{now_ist.hour}:00"

    if (is_hourly_mark or is_closing_mark) and state.get("last_hourly_report_slot") != slot_key:
        target_hour = 15 if is_closing_mark else now_ist.hour - 1
        window_label = "3:00 PM – 3:30 PM (Closing)" if is_closing_mark else f"{target_hour}:00 – {now_ist.hour}:00"

        hour_trades = [t for t in state.get("trades", []) if t.get("hour_bucket") == target_hour]
        all_trades = state.get("trades", [])

        if hour_trades:
            lines = []
            perfect_count = 0
            for t in hour_trades:
                outcome = evaluate_trade_outcome(t, spot)
                if "✅" in outcome:
                    perfect_count += 1
                lines.append(f"• {t['time']} | <b>{t['strike']}</b> @ {t['entry']} → {outcome}")

            trades_summary = "\n".join(lines)
            report_msg = (
                f"📊 <b>HOURLY BOT AUDIT ({window_label})</b>\n"
                f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
                f"🔢 Trades Given (Last 1 Hr): <b>{len(hour_trades)}</b> | Perfect (Target Hit): <b>{perfect_count}</b>\n\n"
                f"{trades_summary}\n\n"
                f"📈 Total Trades Today: <b>{len(all_trades)}</b>"
            )
        else:
            reasons = state.get("hourly_no_trade_reasons", [])
            # Keep unique top 3 reasons from the last hour
            unique_reasons = list(dict.fromkeys([r.split(": ", 1)[-1] for r in reasons[-6:]]))[:3]
            reason_text = "\n".join([f"• {r}" for r in unique_reasons]) if unique_reasons else "• Clean setup criteria not met (No breakout/reversal confirmation)"

            report_msg = (
                f"📊 <b>HOURLY BOT AUDIT ({window_label})</b>\n"
                f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
                f"🔢 Trades Given (Last 1 Hr): <b>0</b>\n\n"
                f"❓ <b>Trade Kyun Nahi Diya:</b>\n"
                f"{reason_text}\n\n"
                f"📈 Total Trades Today: <b>{len(all_trades)}</b>"
            )

        if send_telegram_message(report_msg):
            state["last_hourly_report_slot"] = slot_key
            state["hourly_no_trade_reasons"] = []

    save_state(state)


if __name__ == "__main__":
    run_single_cloud_check()