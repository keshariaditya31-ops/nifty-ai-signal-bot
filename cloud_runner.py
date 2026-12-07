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
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                data.setdefault("api_health_state", "OK")
                data.setdefault("last_api_issue", "")
                data.setdefault("notified_blockers", [])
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
        "api_health_state": "OK",
        "last_api_issue": "",
        "notified_blockers": [],
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def notify_instant_blocker(state, now_ist, blocker_key, title, detail, spot=0):
    """
    Sends an immediate 1-time Telegram alert whenever ANY issue or rule prevents the bot
    from giving trades, without waiting for the hourly audit (zero-spam deduplicated).
    """
    notified = state.setdefault("notified_blockers", [])
    if blocker_key in notified:
        return
    time_str = now_ist.strftime("%I:%M %p IST")
    spot_line = f"\n📊 Current NIFTY Spot: <b>{spot}</b>" if spot and spot > 0 else ""
    msg = (
        f"🔔 <b>INSTANT BOT BLOCKER ALERT ({time_str})</b>\n"
        f"⚠️ <b>Status:</b> {title}\n"
        f"📌 <b>Reason:</b> {detail}{spot_line}\n"
        f"🛡️ <i>Bot is active and will resume signals automatically once cleared.</i>"
    )
    if send_telegram_message(msg):
        notified.append(blocker_key)
        save_state(state)


def handle_api_health_alert(state, now_ist, health_status, issue_detail="", spot=0):
    """
    Sends instant Telegram alert when broker/data issue occurs (1-time per incident, zero spam)
    and sends 1-time recovery alert when Angel One primary feed restores.
    health_status: 'OK' | 'BACKUP_ACTIVE' | 'CRITICAL_DOWN'
    """
    prev_status = state.get("api_health_state", "OK")
    time_str = now_ist.strftime("%I:%M %p IST")

    if health_status == "OK":
        if prev_status != "OK":
            msg = (
                f"✅ <b>BOT PRIMARY DATA RESTORED ({time_str})</b>\n"
                f"📡 Angel One SmartAPI candle feed is back to normal.\n"
                f"📊 Current NIFTY Spot: <b>{spot}</b>\n"
                f"🧠 <b>V4.8 Chart-Insight Engine</b> scanning at full speed."
            )
            if send_telegram_message(msg):
                state["api_health_state"] = "OK"
                state["last_api_issue"] = ""
                save_state(state)
        return

    if prev_status != health_status:
        if health_status == "BACKUP_ACTIVE":
            msg = (
                f"⚠️ <b>INSTANT API HEALTH NOTICE ({time_str})</b>\n"
                f"🔌 <b>Issue:</b> {issue_detail or 'Angel One candle throttle detected'}\n"
                f"🛡️ <b>Auto-Failover Active:</b> Switched to <b>Yahoo Finance (^NSEI) Backup Feed</b>.\n"
                f"📊 Live NIFTY Spot: <b>{spot}</b> — V4.8 scans continuing with zero downtime!"
            )
        else:
            msg = (
                f"🚨 <b>INSTANT BOT HEALTH ALERT ({time_str})</b>\n"
                f"❌ <b>Issue:</b> {issue_detail or 'Broker API / Data feed unavailable'}\n"
                f"🔄 <b>Action:</b> Auto-retry active every 5 mins. Will notify immediately once restored."
            )
        if send_telegram_message(msg):
            state["api_health_state"] = health_status
            state["last_api_issue"] = issue_detail
            save_state(state)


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
        f"🛡️ Status: <b>V4.8 Chart-Insight Engine Active & Standby</b>\n"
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
        if "SL Hit" in outcome:
            t["sl_hit"] = True
            t["sl_hit_time"] = now_ist.isoformat()
            sl_count += 1
    return sl_count


