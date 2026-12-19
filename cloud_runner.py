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
TRIDENT_STATE_FILE = "trident_state.json"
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


def _empty_health():
    return {
        "scans": 0,
        "angel": 0,
        "yahoo": 0,
        "fail": 0,
        "stale": 0,
        "exceptions": 0,
        "missed_tech": [],
        "last_status": "NONE",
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
                data.setdefault("closing_summary_sent", False)
                data.setdefault("last_known_spot", 0.0)
                data.setdefault("v77_health", _empty_health())
                data.setdefault("trident_health", _empty_health())
                data.setdefault("trident_trades_today", [])
                return data
        except Exception:
            pass
    return {
        "date": today_str,
        "engine_version": BOT_VERSION,
        "morning_alert_sent": False,
        "closing_summary_sent": False,
        "btst_checked": False,
        "macro_events": None,
        "last_signal_time": None,
        "last_hourly_report_slot": None,
        "last_trident_hourly_slot": None,
        "off_day_heartbeats": [],
        "trades": [],
        "trident_trades_today": [],
        "api_health_state": "OK",
        "last_api_issue": "",
        "critical_alert_sent": False,
        "backup_streak": 0,
        "notified_blockers": [],
        "v77_state": {},
        "last_known_spot": 0.0,
        "v77_health": _empty_health(),
        "trident_health": _empty_health(),
    }


def save_state(state):
    state["engine_version"] = BOT_VERSION
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def _record_engine_health(state, key, feed_source, status_reason="OK", stale=False, is_exc=False, tech_miss=None):
    h = state.setdefault(key, _empty_health())
    h.setdefault("stale", 0)
    h.setdefault("exceptions", 0)
    h.setdefault("missed_tech", [])
    h["scans"] += 1
    if feed_source in ("ANGEL", "ANGEL_ONE"):
        h["angel"] += 1
    elif feed_source in ("YAHOO", "YAHOO_BACKUP"):
        h["yahoo"] += 1
    else:
        h["fail"] += 1
    if stale:
        h["stale"] += 1
    if is_exc:
        h["exceptions"] += 1
    if tech_miss:
        h["missed_tech"].append(str(tech_miss)[:120])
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


def handle_api_health_alert(state, now_ist, health_status, issue_detail="", spot=0):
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
                f"📊 NIFTY Spot: <b>{spot}</b>"
            )
            if send_telegram_message(msg):
                state["critical_alert_sent"] = False
        save_state(state)
        return

    if health_status == "BACKUP_ACTIVE":
        state["api_health_state"] = "BACKUP_ACTIVE"
        state["last_api_issue"] = issue_detail
        state["backup_streak"] = state.get("backup_streak", 0) + 1
        if was_critical:
            msg = (
                f"✅ <b>BOT BACKUP FEED RESTORED ({time_str})</b>\n"
                f"🛡️ Yahoo Finance (^NSEI) Backup Feed active @ <b>{spot}</b>."
            )
            if send_telegram_message(msg):
                state["critical_alert_sent"] = False
        save_state(state)
        return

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
        return
    if now_ist.weekday() >= 5:
        return

    day_type = "Weekend" if now_ist.weekday() >= 5 else "Market Holiday"
    msg = (
        f"💓 <b>You will become Billionaire very soon, Jai Bholenaath</b>\n"
        f"📅 Date: {today_str} ({day_type})\n"
        f"⏰ Slot: <b>{slot_label}</b>\n"
        f"🛡️ Status: <b>{BOT_VERSION} Standby</b>"
    )
    if send_telegram_message(msg):
        sent_slots.append(slot)
        save_state(state)


