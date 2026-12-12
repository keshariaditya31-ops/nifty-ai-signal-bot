import os
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

load_dotenv()

from strategy_engine import (
    connect_angel,
    NIFTY_SPOT_TOKEN,
    get_nearest_nifty_fut_token,
    fetch_candles,
    calc_ema,
    calc_rsi,
    calc_atr,
    analyze_fractal_structure,
    compute_orb_levels,
    get_session_window,
    get_itm_strike,
)

IST = timezone(timedelta(hours=5, minutes=30))

MAX_SIGNALS_PER_DAY = 3
MAX_SL_PER_DAY = 2
SAME_SIDE_SL_COOLDOWN_CANDLES = 9  # 45 minutes


def simulate_intraday_outcome(trade, future_candles, start_idx):
    side = trade["side"]
    entry = trade["entry"]
    sl = trade["sl"]
    t1 = trade["t1"]
    t2 = trade["t2"]
    hit_t1 = False
    active_sl = sl

    for offset, c in enumerate(future_candles):
        cur_idx = start_idx + 1 + offset
        ts_part = c["ts"].split("T")[-1][:5]
        if ts_part >= "15:25":
            exit_px = c["close"]
            if hit_t1:
                rem_pnl = max(0.0, (exit_px - entry) if side == "CE" else (entry - exit_px))
                total_pnl = round(abs(t1 - entry) * 0.5 + rem_pnl * 0.5, 1)
                return "WIN (T1+EOD)", total_pnl, None
            pnl = round((exit_px - entry) if side == "CE" else (entry - exit_px), 1)
            return ("WIN (EOD)" if pnl > 0 else "LOSS (EOD)"), pnl, (cur_idx if pnl <= 0 else None)

        if side == "CE":
            if c["low"] <= active_sl:
                if hit_t1:
                    return "WIN (T1+Trail)", round((t1 - entry) * 0.5, 1), None
                return "LOSS (SL)", round(sl - entry, 1), cur_idx
            if c["high"] >= t2:
                return "WIN (T2)", round((t1 - entry) * 0.5 + (t2 - entry) * 0.5, 1), None
            if not hit_t1 and c["high"] >= t1:
                hit_t1 = True
                active_sl = entry
        else:
            if c["high"] >= active_sl:
                if hit_t1:
                    return "WIN (T1+Trail)", round((entry - t1) * 0.5, 1), None
                return "LOSS (SL)", round(entry - sl, 1), cur_idx
            if c["low"] <= t2:
                return "WIN (T2)", round((entry - t1) * 0.5 + (entry - t2) * 0.5, 1), None
            if not hit_t1 and c["low"] <= t1:
                hit_t1 = True
                active_sl = entry

    last_px = future_candles[-1]["close"] if future_candles else entry
    if hit_t1:
        return "WIN (T1+Close)", round(abs(t1 - entry) * 0.5, 1), None
    pnl = round((last_px - entry) if side == "CE" else (entry - last_px), 1)
    return ("WIN (Close)" if pnl > 0 else "LOSS (Close)"), pnl, None