def format_v48_signal_alert(setup, ai_audit):
    is_btst = setup.get("mode") == "BTST"
    side = setup["side"]
    pattern = setup["pattern"]
    session_win = setup.get("session_window", "INTRADAY")
    strike = setup["strike"]
    entry_spot = setup["spot"]
    trigger_close = setup.get("trigger_close", entry_spot)
    sl = setup["sl"]
    sl_pts = setup["sl_points"]
    t1 = setup["target_1"]
    t2 = setup["target_2"]
    t3 = setup["target_3"]
    score = setup["score"]
    tier = setup.get("score_tier", "High-Conviction")
    feed_tag = " [Backup Feed]" if setup.get("data_source") == "YAHOO_BACKUP" else ""

    header = (
        f"🌙 <b>NIFTY BTST OVERNIGHT SIGNAL — {side}</b>{feed_tag}"
        if is_btst
        else f"🚨 <b>NIFTY OPTIONS KING V4.8 — {side} SIGNAL</b>{feed_tag}"
    )

    entry_line = (
        f"• <b>Spot Entry:</b> {entry_spot}\n"
        if is_btst
        else f"• <b>Pullback Limit Zone:</b> <b>{entry_spot}</b> (Signal Close: {trigger_close})\n"
    )

    opt_lvl = setup.get("option_levels")
    oc = setup.get("option_chain")
    greeks_block = ""
    if opt_lvl and oc:
        g = oc["greeks"]
        greeks_block = (
            f"\n💎 <b>Option Contract ({opt_lvl['symbol']} | Exp: {opt_lvl['expiry']}):</b>\n"
            f"• <b>Option LTP Entry:</b> ₹{opt_lvl['entry']} | <b>SL:</b> ₹{opt_lvl['sl']} | <b>T1:</b> ₹{opt_lvl['t1']} | <b>T2:</b> ₹{opt_lvl['t2']}\n"
            f"• <b>Greeks & OI:</b> Delta {g['delta']} | Theta {g['theta']}/day ({g['theta_burn_pct']}%) | IV {oc['iv']}% | PCR {oc['pcr']}\n"
        )

    hold_note = (
        "⏰ <b>BTST Rule:</b> Hold overnight & book gap-up/down at 9:16–9:25 AM tomorrow.\n"
        if is_btst
        else ""
    )

    reasons = ai_audit.get("reasons", [])
    reasons_block = "\n".join([f"• {r}" for r in reasons[:3]]) if reasons else "• Multi-timeframe structure & momentum aligned."
    warning = ai_audit.get("risk_warning", "Follow strict spot & option stop-loss.")

    return (
        f"{header}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Setup:</b> {pattern} [{session_win}]\n"
        f"{entry_line}"
        f"• <b>Strike Suggestion:</b> {strike}\n"
        f"• <b>Spot Stop Loss:</b> {sl} (-{sl_pts} pts)\n"
        f"• <b>Spot Target 1:</b> {t1} (Book 50%)\n"
        f"• <b>Spot Target 2:</b> {t2} (Trail SL to Cost)\n"
        f"• <b>Spot Target 3:</b> {t3} (1:4 Runner)\n"
        f"• <b>V4.8 Champion Score:</b> {score}/100 ({tier})\n"
        f"{greeks_block}"
        f"{hold_note}\n"
        f"<b>AI Chief Risk Officer Audit (PASS):</b>\n"
        f"{reasons_block}\n\n"
        f"⚠️ <b>Risk Warning:</b> {warning}\n"
        f"👉 <i>Execute manually on Dhan with strict SL.</i>"
    )