def track_and_reply_v77_trades(state, spot, now_ist):
    """Sends native Telegram reply alerts under the original V7.7 signal card on T1/T2/SL hit."""
    hhmm = now_ist.hour * 100 + now_ist.minute
    if spot <= 0 or hhmm > 1530:
        return 0
    sl_count = 0
    for t in state.get("trades", []):
        side = t["side"]
        entry = float(t["entry"])
        sl = float(t["sl"])
        t1 = float(t["t1"])
        t2 = float(t["t2"])
        reply_id = t.get("msg_id")

        if t.get("closed"):
            if t.get("sl_hit"):
                sl_count += 1
            continue

        if side == "CE":
            if not t.get("t1_hit") and spot >= t1:
                t["t1_hit"] = True
                pts = round(t1 - entry, 1)
                t["points_booked"] = t.get("points_booked", 0.0) + pts
                send_telegram_message(
                    f"✅ <b>V7.7 T1 HIT (+{pts} pts)</b> | <code>{t['strike']}</code>\n"
                    f"⚡ Book 50% & Trail SL to Cost (<code>{entry:.2f}</code>)",
                    reply_to_message_id=reply_id,
                )
            if t.get("t1_hit") and not t.get("t2_hit") and spot >= t2:
                t["t2_hit"] = True
                t["closed"] = True
                pts = round(t2 - entry, 1)
                t["points_booked"] = pts
                send_telegram_message(
                    f"🎯 <b>V7.7 T2 HIT (+{pts} pts) — FULL BOOK</b> | <code>{t['strike']}</code>",
                    reply_to_message_id=reply_id,
                )
            if not t.get("closed") and spot <= (entry if t.get("t1_hit") else sl):
                t["closed"] = True
                if t.get("t1_hit"):
                    send_telegram_message(
                        f"🔒 <b>V7.7 TRAIL EXIT @ COST</b> | <code>{t['strike']}</code>",
                        reply_to_message_id=reply_id,
                    )
                else:
                    t["sl_hit"] = True
                    t["sl_hit_time"] = now_ist.isoformat()
                    t["points_booked"] = round(sl - entry, 1)
                    sl_count += 1
                    send_telegram_message(
                        f"🛑 <b>V7.7 SL HIT ({t['points_booked']} pts)</b> | <code>{t['strike']}</code>",
                        reply_to_message_id=reply_id,
                    )
        else:
            if not t.get("t1_hit") and spot <= t1:
                t["t1_hit"] = True
                pts = round(entry - t1, 1)
                t["points_booked"] = t.get("points_booked", 0.0) + pts
                send_telegram_message(
                    f"✅ <b>V7.7 T1 HIT (+{pts} pts)</b> | <code>{t['strike']}</code>\n"
                    f"⚡ Book 50% & Trail SL to Cost (<code>{entry:.2f}</code>)",
                    reply_to_message_id=reply_id,
                )
            if t.get("t1_hit") and not t.get("t2_hit") and spot <= t2:
                t["t2_hit"] = True
                t["closed"] = True
                pts = round(entry - t2, 1)
                t["points_booked"] = pts
                send_telegram_message(
                    f"🎯 <b>V7.7 T2 HIT (+{pts} pts) — FULL BOOK</b> | <code>{t['strike']}</code>",
                    reply_to_message_id=reply_id,
                )
            if not t.get("closed") and spot >= (entry if t.get("t1_hit") else sl):
                t["closed"] = True
                if t.get("t1_hit"):
                    send_telegram_message(
                        f"🔒 <b>V7.7 TRAIL EXIT @ COST</b> | <code>{t['strike']}</code>",
                        reply_to_message_id=reply_id,
                    )
                else:
                    t["sl_hit"] = True
                    t["sl_hit_time"] = now_ist.isoformat()
                    t["points_booked"] = round(entry - sl, 1)
                    sl_count += 1
                    send_telegram_message(
                        f"🛑 <b>V7.7 SL HIT ({t['points_booked']} pts)</b> | <code>{t['strike']}</code>",
                        reply_to_message_id=reply_id,
                    )
    return sl_count


