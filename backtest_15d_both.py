import os
import csv
import time
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

load_dotenv()

from strategy_engine import (
    connect_angel,
    NIFTY_SPOT_TOKEN,
    get_nearest_nifty_fut_token,
    fetch_candles,
    _build_fut_vwap_map,
    get_itm_strike,
)
from sr_zone_engine import ZoneEngine
from market_regime import MarketRegimeEngine
from v77_engine import V77Engine
from trident_engine import (
    aggregate_bars_from_1m,
    _build_major_sr_levels,
    _ema,
)

IST = timezone(timedelta(hours=5, minutes=30))
DAYS_TO_BACKTEST = 15


def _fetch_1m_history(smart_api, days_back=26):
    """Fetch 1m spot candles in 5-day chunks with rate-limit sleep & retry."""
    now_ist = datetime.now(IST)
    all_bars = {}
    chunk_days = 5

    for offset in range(0, days_back, chunk_days):
        to_dt = now_ist - timedelta(days=offset)
        from_dt = now_ist - timedelta(days=min(days_back, offset + chunk_days))
        params = {
            "exchange": "NSE",
            "symboltoken": NIFTY_SPOT_TOKEN,
            "interval": "ONE_MINUTE",
            "fromdate": from_dt.strftime("%Y-%m-%d 09:15"),
            "todate": to_dt.strftime("%Y-%m-%d %H:%M"),
        }
        raw = []
        for attempt in range(3):
            time.sleep(3.5 + attempt * 2.0)
            try:
                resp = smart_api.getCandleData(params)
                if isinstance(resp, dict) and resp.get("status") and resp.get("data"):
                    raw = resp.get("data") or []
                    print(f"[OK] Chunk {from_dt.date()} -> {to_dt.date()}: {len(raw)} bars")
                    break
                msg = str(resp.get("message", "")) if isinstance(resp, dict) else ""
                print(f"[RETRY {attempt+1}] {from_dt.date()} -> {to_dt.date()}: {msg}")
            except Exception as e:
                print(f"[RETRY {attempt+1}] {from_dt.date()} -> {to_dt.date()} error: {e}")

        for r in raw:
            if len(r) >= 5:
                ts = str(r[0]).replace("T", " ")[:19]
                all_bars[ts] = {
                    "ts": ts,
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                    "volume": float(r[5]) if len(r) > 5 else 0.0,
                }

    return [all_bars[k] for k in sorted(all_bars.keys())]