def maybe_send_hourly_report(now_ist, state, spot, sl_hits_today):
    """Sends hourly bot audit between 10:00 AM and 3:30 PM IST (only in first 10 mins of each hour)."""
    if now_ist.minute > 10:
        return
    hour = now_ist.hour
    if hour < 10 or hour > 15:
        return

    slot_key = f"{hour:02d}:00"
    if state.get("last_hourly_report_slot") == slot_key:
        return

    window_label = f"{hour - 1:02d}:00 – {hour:02d}:00"
    all_trades = state.get("trades", [])
    hour_trades = [t for t in all_trades if t.get("hour") == hour - 1]

    if hour_trades:
        lines = []
        perfect_count = 0
        for idx, t in enumerate(hour_trades, 1):
            outcome = evaluate_trade_outcome(t, spot) if spot > 0 else "⏳ Pending"
            if "T1" in outcome or "T2" in outcome or "T3" in outcome:
                perfect_count += 1
            lines.append(f"{idx}. <b>{t['strike']}</b> ({t['pattern']}) @ {t['entry']} → {outcome}")
        trades_summary = "\n".join(lines)
        report_msg = (
            f"📊 <b>V4.8 HOURLY BOT AUDIT ({window_label})</b>\n"
            f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
            f"🔢 Trades Given (Last 1 Hr): <b>{len(hour_trades)}</b> | Perfect: <b>{perfect_count}</b>\n\n"
            f"{trades_summary}\n\n"
            f"📈 Total Trades Today: <b>{len(all_trades)}/{MAX_SIGNALS_PER_DAY}</b> | SL Hits: <b>{sl_hits_today}/{MAX_SL_PER_DAY}</b>"
        )
    else:
        reasons = state.get("hourly_no_trade_reasons", [])
        unique_reasons = list(dict.fromkeys([r.split(": ", 1)[-1] for r in reasons[-8:]]))[:3]
        reason_text = "\n".join([f"• {r}" for r in unique_reasons]) if unique_reasons else "• Awaiting A+ V4.8 setup"
        report_msg = (
            f"📊 <b>V4.8 HOURLY BOT AUDIT ({window_label})</b>\n"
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


def run_single_cloud_check():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    print(f"V4.8 Cloud Scan Started at {today_str} {now_ist.strftime('%H:%M:%S IST')}")

    state = load_state(today_str)

    # Trading Off Day (Weekend Sat/Sun OR NSE Market Holiday) -> 3 Heartbeat Alerts (10 AM, 2 PM, 6 PM)
    if now_ist.weekday() >= 5 or today_str in MARKET_HOLIDAYS:
        handle_trading_off_day_heartbeat(now_ist, today_str, state)
        return

    current_hhmm = now_ist.hour * 100 + now_ist.minute
    if current_hhmm < 900 or current_hhmm > 1535:
        print("Outside active window (9:00 AM - 3:35 PM IST).")
        return

    if state.get("macro_events") is None:
        state["macro_events"] = get_todays_macro_events()

    is_blocked, block_reason, _ = check_macro_blackout(state["macro_events"])

    try:
        smart_api = connect_angel()
    except Exception as e:
        err_msg = f"SmartAPI Login Failed: {e}"
        print(f"⚠️ {err_msg}")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {err_msg}")
        handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=err_msg)
        save_state(state)
        return

    # 1. 9:00 AM Good Morning Alert
    if not state.get("morning_alert_sent", False):
        try:
            probe = evaluate_nifty_setup(smart_api, mode="INTRADAY")
        except Exception as e:
            probe = {"data_source": "FAILED", "api_warning": str(e)}

        spot = probe.get("spot", 0)
        pdh = probe.get("pdh", 0)
        pdl = probe.get("pdl", 0)
        pdc = probe.get("pdc", 0)
        d_src = probe.get("data_source", "FAILED")

        if d_src == "YAHOO_BACKUP":
            handle_api_health_alert(state, now_ist, "BACKUP_ACTIVE", issue_detail=probe.get("api_warning", ""), spot=spot)
        elif d_src == "FAILED":
            handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=probe.get("api_warning", ""), spot=0)

        feed_note = " (Yahoo Backup Feed)" if d_src == "YAHOO_BACKUP" else ""
        macro_lines = (
            "\n".join([f"  ⚠️ {ev['title']} ({ev['start']}–{ev['end']} IST)" for ev in state["macro_events"]])
            if state["macro_events"]
            else "  ✅ No High-Impact Macro Blackouts Today"
        )
        phase = "Pre-Market Analysis (Live entries at 9:30 AM)" if current_hhmm < 930 else "Live Market Active"
        morning_msg = (
            f"👑 <b>GOOD MORNING ADI — NIFTY OPTIONS KING V4.8 LIVE!</b>\n"
            f"📅 Date: {today_str} | ⏰ {now_ist.strftime('%I:%M %p')} IST\n"
            f"📡 Mode: <b>{phase}</b>{feed_note}\n"
            f"📊 NIFTY Spot: <b>{spot}</b>\n"
            f"🔺 PDH: {pdh} | 🔻 PDL: {pdl} | 📌 PDC: {pdc}\n"
            f"🧠 V4.8 Champion Engine: Pre-10 AM Breakout Guard + VWAP/EMA21 Reclaim + 15m-Aligned BOS/CHoCH + Option Greeks\n"
            f"🔒 Daily Locks: Max {MAX_SIGNALS_PER_DAY} Trades | Max {MAX_SL_PER_DAY} SL Stop | 10m Cooldown & 45m Same-Side SL Guard\n"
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
        notify_instant_blocker(
            state,
            now_ist,
            blocker_key=f"MACRO:{block_reason}",
            title="High-Impact Macro Event Blackout",
            detail=f"{block_reason} — Fresh entries paused until event window ends.",
        )
        save_state(state)
        return

    is_btst_window = (1510 <= current_hhmm <= 1525)
    scan_mode = "BTST" if is_btst_window else "INTRADAY"

    try:
        setup = evaluate_nifty_setup(smart_api, mode=scan_mode)
    except Exception as e:
        err_msg = f"Strategy Scan Exception: {e}"
        print(f"⚠️ {err_msg}")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {err_msg}")
        handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=err_msg)
        save_state(state)
        return

    spot = setup.get("spot", 0)
    data_source = setup.get("data_source", "FAILED")
    api_warning = setup.get("api_warning", "")

    if data_source == "ANGEL_ONE":
        handle_api_health_alert(state, now_ist, "OK", spot=spot)
    elif data_source == "YAHOO_BACKUP":
        handle_api_health_alert(state, now_ist, "BACKUP_ACTIVE", issue_detail=api_warning, spot=spot)
    else:
        handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=api_warning or setup.get("reason", ""), spot=spot)

    trades_today = state.get("trades", [])
    sl_hits_today = count_sl_hits_today(trades_today, spot, now_ist) if spot > 0 else 0

    # Instant Alert if 2nd SL hit just triggered daily trading lock
    if sl_hits_today >= MAX_SL_PER_DAY:
        notify_instant_blocker(
            state,
            now_ist,
            blocker_key="DAILY_MAX_SL_LOCK",
            title=f"Daily Max SL Lock Triggered ({sl_hits_today}/{MAX_SL_PER_DAY} SL Hit)",
            detail="Capital protection lock activated — no further trades will be given today.",
            spot=spot,
        )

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
                f"❓ <b>Reason:</b> {reason}\n"
                f"💡 No institutional closing edge detected."
            )
            state["btst_checked"] = True
            state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: BTST skipped ({reason})")
        else:
            ai_audit = validate_signal_with_gemini(setup)
            if ai_audit.get("decision") == "PASS":
                msg = format_v48_signal_alert(setup, ai_audit)
                if send_telegram_message(msg):
                    state["btst_checked"] = True
                    state["trades"].append({
                        "time": now_ist.strftime("%H:%M"),
                        "hour": now_ist.hour,
                        "mode": "BTST",
                        "side": setup["side"],
                        "pattern": setup["pattern"],
                        "strike": setup["strike"],
                        "entry": setup["spot"],
                        "sl": setup["sl"],
                        "t1": setup["target_1"],
                        "t2": setup["target_2"],
                        "t3": setup["target_3"],
                        "sl_hit": False,
                    })
            else:
                veto_reason = ai_audit.get("risk_warning", "AI Risk Officer Veto")
                send_telegram_message(
                    f"🌙 <b>BTST CLOSING SCAN (3:15 PM) — AI RISK VETO</b>\n"
                    f"📍 NIFTY Spot: <b>{spot}</b>\n"
                    f"🛡️ <b>AI Audit:</b> {veto_reason}"
                )
                state["btst_checked"] = True
        save_state(state)
        maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
        return

    # 3. Intraday Signal Checks (9:30 AM - 2:30 PM IST)
    if setup.get("status") != "POTENTIAL_SETUP":
        reason = setup.get("reason", "No valid V4.8 setup")
        print(f"Scan Result: NO_TRADE ({reason})")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {reason}")
        if "Option Guard Rejected" in reason:
            notify_instant_blocker(
                state,
                now_ist,
                blocker_key=f"OPT_GUARD:{now_ist.hour}:{reason[:35]}",
                title="Option Greeks / Spread Guard Blocked Setup",
                detail=reason,
                spot=spot,
            )
        save_state(state)
        maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
        return

    # Daily Trade & SL Locks
    if len(trades_today) >= MAX_SIGNALS_PER_DAY:
        msg = f"Daily Max Trades ({MAX_SIGNALS_PER_DAY}/{MAX_SIGNALS_PER_DAY}) reached"
        print(f"Scan Result: NO_TRADE ({msg})")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {msg}")
        notify_instant_blocker(
            state,
            now_ist,
            blocker_key="DAILY_MAX_TRADES_LOCK",
            title=f"Daily Max Trades Quota Completed ({MAX_SIGNALS_PER_DAY}/{MAX_SIGNALS_PER_DAY})",
            detail="All 3 daily signal slots used — no further alerts today.",
            spot=spot,
        )
        save_state(state)
        maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
        return

    if sl_hits_today >= MAX_SL_PER_DAY:
        msg = f"Daily Max SL Lock ({sl_hits_today}/{MAX_SL_PER_DAY}) hit — trading halted for today"
        print(f"Scan Result: NO_TRADE ({msg})")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {msg}")
        save_state(state)
        maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
        return

    # 10-Min General Cooldown Check
    last_sig_iso = state.get("last_signal_time")
    if last_sig_iso:
        try:
            elapsed = (now_ist - datetime.fromisoformat(last_sig_iso)).total_seconds()
            if elapsed < GENERAL_COOLDOWN_SEC:
                rem = int((GENERAL_COOLDOWN_SEC - elapsed) // 60) + 1
                msg = f"10m Cooldown active ({rem}m remaining)"
                print(f"Scan Result: NO_TRADE ({msg})")
                state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {msg}")
                save_state(state)
                maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
                return
        except Exception:
            pass

    # 45-Min Same-Side SL Cooldown Guard
    side = setup["side"]
    for t in reversed(trades_today):
        if t.get("side") == side and t.get("sl_hit") and t.get("sl_hit_time"):
            try:
                sl_elapsed = (now_ist - datetime.fromisoformat(t["sl_hit_time"])).total_seconds()
                if sl_elapsed < SAME_SIDE_SL_COOLDOWN_SEC:
                    rem = int((SAME_SIDE_SL_COOLDOWN_SEC - sl_elapsed) // 60) + 1
                    msg = f"45m Same-Side ({side}) SL Guard active ({rem}m remaining)"
                    print(f"Scan Result: NO_TRADE ({msg})")
                    state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {msg}")
                    notify_instant_blocker(
                        state,
                        now_ist,
                        blocker_key=f"SL_GUARD_{side}_{t.get('sl_hit_time')}",
                        title=f"45m Same-Side ({side}) SL Guard Blocked Setup",
                        detail=f"{setup['pattern']} ({setup['strike']}) skipped — {rem} mins left on {side} cooldown.",
                        spot=spot,
                    )
                    save_state(state)
                    maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
                    return
            except Exception:
                pass
            break

    # Gemini AI Chief Risk Officer Validation
    ai_audit = validate_signal_with_gemini(setup)
    if ai_audit.get("decision") != "PASS":
        veto_reason = ai_audit.get("risk_warning", "AI Risk Officer Veto")
        print(f"Scan Result: NO_TRADE (AI Veto: {veto_reason})")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: AI Veto ({veto_reason})")
        notify_instant_blocker(
            state,
            now_ist,
            blocker_key=f"AI_VETO:{now_ist.hour}:{setup['pattern']}:{side}",
            title=f"AI Chief Risk Officer Vetoed {setup['strike']} ({setup['pattern']})",
            detail=veto_reason,
            spot=spot,
        )
        save_state(state)
        maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
        return

    # Send Live V4.8 Signal Alert!
    alert_msg = format_v48_signal_alert(setup, ai_audit)
    if send_telegram_message(alert_msg):
        state["last_signal_time"] = now_ist.isoformat()
        state["trades"].append({
            "time": now_ist.strftime("%H:%M"),
            "hour": now_ist.hour,
            "mode": "INTRADAY",
            "side": setup["side"],
            "pattern": setup["pattern"],
            "strike": setup["strike"],
            "entry": setup["spot"],
            "sl": setup["sl"],
            "t1": setup["target_1"],
            "t2": setup["target_2"],
            "t3": setup["target_3"],
            "sl_hit": False,
        })
        save_state(state)
        print(f"✅ LIVE V4.8 SIGNAL SENT: {setup['strike']} ({setup['pattern']})")

    maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)


if __name__ == "__main__":
    run_single_cloud_check()