def format_v77_signal_alert(setup):
    """Compact, 1-second readable V7.7 Signal Card."""
    side = setup["side"]
    side_dots = "🟢🟢" if side == "CE" else "🔴🔴"
    pattern = setup["pattern"]
    strike = setup["strike"]
    strike_clean = f"NIFTY {str(strike).replace(' ', '')}"
    entry_spot = setup["spot"]
    sl = setup["sl"]
    sl_pts = setup["sl_points"]
    t1 = setup["target_1"]
    t2 = setup["target_2"]
    score = setup["score"]
    tier = "A+" if score >= 75 else "HC"
    now_str = datetime.now(IST).strftime("%H:%M")

    t1_pts = round(abs(t1 - entry_spot), 0)
    t2_pts = round(abs(t2 - entry_spot), 0)

    opt_line = ""
    opt = setup.get("option_levels") or {}
    opt_sl = setup.get("opt_sl") or opt.get("sl")
    opt_t1 = setup.get("opt_t1") or opt.get("t1")
    opt_t2 = setup.get("opt_t2") or opt.get("t2")
    if opt_sl and opt_t1 and opt_t2:
        opt_line = f"💰 <b>OPT    :</b> SL ₹{opt_sl} | T1 ₹{opt_t1} | T2 ₹{opt_t2}\n"

    return (
        f"{side_dots} <b>BUY {strike}  [V7.7]</b> {side_dots}\n"
        f"⏱ <i>{now_str} IST  |  Score: {score} ({tier})</i>\n\n"
        f"▶ <b>OPTION :</b> {strike_clean}\n"
        f"{opt_line}"
        f"📊 <b>SPOT   :</b> <code>{entry_spot}</code>\n"
        f"🛑 <b>SL     :</b> <code>{sl}</code> (-{sl_pts} pts)\n"
        f"🎯 <b>T1     :</b> <code>{t1}</code> (+{t1_pts:.0f})\n"
        f"🎯 <b>T2     :</b> <code>{t2}</code> (+{t2_pts:.0f})\n\n"
        f"ℹ️ <i>{pattern}</i>"
    )


def _format_hourly_health_audit(engine_label, emoji, window_label, spot, h):
    missed = h.get("missed_tech", [])
    miss_block = (
        "\n".join([f"• {m}" for m in missed[-5:]])
        if missed
        else "• None — clean run"
    )
    engine_state = "🟢 ACTIVE" if h.get("exceptions", 0) == 0 and h.get("fail", 0) == 0 else "⚠️ CHECK NEEDED"
    return (
        f"{emoji} <b>{engine_label} HOURLY HEALTH AUDIT ({window_label})</b>\n"
        f"📍 Spot: <b>{spot}</b> | Engine: <b>{engine_state}</b>\n\n"
        f"🩺 <b>System Health (Last 1 Hr):</b>\n"
        f"• Scans: <code>{h.get('scans', 0)}</code> | Angel: <code>{h.get('angel', 0)}</code> | Yahoo: <code>{h.get('yahoo', 0)}</code> | Fail: <code>{h.get('fail', 0)}</code>\n"
        f"• Stale / Missing Data: <code>{h.get('stale', 0)}</code> | Exceptions: <code>{h.get('exceptions', 0)}</code>\n\n"
        f"⚠️ <b>Missed Potential Trades (Tech Issue Only):</b> <code>{len(missed)}</code>\n"
        f"{miss_block}"
    )


def maybe_send_hourly_report(now_ist, state, spot):
    hhmm = now_ist.hour * 100 + now_ist.minute
    if hhmm < 1130 or hhmm > 1145:
        return
    slot_key = "11:30"
    if state.get("last_hourly_report_slot") == slot_key:
        return

    report_msg = _format_hourly_health_audit(
        "V7.7", "🛡️", "09:15 – 11:30", spot, state.get("v77_health", _empty_health())
    )
    if send_telegram_message(report_msg):
        state["last_hourly_report_slot"] = slot_key
        state["v77_health"] = _empty_health()
        save_state(state)


