import os
import time
import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from strategy_engine import connect_angel, evaluate_nifty_setup
from telegram_notifier import send_telegram_message
from macro_filter import get_todays_macro_events, check_macro_blackout

STATE_FILE = "bot_state.json"
YAHOO_1M_CACHE_FILE = "yahoo_1m_cache.json"
IST = timezone(timedelta(hours=5, minutes=30))
BOT_VERSION = "V7.7"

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
                data.setdefault("critical_alert_sent", False)
                data.setdefault("backup_streak", 0)
                data.setdefault("notified_blockers", [])
                data.setdefault("v77_state", {})
                data.setdefault("last_trident_hourly_slot", None)
                data.setdefault("trident_hourly_statuses", [])
                data.setdefault("last_known_spot", 0.0)
                data.setdefault("v77_health", {"scans": 0, "angel": 0, "yahoo": 0, "fail": 0, "last_status": "NONE"})
                data.setdefault("trident_health", {"scans": 0, "angel": 0, "yahoo": 0, "fail": 0, "last_status": "NONE"})
                return data
        except Exception:
            pass
    return {
        "date": today_str,
        "engine_version": BOT_VERSION,
        "morning_alert_sent": False,
        "btst_checked": False,
        "macro_events": None,
        "last_signal_time": None,
        "last_hourly_report_slot": None,
        "last_trident_hourly_slot": None,
        "trident_hourly_statuses": [],
        "off_day_heartbeats": [],
        "trades": [],
        "hourly_no_trade_reasons": [],
        "api_health_state": "OK",
        "last_api_issue": "",
        "critical_alert_sent": False,
        "backup_streak": 0,
        "notified_blockers": [],
        "v77_state": {},
        "last_known_spot": 0.0,
        "v77_health": {"scans": 0, "angel": 0, "yahoo": 0, "fail": 0, "last_status": "NONE"},
        "trident_health": {"scans": 0, "angel": 0, "yahoo": 0, "fail": 0, "last_status": "NONE"},
    }


def save_state(state):
    state["engine_version"] = BOT_VERSION
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def _record_engine_health(state, key, feed_source, status_reason="OK"):
    """Har 3m scan ka real-work counter aur last status save kare."""
    h = state.setdefault(
        key,
        {"scans": 0, "angel": 0, "yahoo": 0, "fail": 0, "last_status": "NONE"},
    )
    h["scans"] += 1
    if feed_source in ("ANGEL", "ANGEL_ONE"):
        h["angel"] += 1
    elif feed_source in ("YAHOO", "YAHOO_BACKUP"):
        h["yahoo"] += 1
    else:
        h["fail"] += 1
    h["last_status"] = str(status_reason)[:60]
    return h


def _fetch_trident_bars_yahoo(symbol="^NSEI", range_str="5d"):
    """Yahoo Finance 1m fallback with 2-min local cache + query2 fallback for 429 protection."""
    now_ts = time.time()
    if os.path.exists(YAHOO_1M_CACHE_FILE):
        try:
            with open(YAHOO_1M_CACHE_FILE, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if (now_ts - float(cached.get("ts", 0))) < 120 and cached.get("bars"):
                return cached["bars"]
        except Exception:
            pass

    hosts = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }
    last_err = None
    for idx, host in enumerate(hosts):
        url = (
            f"https://{host}/v8/finance/chart/"
            f"{urllib.parse.quote(symbol)}?interval=1m&range={range_str}"
        )
        try:
            if idx > 0:
                time.sleep(2.5)
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            result = data["chart"]["result"][0]
            timestamps = result.get("timestamp", [])
            quote = result["indicators"]["quote"][0]
            opens = quote.get("open", [])
            highs = quote.get("high", [])
            lows = quote.get("low", [])
            closes = quote.get("close", [])

            bars = []
            for ts, o, h, l, c in zip(timestamps, opens, highs, lows, closes):
                if o is None or h is None or l is None or c is None:
                    continue
                dt_ist = datetime.fromtimestamp(ts, tz=IST)
                bars.append({
                    "ts": dt_ist.strftime("%Y-%m-%d %H:%M:%S"),
                    "open": round(float(o), 2),
                    "high": round(float(h), 2),
                    "low": round(float(l), 2),
                    "close": round(float(c), 2),
                })

            if bars:
                try:
                    with open(YAHOO_1M_CACHE_FILE, "w", encoding="utf-8") as f:
                        json.dump({"ts": now_ts, "bars": bars}, f)
                except Exception:
                    pass
                return bars
        except Exception as e:
            last_err = e
            continue

    raise last_err if last_err else RuntimeError("Yahoo 1m feed returned empty bars")


