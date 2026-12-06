import os
import json
from datetime import datetime, timezone, timedelta
from strategy_engine import connect_angel, evaluate_nifty_setup
from ai_validator import validate_signal_with_gemini
from telegram_notifier import send_telegram_message
from macro_filter import get_todays_macro_events, check_macro_blackout, check_overnight_btst_risk

STATE_FILE = "bot_state.json"
IST = timezone(timedelta(hours=5, minutes=30))

MAX_SIGNALS_PER_DAY = 3
MAX_SL_PER_DAY = 2
GENERAL_COOLDOWN_SEC = 600        # 10 minutes between consecutive trades (V4.8)
SAME_SIDE_SL_COOLDOWN_SEC = 2700  # 45 minutes cooldown on same direction after an SL hit

# NSE Market Holidays (YYYY-MM-DD) — weekends (Sat/Sun) are automatically detected
MARKET_HOLIDAYS = {
    "2026-01-26",
    "2026-03-03",
    "2026-03-26",
    "2026-03-31",
    "2026-04-03",
    "2026-04-14",
    "2026-05-01",
    "2026-05-28",
    "2026-06-26",
    "2026-09-14",
    "2026-10-02",
    "2026-10-20",
    "2026-11-10",
    "2026-11-24",
    "2026-12-25",
}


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
        "btst_checked": False,
        "macro_events": None,
        "last_signal_time": None,
        "last_hourly_report_slot": None,
        "off_day_heartbeats": [],
        "trades": [],
        "hourly_no_trade_reasons": [],
    }


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def handle_trading_off_day_heartbeat(now_ist, today_str, state):
    """Sends 3 heartbeat pings (10 AM, 2 PM, 6 PM IST) on weekends & market holidays."""
    hhmm = now_ist.hour * 100 + now_ist.minute
    sent_slots = state.setdefault("off_day_heartbeats", [])

    slot = None
    slot_label = ""
    if 1000 <= hhmm <= 1025:
        slot = "MORNING_10AM"
        slot_label = "Morning Check (10:00 AM)"
    elif 1400 <= hhmm <= 1425:
        slot = "AFTERNOON_2PM"
        slot_label = "Afternoon Check (2:00 PM)"
    elif 1800 <= hhmm <= 1825:
        slot = "EVENING_6PM"
        slot_label = "Evening Check (6:00 PM)"

    if not slot or slot in sent_slots:
        print(f"Trading Off Day ({today_str}) — Heartbeat standby ({now_ist.strftime('%H:%M IST')}).")
        return

    day_type = "Weekend" if now_ist.weekday() >= 5 else "Market Holiday"
    msg = (
        f"💓 <b>I'm working, I'm not sleeping!</b>\n"
        f"📅 Date: {today_str} ({day_type})\n"
        f"⏰ Slot: <b>{slot_label}</b>\n"
        f"🛡️ Status: <b>V4.4 Apex Cloud Engine Active & Standby</b>\n"
        f"🚀 Ready for next live market open (9:00 AM IST)."
    )
    if send_telegram_message(msg):
        sent_slots.append(slot)
        save_state(state)
        print(f"✅ Sent Off-Day Heartbeat: {slot}")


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


def count_sl_hits_today(trades, current_spot, now_ist):
    sl_count = 0
    for t in trades:
        if t.get("sl_hit"):
            sl_count += 1
            continue
        outcome = evaluate_trade_outcome(t, current_spot)
        if "❌ SL Hit" in outcome:
            t["sl_hit"] = True
            t["sl_hit_iso"] = now_ist.isoformat()
            sl_count += 1
    return sl_count


