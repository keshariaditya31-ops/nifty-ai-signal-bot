import os
import json
from datetime import datetime, timezone, timedelta
from strategy_engine import get_itm_strike
from telegram_notifier import send_telegram_message

IST = timezone(timedelta(hours=5, minutes=30))
TRIDENT_STATE_FILE = "trident_state.json"


def _ema(prev, val, period):
    if prev is None:
        return val
    k = 2.0 / (period + 1.0)
    return val * k + prev * (1.0 - k)


def _floor_bucket(dt, tf_min):
    anchor = dt.replace(hour=9, minute=15, second=0, microsecond=0)
    elapsed = int((dt - anchor).total_seconds() // 60)
    idx = max(0, elapsed // tf_min)
    return anchor + timedelta(minutes=idx * tf_min)


def aggregate_bars_from_1m(bars_1m, tf_min):
    seen = set()
    clean = []
    for b in sorted(bars_1m, key=lambda x: x["ts"]):
        if b["ts"] not in seen:
            seen.add(b["ts"])
            clean.append(b)

    buckets = {}
    counts = {}
    for b in clean:
        dt = datetime.strptime(b["ts"][:19], "%Y-%m-%d %H:%M:%S")
        hhmm = dt.hour * 100 + dt.minute
        if hhmm < 915 or hhmm > 1529:
            continue
        b_start = _floor_bucket(dt, tf_min)
        key = b_start.strftime("%Y-%m-%d %H:%M:%S")
        if key not in buckets:
            buckets[key] = {
                "ts": key,
                "open": float(b["open"]),
                "high": float(b["high"]),
                "low": float(b["low"]),
                "close": float(b["close"]),
            }
            counts[key] = 1
        else:
            cur = buckets[key]
            cur["high"] = max(cur["high"], float(b["high"]))
            cur["low"] = min(cur["low"], float(b["low"]))
            cur["close"] = float(b["close"])
            counts[key] += 1

    return [buckets[k] for k in sorted(buckets.keys()) if counts[k] == tf_min]


def _build_major_sr_levels(prev_days_bars, cur_day_bars, orh, orl):
    raw = []
    for d_bars in prev_days_bars[-3:]:
        if not d_bars:
            continue
        raw.append(("PDH", max(x["high"] for x in d_bars)))
        raw.append(("PDL", min(x["low"] for x in d_bars)))
        for i in range(5, len(d_bars) - 5):
            h, l = d_bars[i]["high"], d_bars[i]["low"]
            if h >= max(x["high"] for x in d_bars[i - 5 : i + 6]):
                drop = h - min(x["low"] for x in d_bars[i : min(len(d_bars), i + 12)])
                if drop >= 40.0:
                    raw.append(("SWING HIGH", h))
            if l <= min(x["low"] for x in d_bars[i - 5 : i + 6]):
                rise = max(x["high"] for x in d_bars[i : min(len(d_bars), i + 12)]) - l
                if rise >= 40.0:
                    raw.append(("SWING LOW", l))

    if orh is not None:
        raw.append(("ORH", orh))
    if orl is not None:
        raw.append(("ORL", orl))

    for i in range(4, len(cur_day_bars) - 4):
        h, l = cur_day_bars[i]["high"], cur_day_bars[i]["low"]
        if h >= max(x["high"] for x in cur_day_bars[i - 4 : i + 5]):
            if (h - min(x["low"] for x in cur_day_bars[i:])) >= 35.0:
                raw.append(("INTRADAY SWING", h))
        if l <= min(x["low"] for x in cur_day_bars[i - 4 : i + 5]):
            if (max(x["high"] for x in cur_day_bars[i:]) - l) >= 35.0:
                raw.append(("INTRADAY SWING", l))

    raw.sort(key=lambda x: x[1])
    clustered = []
    for tag, lv in raw:
        if not clustered or abs(lv - clustered[-1][1]) > 14.0:
            clustered.append([tag, round(lv, 2)])
        else:
            better = tag if tag in ("PDH", "PDL", "ORH", "ORL") else clustered[-1][0]
            clustered[-1] = [better, round(0.5 * (clustered[-1][1] + lv), 2)]
    return clustered


def _load_state(today_str):
    if os.path.exists(TRIDENT_STATE_FILE):
        try:
            with open(TRIDENT_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if st.get("date") == today_str:
                return st
        except Exception:
            pass
    return {
        "date": today_str,
        "last_bar_ts": None,
        "last_sig_ts": None,
        "sl_today": 0,
        "open_trade": None,
        "signals_sent": 0,
        "zone_cooldowns": {},
    }


def _save_state(st):
    try:
        with open(TRIDENT_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2)
    except Exception:
        pass


def _fetch_option_ltp(smart_api, strike, side):
    # strike already includes CE/PE (e.g. "25550 CE"), so never append side again
    clean_strike = str(strike).replace(" PE PE", " PE").replace(" CE CE", " CE").strip()
    if smart_api is None:
        return None, f"NIFTY {clean_strike}"
    try:
        res = smart_api.searchScrip("NFO", f"NIFTY {clean_strike}")
        if isinstance(res, dict) and res.get("status") and res.get("data"):
            # Pick nearest weekly/monthly NIFTY option contract
            cands = [x for x in res["data"] if x.get("tradingsymbol", "").startswith("NIFTY") and x.get("tradingsymbol", "").endswith(side)]
            cands.sort(key=lambda x: x.get("tradingsymbol", ""))
            if cands:
                sym = cands[0]["tradingsymbol"]
                tok = cands[0]["symboltoken"]
                ltp_resp = smart_api.ltpData("NFO", sym, tok)
                if isinstance(ltp_resp, dict) and ltp_resp.get("status") and ltp_resp.get("data"):
                    return float(ltp_resp["data"]["ltp"]), sym
    except Exception:
        pass
    return None, f"NIFTY {clean_strike}"


def _format_trident_card(sig, opt_sym, opt_ltp):
    side_emoji = "🟢" if sig["side"] == "CE" else "🔴"
    setup_map = {
        "ZN_BN": "Major Support Bounce (3m/5m)",
        "ZN_RJ": "Major Resistance Rejection (3m/5m)",
        "ZN_BO": "Major Zone Breakout (5m Trend)",
        "ZN_BD": "Major Zone Breakdown (5m Trend)",
    }
    setup_lbl = setup_map.get(sig["setup"], sig["setup"])

    t1_line = f"🎯 <b>T1:</b> <code>{sig['t1']:.2f}</code> (+22 pts) ✅"
    if sig["active_stage"] >= 2:
        t2_line = f"🎯 <b>T2:</b> <code>{sig['t2']:.2f}</code> (+42 pts) ✅"
    else:
        t2_line = f"🎯 <s>T2: {sig['t2']:.2f} (+42 pts)</s> ❌"

    if sig.get("t3_init"):
        t3_line = f"🎯 <b>T3:</b> <code>{sig['t3']:.2f}</code> (+65 pts) ✅"
    else:
        t3_line = f"🎯 <s>T3: {sig['t3']:.2f} (+65 pts)</s> ❌ <i>(15m Trail Unlock)</i>"

    opt_block = ""
    if opt_ltp is not None and opt_ltp > 0:
        delta = 0.58
        sl_pts = abs(sig["entry"] - sig["sl"])
        opt_sl = max(1.0, round(opt_ltp - sl_pts * delta, 1))
        opt_t1 = round(opt_ltp + 22.0 * delta, 1)
        opt_t2 = round(opt_ltp + 42.0 * delta, 1)
        opt_block = (
            f"\n💎 <b>Option:</b> <code>{opt_sym}</code>\n"
            f"💵 <b>Est. LTP:</b> <code>₹{opt_ltp:.1f}</code> | <b>Opt SL:</b> <code>₹{opt_sl:.1f}</code> | <b>Opt T1:</b> <code>₹{opt_t1:.1f}</code>"
            + (f" | <b>T2:</b> <code>₹{opt_t2:.1f}</code>" if sig["active_stage"] >= 2 else "")
        )
    else:
        opt_block = f"\n💎 <b>Strike (1-ITM):</b> <code>{opt_sym}</code>"

    exit_rule = (
        "Book 100% at T1 (T2/T3 unconfirmed)"
        if sig["active_stage"] == 1
        else "Book 50% at T1 -> Trail SL to Cost -> Hold for T2/T3"
    )

    return (
        f"🔱 <b>NIFTY TRIDENT S&R V1.0</b>\n"
        f"{side_emoji} <b>BUY NIFTY {sig['strike']}</b> | <i>{sig['time']} IST</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>Setup:</b> {setup_lbl}\n"
        f"🧱 <b>S&R Zone:</b> <code>{sig['zone']}</code> (Room: <code>{sig['room']:.0f} pts</code>)\n"
        f"📍 <b>Spot Entry:</b> <code>{sig['entry']:.2f}</code>\n"
        f"🛑 <b>Spot SL:</b> <code>{sig['sl']:.2f}</code> ({abs(sig['entry'] - sig['sl']):.1f} pts)\n"
        f"{t1_line}\n"
        f"{t2_line}\n"
        f"{t3_line}"
        f"{opt_block}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚡ <b>Plan:</b> {exit_rule}"
    )


def evaluate_trident_live(bars_1m, smart_api=None, dry_run=False):
    if not bars_1m or len(bars_1m) < 60:
        return {"status": "NO_DATA"}

    bars_3m = aggregate_bars_from_1m(bars_1m, 3)
    bars_5m = aggregate_bars_from_1m(bars_1m, 5)
    bars_15m = aggregate_bars_from_1m(bars_1m, 15)

    if len(bars_3m) < 15 or len(bars_5m) < 25 or len(bars_15m) < 21:
        return {"status": "WARMING_UP"}

    last_b3 = bars_3m[-1]
    today_str = last_b3["ts"][:10]
    end_3m = datetime.strptime(last_b3["ts"], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=3)
    t_str = end_3m.strftime("%H:%M")

    st = _load_state(today_str)
    if st.get("last_bar_ts") == last_b3["ts"]:
        return {"status": "ALREADY_PROCESSED", "bar": last_b3["ts"]}
    st["last_bar_ts"] = last_b3["ts"]

    # Compute EMAs across 3m, 5m, 15m
    ema9_3m = ema21_3m = None
    for b in bars_3m:
        ema9_3m = _ema(ema9_3m, b["close"], 9)
        ema21_3m = _ema(ema21_3m, b["close"], 21)

    ema9_5m = ema21_5m = None
    by_day_5m = {}
    for b in bars_5m:
        ema9_5m = _ema(ema9_5m, b["close"], 9)
        ema21_5m = _ema(ema21_5m, b["close"], 21)
        by_day_5m.setdefault(b["ts"][:10], []).append(b)

    ema20_15m = None
    for b in bars_15m:
        ema20_15m = _ema(ema20_15m, b["close"], 20)

    last_b5 = bars_5m[-1]
    last_b15 = bars_15m[-1]
    bull_5m = last_b5["close"] > ema9_5m > ema21_5m
    bear_5m = last_b5["close"] < ema9_5m < ema21_5m
    bull_15m = (last_b15["close"] > ema20_15m) and (last_b15["close"] >= last_b15["open"])
    bear_15m = (last_b15["close"] < ema20_15m) and (last_b15["close"] <= last_b15["open"])

    # Manage active trade state & send clean exit/trail alerts
    closed_msg = None
    open_tr = st.get("open_trade")
    if open_tr is not None:
        en = open_tr["entry"]
        side = open_tr["side"]

        if side == "CE":
            if last_b3["low"] <= open_tr["active_sl"]:
                px = open_tr["active_sl"]
                if not open_tr.get("t1_done"):
                    st["sl_today"] = st.get("sl_today", 0) + 1
                    closed_msg = f"🛑 <b>TRIDENT SL HIT</b> | NIFTY {open_tr['strike']} | Spot: <code>{px:.2f}</code> ({px - en:+.1f} pts)"
                else:
                    closed_msg = f"🔒 <b>TRIDENT TRAIL EXIT</b> | NIFTY {open_tr['strike']} | Spot: <code>{px:.2f}</code>"
                st["open_trade"] = None
            else:
                if not open_tr.get("t1_done") and last_b3["high"] >= open_tr["t1"]:
                    if open_tr["active_stage"] == 1:
                        closed_msg = f"✅ <b>TRIDENT T1 FULL BOOK</b> | NIFTY {open_tr['strike']} | Spot: <code>{open_tr['t1']:.2f}</code> (+22.0 pts)"
                        st["open_trade"] = None
                    else:
                        open_tr["t1_done"] = True
                        open_tr["active_sl"] = en
                        closed_msg = f"✅ <b>TRIDENT T1 HIT (+22 pts)</b> | Book 50% & Trail SL to Cost (<code>{en:.2f}</code>)"
                if st.get("open_trade") and open_tr["active_stage"] >= 2 and not open_tr.get("t2_done") and last_b3["high"] >= open_tr["t2"]:
                    if bull_15m and open_tr.get("room", 0) >= 55.0:
                        open_tr["t2_done"] = True
                        open_tr["active_sl"] = open_tr["t1"]
                        closed_msg = f"🔥 <b>TRIDENT T2 HIT (+42 pts) — T3 UNLOCKED!</b> | 15m Bullish -> Trail SL to T1 (<code>{open_tr['t1']:.2f}</code>) for T3 (<code>{open_tr['t3']:.2f}</code>)"
                    else:
                        closed_msg = f"🎯 <b>TRIDENT T2 FULL BOOK (+42 pts)</b> | NIFTY {open_tr['strike']} | Spot: <code>{open_tr['t2']:.2f}</code>"
                        st["open_trade"] = None
                if st.get("open_trade") and open_tr.get("t2_done") and last_b3["high"] >= open_tr["t3"]:
                    closed_msg = f"🏆 <b>TRIDENT T3 JACKPOT (+65 pts)</b> | NIFTY {open_tr['strike']} | Spot: <code>{open_tr['t3']:.2f}</code>"
                    st["open_trade"] = None
        else:
            if last_b3["high"] >= open_tr["active_sl"]:
                px = open_tr["active_sl"]
                if not open_tr.get("t1_done"):
                    st["sl_today"] = st.get("sl_today", 0) + 1
                    closed_msg = f"🛑 <b>TRIDENT SL HIT</b> | NIFTY {open_tr['strike']} | Spot: <code>{px:.2f}</code> ({en - px:+.1f} pts)"
                else:
                    closed_msg = f"🔒 <b>TRIDENT TRAIL EXIT</b> | NIFTY {open_tr['strike']} | Spot: <code>{px:.2f}</code>"
                st["open_trade"] = None
            else:
                if not open_tr.get("t1_done") and last_b3["low"] <= open_tr["t1"]:
                    if open_tr["active_stage"] == 1:
                        closed_msg = f"✅ <b>TRIDENT T1 FULL BOOK</b> | NIFTY {open_tr['strike']} | Spot: <code>{open_tr['t1']:.2f}</code> (+22.0 pts)"
                        st["open_trade"] = None
                    else:
                        open_tr["t1_done"] = True
                        open_tr["active_sl"] = en
                        closed_msg = f"✅ <b>TRIDENT T1 HIT (+22 pts)</b> | Book 50% & Trail SL to Cost (<code>{en:.2f}</code>)"
                if st.get("open_trade") and open_tr["active_stage"] >= 2 and not open_tr.get("t2_done") and last_b3["low"] <= open_tr["t2"]:
                    if bear_15m and open_tr.get("room", 0) >= 55.0:
                        open_tr["t2_done"] = True
                        open_tr["active_sl"] = open_tr["t1"]
                        closed_msg = f"🔥 <b>TRIDENT T2 HIT (+42 pts) — T3 UNLOCKED!</b> | 15m Bearish -> Trail SL to T1 (<code>{open_tr['t1']:.2f}</code>) for T3 (<code>{open_tr['t3']:.2f}</code>)"
                    else:
                        closed_msg = f"🎯 <b>TRIDENT T2 FULL BOOK (+42 pts)</b> | NIFTY {open_tr['strike']} | Spot: <code>{open_tr['t2']:.2f}</code>"
                        st["open_trade"] = None
                if st.get("open_trade") and open_tr.get("t2_done") and last_b3["low"] <= open_tr["t3"]:
                    closed_msg = f"🏆 <b>TRIDENT T3 JACKPOT (+65 pts)</b> | NIFTY {open_tr['strike']} | Spot: <code>{open_tr['t3']:.2f}</code>"
                    st["open_trade"] = None

        if closed_msg and not dry_run:
            send_telegram_message(closed_msg)
        _save_state(st)

    in_trade_now = st.get("open_trade") is not None

    # Entry Scan Guards (TRIDENT_G20)
    if st.get("sl_today", 0) >= 2:
        _save_state(st)
        return {"status": "MAX_SL_DAY"}
    if t_str < "09:30" or t_str > "14:55":
        _save_state(st)
        return {"status": "IN_TRADE", "update": closed_msg} if in_trade_now else {"status": "OUTSIDE_WINDOW", "time": t_str}
    # if st.get("last_sig_ts"):
    #     prev_sig_dt = datetime.strptime(st["last_sig_ts"], "%Y-%m-%d %H:%M:%S")
    #     if (end_3m - prev_sig_dt).total_seconds() < 1200:
    #         _save_state(st)
    #         return {"status": "COOLDOWN"}

    b3, prev1, prev2 = bars_3m[-1], bars_3m[-2], bars_3m[-3]
    c, o, h, l = b3["close"], b3["open"], b3["high"], b3["low"]
    rng = max(0.05, h - l)
    body = abs(c - o)
    if body < 6.0 or (body / rng) < 0.55:
        _save_state(st)
        return {"status": "IN_TRADE", "update": closed_msg} if in_trade_now else {"status": "WEAK_CANDLE"}

    days_sorted = sorted(by_day_5m.keys())
    prev_days = [by_day_5m[d] for d in days_sorted if d < today_str][-3:]
    cur_day_5m = by_day_5m.get(today_str, [])
    orh = max(x["high"] for x in cur_day_5m[:6]) if cur_day_5m else None
    orl = min(x["low"] for x in cur_day_5m[:6]) if cur_day_5m else None

    levels = _build_major_sr_levels(prev_days, cur_day_5m, orh, orl)
    sig = None

    for tag, lv in levels:
        buf_lo, buf_hi = lv - 10.0, lv + 10.0

        # 1. Major Support Bounce
        touched_sup = min(l, prev1["low"], prev2["low"]) <= buf_hi and min(l, prev1["low"], prev2["low"]) >= lv - 16.0
        if touched_sup and c > o and c > buf_hi and c > ema9_3m and prev1["close"] <= buf_hi + 4.0:
            sl_dist = max(16.0, min(23.0, round((c - min(l, prev1["low"], prev2["low"])) + 4.0, 2)))
            next_res = [x[1] for x in levels if x[1] > c + 12.0]
            room = (min(next_res) - c) if next_res else 120.0
            if room >= 18.0:
                t1, t2, t3 = round(c + 22.0, 2), round(c + 42.0, 2), round(c + 65.0, 2)
                t2_ok = (room >= 38.0) and (bull_5m or c > ema21_5m)
                t3_init = t2_ok and (room >= 55.0) and bull_15m
                stage = 2 if t2_ok else 1
                sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                sig = ("CE", "ZN_BN", f"{tag} ({lv:.1f})", c, round(c - sl_dist, 2), t1, t2, t3, stage, t3_init, room)
                break

        # 2. Major Resistance Rejection
        touched_res = max(h, prev1["high"], prev2["high"]) >= buf_lo and max(h, prev1["high"], prev2["high"]) <= lv + 16.0
        if touched_res and c < o and c < buf_lo and c < ema9_3m and prev1["close"] >= buf_lo - 4.0:
            sl_dist = max(16.0, min(23.0, round((max(h, prev1["high"], prev2["high"]) - c) + 4.0, 2)))
            next_sup = [x[1] for x in levels if x[1] < c - 12.0]
            room = (c - max(next_sup)) if next_sup else 120.0
            if room >= 18.0:
                t1, t2, t3 = round(c - 22.0, 2), round(c - 42.0, 2), round(c - 65.0, 2)
                t2_ok = (room >= 38.0) and (bear_5m or c < ema21_5m)
                t3_init = t2_ok and (room >= 55.0) and bear_15m
                stage = 2 if t2_ok else 1
                sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                sig = ("PE", "ZN_RJ", f"{tag} ({lv:.1f})", c, round(c + sl_dist, 2), t1, t2, t3, stage, t3_init, room)
                break

        # 3. Major Zone Breakout
        if bull_5m and c > o and c > ema9_3m and prev1["close"] <= buf_hi and c > buf_hi + 2.0:
            sl_dist = max(16.0, min(23.0, round((c - min(l, lv)) + 3.0, 2)))
            next_res = [x[1] for x in levels if x[1] > c + 12.0]
            room = (min(next_res) - c) if next_res else 120.0
            if room >= 18.0:
                t1, t2, t3 = round(c + 22.0, 2), round(c + 42.0, 2), round(c + 65.0, 2)
                t2_ok = (room >= 38.0)
                t3_init = t2_ok and (room >= 55.0) and bull_15m
                stage = 2 if t2_ok else 1
                sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                sig = ("CE", "ZN_BO", f"{tag} ({lv:.1f})", c, round(c - sl_dist, 2), t1, t2, t3, stage, t3_init, room)
                break

        # 4. Major Zone Breakdown
        if bear_5m and c < o and c < ema9_3m and prev1["close"] >= buf_lo and c < buf_lo - 2.0:
            sl_dist = max(16.0, min(23.0, round((max(h, lv) - c) + 3.0, 2)))
            next_sup = [x[1] for x in levels if x[1] < c - 12.0]
            room = (c - max(next_sup)) if next_sup else 120.0
            if room >= 18.0:
                t1, t2, t3 = round(c - 22.0, 2), round(c - 42.0, 2), round(c - 65.0, 2)
                t2_ok = (room >= 38.0)
                t3_init = t2_ok and (room >= 55.0) and bear_15m
                stage = 2 if t2_ok else 1
                sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                sig = ("PE", "ZN_BD", f"{tag} ({lv:.1f})", c, round(c + sl_dist, 2), t1, t2, t3, stage, t3_init, room)
                break

    if sig is None:
        _save_state(st)
        return {"status": "IN_TRADE", "update": closed_msg} if in_trade_now else {"status": "NO_SETUP", "time": t_str}

    side, stype, zname, en, sl, t1, t2, t3, stage, t3_init, room = sig

    # IN_TRADE: Block new entry, but send Hold Confirmation if signal is in the same direction
    if in_trade_now:
        cur_tr = st["open_trade"]
        if side == cur_tr["side"]:
            hold_msg = (
                f"🔱 <b>TRIDENT HOLD CONFIRMATION ({side})</b> | <i>{t_str} IST</i>\n"
                f"📌 Same-direction setup confirmed: <b>{stype}</b> @ <code>{en:.2f}</code>\n"
                f"🧱 <b>Zone:</b> <code>{zname}</code> | <b>Active Trade:</b> NIFTY {cur_tr['strike']}\n"
                f"💡 <i>Hold existing trade with trailed SL — no new entry added.</i>"
            )
            if not dry_run:
                send_telegram_message(hold_msg)
            _save_state(st)
            return {"status": "IN_TRADE_HOLD_CONFIRM", "update": hold_msg}
        _save_state(st)
        return {"status": "IN_TRADE", "update": closed_msg}
    # 20-minute same zone + side cooldown
    zone_cooldowns = st.setdefault("zone_cooldowns", {})
    zk = f"{zname}|{side}"
    prev_zk_ts = zone_cooldowns.get(zk)
    if prev_zk_ts:
        prev_zk_dt = datetime.strptime(prev_zk_ts, "%Y-%m-%d %H:%M:%S")
        if (end_3m - prev_zk_dt).total_seconds() < 1200:
            _save_state(st)
            return {"status": "ZONE_COOLDOWN", "zone": zname}

    zone_cooldowns[zk] = end_3m.strftime("%Y-%m-%d %H:%M:%S")
    strike = get_itm_strike(en, side)
    opt_ltp, opt_sym = _fetch_option_ltp(smart_api, strike, side)

    sig_obj = {
        "time": t_str,
        "side": side,
        "strike": strike,
        "setup": stype,
        "zone": zname,
        "entry": en,
        "sl": sl,
        "active_sl": sl,
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "active_stage": stage,
        "t3_init": t3_init,
        "room": room,
        "t1_done": False,
        "t2_done": False,
    }

    msg = _format_trident_card(sig_obj, opt_sym, opt_ltp)
    if not dry_run:
        send_telegram_message(msg)

    st["last_sig_ts"] = end_3m.strftime("%Y-%m-%d %H:%M:%S")
    st["open_trade"] = sig_obj
    st["signals_sent"] = st.get("signals_sent", 0) + 1
    _save_state(st)

    return {"status": "SIGNAL", "signal": sig_obj, "message": msg}