def notify_instant_blocker(state, now_ist, blocker_key, title, detail, spot=0):
    notified = state.setdefault("notified_blockers", [])
    if blocker_key in notified:
        return
    time_str = now_ist.strftime("%I:%M %p IST")
    spot_line = f"\n📊 Current NIFTY Spot: <b>{spot}</b>" if spot and spot > 0 else ""
    msg = (
        f"🔔 <b>INSTANT BOT BLOCKER ALERT ({time_str})</b>\n"
        f"⚠️ <b>Status:</b> {title}\n"
        f"📌 <b>Reason:</b> {detail}{spot_line}\n"
        f"🛡️ <i>{BOT_VERSION} Engine active and will resume signals automatically once cleared.</i>"
    )
    if send_telegram_message(msg):
        notified.append(blocker_key)
        save_state(state)


def handle_api_health_alert(state, now_ist, health_status, issue_detail="", spot=0):
    """
    ZERO COOLDOWN for CRITICAL_DOWN: Har failure par turant Telegram alert aayega
    jab tak feed restore na ho.
    """
    time_str = now_ist.strftime("%I:%M %p IST")
    was_critical = state.get("critical_alert_sent", False)

    if health_status == "OK":
        state["api_health_state"] = "OK"
        state["last_api_issue"] = ""
        state["backup_streak"] = 0
        if was_critical:
            msg = (
                f"✅ <b>BOT DATA FEED RESTORED ({time_str})</b>\n"
                f"📡 Angel One SmartAPI primary feed is back online.\n"
                f"📊 Current NIFTY Spot: <b>{spot}</b>"
            )
            if send_telegram_message(msg):
                state["critical_alert_sent"] = False
        save_state(state)
        return

    if health_status == "BACKUP_ACTIVE":
        state["api_health_state"] = "BACKUP_ACTIVE"
        state["last_api_issue"] = issue_detail
        state["backup_streak"] = state.get("backup_streak", 0) + 1
        print(f"🛡️ Silent Failover Active (Streak {state['backup_streak']}): Yahoo Backup running @ {spot} ({issue_detail})")
        if was_critical:
            msg = (
                f"✅ <b>BOT BACKUP FEED RESTORED ({time_str})</b>\n"
                f"🛡️ Switched to Yahoo Finance (^NSEI) Backup Feed @ <b>{spot}</b>."
            )
            if send_telegram_message(msg):
                state["critical_alert_sent"] = False
        save_state(state)
        return

    # CRITICAL_DOWN: ZERO COOLDOWN — har baar turant notify karo
    state["api_health_state"] = "CRITICAL_DOWN"
    state["last_api_issue"] = issue_detail
    msg = (
        f"🚨 <b>INSTANT BOT HEALTH ALERT ({time_str})</b>\n"
        f"❌ <b>Issue:</b> {issue_detail or 'Both Primary & Backup Data feeds unavailable'}\n"
        f"<i>(No cooldown — problem fix hone tak alert aayega)</i>"
    )
    if send_telegram_message(msg):
        state["critical_alert_sent"] = True
    save_state(state)