def maybe_send_trident_hourly_report(now_ist, state, spot):
    hhmm = now_ist.hour * 100 + now_ist.minute
    if hhmm < 1130 or hhmm > 1145:
        return
    slot_key = "11:30"
    if state.get("last_trident_hourly_slot") == slot_key:
        return

    report_msg = _format_hourly_health_audit(
        "TRIDENT V1.0", "🔱", "09:15 – 11:30", spot, state.get("trident_health", _empty_health())
    )
    if send_telegram_message(report_msg):
        state["last_trident_hourly_slot"] = slot_key
        state["trident_health"] = _empty_health()
        save_state(state)


def maybe_send_closing_summary(now_ist, state, today_str):
    """15:15 IST Market Close Report — Complete Day Scoreboard for V7.7 + Trident."""
    hhmm = now_ist.hour * 100 + now_ist.minute
    if hhmm < 1515 or hhmm > 1535 or state.get("closing_summary_sent", False):
        return

    v_trades = state.get("trades", [])
    v_tgt = sum(1 for t in v_trades if t.get("t1_hit") or t.get("t2_hit"))
    v_sl = sum(1 for t in v_trades if t.get("sl_hit"))
    v_gain = round(sum(float(t.get("points_booked", 0.0)) for t in v_trades if float(t.get("points_booked", 0.0)) > 0), 1)
    v_loss = round(sum(float(t.get("points_booked", 0.0)) for t in v_trades if float(t.get("points_booked", 0.0)) < 0), 1)
    v_net = round(v_gain + v_loss, 1)

    t_trades = state.get("trident_trades_today", [])
    t_tgt = sum(1 for t in t_trades if t.get("t1_done") or t.get("t2_done"))
    t_sl = sum(1 for t in t_trades if t.get("sl_hit"))
    t_gain = round(sum(float(t.get("points_booked", 0.0)) for t in t_trades if float(t.get("points_booked", 0.0)) > 0), 1)
    t_loss = round(sum(float(t.get("points_booked", 0.0)) for t in t_trades if float(t.get("points_booked", 0.0)) < 0), 1)
    t_net = round(t_gain + t_loss, 1)

    tot_tr = len(v_trades) + len(t_trades)
    tot_tgt = v_tgt + t_tgt
    tot_sl = v_sl + t_sl
    tot_net = round(v_net + t_net, 1)

    msg = (
        f"🏁 <b>MARKET CLOSE SUMMARY — {today_str} (15:15 IST)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👑 <b>V7.7 Engine</b>\n"
        f"• Trades: <b>{len(v_trades)}</b> | Targets Hit: <b>{v_tgt}</b> | SL Hits: <b>{v_sl}</b>\n"
        f"• Points Gained: <code>+{v_gain}</code> | Lost: <code>{v_loss}</code> | Net: <b>{v_net:+} pts</b>\n\n"
        f"🔱 <b>Trident S&R V1.0</b>\n"
        f"• Trades: <b>{len(t_trades)}</b> | Targets Hit: <b>{t_tgt}</b> | SL Hits: <b>{t_sl}</b>\n"
        f"• Points Gained: <code>+{t_gain}</code> | Lost: <code>{t_loss}</code> | Net: <b>{t_net:+} pts</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>COMBINED DAY TOTAL</b>\n"
        f"• Total Trades: <b>{tot_tr}</b> (Targets: <b>{tot_tgt}</b> | SL: <b>{tot_sl}</b>)\n"
        f"• Total Points: <b>{tot_net:+} pts net</b>"
    )
    if send_telegram_message(msg):
        state["closing_summary_sent"] = True
        save_state(state)