def simulate_v77_15d(m5_all, fut_map, target_dates):
    trades = []
    z_eng = ZoneEngine()
    r_eng = MarketRegimeEngine()
    v77 = V77Engine()
    recent_bars = []
    open_tr = None

    for b in m5_all:
        day_str = b["ts"][:10]
        hhmm = b["ts"][11:16]
        is_target_day = day_str in target_dates

        v77.update_session_levels(b)
        z_snap = z_eng.update(b)
        r_snap = r_eng.update(b, z_snap["atr5"])
        recent_bars.append(b)
        if len(recent_bars) > 10:
            recent_bars.pop(0)

        if not is_target_day:
            continue

        if open_tr is not None:
            side = open_tr["side"]
            en = open_tr["entry"]
            if hhmm >= "15:25":
                exit_px = b["close"]
                if open_tr["t1_hit"]:
                    rem = max(0.0, (exit_px - en) if side == "CE" else (en - exit_px))
                    pts = round(abs(open_tr["t1"] - en) * 0.5 + rem * 0.5, 1)
                    open_tr.update({"exit_time": hhmm, "status": "WIN (T1+EOD)", "pts": pts})
                else:
                    pts = round((exit_px - en) if side == "CE" else (en - exit_px), 1)
                    open_tr.update({"exit_time": hhmm, "status": "WIN (EOD)" if pts > 0 else "LOSS (EOD)", "pts": pts})
                trades.append(open_tr)
                open_tr = None
            elif side == "CE":
                if b["low"] <= open_tr["active_sl"]:
                    if open_tr["t1_hit"]:
                        pts = round((open_tr["t1"] - en) * 0.5, 1)
                        open_tr.update({"exit_time": hhmm, "status": "WIN (T1+Trail)", "pts": pts})
                    else:
                        pts = round(open_tr["sl"] - en, 1)
                        open_tr.update({"exit_time": hhmm, "status": "LOSS (SL)", "pts": pts})
                    trades.append(open_tr)
                    open_tr = None
                elif b["high"] >= open_tr["t2"]:
                    pts = round((open_tr["t1"] - en) * 0.5 + (open_tr["t2"] - en) * 0.5, 1)
                    open_tr.update({"exit_time": hhmm, "status": "WIN (T2)", "pts": pts})
                    trades.append(open_tr)
                    open_tr = None
                elif not open_tr["t1_hit"] and b["high"] >= open_tr["t1"]:
                    open_tr["t1_hit"] = True
                    open_tr["active_sl"] = en
            else:
                if b["high"] >= open_tr["active_sl"]:
                    if open_tr["t1_hit"]:
                        pts = round((en - open_tr["t1"]) * 0.5, 1)
                        open_tr.update({"exit_time": hhmm, "status": "WIN (T1+Trail)", "pts": pts})
                    else:
                        pts = round(en - open_tr["sl"], 1)
                        open_tr.update({"exit_time": hhmm, "status": "LOSS (SL)", "pts": pts})
                    trades.append(open_tr)
                    open_tr = None
                elif b["low"] <= open_tr["t2"]:
                    pts = round((en - open_tr["t1"]) * 0.5 + (en - open_tr["t2"]) * 0.5, 1)
                    open_tr.update({"exit_time": hhmm, "status": "WIN (T2)", "pts": pts})
                    trades.append(open_tr)
                    open_tr = None
                elif not open_tr["t1_hit"] and b["low"] <= open_tr["t1"]:
                    open_tr["t1_hit"] = True
                    open_tr["active_sl"] = en

        vwap_bull, rel_vol = fut_map.get(b["ts"], (None, 1.0))
        sig = v77.evaluate(
            bar=b,
            recent_bars=recent_bars,
            z_snap=z_snap,
            r_snap=r_snap,
            fut_vwap_bull=vwap_bull,
            rel_vol=rel_vol,
        )
        if sig.get("status") == "SIGNAL" and open_tr is None:
            side = sig["side"]
            en = round(sig["entry"], 2)
            open_tr = {
                "engine": "V7.7",
                "date": day_str,
                "entry_time": hhmm,
                "side": side,
                "strike": get_itm_strike(en, side, 50),
                "setup": f"{sig['setup']} ({sig['zone_id']})",
                "entry": en,
                "sl": round(sig["sl"], 2),
                "active_sl": round(sig["sl"], 2),
                "t1": round(sig["t1"], 2),
                "t2": round(sig["t2"], 2),
                "t1_hit": False,
                "exit_time": "",
                "status": "OPEN",
                "pts": 0.0,
            }

    return trades