def handle_trading_off_day_heartbeat(now_ist, today_str, state):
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
        print(f"Trading Off Day ({today_str}) — {BOT_VERSION} Heartbeat standby ({now_ist.strftime('%H:%M IST')}).")
        return

    day_type = "Weekend" if now_ist.weekday() >= 5 else "Market Holiday"
    msg = (
        f"💓 <b>You will become Billionaire very soon, Jai Bholenaath</b>\n"
        f"📅 Date: {today_str} ({day_type})\n"
        f"⏰ Slot: <b>{slot_label}</b>\n"
        f"🛡️ Status: <b>{BOT_VERSION} Sweep & Reclaim Engine Active & Standby</b>\n"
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

    if side == "CE":
        if current_spot >= t2:
            return "✅ T2 Hit"
        if current_spot >= t1:
            return "✅ T1 Hit (Trail Cost)"
        if current_spot <= sl:
            return "❌ SL Hit"
        return f"⏳ Running ({round(current_spot - entry, 1):+} pts)"
    else:
        if current_spot <= t2:
            return "✅ T2 Hit"
        if current_spot <= t1:
            return "✅ T1 Hit (Trail Cost)"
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


def format_v77_signal_alert(setup):
    side = setup["side"]
    pattern = setup["pattern"]
    regime = setup.get("session_window", "INTRADAY")
    strike = setup["strike"]
    entry_spot = setup["spot"]
    max_chase = setup.get("max_chase", entry_spot)
    valid_sec = setup.get("valid_until_sec", 150)
    sl = setup["sl"]
    sl_pts = setup["sl_points"]
    t1 = setup["target_1"]
    t2 = setup["target_2"]
    score = setup["score"]
    tier = setup.get("score_tier", "High-Conviction")
    rec_lots = setup.get("rec_lots", 1)
    exp_tag = " [EXPIRY]" if setup.get("is_expiry") else ""
    feed_tag = " [Backup Feed]" if setup.get("data_source") == "YAHOO_BACKUP" else ""

    header = f"🚨 <b>NIFTY OPTIONS KING {BOT_VERSION} — {side} SIGNAL</b>{exp_tag}{feed_tag}"

    opt_lvl = setup.get("option_levels")
    oc = setup.get("option_chain")
    greeks_block = ""
    if opt_lvl and oc:
        g = oc["greeks"]
        greeks_block = (
            f"\n💎 <b>Option Contract ({opt_lvl['symbol']} | Exp: {opt_lvl['expiry']}):</b>\n"
            f"• <b>Option LTP Entry:</b> ₹{opt_lvl['entry']} | <b>SL:</b> ₹{opt_lvl['sl']} | <b>T1:</b> ₹{opt_lvl['t1']} | <b>T2:</b> ₹{opt_lvl['t2']}\n"
            f"• <b>Greeks & OI:</b> Delta {g.get('delta', 'N/A')} | IV {oc.get('iv', 'N/A')}% | PCR {oc.get('pcr', 'N/A')}\n"
        )

    return (
        f"{header}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Setup:</b> {pattern}\n"
        f"• <b>Regime:</b> {regime} | <b>Score:</b> {score}/100 ({tier})\n"
        f"• <b>Spot Entry:</b> <b>{entry_spot}</b> (Max Chase: <b>{max_chase}</b> | Valid: {valid_sec}s)\n"
        f"• <b>Strike Suggestion:</b> <b>{strike}</b> | <b>Rec. Lots:</b> {rec_lots} (₹2k Risk Cap)\n"
        f"• <b>Spot Stop Loss:</b> {sl} (-{sl_pts} pts)\n"
        f"• <b>Spot Target 1:</b> {t1} (Book 65% + Trail SL to Cost)\n"
        f"• <b>Spot Target 2:</b> {t2} (Book Remaining 35%)\n"
        f"{greeks_block}\n"
        f"👉 <i>Execute manually on Dhan within {valid_sec}s if Spot hasn't crossed Max Chase.</i>"
    )


def maybe_send_hourly_report(now_ist, state, spot, sl_hits_today):
    if now_ist.minute > 10:
        return
    hour = now_ist.hour
    if hour < 10 or hour > 15:
        return

    slot_key = f"{hour:02d}:00"
    if state.get("last_hourly_report_slot") == slot_key:
        return

    h = state.get("v77_health", {})
    health_line = (
        f"🩺 <b>Engine Health:</b> Scans: <code>{h.get('scans', 0)}</code> | "
        f"Angel: <code>{h.get('angel', 0)}</code> | Yahoo: <code>{h.get('yahoo', 0)}</code> | "
        f"Fail: <code>{h.get('fail', 0)}</code> | Last: <code>{h.get('last_status', 'NONE')}</code>"
    )

    window_label = f"{hour - 1:02d}:00 – {hour:02d}:00"
    all_trades = state.get("trades", [])
    hour_trades = [t for t in all_trades if t.get("hour") == hour - 1]

    if hour_trades:
        lines = []
        perfect_count = 0
        for idx, t in enumerate(hour_trades, 1):
            outcome = evaluate_trade_outcome(t, spot) if spot > 0 else "⏳ Pending"
            if "T1" in outcome or "T2" in outcome:
                perfect_count += 1
            lines.append(f"{idx}. <b>{t['strike']}</b> ({t['pattern']}) @ {t['entry']} → {outcome}")
        trades_summary = "\n".join(lines)
        report_msg = (
            f"📊 <b>{BOT_VERSION} HOURLY BOT AUDIT ({window_label})</b>\n"
            f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
            f"{health_line}\n"
            f"🔢 Trades Given (Last 1 Hr): <b>{len(hour_trades)}</b> | Targets Hit: <b>{perfect_count}</b>\n\n"
            f"{trades_summary}\n\n"
            f"📈 Total Trades Today: <b>{len(all_trades)}</b> | SL Hits: <b>{sl_hits_today}</b>"
        )
    else:
        reasons = state.get("hourly_no_trade_reasons", [])
        unique_reasons = list(dict.fromkeys([r.split(": ", 1)[-1] for r in reasons[-8:]]))[:3]
        reason_text = "\n".join([f"• {r}" for r in unique_reasons]) if unique_reasons else "• Awaiting liquidity sweep / flip retest"
        report_msg = (
            f"📊 <b>{BOT_VERSION} HOURLY BOT AUDIT ({window_label})</b>\n"
            f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
            f"{health_line}\n"
            f"🔢 Trades Given (Last 1 Hr): <b>0</b>\n\n"
            f"❓ <b>Trade Kyun Nahi Diya:</b>\n"
            f"{reason_text}\n\n"
            f"📈 Total Trades Today: <b>{len(all_trades)}</b> | SL Hits: <b>{sl_hits_today}</b>"
        )

    if send_telegram_message(report_msg):
        state["last_hourly_report_slot"] = slot_key
        state["hourly_no_trade_reasons"] = []
        state["v77_health"] = {"scans": 0, "angel": 0, "yahoo": 0, "fail": 0, "last_status": "RESET"}
        save_state(state)


def maybe_send_trident_hourly_report(now_ist, state, spot):
    if now_ist.minute < 15 or now_ist.minute > 25:
        return
    hour = now_ist.hour
    if hour < 10 or hour > 15:
        return

    slot_key = f"{hour:02d}:15"
    if state.get("last_trident_hourly_slot") == slot_key:
        return

    h = state.get("trident_health", {})
    health_line = (
        f"🩺 <b>Engine Health:</b> Scans: <code>{h.get('scans', 0)}</code> | "
        f"Angel: <code>{h.get('angel', 0)}</code> | Yahoo: <code>{h.get('yahoo', 0)}</code> | "
        f"Fail: <code>{h.get('fail', 0)}</code> | Last: <code>{h.get('last_status', 'NONE')}</code>"
    )

    window_label = f"{hour - 1:02d}:15 – {hour:02d}:15"
    statuses = state.get("trident_hourly_statuses", [])
    unique_statuses = list(dict.fromkeys([s.split(": ", 1)[-1] for s in statuses[-10:]]))[:4]
    status_text = "\n".join([f"• {s}" for s in unique_statuses]) if unique_statuses else "• Scanning 3m/5m/15m S&R zones"

    report_msg = (
        f"🔱 <b>TRIDENT S&R V1.0 HOURLY AUDIT ({window_label})</b>\n"
        f"📍 Current NIFTY Spot: <b>{spot}</b>\n"
        f"{health_line}\n\n"
        f"📋 <b>Last 1 Hr Scan Summary:</b>\n"
        f"{status_text}"
    )

    if send_telegram_message(report_msg):
        state["last_trident_hourly_slot"] = slot_key
        state["trident_hourly_statuses"] = []
        state["trident_health"] = {"scans": 0, "angel": 0, "yahoo": 0, "fail": 0, "last_status": "RESET"}
        save_state(state)


def notify_health_issue(state, now_ist, issue_key, msg_text):
    """ZERO COOLDOWN: Har error/feed fail par turant Telegram alert."""
    try:
        health = state.setdefault("health_alerts", {})
        if send_telegram_message(
            f"🚨 <b>BOT HEALTH ALERT</b>\n"
            f"{msg_text}\n"
            f"🕒 <i>{now_ist.strftime('%H:%M:%S IST')} (No cooldown)</i>"
        ):
            health[issue_key] = int(now_ist.timestamp())
            save_state(state)
    except Exception as _he:
        print(f"[HealthNotifyErr] {_he}")


def notify_health_recovered(state, now_ist, issue_key, msg_text):
    """Notify once when a previously alerted issue recovers."""
    try:
        health = state.get("health_alerts", {})
        if health.get(issue_key, 0) > 0:
            if send_telegram_message(
                f"✅ <b>BOT HEALTH RECOVERED</b>\n"
                f"{msg_text}\n"
                f"🕒 <i>{now_ist.strftime('%H:%M:%S IST')}</i>"
            ):
                health[issue_key] = 0
                save_state(state)
    except Exception as _re:
        print(f"[HealthRecoverErr] {_re}")


def run_single_cloud_check():
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    print(f"{BOT_VERSION} Cloud Scan Started at {today_str} {now_ist.strftime('%H:%M:%S IST')}")

    state = load_state(today_str)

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
        _record_engine_health(state, "v77_health", "NONE", "LOGIN_FAIL")
        handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=err_msg)
        save_state(state)
        return

    # 1. 9:00 AM Good Morning Alert (guarded to 08:45–09:35 so Render restarts never spam mid-day)
    if not state.get("morning_alert_sent", False) and (845 <= current_hhmm <= 935):
        try:
            probe = evaluate_nifty_setup(smart_api, mode="INTRADAY", persisted_state=state.get("v77_state"))
        except Exception as e:
            probe = {"data_source": "FAILED", "api_warning": str(e)}

        spot = probe.get("spot", 0)
        if spot and spot > 0:
            state["last_known_spot"] = spot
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
        phase = "Pre-Market Analysis (Live entries 09:40–14:45 IST)" if current_hhmm < 940 else "Live Market Active"
        morning_msg = (
            f"👑 <b>GOOD MORNING ADI — {BOT_VERSION} + 🔱 TRIDENT S&R V1.0 LIVE!</b>\n"
            f"📅 Date: {today_str} | ⏰ {now_ist.strftime('%I:%M %p')} IST\n"
            f"📡 Mode: <b>{phase}</b>{feed_note}\n"
            f"📊 NIFTY Spot: <b>{spot}</b>\n"
            f"🔺 PDH: {pdh} | 🔻 PDL: {pdl} | 📌 PDC: {pdc}\n"
            f"⚙️ <b>Engine:</b> V7.7 (PDH/PDL + ORB Sweep) + 🔱 Trident S&R V1.0 (3m/5m/15m Multi-TF)\n"
            f"🛡️ <b>Today's Macro Shield:</b>\n{macro_lines}"
        )
        if send_telegram_message(morning_msg):
            state["morning_alert_sent"] = True
            save_state(state)

    if current_hhmm < 915:
        save_state(state)
        return

    # Run Trident S&R V1.0 first, then pause 2s to reduce Angel One rate-limit collisions
    run_trident_cloud_step(smart_api, now_ist, state)
    time.sleep(2.0)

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

    # Pre-Warm Smart Wait for exact 3m candle close
    now_pre = datetime.now(IST)
    if now_pre.minute % 3 == 2:
        wait_sec = (60 - now_pre.second) + 2
        if 0 < wait_sec <= 65:
            print(f"Pre-warmed at {now_pre.strftime('%H:%M:%S')} IST -> waiting {wait_sec}s for exact 3m candle close...")
            time.sleep(wait_sec)
            now_ist = datetime.now(IST)

    try:
        setup = evaluate_nifty_setup(smart_api, mode="INTRADAY", persisted_state=state.get("v77_state"))
    except Exception as e:
        err_msg = f"Strategy Scan Exception: {e}"
        print(f"⚠️ {err_msg}")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {err_msg}")
        _record_engine_health(state, "v77_health", "NONE", f"ERR: {str(e)[:40]}")
        handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=err_msg)
        save_state(state)
        return

    if setup.get("v77_state"):
        state["v77_state"] = setup["v77_state"]

    spot = setup.get("spot", 0) or state.get("last_known_spot", 0.0)
    if setup.get("spot", 0) > 0:
        state["last_known_spot"] = setup["spot"]

    data_source = setup.get("data_source", "FAILED")
    api_warning = setup.get("api_warning", "")

    if data_source == "ANGEL_ONE":
        handle_api_health_alert(state, now_ist, "OK", spot=spot)
    elif data_source == "YAHOO_BACKUP":
        handle_api_health_alert(state, now_ist, "BACKUP_ACTIVE", issue_detail=api_warning, spot=spot)
    else:
        handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=api_warning or setup.get("reason", ""), spot=spot)

    v77_status = setup.get("status", "UNKNOWN")
    if v77_status != "POTENTIAL_SETUP":
        reason = setup.get("reason", "No valid V7.7 setup")
        _record_engine_health(state, "v77_health", data_source, reason)
        print(f"Scan Result: NO_TRADE ({reason})")
        state["hourly_no_trade_reasons"].append(f"{now_ist.strftime('%H:%M')}: {reason}")
        save_state(state)
        trades_today = state.get("trades", [])
        sl_hits_today = count_sl_hits_today(trades_today, spot, now_ist) if spot > 0 else 0
        maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)
        return

    _record_engine_health(state, "v77_health", data_source, "SIGNAL")
    trades_today = state.get("trades", [])
    sl_hits_today = count_sl_hits_today(trades_today, spot, now_ist) if spot > 0 else 0

    # Send Live Signal Alert directly (100% Pure Python V7.7)
    alert_msg = format_v77_signal_alert(setup)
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
        print(f"✅ LIVE {BOT_VERSION} SIGNAL SENT: {setup['strike']} ({setup['pattern']})")

    maybe_send_hourly_report(now_ist, state, spot, sl_hits_today)