def notify_health_issue(state, now_ist, issue_key, msg_text):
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
        _record_engine_health(state, "v77_health", "NONE", "LOGIN_FAIL", is_exc=True, tech_miss=err_msg)
        handle_api_health_alert(state, now_ist, "CRITICAL_DOWN", issue_detail=err_msg)
        save_state(state)
        return

    # 1. 09:00 AM Strict Pre-Flight Good Morning Check (NO false LIVE! message)
    if not state.get("morning_alert_sent", False) and (845 <= current_hhmm <= 935):
        v77_ok, trident_ok = False, False
        v77_err, trident_err = "", ""
        probe = {}

        try:
            probe = evaluate_nifty_setup(smart_api, mode="INTRADAY", persisted_state=state.get("v77_state"))
            if probe.get("data_source") != "FAILED" and probe.get("spot", 0) > 0 and probe.get("pdh", 0) > 0:
                v77_ok = True
            else:
                v77_err = probe.get("api_warning") or probe.get("reason") or "Invalid spot/PDH/PDL"
        except Exception as e:
            v77_err = str(e)[:120]

        try:
            from trident_engine import evaluate_trident_live
            _ = evaluate_trident_live  # import verification
            trident_ok = True
        except Exception as e:
            trident_err = str(e)[:120]

        if v77_ok and trident_ok:
            spot = probe.get("spot", 0)
            state["last_known_spot"] = spot
            pdh, pdl, pdc = probe.get("pdh", 0), probe.get("pdl", 0), probe.get("pdc", 0)
            d_src = probe.get("data_source", "ANGEL_ONE")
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
        else:
            fail_msg = (
                f"🚨 <b>MORNING STARTUP CHECK FAILED ({now_ist.strftime('%I:%M %p IST')})</b>\n"
                f"• V7.7: {'🟢 OK' if v77_ok else f'❌ {v77_err}'}\n"
                f"• Trident V1.0: {'🟢 OK' if trident_ok else f'❌ {trident_err}'}\n"
                f"<i>LIVE! alert blocked until both engines pass check.</i>"
            )
            send_telegram_message(fail_msg)
            save_state(state)

    if current_hhmm < 915:
        save_state(state)
        return

    # 2. Run Trident S&R V1.0 first & reuse its 1m -> 5m bars for V7.7 (Single Shared Fetch)
    shared_bars_1m, shared_feed_src = run_trident_cloud_step(smart_api, now_ist, state)
    shared_m5 = None
    shared_m5_src = None
    if shared_bars_1m:
        try:
            from trident_engine import aggregate_bars_from_1m
            raw_m5 = aggregate_bars_from_1m(shared_bars_1m, 5)
            shared_m5 = [
                {
                    "ts": b["ts"],
                    "open": float(b["open"]),
                    "high": float(b["high"]),
                    "low": float(b["low"]),
                    "close": float(b["close"]),
                    "volume": 0.0,
                }
                for b in raw_m5
            ]
            shared_m5_src = "ANGEL_ONE" if shared_feed_src == "ANGEL" else ("YAHOO_BACKUP" if shared_feed_src == "YAHOO" else "FAILED")
        except Exception as _agg_err:
            print(f"Shared 5m aggregation skipped: {_agg_err}")

    if is_blocked:
        save_state(state)
        maybe_send_closing_summary(now_ist, state, today_str)
        return

    # 3. Evaluate V7.7
    try:
        setup = evaluate_nifty_setup(
            smart_api,
            mode="INTRADAY",
            persisted_state=state.get("v77_state"),
            preloaded_m5_candles=shared_m5,
            preloaded_source=shared_m5_src,
        )
    except Exception as e:
        err_msg = f"V7.7 Exception: {str(e)[:80]}"
        _record_engine_health(state, "v77_health", "NONE", err_msg, is_exc=True, tech_miss=err_msg)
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

    # Track active V7.7 trades & send threaded T1/T2/SL replies
    track_and_reply_v77_trades(state, spot, now_ist)

    if setup.get("status") != "POTENTIAL_SETUP":
        reason = setup.get("reason", "No valid V7.7 setup")
        _record_engine_health(state, "v77_health", data_source, reason, stale=(data_source == "FAILED"))
        save_state(state)
        maybe_send_hourly_report(now_ist, state, spot)
        maybe_send_closing_summary(now_ist, state, today_str)
        return

    # V7.7 Active Trade Lock: no new trade while one is open (unless SL hit), and 20-min cooldown
    active_v77 = [t for t in state.get("trades", []) if not t.get("closed") and not t.get("t1_hit") and not t.get("sl_hit")]
    last_sig_iso = state.get("last_signal_time")
    last_v77_was_sl = bool(state.get("trades") and state["trades"][-1].get("sl_hit"))
    if active_v77:
        _record_engine_health(state, "v77_health", data_source, "IN_TRADE_LOCK")
        save_state(state)
        maybe_send_hourly_report(now_ist, state, spot)
        maybe_send_closing_summary(now_ist, state, today_str)
        return
    if last_sig_iso and not last_v77_was_sl:
        elapsed = (now_ist - datetime.fromisoformat(last_sig_iso)).total_seconds()
        if elapsed < 1200:
            _record_engine_health(state, "v77_health", data_source, "COOLDOWN_20M")
            save_state(state)
            maybe_send_hourly_report(now_ist, state, spot)
            maybe_send_closing_summary(now_ist, state, today_str)
            return

    # Send Compact V7.7 Signal Card & save msg_id for reply threading
    alert_msg = format_v77_signal_alert(setup)
    msg_id = send_telegram_message(alert_msg, return_message_id=True)
    if msg_id:
        _record_engine_health(state, "v77_health", data_source, "SIGNAL")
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
            "msg_id": msg_id,
            "sl_hit": False,
            "t1_hit": False,
            "t2_hit": False,
            "closed": False,
            "points_booked": 0.0,
        })
        save_state(state)
    else:
        _record_engine_health(
            state,
            "v77_health",
            data_source,
            "TG_SEND_FAIL",
            is_exc=True,
            tech_miss=f"{setup['strike']} signal failed to send on Telegram",
        )
        save_state(state)

    maybe_send_hourly_report(now_ist, state, spot)
    maybe_send_closing_summary(now_ist, state, today_str)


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

        if not bars_1m:
            try:
                bars_1m = _fetch_trident_bars_yahoo("^NSEI", range_str="5d")
                if bars_1m:
                    feed_source = "YAHOO"
            except Exception as ye:
                yahoo_err = str(ye)[:120]

        if bars_1m:
            spot = bars_1m[-1]["close"]
            state["last_known_spot"] = spot
            notify_health_recovered(state, now_ist, "trident_feed", "Trident S&R V1.0 data feed recovered.")

            res = evaluate_trident_live(
                bars_1m,
                smart_api if feed_source == "ANGEL" else None,
                dry_run=False,
            )
            status = res.get("status", "UNKNOWN") if isinstance(res, dict) else str(res)
            _record_engine_health(state, "trident_health", feed_source, status)
            if status == "SIGNAL" and isinstance(res, dict) and res.get("signal"):
                sg = res["signal"]
                state.setdefault("trident_trades_today", []).append({
                    "time": sg.get("time"),
                    "side": sg.get("side"),
                    "strike": sg.get("strike"),
                    "entry": sg.get("entry"),
                    "t1_done": False,
                    "t2_done": False,
                    "sl_hit": False,
                    "points_booked": 0.0,
                })
        else:
            _record_engine_health(state, "trident_health", "NONE", "DATA_FAIL", stale=True)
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
        _record_engine_health(state, "trident_health", "NONE", "ERR", is_exc=True, tech_miss=f"Trident exception: {str(e)[:80]}")
        notify_health_issue(
            state,
            now_ist,
            "trident_exc",
            f"<b>Trident S&R V1.0 Exception:</b>\n<code>{str(e)[:200]}</code>",
        )
        save_state(state)

    try:
        maybe_send_trident_hourly_report(now_ist, state, spot)
    except Exception as he:
        notify_health_issue(
            state,
            now_ist,
            "trident_audit",
            f"<b>Trident S&R V1.0 Audit Error:</b>\n<code>{str(he)[:200]}</code>",
        )

    return bars_1m, feed_source


if __name__ == "__main__":
    run_single_cloud_check()