def simulate_trident_15d(bars_1m, target_dates, label="TRIDENT_RAW", max_sl_day=None, cooldown_min=0):
    bars_3m = aggregate_bars_from_1m(bars_1m, 3)
    bars_5m = aggregate_bars_from_1m(bars_1m, 5)
    bars_15m = aggregate_bars_from_1m(bars_1m, 15)

    ema9_3m = ema21_3m = None
    e9_3m_map = {}
    for b in bars_3m:
        ema9_3m = _ema(ema9_3m, b["close"], 9)
        ema21_3m = _ema(ema21_3m, b["close"], 21)
        e9_3m_map[b["ts"]] = ema9_3m

    ema9_5m = ema21_5m = None
    b5_state = {}
    by_day_5m = {}
    for b in bars_5m:
        ema9_5m = _ema(ema9_5m, b["close"], 9)
        ema21_5m = _ema(ema21_5m, b["close"], 21)
        b5_state[b["ts"]] = (b["close"], ema9_5m, ema21_5m)
        by_day_5m.setdefault(b["ts"][:10], []).append(b)

    ema20_15m = None
    b15_state = {}
    for b in bars_15m:
        ema20_15m = _ema(ema20_15m, b["close"], 20)
        b15_state[b["ts"]] = (b["close"], b["open"], ema20_15m)

    b5_keys = sorted(b5_state.keys())
    b15_keys = sorted(b15_state.keys())
    i5 = i15 = 0

    trades = []
    open_tr = None
    days_sorted = sorted(by_day_5m.keys())
    sl_by_day = {}
    last_zone_sig_dt = {}  # key: (day_str, zname, side) -> datetime

    for idx in range(2, len(bars_3m)):
        b3 = bars_3m[idx]
        prev1 = bars_3m[idx - 1]
        prev2 = bars_3m[idx - 2]
        day_str = b3["ts"][:10]
        if day_str not in target_dates:
            continue

        end_3m = datetime.strptime(b3["ts"], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=3)
        t_str = end_3m.strftime("%H:%M")

        while i5 + 1 < len(b5_keys) and b5_keys[i5 + 1] <= b3["ts"]:
            i5 += 1
        while i15 + 1 < len(b15_keys) and b15_keys[i15 + 1] <= b3["ts"]:
            i15 += 1

        c5, e9_5, e21_5 = b5_state[b5_keys[i5]]
        c15, o15, e20_15 = b15_state[b15_keys[i15]]
        bull_5m = c5 > e9_5 > e21_5
        bear_5m = c5 < e9_5 < e21_5
        bull_15m = (c15 > e20_15) and (c15 >= o15)
        bear_15m = (c15 < e20_15) and (c15 <= o15)

        if open_tr is not None:
            en = open_tr["entry"]
            side = open_tr["side"]
            if t_str >= "15:25":
                exit_px = b3["close"]
                pts = round((exit_px - en) if side == "CE" else (en - exit_px), 1)
                if open_tr["t1_done"]:
                    pts = round(22.0 * 0.5 + max(0.0, pts) * 0.5, 1)
                    open_tr.update({"exit_time": t_str, "status": "WIN (T1+EOD)", "pts": pts})
                else:
                    open_tr.update({"exit_time": t_str, "status": "WIN (EOD)" if pts > 0 else "LOSS (EOD)", "pts": pts})
                    if pts < 0:
                        sl_by_day[day_str] = sl_by_day.get(day_str, 0) + 1
                trades.append(open_tr)
                open_tr = None
            elif side == "CE":
                if b3["low"] <= open_tr["active_sl"]:
                    px = open_tr["active_sl"]
                    if not open_tr["t1_done"]:
                        open_tr.update({"exit_time": t_str, "status": "LOSS (SL)", "pts": round(px - en, 1)})
                        sl_by_day[day_str] = sl_by_day.get(day_str, 0) + 1
                    else:
                        open_tr.update({"exit_time": t_str, "status": "WIN (T1+Trail)", "pts": 11.0})
                    trades.append(open_tr)
                    open_tr = None
                else:
                    if not open_tr["t1_done"] and b3["high"] >= open_tr["t1"]:
                        if open_tr["active_stage"] == 1:
                            open_tr.update({"exit_time": t_str, "status": "WIN (T1)", "pts": 22.0})
                            trades.append(open_tr)
                            open_tr = None
                        else:
                            open_tr["t1_done"] = True
                            open_tr["active_sl"] = en
                    if open_tr and open_tr["active_stage"] >= 2 and not open_tr["t2_done"] and b3["high"] >= open_tr["t2"]:
                        if bull_15m and open_tr["room"] >= 55.0:
                            open_tr["t2_done"] = True
                            open_tr["active_sl"] = open_tr["t1"]
                        else:
                            open_tr.update({"exit_time": t_str, "status": "WIN (T2)", "pts": 32.0})
                            trades.append(open_tr)
                            open_tr = None
                    if open_tr and open_tr["t2_done"] and b3["high"] >= open_tr["t3"]:
                        open_tr.update({"exit_time": t_str, "status": "WIN (T3)", "pts": 43.5})
                        trades.append(open_tr)
                        open_tr = None
            else:
                if b3["high"] >= open_tr["active_sl"]:
                    px = open_tr["active_sl"]
                    if not open_tr["t1_done"]:
                        open_tr.update({"exit_time": t_str, "status": "LOSS (SL)", "pts": round(en - px, 1)})
                        sl_by_day[day_str] = sl_by_day.get(day_str, 0) + 1
                    else:
                        open_tr.update({"exit_time": t_str, "status": "WIN (T1+Trail)", "pts": 11.0})
                    trades.append(open_tr)
                    open_tr = None
                else:
                    if not open_tr["t1_done"] and b3["low"] <= open_tr["t1"]:
                        if open_tr["active_stage"] == 1:
                            open_tr.update({"exit_time": t_str, "status": "WIN (T1)", "pts": 22.0})
                            trades.append(open_tr)
                            open_tr = None
                        else:
                            open_tr["t1_done"] = True
                            open_tr["active_sl"] = en
                    if open_tr and open_tr["active_stage"] >= 2 and not open_tr["t2_done"] and b3["low"] <= open_tr["t2"]:
                        if bear_15m and open_tr["room"] >= 55.0:
                            open_tr["t2_done"] = True
                            open_tr["active_sl"] = open_tr["t1"]
                        else:
                            open_tr.update({"exit_time": t_str, "status": "WIN (T2)", "pts": 32.0})
                            trades.append(open_tr)
                            open_tr = None
                    if open_tr and open_tr["t2_done"] and b3["low"] <= open_tr["t3"]:
                        open_tr.update({"exit_time": t_str, "status": "WIN (T3)", "pts": 43.5})
                        trades.append(open_tr)
                        open_tr = None

        if open_tr is not None or t_str < "09:30" or t_str > "14:55":
            continue
        if max_sl_day is not None and sl_by_day.get(day_str, 0) >= max_sl_day:
            continue

        c, o, h, l = b3["close"], b3["open"], b3["high"], b3["low"]
        rng = max(0.05, h - l)
        body = abs(c - o)
        if body < 6.0 or (body / rng) < 0.55:
            continue

        ema9_3m_val = e9_3m_map[b3["ts"]]
        prev_days = [by_day_5m[d] for d in days_sorted if d < day_str][-3:]
        cur_day_5m = [x for x in by_day_5m.get(day_str, []) if x["ts"] <= b3["ts"]]
        orh = max(x["high"] for x in cur_day_5m[:6]) if cur_day_5m else None
        orl = min(x["low"] for x in cur_day_5m[:6]) if cur_day_5m else None
        levels = _build_major_sr_levels(prev_days, cur_day_5m, orh, orl)

        sig = None
        for tag, lv in levels:
            buf_lo, buf_hi = lv - 10.0, lv + 10.0
            touched_sup = min(l, prev1["low"], prev2["low"]) <= buf_hi and min(l, prev1["low"], prev2["low"]) >= lv - 16.0
            if touched_sup and c > o and c > buf_hi and c > ema9_3m_val and prev1["close"] <= buf_hi + 4.0:
                sl_dist = max(16.0, min(23.0, round((c - min(l, prev1["low"], prev2["low"])) + 4.0, 2)))
                next_res = [x[1] for x in levels if x[1] > c + 12.0]
                room = (min(next_res) - c) if next_res else 120.0
                if room >= 18.0:
                    t1, t2, t3 = round(c + 22.0, 2), round(c + 42.0, 2), round(c + 65.0, 2)
                    t2_ok = (room >= 38.0) and (bull_5m or c > e21_5)
                    stage = 2 if t2_ok else 1
                    sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                    sig = ("CE", "ZN_BN", f"{tag} ({lv:.1f})", c, round(c - sl_dist, 2), t1, t2, t3, stage, room)
                    break

            touched_res = max(h, prev1["high"], prev2["high"]) >= buf_lo and max(h, prev1["high"], prev2["high"]) <= lv + 16.0
            if touched_res and c < o and c < buf_lo and c < ema9_3m_val and prev1["close"] >= buf_lo - 4.0:
                sl_dist = max(16.0, min(23.0, round((max(h, prev1["high"], prev2["high"]) - c) + 4.0, 2)))
                next_sup = [x[1] for x in levels if x[1] < c - 12.0]
                room = (c - max(next_sup)) if next_sup else 120.0
                if room >= 18.0:
                    t1, t2, t3 = round(c - 22.0, 2), round(c - 42.0, 2), round(c - 65.0, 2)
                    t2_ok = (room >= 38.0) and (bear_5m or c < e21_5)
                    stage = 2 if t2_ok else 1
                    sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                    sig = ("PE", "ZN_RJ", f"{tag} ({lv:.1f})", c, round(c + sl_dist, 2), t1, t2, t3, stage, room)
                    break

            if bull_5m and c > o and c > ema9_3m_val and prev1["close"] <= buf_hi and c > buf_hi + 2.0:
                sl_dist = max(16.0, min(23.0, round((c - min(l, lv)) + 3.0, 2)))
                next_res = [x[1] for x in levels if x[1] > c + 12.0]
                room = (min(next_res) - c) if next_res else 120.0
                if room >= 18.0:
                    t1, t2, t3 = round(c + 22.0, 2), round(c + 42.0, 2), round(c + 65.0, 2)
                    stage = 2 if (room >= 38.0) else 1
                    sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                    sig = ("CE", "ZN_BO", f"{tag} ({lv:.1f})", c, round(c - sl_dist, 2), t1, t2, t3, stage, room)
                    break

            if bear_5m and c < o and c < ema9_3m_val and prev1["close"] >= buf_lo and c < buf_lo - 2.0:
                sl_dist = max(16.0, min(23.0, round((max(h, lv) - c) + 3.0, 2)))
                next_sup = [x[1] for x in levels if x[1] < c - 12.0]
                room = (c - max(next_sup)) if next_sup else 120.0
                if room >= 18.0:
                    t1, t2, t3 = round(c - 22.0, 2), round(c - 42.0, 2), round(c - 65.0, 2)
                    stage = 2 if (room >= 38.0) else 1
                    sl_dist = min(28.0, round(22.0 / 2.0, 2)) if stage == 1 else max(10.0, min(28.0, sl_dist))
                    sig = ("PE", "ZN_BD", f"{tag} ({lv:.1f})", c, round(c + sl_dist, 2), t1, t2, t3, stage, room)
                    break

        if sig:
            side, stype, zname, en, sl, t1, t2, t3, stage, room = sig
            if cooldown_min > 0:
                zk = (day_str, zname, side)
                prev_dt = last_zone_sig_dt.get(zk)
                if prev_dt and (end_3m - prev_dt).total_seconds() < cooldown_min * 60:
                    continue
                last_zone_sig_dt[zk] = end_3m

            open_tr = {
                "engine": label,
                "date": day_str,
                "entry_time": t_str,
                "side": side,
                "strike": get_itm_strike(en, side, 50),
                "setup": f"{stype} ({zname})",
                "entry": en,
                "sl": sl,
                "active_sl": sl,
                "t1": t1,
                "t2": t2,
                "t3": t3,
                "active_stage": stage,
                "room": room,
                "t1_done": False,
                "t2_done": False,
                "exit_time": "",
                "status": "OPEN",
                "pts": 0.0,
            }

    return trades