def run_trident_cloud_step(smart_api, now_ist, state):
    bars_1m = []
    feed_source = "NONE"
    spot = state.get("last_known_spot", 0.0)
    angel_err = None
    yahoo_err = None

    try:
        from trident_engine import evaluate_trident_live
        start_ist = now_ist - timedelta(days=5)
        params = {
            "exchange": "NSE",
            "symboltoken": "99926000",
            "interval": "ONE_MINUTE",
            "fromdate": start_ist.strftime("%Y-%m-%d 09:15"),
            "todate": now_ist.strftime("%Y-%m-%d %H:%M"),
        }

        # 1) Primary: Angel One SmartAPI (clean spacing to avoid rate limit)
        try:
            time.sleep(2.0)
            resp = smart_api.getCandleData(params)
            raw = resp.get("data", []) if isinstance(resp, dict) else []
            if not raw:
                time.sleep(3.5)
                resp = smart_api.getCandleData(params)
                raw = resp.get("data", []) if isinstance(resp, dict) else []
            bars_1m = [
                {
                    "ts": str(r[0]).replace("T", " ")[:19],
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                }
                for r in raw if len(r) >= 5
            ]
            if bars_1m:
                feed_source = "ANGEL"
        except Exception as ae:
            angel_err = str(ae)[:120]
            print(f"Trident Angel feed warning: {angel_err}")

        # 2) Fallback: Yahoo Finance ^NSEI (2-min cache + query2 fallback)
        if not bars_1m:
            try:
                bars_1m = _fetch_trident_bars_yahoo("^NSEI", range_str="5d")
                if bars_1m:
                    feed_source = "YAHOO"
                    print("🛡️ Trident switched to Yahoo Finance (^NSEI) Backup Feed.")
            except Exception as ye:
                yahoo_err = str(ye)[:120]
                print(f"Trident Yahoo backup warning: {yahoo_err}")

        # 3) Evaluate Trident Engine + Track Real Work
        if bars_1m:
            spot = bars_1m[-1]["close"]
            state["last_known_spot"] = spot
            notify_health_recovered(state, now_ist, "trident_feed", "Trident S&R V1.0 data feed recovered.")

            # NOTE: evaluate_trident_live(..., dry_run=False) already sends the Telegram card!
            res = evaluate_trident_live(
                bars_1m,
                smart_api if feed_source == "ANGEL" else None,
                dry_run=False,
            )
            status = res.get("status", "UNKNOWN") if isinstance(res, dict) else str(res)
            reason = res.get("reason", status) if isinstance(res, dict) else status
            print(f"Trident V1.0 Cloud Status ({feed_source}): {status}")

            _record_engine_health(state, "trident_health", feed_source, status)
            state.setdefault("trident_hourly_statuses", []).append(
                f"{now_ist.strftime('%H:%M')}: {reason}"
            )
        else:
            _record_engine_health(state, "trident_health", "NONE", "DATA_FAIL")
            state.setdefault("trident_hourly_statuses", []).append(
                f"{now_ist.strftime('%H:%M')}: DATA_FAIL (Angel + Yahoo)"
            )
            notify_health_issue(
                state,
                now_ist,
                "trident_feed",
                f"<b>Trident S&R V1.0:</b> Dono feeds fail ho gaye.\n"
                f"Angel: <code>{angel_err or 'empty'}</code>\n"
                f"Yahoo: <code>{yahoo_err or 'empty'}</code>",
            )

        save_state(state)

    except Exception as e:
        print(f"Trident V1.0 Cloud Warning: {e}")
        _record_engine_health(state, "trident_health", "NONE", f"ERR: {str(e)[:40]}")
        state.setdefault("trident_hourly_statuses", []).append(
            f"{now_ist.strftime('%H:%M')}: ERR ({str(e)[:60]})"
        )
        notify_health_issue(
            state,
            now_ist,
            "trident_exc",
            f"<b>Trident S&R V1.0 Exception:</b>\n<code>{str(e)[:200]}</code>",
        )
        save_state(state)

    # 4) ALWAYS run Trident :15 audit check outside `if bars_1m:`
    try:
        maybe_send_trident_hourly_report(now_ist, state, spot)
    except Exception as he:
        print(f"Trident hourly report warning: {he}")
        notify_health_issue(
            state,
            now_ist,
            "trident_audit",
            f"<b>Trident S&R V1.0 Audit Error:</b>\n<code>{str(he)[:200]}</code>",
        )


if __name__ == "__main__":
    run_single_cloud_check()