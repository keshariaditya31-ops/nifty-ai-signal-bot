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
            return "✅ T3 Runner Hit (1:4)"
        if current_spot >= t2:
            return "✅ T2 Hit"
        if current_spot >= t1:
            return "✅ T1 Hit"
        if current_spot <= sl:
            return "❌ SL Hit"
        return f"⏳ Running ({round(current_spot - entry, 1):+} pts)"
    else:
        if current_spot <= t3:
            return "✅ T3 Runner Hit (1:4)"
        if current_spot <= t2:
            return "✅ T2 Hit"
        if current_spot <= t1:
            return "✅ T1 Hit"
        if current_spot >= sl:
            return "❌ SL Hit"
        return f"⏳ Running ({round(entry - current_spot, 1):+} pts)"


def run_single_cloud_check():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    print(f"Cloud Scan Started at {today_str} {now_ist.strftime('%H:%M:%S IST')}")

    if now_ist.weekday() >= 5:
        print("Weekend — Market closed.")
        return

    current_hhmm = now_ist.hour * 100 + now_ist.minute
    if current_hhmm < 900 or current_hhmm > 1535:
        print("Outside active window (9:00 AM - 3:30 PM IST).")
        return

    state = load_state(today_str)

    try:
        smart_api = connect_angel()
        setup = evaluate_nifty_setup(smart_api)
    except Exception as e:
        err_str = str(e)
        print(f"⚠️ Temporary SmartAPI / Shared-IP Issue (Gracefully Skipped): {err_str}")
        state["hourly_no_trade_reasons"].append(
            f"{now_ist.strftime('%H:%M')}: Temporary broker API throttle — auto-retried next cycle"
        )
        save_state(state)
        return

    spot = setup.get("spot", 0)
    pdh = setup.get("pdh", 0)
    pdl = setup.get("pdl", 0)
    pdc = setup.get("pdc", 0)

    # 1. 9:00 AM Good Morning & Pre-Market Alert
    if not state.get("morning_alert_sent", False):
        phase = "Pre-Market Analysis (Live entries at 9:15 AM)" if current_hhmm < 915 else "Live Market Active"
        morning_msg = (
            f"🟢 <b>GOOD MORNING ADI — NIFTY AI BOT V2 LIVE!</b>\n"
            f"📅 Date: {today_str} | ⏰ {now_ist.strftime('%I:%M %p')} IST\n"
            f"📡 Mode: <b>{phase}</b>\n"
            f"📊 NIFTY Spot: <b>{spot}</b>\n"
            f"🔺 PDH: {pdh} | 🔻 PDL: {pdl} | 📌 PDC: {pdc}\n"
            f"🧠 Engine: 1D/1H/15m/5m + Futures VWAP + ATR Dynamic SL + 100-Pt Score\n"
            f"📊 Hourly Audits: 10:00 AM to 3:30 PM IST"
        )
        if send_telegram_message(morning_msg):
            state["morning_alert_sent"] = True
            save_state(state)

    # 2. Pre-Market Window (9:00 AM - 9:14 AM)
    if current_hhmm < 915:
        reason = setup.get("reason", "Pre-market observation")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: Pre-market ({reason})")
        save_state(state)
        print("Pre-market analysis logged.")
        return

    # 3. Live Market Scan (9:15 AM - 3:30 PM)
    if setup.get("status") != "POTENTIAL_SETUP":
        reason = setup.get("reason", "No setup >= 70 score")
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
            decision = ai_result.get("decision", "REJECT")
            print(f"AI Audit Verdict: {decision} | {ai_result}")

            if decision == "PASS":
                side = setup["side"]
                strike = setup["strike"]
                sl = setup["sl"]
                sl_pts = setup["sl_points"]
                t1 = setup["target_1"]
                t2 = setup["target_2"]
                t3 = setup["target_3"]
                score = setup["score"]
                tier = setup["score_tier"]
                pattern = setup["pattern"]

                reasons = ai_result.get("technical_reasons") or [
                    f"15m/5m trend aligned ({setup['indicators']['struct_5m']})",
                    f"RSI at {setup['indicators']['rsi_5m']} with {setup['indicators']['rel_volume']}x Futures volume",
                ]
                reasons_block = "\n".join([f"• {r}" for r in reasons[:4]])
                warning = ai_result.get("risk_warning", f"Watch nearby S/R levels ({setup['nearest_sup']} / {setup['nearest_res']})")

                emoji = "🚀" if side == "CE" else "🔻"
                trade_msg = (
                    f"{emoji} <b>NIFTY – {side} SIGNAL</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"• <b>Setup:</b> {pattern}\n"
                    f"• <b>Spot Entry:</b> {spot}\n"
                    f"• <b>Strike Suggestion:</b> {strike}\n"
                    f"• <b>Stop Loss:</b> {sl} (-{sl_pts} pts ATR/Structure)\n"
                    f"• <b>Target 1:</b> {t1} (Book 50%)\n"
                    f"• <b>Target 2:</b> {t2} (Trail SL to Cost)\n"
                    f"• <b>Target 3:</b> {t3} (1:4 Runner)\n"
                    f"• <b>Technical Score:</b> {score}/100 ({tier})\n"
                    f"• <b>Gemini Decision:</b> PASS\n\n"
                    f"<b>Technical Reasons:</b>\n"
                    f"{reasons_block}\n\n"
                    f"⚠️ <b>Risk Warning:</b> {warning}"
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
                        "score": score,
                    })
                    print("Structured V2 trade alert sent!")
            elif decision == "WAIT":
                wait_msg = ai_result.get("strongest_against", "Confirmation candle/retest pending")
                state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: AI WAIT ({setup['pattern']} {setup['side']} — {wait_msg})")
            else:
                rej_msg = ai_result.get("strongest_against", "Failed AI risk audit")
                state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: AI REJECT ({setup['pattern']} {setup['side']} — {rej_msg})")

    # 4. Hourly Performance & Reason Audit Report
    is_hourly_mark = (10 <= now_ist.hour <= 15 and now_ist.minute <= 25)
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
                lines.append(f"• {t['time']} | <b>{t['strike']}</b> (Score {t.get('score', '-')}/100) @ {t['entry']} → {outcome}")

            trades_summary = "\n".join(lines)
            report_msg = (
                f"📊 <b>HOURLY BOT AUDIT ({window_label})</b>\n"
                f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
                f"🔢 Trades Given (Last 1 Hr): <b>{len(hour_trades)}</b> | Perfect: <b>{perfect_count}</b>\n\n"
                f"{trades_summary}\n\n"
                f"📈 Total Trades Today: <b>{len(all_trades)}</b>"
            )
        else:
            reasons = state.get("hourly_no_trade_reasons", [])
            unique_reasons = list(dict.fromkeys([r.split(": ", 1)[-1] for r in reasons[-6:]]))[:3]
            reason_text = "\n".join([f"• {r}" for r in unique_reasons]) if unique_reasons else "• No setup reached >= 70/100 score threshold"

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