def _print_summary(label, grp):
    tot = len(grp)
    wins = sum(1 for t in grp if "WIN" in t["status"])
    sls = sum(1 for t in grp if "LOSS" in t["status"])
    pts = round(sum(t["pts"] for t in grp), 1)
    wr = round((wins / tot) * 100.0, 1) if tot > 0 else 0.0
    print(f"SUMMARY {label:<14} -> Trades: {tot:<3} | Wins: {wins:<2} | Losses: {sls:<2} | WR: {wr:<5}% | Net Spot Pts: {pts:+.1f}")


def main():
    print("Connecting to Angel One SmartAPI for FULL 15-DAY BACKTEST (with rate-limit sleep)...")
    smart_api = connect_angel()

    bars_1m = _fetch_1m_history(smart_api, days_back=26)
    if len(bars_1m) < 500:
        print(f"Not enough 1m data fetched ({len(bars_1m)} bars).")
        return

    m5_all = aggregate_bars_from_1m(bars_1m, 5)
    all_days = sorted({b["ts"][:10] for b in m5_all})
    target_dates = set(all_days[-DAYS_TO_BACKTEST:])
    print(f"\nLoaded {len(bars_1m)} 1m bars | {len(m5_all)} 5m bars | Backtest Days ({len(target_dates)}): {sorted(target_dates)[0]} -> {sorted(target_dates)[-1]}")

    fut_token, _ = get_nearest_nifty_fut_token()
    fut_map = {}
    if fut_token:
        fut_5m, _, _ = fetch_candles(smart_api, "NFO", fut_token, "FIVE_MINUTE", 25, allow_backup=False)
        fut_map = _build_fut_vwap_map(fut_5m)

    v77_trades = simulate_v77_15d(m5_all, fut_map, target_dates)
    tri_raw = simulate_trident_15d(bars_1m, target_dates, label="TRIDENT_RAW", max_sl_day=None, cooldown_min=0)
    tri_g20 = simulate_trident_15d(bars_1m, target_dates, label="TRIDENT_G20", max_sl_day=2, cooldown_min=20)
    tri_g30 = simulate_trident_15d(bars_1m, target_dates, label="TRIDENT_G30", max_sl_day=2, cooldown_min=30)

    print("\n" + "=" * 96)
    print("HEAD-TO-HEAD COMPARISON (FULL 15-DAY RANGE)")
    print("=" * 96)
    _print_summary("V7.7", v77_trades)
    _print_summary("TRIDENT_RAW", tri_raw)
    _print_summary("TRIDENT_G20", tri_g20)
    _print_summary("TRIDENT_G30", tri_g30)
    print("=" * 96)

    print("\nTRIDENT_G20 TRADE LOG (MAX_SL_DAY=2 + 20m ZONE COOLDOWN):")
    print("-" * 116)
    for t in tri_g20:
        print(f"{t['date']:<10} | {t['entry_time']:<5} -> {t['exit_time']:<5} | {t['strike']:<9} | {t['setup'][:26]:<26} | {t['entry']:<8.2f} | {t['status']:<14} | {t['pts']:+.1f}")
    print("-" * 116)

    all_save = v77_trades + tri_g20 + tri_g30
    with open("backtest_15d_guarded.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["engine", "date", "entry_time", "exit_time", "side", "strike", "setup", "entry", "sl", "t1", "t2", "status", "pts"])
        writer.writeheader()
        for t in all_save:
            writer.writerow({k: t.get(k, "") for k in writer.fieldnames})
    print("Saved CSV -> backtest_15d_guarded.csv")


if __name__ == "__main__":
    main()