def is_same_side_sl_locked(trades, side, now_ist):
    for t in reversed(trades):
        if t.get("side") == side and t.get("sl_hit"):
            sl_iso = t.get("sl_hit_iso") or t.get("entry_iso")
            if sl_iso:
                elapsed = (now_ist - datetime.fromisoformat(sl_iso)).total_seconds()
                if elapsed < SAME_SIDE_SL_COOLDOWN_SEC:
                    return True, int((SAME_SIDE_SL_COOLDOWN_SEC - elapsed) // 60)
    return False, 0


def format_v4_signal_message(setup, ai_result, is_btst=False):
    side = setup["side"]
    strike = setup["strike"]
    spot = setup["spot"]
    trigger_close = setup.get("trigger_close", spot)
    sl = setup["sl"]
    sl_pts = setup["sl_points"]
    t1 = setup["target_1"]
    t2 = setup["target_2"]
    t3 = setup["target_3"]
    score = setup["score"]
    tier = setup["score_tier"]
    pattern = setup["pattern"]
    session_win = setup.get("session_window", "")

    oc = setup.get("option_chain") or {}
    greeks = oc.get("greeks") or {}
    opt_lvl = setup.get("option_levels") or {}

    reasons = ai_result.get("technical_reasons") or [
        f"15m/5m fractal structure aligned ({setup['indicators']['struct_5m']})",
        f"RSI at {setup['indicators']['rsi_5m']} with {setup['indicators']['rel_volume']}x Futures volume",
    ]
    reasons_block = "\n".join([f"• {r}" for r in reasons[:4]])
    warning = ai_result.get("risk_warning", "Maintain strict stop-loss discipline.")

    header = (
        f"🌙 <b>INSTITUTIONAL BTST CALL — NIFTY {side}</b>"
        if is_btst
        else f"{'🚀' if side == 'CE' else '🔻'} <b>NIFTY OPTIONS KING V4.4 – {side} SIGNAL</b>"
    )

    entry_line = (
        f"• <b>Spot Entry:</b> {spot}\n"
        if is_btst
        else f"• <b>Pullback Entry Zone:</b> {spot} (Signal Close: {trigger_close})\n"
    )

    greeks_block = ""
    if oc and greeks:
        greeks_block = (
            f"\n📐 <b>Option Chain & Greeks ({oc.get('expiry', '')} | {oc.get('dte_days', 0)} DTE):</b>\n"
            f"• <b>Contract:</b> {opt_lvl.get('symbol', strike)} @ <b>₹{opt_lvl.get('entry', '-')}</b> (Spread: ₹{oc.get('spread', 0)})\n"
            f"• <b>Option Levels:</b> SL ₹{opt_lvl.get('sl', '-')} | T1 ₹{opt_lvl.get('t1', '-')} | T2 ₹{opt_lvl.get('t2', '-')}\n"
            f"• <b>Greeks:</b> Δ {greeks.get('delta')} | θ {greeks.get('theta_daily')}/day ({greeks.get('theta_burn_pct')}%) | IV {greeks.get('iv_pct')}%\n"
            f"• <b>OI Flow:</b> PCR <b>{oc.get('pcr')}</b> | Call Wall: {oc.get('call_wall')} | Put Wall: {oc.get('put_wall')}\n"
        )

    hold_note = "\n⏰ <b>BTST Rule:</b> Hold overnight & book gap-up/down at 9:16–9:25 AM tomorrow.\n" if is_btst else ""

    return (
        f"{header}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Setup:</b> {pattern} [{session_win}]\n"
        f"{entry_line}"
        f"• <b>Strike Suggestion:</b> {strike}\n"
        f"• <b>Spot Stop Loss:</b> {sl} (-{sl_pts} pts)\n"
        f"• <b>Spot Target 1:</b> {t1} (Book 50%)\n"
        f"• <b>Spot Target 2:</b> {t2} (Trail SL to Cost)\n"
        f"• <b>Spot Target 3:</b> {t3} (1:4 Runner)\n"
        f"• <b>V4.4 Apex Score:</b> {score}/100 ({tier})\n"
        f"{greeks_block}"
        f"{hold_note}\n"
        f"<b>AI Chief Risk Officer Audit (PASS):</b>\n"
        f"{reasons_block}\n\n"
        f"⚠️ <b>Risk Warning:</b> {warning}"
    )


def run_single_cloud_check():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    print(f"V4.4 Cloud Scan Started at {today_str} {now_ist.strftime('%H:%M:%S IST')}")

    state = load_state(today_str)

    # Trading Off Day (Weekend Sat/Sun OR NSE Market Holiday) -> 3 Heartbeat Alerts (10 AM, 2 PM, 6 PM)
    if now_ist.weekday() >= 5 or today_str in MARKET_HOLIDAYS:
        handle_trading_off_day_heartbeat(now_ist, today_str, state)
        return

    current_hhmm = now_ist.hour * 100 + now_ist.minute
    if current_hhmm < 900 or current_hhmm > 1535:
        print("Outside active window (9:00 AM - 3:30 PM IST).")
        return

    if state.get("macro_events") is None:
        state["macro_events"] = get_todays_macro_events()

    is_blocked, block_reason, _ = check_macro_blackout(state["macro_events"])

    try:
        smart_api = connect_angel()
    except Exception as e:
        print(f"⚠️ Temporary SmartAPI Login Throttle (Gracefully Skipped): {e}")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: Temporary broker API throttle")
        save_state(state)
        return

    # 1. 9:00 AM Good Morning Alert
    if not state.get("morning_alert_sent", False):
        try:
            probe = evaluate_nifty_setup(smart_api, mode="INTRADAY")
        except Exception:
            probe = {}
        spot = probe.get("spot", 0)
        pdh = probe.get("pdh", 0)
        pdl = probe.get("pdl", 0)
        pdc = probe.get("pdc", 0)

        macro_lines = (
            "\n".join([f"  ⚠️ {ev['title']} ({ev['start']}–{ev['end']} IST)" for ev in state["macro_events"]])
            if state["macro_events"]
            else "  ✅ No High-Impact Macro Blackouts Today"
        )
        phase = "Pre-Market Analysis (Live entries at 9:30 AM)" if current_hhmm < 930 else "Live Market Active"
        morning_msg = (
            f"👑 <b>GOOD MORNING ADI — NIFTY OPTIONS KING V4.4 APEX LIVE!</b>\n"
            f"📅 Date: {today_str} | ⏰ {now_ist.strftime('%I:%M %p')} IST\n"
            f"📡 Mode: <b>{phase}</b>\n"
            f"📊 NIFTY Spot: <b>{spot}</b>\n"
            f"🔺 PDH: {pdh} | 🔻 PDL: {pdl} | 📌 PDC: {pdc}\n"
            f"🧠 V4.4 Engine: Pullback Limit Entry + Morning Chop Filter + Fractal BOS/CHoCH + Liquidity Sweep + Greeks\n"
            f"🔒 Daily Locks: Max {MAX_SIGNALS_PER_DAY} Trades | Max {MAX_SL_PER_DAY} SL Stop | 45m Same-Side SL Guard\n"
            f"🛡️ <b>Today's Macro Shield:</b>\n{macro_lines}"
        )
        if send_telegram_message(morning_msg):
            state["morning_alert_sent"] = True
            save_state(state)

    if current_hhmm < 915:
        save_state(state)
        return

    if is_blocked:
        print(f"Scan Result: NO_TRADE ({block_reason})")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {block_reason}")
        save_state(state)
        return

    is_btst_window = (1510 <= current_hhmm <= 1525)
    scan_mode = "BTST" if is_btst_window else "INTRADAY"

    try:
        setup = evaluate_nifty_setup(smart_api, mode=scan_mode)
    except Exception as e:
        print(f"⚠️ Temporary SmartAPI Data Throttle (Gracefully Skipped): {e}")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: Temporary broker API throttle")
        save_state(state)
        return

    spot = setup.get("spot", 0)
    trades_today = state.get("trades", [])
    sl_hits_today = count_sl_hits_today(trades_today, spot, now_ist) if spot > 0 else 0

    # 2. Institutional BTST Window (3:10 PM - 3:25 PM IST)
    if is_btst_window and not state.get("btst_checked", False):
        risky_overnight, overnight_reason = check_overnight_btst_risk(state["macro_events"])
        if sl_hits_today >= MAX_SL_PER_DAY:
            send_telegram_message(
                f"🌙 <b>BTST CLOSING SCAN — SKIPPED</b>\n🛡️ Daily Max SL Lock ({sl_hits_today}/{MAX_SL_PER_DAY}) active."
            )
            state["btst_checked"] = True
        elif risky_overnight:
            send_telegram_message(
                f"🌙 <b>BTST CLOSING SCAN (3:15 PM) — NO OVERNIGHT TRADE</b>\n"
                f"📍 NIFTY Spot: <b>{spot}</b>\n"
                f"🛡️ <b>Reason:</b> {overnight_reason}\n"
                f"💡 Capital protected from overnight gap/theta risk."
            )
            state["btst_checked"] = True
            state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: BTST skipped ({overnight_reason})")
        elif setup.get("status") != "POTENTIAL_SETUP":
            reason = setup.get("reason", "Weak closing structure")
            send_telegram_message(
                f"🌙 <b>BTST CLOSING SCAN (3:15 PM) — NO OVERNIGHT TRADE</b>\n"
                f"📍 NIFTY Spot: <b>{spot}</b>\n"
                f"❓ <b>Reason:</b> {reason}"
            )
            state["btst_checked"] = True
            state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: BTST skipped ({reason})")
        else:
            ai_result = validate_signal_with_gemini(setup)
            if ai_result.get("decision") == "PASS":
                msg = format_v4_signal_message(setup, ai_result, is_btst=True)
                if send_telegram_message(msg):
                    state["btst_checked"] = True
                    state["last_signal_time"] = now_ist.isoformat()
                    state["trades"].append({
                        "time": now_ist.strftime("%I:%M %p") + " (BTST)",
                        "entry_iso": now_ist.isoformat(),
                        "hour_bucket": now_ist.hour,
                        "side": setup["side"],
                        "strike": setup["strike"],
                        "entry": spot,
                        "sl": setup["sl"],
                        "t1": setup["target_1"],
                        "t2": setup["target_2"],
                        "t3": setup["target_3"],
                        "score": setup["score"],
                        "sl_hit": False,
                    })
            else:
                rej = ai_result.get("strongest_against", "Failed BTST AI risk audit")
                send_telegram_message(
                    f"🌙 <b>BTST CLOSING SCAN — AI REJECTED</b>\n📍 NIFTY Spot: <b>{spot}</b>\n❓ {rej}"
                )
                state["btst_checked"] = True

    # 3. Live Intraday Scan with Daily Hard Locks & Anti-Revenge Guard
    elif not is_btst_window:
        if sl_hits_today >= MAX_SL_PER_DAY:
            reason = f"Daily Max SL Lock ({sl_hits_today}/{MAX_SL_PER_DAY}) reached — capital protected"
            print(reason)
            state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {reason}")
        elif len(trades_today) >= MAX_SIGNALS_PER_DAY:
            reason = f"Daily Max Trades Lock ({len(trades_today)}/{MAX_SIGNALS_PER_DAY}) reached — discipline active"
            print(reason)
            state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {reason}")
        elif setup.get("status") != "POTENTIAL_SETUP":
            reason = setup.get("reason", "Awaiting clean V4.4 setup")
            print(f"Scan Result: NO_TRADE ({reason})")
            state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {reason}")
        else:
            side_locked, mins_left = is_same_side_sl_locked(trades_today, setup["side"], now_ist)
            last_ts = state.get("last_signal_time")
            cooldown_ok = True
            if side_locked:
                cooldown_ok = False
                state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: Same-side ({setup['side']}) SL cooldown ({mins_left}m left)")
            elif last_ts:
                elapsed = (now_ist - datetime.fromisoformat(last_ts)).total_seconds()
                if elapsed < GENERAL_COOLDOWN_SEC:
                    cooldown_ok = False
                    print(f"20-min cooldown active ({int(elapsed)}s elapsed).")

            if cooldown_ok:
                ai_result = validate_signal_with_gemini(setup)
                decision = ai_result.get("decision", "REJECT")
                print(f"AI Audit Verdict: {decision} | {ai_result}")

                if decision == "PASS":
                    trade_msg = format_v4_signal_message(setup, ai_result, is_btst=False)
                    if send_telegram_message(trade_msg):
                        state["last_signal_time"] = now_ist.isoformat()
                        state["trades"].append({
                            "time": now_ist.strftime("%I:%M %p"),
                            "entry_iso": now_ist.isoformat(),
                            "hour_bucket": now_ist.hour,
                            "side": setup["side"],
                            "strike": setup["strike"],
                            "entry": spot,
                            "sl": setup["sl"],
                            "t1": setup["target_1"],
                            "t2": setup["target_2"],
                            "t3": setup["target_3"],
                            "score": setup["score"],
                            "sl_hit": False,
                        })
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
                f"📊 <b>V4.4 HOURLY BOT AUDIT ({window_label})</b>\n"
                f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
                f"🔢 Trades Given (Last 1 Hr): <b>{len(hour_trades)}</b> | Perfect: <b>{perfect_count}</b>\n\n"
                f"{trades_summary}\n\n"
                f"📈 Total Trades Today: <b>{len(all_trades)}/{MAX_SIGNALS_PER_DAY}</b> | SL Hits: <b>{sl_hits_today}/{MAX_SL_PER_DAY}</b>"
            )
        else:
            reasons = state.get("hourly_no_trade_reasons", [])
            unique_reasons = list(dict.fromkeys([r.split(": ", 1)[-1] for r in reasons[-6:]]))[:3]
            reason_text = "\n".join([f"• {r}" for r in unique_reasons]) if unique_reasons else "• Awaiting A+ V4.4 setup"

            report_msg = (
                f"📊 <b>V4.4 HOURLY BOT AUDIT ({window_label})</b>\n"
                f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
                f"🔢 Trades Given (Last 1 Hr): <b>0</b>\n\n"
                f"❓ <b>Trade Kyun Nahi Diya:</b>\n"
                f"{reason_text}\n\n"
                f"📈 Total Trades Today: <b>{len(all_trades)}/{MAX_SIGNALS_PER_DAY}</b> | SL Hits: <b>{sl_hits_today}/{MAX_SL_PER_DAY}</b>"
            )

        if send_telegram_message(report_msg):
            state["last_hourly_report_slot"] = slot_key
            state["hourly_no_trade_reasons"] = []

    save_state(state)


if __name__ == "__main__":
    run_single_cloud_check()