def evaluate_engine(variant_name, target_dates, daily_c, hour_c, m15_c, m5_c, fut_5m):
    all_trades = []
    daily_stats = []
    cooldown_candles = 2 if variant_name == "V4.8_UPGRADED" else 4

    for day_str in target_dates:
        day_m5 = [c for c in m5_c if c["ts"].startswith(day_str)]
        if len(day_m5) < 10:
            continue

        prev_days = [d for d in daily_c if d["ts"][:10] < day_str]
        if not prev_days:
            continue
        prev_day = prev_days[-1]
        pdh = round(prev_day["high"], 2)
        pdl = round(prev_day["low"], 2)

        orb_high, orb_low = compute_orb_levels(day_m5)
        day_trades = []
        sl_hits_today = 0
        last_entry_idx = -99
        sl_block_until = {"CE": -99, "PE": -99}

        for idx in range(3, len(day_m5) - 3):
            if len(day_trades) >= MAX_SIGNALS_PER_DAY or sl_hits_today >= MAX_SL_PER_DAY:
                break
            if idx - last_entry_idx < cooldown_candles:
                continue

            cur_c = day_m5[idx]
            ts_str = cur_c["ts"]
            hhmm_str = ts_str.split("T")[-1][:5]
            if hhmm_str < "09:30" or hhmm_str > "14:30":
                continue

            morning_slice = day_m5[: min(idx + 1, 12)]
            morning_range = round(max(c["high"] for c in morning_slice) - min(c["low"] for c in morning_slice), 1)
            is_chop_morning = (hhmm_str >= "10:15" and morning_range < 70.0)

            sim_dt = datetime.strptime(f"{day_str} {hhmm_str}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)
            session_window = get_session_window(sim_dt)

            hist_5m = [c for c in m5_c if c["ts"] <= ts_str][-80:]
            hist_15m = [c for c in m15_c if c["ts"] <= ts_str][-50:]
            hist_1h = [c for c in hour_c if c["ts"] <= ts_str][-40:]

            if len(hist_5m) < 25 or len(hist_15m) < 15 or len(hist_1h) < 12:
                continue

            last_5m = hist_5m[-1]
            prev_5m = hist_5m[-2]
            spot = round(last_5m["close"], 2)

            day_fut = [c for c in fut_5m if c["ts"].startswith(day_str) and c["ts"] <= ts_str and c["volume"] > 0]
            if day_fut:
                cum_pv = sum(((c["high"] + c["low"] + c["close"]) / 3.0) * c["volume"] for c in day_fut)
                cum_vol = sum(c["volume"] for c in day_fut)
                vwap = round(cum_pv / cum_vol, 2) if cum_vol > 0 else None
                vols = [c["volume"] for c in day_fut]
                avg_v = sum(vols[-10:]) / len(vols[-10:])
                rel_vol = round(vols[-1] / avg_v, 2) if avg_v > 0 else 1.0
                fut_close = round(day_fut[-1]["close"], 2)
            else:
                vwap, rel_vol, fut_close = None, 1.0, None

            closes_5m = [c["close"] for c in hist_5m]
            closes_15m = [c["close"] for c in hist_15m]
            closes_1h = [c["close"] for c in hist_1h]

            ema9_5m = calc_ema(closes_5m, 9)
            ema21_5m = calc_ema(closes_5m, 21)
            ema50_5m = calc_ema(closes_5m, 50)
            rsi_5m = calc_rsi(closes_5m, 14)
            prev_rsi_5m = calc_rsi(closes_5m[:-1], 14)
            atr_5m = calc_atr(hist_5m, 14)

            ema9_15m = calc_ema(closes_15m, 9)
            ema21_15m = calc_ema(closes_15m, 21)
            ema9_1h = calc_ema(closes_1h, 9)
            ema21_1h = calc_ema(closes_1h, 21)

            frac_5m = analyze_fractal_structure(hist_5m)
            frac_15m = analyze_fractal_structure(hist_15m)
            frac_1h = analyze_fractal_structure(hist_1h)

            struct_5m = frac_5m["trend"]
            struct_event_5m = frac_5m["event"]
            struct_15m = frac_15m["trend"]
            struct_1h = frac_1h["trend"]

            swing_high = frac_5m["last_sh"] or round(max(c["high"] for c in hist_5m[-21:-1]), 2)
            swing_low = frac_5m["last_sl"] or round(min(c["low"] for c in hist_5m[-21:-1]), 2)

            retest_buf = round(max(3.0, atr_5m * 0.25), 2)

            body = abs(last_5m["close"] - last_5m["open"])
            c_range = max(last_5m["high"] - last_5m["low"], 0.5)
            close_in_candle_pct = ((last_5m["close"] - last_5m["low"]) / c_range) * 100.0
            is_green = last_5m["close"] > last_5m["open"]
            is_red = last_5m["close"] < last_5m["open"]

            key_up_levels = [lvl for lvl in [pdh, orb_high, swing_high] if lvl is not None]
            key_dn_levels = [lvl for lvl in [pdl, orb_low, swing_low] if lvl is not None]
            res_level = min([l for l in key_up_levels if l >= prev_5m["close"] - 2], default=swing_high)
            sup_level = max([l for l in key_dn_levels if l <= prev_5m["close"] + 2], default=swing_low)

            bull_15m_ok = (ema9_15m > ema21_15m and struct_15m == "BULLISH_HH_HL")
            bear_15m_ok = (ema9_15m < ema21_15m and struct_15m == "BEARISH_LH_LL")

            candidate = None

            # ================= V4.5 BASELINE =================
            if variant_name == "V4.5_CURRENT":
                if not is_chop_morning:
                    if bull_15m_ok and struct_event_5m in ("CHoCH_BULLISH", "BOS_BULLISH") and is_green and close_in_candle_pct >= 65.0 and body <= atr_5m * 3.0:
                        candidate = ("CE", "CHoCH/BOS Bull", swing_low, res_level)
                    elif bear_15m_ok and struct_event_5m in ("CHoCH_BEARISH", "BOS_BEARISH") and is_red and close_in_candle_pct <= 35.0 and body <= atr_5m * 3.0:
                        candidate = ("PE", "CHoCH/BOS Bear", sup_level, swing_high)

                if not candidate and not is_chop_morning:
                    if is_green and prev_5m["close"] > res_level and last_5m["low"] <= res_level + retest_buf and last_5m["close"] > res_level:
                        candidate = ("CE", "Breakout Retest", sup_level, res_level)
                    elif is_red and prev_5m["close"] < sup_level and last_5m["high"] >= sup_level - retest_buf and last_5m["close"] < sup_level:
                        candidate = ("PE", "Breakdown Retest", sup_level, res_level)
                    elif bull_15m_ok and is_green and last_5m["close"] > res_level and prev_5m["close"] <= res_level and close_in_candle_pct >= 65.0 and body <= atr_5m * 3.0:
                        candidate = ("CE", "Level Breakout", sup_level, res_level)
                    elif bear_15m_ok and is_red and last_5m["close"] < sup_level and prev_5m["close"] >= sup_level and close_in_candle_pct <= 35.0 and body <= atr_5m * 3.0:
                        candidate = ("PE", "Key Level Breakdown", sup_level, res_level)

                if not candidate and not is_chop_morning:
                    if ema9_15m > ema21_15m and ema9_5m > ema21_5m and is_green and close_in_candle_pct >= 68.0 and rel_vol >= 1.10 and last_5m["low"] <= ema9_5m + retest_buf and 53 <= rsi_5m <= 69 and body <= atr_5m * 2.2:
                        candidate = ("CE", "Momentum Scalp", sup_level, res_level)
                    elif ema9_15m < ema21_15m and ema9_5m < ema21_5m and is_red and close_in_candle_pct <= 32.0 and rel_vol >= 1.10 and last_5m["high"] >= ema9_5m - retest_buf and 31 <= rsi_5m <= 47 and body <= atr_5m * 2.2:
                        candidate = ("PE", "Momentum Scalp", sup_level, res_level)

            # ================= V4.8 / V4.9 CHART-INSIGHT UPGRADE =================
            elif variant_name == "V4.8_UPGRADED":
                after_10am = (hhmm_str >= "10:00")

                # 1. VWAP + EMA-21 Reclaim Reversal (Support Bounce / Resistance Rejection with Confirmation)
                recent_low = min(c["low"] for c in hist_5m[-12:])
                recent_high = max(c["high"] for c in hist_5m[-12:])
                min_recent_rsi = min(calc_rsi(closes_5m[: len(closes_5m) - k], 14) for k in range(1, 7))
                max_recent_rsi = max(calc_rsi(closes_5m[: len(closes_5m) - k], 14) for k in range(1, 7))

                if (
                    after_10am
                    and is_green
                    and close_in_candle_pct >= 70.0
                    and last_5m["close"] > ema21_5m
                    and prev_5m["close"] <= ema21_5m
                    and min_recent_rsi <= 35.0
                    and 45.0 <= rsi_5m <= 65.0
                    and (vwap is None or fut_close is None or fut_close >= vwap)
                ):
                    candidate = ("CE", "VWAP/EMA21 Reclaim", recent_low, res_level)
                elif (
                    after_10am
                    and is_red
                    and close_in_candle_pct <= 30.0
                    and last_5m["close"] < ema21_5m
                    and prev_5m["close"] >= ema21_5m
                    and max_recent_rsi >= 65.0
                    and 35.0 <= rsi_5m <= 55.0
                    and (vwap is None or fut_close is None or fut_close <= vwap)
                ):
                    candidate = ("PE", "VWAP/EMA21 Reclaim", sup_level, recent_high)

                # 2. 15m-Aligned Structural BOS / CHoCH (Direct Bullish CHoCH blocked before 10:00 AM)
                if not candidate and not is_chop_morning:
                    if after_10am and bull_15m_ok and struct_event_5m in ("CHoCH_BULLISH", "BOS_BULLISH") and is_green and close_in_candle_pct >= 65.0 and body <= atr_5m * 3.0:
                        candidate = ("CE", "CHoCH/BOS Bull", swing_low, res_level)
                    elif bear_15m_ok and struct_event_5m in ("CHoCH_BEARISH", "BOS_BEARISH") and is_red and close_in_candle_pct <= 35.0 and body <= atr_5m * 3.0:
                        candidate = ("PE", "CHoCH/BOS Bear", sup_level, swing_high)

                # 3. Trend-Aligned Retests + Direct Breakouts (Only after 10:00 AM)
                if not candidate and not is_chop_morning:
                    if (
                        bull_15m_ok
                        and struct_5m == "BULLISH_HH_HL"
                        and is_green
                        and close_in_candle_pct >= 65.0
                        and prev_5m["close"] > res_level
                        and last_5m["low"] <= res_level + retest_buf
                        and last_5m["close"] > res_level
                    ):
                        candidate = ("CE", "Breakout Retest", sup_level, res_level)
                    elif (
                        bear_15m_ok
                        and struct_5m == "BEARISH_LH_LL"
                        and is_red
                        and close_in_candle_pct <= 35.0
                        and prev_5m["close"] < sup_level
                        and last_5m["high"] >= sup_level - retest_buf
                        and last_5m["close"] < sup_level
                    ):
                        candidate = ("PE", "Breakdown Retest", sup_level, res_level)
                    elif after_10am and bull_15m_ok and is_green and last_5m["close"] > res_level and prev_5m["close"] <= res_level and close_in_candle_pct >= 65.0 and body <= atr_5m * 3.0:
                        candidate = ("CE", "Level Breakout", sup_level, res_level)
                    elif after_10am and bear_15m_ok and is_red and last_5m["close"] < sup_level and prev_5m["close"] >= sup_level and close_in_candle_pct <= 35.0 and body <= atr_5m * 3.0:
                        candidate = ("PE", "Key Level Breakdown", sup_level, res_level)

                # 4. Early 15m-Aligned EMA-21 Continuation + Classic Momentum Scalp
                if not candidate and not is_chop_morning:
                    if (
                        ema9_15m > ema21_15m
                        and is_green
                        and close_in_candle_pct >= 72.0
                        and last_5m["close"] > ema21_5m
                        and prev_5m["close"] <= ema21_5m
                        and rel_vol >= 1.15
                        and 52 <= rsi_5m <= 68
                    ):
                        candidate = ("CE", "Early 15m Continuation", sup_level, res_level)
                    elif (
                        ema9_15m < ema21_15m
                        and is_red
                        and close_in_candle_pct <= 28.0
                        and last_5m["close"] < ema21_5m
                        and prev_5m["close"] >= ema21_5m
                        and rel_vol >= 1.15
                        and 32 <= rsi_5m <= 48
                    ):
                        candidate = ("PE", "Early 15m Continuation", sup_level, res_level)
                    elif ema9_15m > ema21_15m and ema9_5m > ema21_5m and is_green and close_in_candle_pct >= 68.0 and rel_vol >= 1.10 and last_5m["low"] <= ema9_5m + retest_buf and 53 <= rsi_5m <= 69 and body <= atr_5m * 2.2:
                        candidate = ("CE", "Momentum Scalp", sup_level, res_level)
                    elif ema9_15m < ema21_15m and ema9_5m < ema21_5m and is_red and close_in_candle_pct <= 32.0 and rel_vol >= 1.10 and last_5m["high"] >= ema9_5m - retest_buf and 31 <= rsi_5m <= 47 and body <= atr_5m * 2.2:
                        candidate = ("PE", "Momentum Scalp", sup_level, res_level)

            if not candidate:
                continue

            side, pattern, nearest_sup, nearest_res = candidate
            if idx < sl_block_until[side]:
                continue

            score = 0
            if (side == "CE" and ema9_15m > ema21_15m and struct_15m == "BULLISH_HH_HL") or (
                side == "PE" and ema9_15m < ema21_15m and struct_15m == "BEARISH_LH_LL"
            ):
                score += 20
            elif (side == "CE" and ema9_15m > ema21_15m) or (side == "PE" and ema9_15m < ema21_15m):
                score += 14
            else:
                score += 6

            if (side == "CE" and ema9_1h > ema21_1h) or (side == "PE" and ema9_1h < ema21_1h):
                score += 10
            elif struct_1h == "CONSOLIDATION":
                score += 4
            else:
                score -= 5

            if "Reclaim" in pattern or "CHoCH" in pattern:
                score += 20
            elif (side == "CE" and struct_5m == "BULLISH_HH_HL") or (side == "PE" and struct_5m == "BEARISH_LH_LL"):
                score += 17
            else:
                score += 11

            if vwap is not None and fut_close is not None:
                score += 10 if ((side == "CE" and fut_close >= vwap) or (side == "PE" and fut_close <= vwap)) else -8
            else:
                score += 5

            if (side == "CE" and spot > ema50_5m and 50 <= rsi_5m <= 74) or (
                side == "PE" and spot < ema50_5m and 26 <= rsi_5m <= 50
            ):
                score += 15
            else:
                score += 9

            score += 10
            room = (pdh - spot if pdh > spot else 50.0) if side == "CE" else (spot - pdl if spot > pdl else 50.0)
            score += 10 if (rel_vol >= 1.15 and room >= 35) else 5
            score = max(0, min(100, score))

            min_req_score = 80 if session_window == "MIDDAY_CHOP" else 74
            if score < min_req_score:
                continue

            pb_target = round(max(ema9_5m, spot - body * 0.40), 2) if side == "CE" else round(min(ema9_5m, spot + body * 0.40), 2)
            filled = False
            entry_idx = idx
            entry_px = pb_target
            entry_time = hhmm_str

            for look_ahead in (1, 2):
                if idx + look_ahead >= len(day_m5) - 1:
                    break
                nxt_c = day_m5[idx + look_ahead]
                if side == "CE" and nxt_c["low"] <= pb_target:
                    entry_idx = idx + look_ahead
                    entry_time = nxt_c["ts"].split("T")[-1][:5]
                    filled = True
                    break
                elif side == "PE" and nxt_c["high"] >= pb_target:
                    entry_idx = idx + look_ahead
                    entry_time = nxt_c["ts"].split("T")[-1][:5]
                    filled = True
                    break

            if not filled:
                continue

            raw_sl_dist = max(14.0, min(24.0, round(atr_5m * 1.3, 1)))
            if side == "CE":
                sl = round(entry_px - raw_sl_dist, 2)
                t1 = round(entry_px + max(25.0, round(raw_sl_dist * 1.5, 1)), 2)
                t2 = round(entry_px + max(45.0, round(raw_sl_dist * 2.3, 1)), 2)
            else:
                sl = round(entry_px + raw_sl_dist, 2)
                t1 = round(entry_px - max(25.0, round(raw_sl_dist * 1.5, 1)), 2)
                t2 = round(entry_px - max(45.0, round(raw_sl_dist * 2.3, 1)), 2)

            trade = {
                "date": day_str,
                "time": entry_time,
                "side": side,
                "pattern": pattern,
                "strike": get_itm_strike(entry_px, side, 50),
                "entry": entry_px,
                "sl": sl,
                "t1": t1,
                "t2": t2,
                "score": score,
            }
            outcome, pnl_pts, sl_idx = simulate_intraday_outcome(trade, day_m5[entry_idx + 1 :], entry_idx)
            trade["outcome"] = outcome
            trade["pnl_pts"] = pnl_pts
            day_trades.append(trade)
            all_trades.append(trade)
            last_entry_idx = entry_idx
            if "LOSS" in outcome:
                sl_hits_today += 1
                hit_at = sl_idx if sl_idx is not None else entry_idx
                sl_block_until[side] = hit_at + SAME_SIDE_SL_COOLDOWN_CANDLES

        d_pnl = round(sum(t["pnl_pts"] for t in day_trades), 1)
        daily_stats.append((day_str, len(day_trades), d_pnl))

    tot = len(all_trades)
    wins = sum(1 for t in all_trades if "WIN" in t["outcome"])
    losses = tot - wins
    acc = round((wins / tot) * 100.0, 1) if tot > 0 else 0.0
    net_pts = round(sum(t["pnl_pts"] for t in all_trades), 1)
    green_days = sum(1 for d in daily_stats if d[2] > 0)
    red_days = sum(1 for d in daily_stats if d[2] < 0)
    no_trade_days = len(daily_stats) - green_days - red_days

    return {
        "name": variant_name,
        "trades": tot,
        "wins": wins,
        "losses": losses,
        "accuracy": acc,
        "net_pts": net_pts,
        "green_days": green_days,
        "red_days": red_days,
        "no_trade_days": no_trade_days,
        "all_trades": all_trades,
    }


def _norm(raw_c):
    if isinstance(raw_c, tuple) and len(raw_c) >= 1:
        raw_c = raw_c[0]
    out = []
    for r in (raw_c or []):
        if isinstance(r, dict):
            out.append(r)
        elif isinstance(r, (list, tuple)) and len(r) >= 6:
            out.append({
                "ts": str(r[0]),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
            })
    return out


def run_v45_vs_v48_backtest():
    print("Connecting to Angel One SmartAPI for 1-MONTH V4.5 vs V4.8 HEAD-TO-HEAD TEST...")
    smart_api = connect_angel()

    daily_c = _norm(fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_DAY", 50))
    hour_c = _norm(fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_HOUR", 45))
    m15_c = _norm(fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIFTEEN_MINUTE", 30))
    m5_c = _norm(fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIVE_MINUTE", 30))

    fut_token, _ = get_nearest_nifty_fut_token()
    fut_5m = _norm(fetch_candles(smart_api, "NFO", fut_token, "FIVE_MINUTE", 30)) if fut_token else []

    all_trading_dates = sorted({c["ts"][:10] for c in m5_c})
    target_dates = all_trading_dates[2:] if len(all_trading_dates) > 5 else all_trading_dates

    v45 = evaluate_engine("V4.5_CURRENT", target_dates, daily_c, hour_c, m15_c, m5_c, fut_5m)
    v48 = evaluate_engine("V4.8_UPGRADED", target_dates, daily_c, hour_c, m15_c, m5_c, fut_5m)

    print("\n" + "=" * 116)
    print(f"⚔️ 1-MONTH HEAD-TO-HEAD: V4.5 (CURRENT) vs V4.8 (CHART-INSIGHT UPGRADE) ({target_dates[0]} to {target_dates[-1]})")
    print("=" * 116)
    print(f"{'Engine Version':<46} | {'Trades':<7} | {'Wins':<5} | {'Losses':<6} | {'Win-Rate':<9} | {'Days (G/R/0)':<12} | {'Net Spot Pts'}")
    print("-" * 116)
    for r, lbl in [(v45, "V4.5 Current Live Engine"), (v48, "V4.8 Chart-Insight Upgrade (Reclaim + Early)")]:
        days_str = f"{r['green_days']}G / {r['red_days']}R / {r['no_trade_days']}N"
        print(f"{lbl:<46} | {r['trades']:<7} | {r['wins']:<5} | {r['losses']:<6} | {r['accuracy']}%{'':<4} | {days_str:<12} | {r['net_pts']:+} pts")
    print("=" * 116)

    print("\n📋 V4.8 ALL TRADES LOG:")
    print("-" * 108)
    for t in v48["all_trades"]:
        print(f"{t['date']:<11} | {t['time']:<5} | {t['strike']:<9} | {t['pattern']:<22} | {str(t['score']) + '/100':<7} | {t['entry']:<9} | {t['outcome']:<15} | {t['pnl_pts']:+} pts")
    print("-" * 108)

    setup_summary = {}
    for t in v48["all_trades"]:
        rec = setup_summary.setdefault(t["pattern"], {"tot": 0, "win": 0, "pts": 0.0})
        rec["tot"] += 1
        if "WIN" in t["outcome"]:
            rec["win"] += 1
        rec["pts"] = round(rec["pts"] + t["pnl_pts"], 1)

    print("\n🧩 V4.8 SETUP-WISE BREAKDOWN:")
    print("-" * 68)
    for p_name, rec in sorted(setup_summary.items(), key=lambda x: x[1]["pts"], reverse=True):
        wr = round((rec["win"] / rec["tot"]) * 100.0, 1) if rec["tot"] > 0 else 0.0
        print(f"{p_name:<24} | {rec['tot']:<7} | {rec['win']:<5} | {wr}%{'':<5} | {rec['pts']:+} pts")
    print("-" * 68)


if __name__ == "__main__":
    run_v45_vs_v48_backtest()