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
GENERAL_COOLDOWN_CANDLES = 4       # 20 minutes
SAME_SIDE_SL_COOLDOWN_CANDLES = 9  # 45 minutes


def simulate_intraday_outcome(trade, future_candles, start_idx):
    """Exact V4.5 live execution: 50% book at T1 & Trail SL to Cost (entry)."""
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


def simulate_btst_outcome(btst_trade, next_day_m5):
    if not next_day_m5:
        return "PENDING (Next Day Data N/A)", 0.0
    side = btst_trade["side"]
    entry = btst_trade["entry"]
    exit_candle = next_day_m5[1] if len(next_day_m5) > 1 else next_day_m5[0]
    exit_px = round(exit_candle["close"], 2)
    pnl = round((exit_px - entry) if side == "CE" else (entry - exit_px), 1)
    outcome = "WIN (Gap Favor)" if pnl >= 8.0 else ("WIN (Flat+)" if pnl > 0 else "LOSS (Gap Against)")
    return outcome, pnl


def run_v4_5_one_month_backtest():
    print("Connecting to Angel One SmartAPI for V4.5 Data-Backed 1-MONTH Backtest...")
    smart_api = connect_angel()

    daily_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_DAY", 50)
    hour_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_HOUR", 45)
    m15_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIFTEEN_MINUTE", 30)
    m5_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIVE_MINUTE", 30)

    fut_token, _ = get_nearest_nifty_fut_token()
    fut_5m = fetch_candles(smart_api, "NFO", fut_token, "FIVE_MINUTE", 30) if fut_token else []

    all_trading_dates = sorted({c["ts"][:10] for c in m5_c})
    target_dates = all_trading_dates[2:] if len(all_trading_dates) > 5 else all_trading_dates

    start_lbl = target_dates[0] if target_dates else "N/A"
    end_lbl = target_dates[-1] if target_dates else "N/A"

    print("\n" + "=" * 112)
    print(f"NIFTY OPTIONS KING V4.5 DATA-BACKED ENGINE — 1-MONTH BACKTEST ({start_lbl} to {end_lbl} | {len(target_dates)} Days)")
    print("Live Rules: No Sweep Trap | 15m-Aligned CHoCH/BOS & Breakouts | Pullback Zone | Chop Filter | 14-24pt SL")
    print("=" * 112)

    all_intraday_trades = []
    daily_stats = []
    btst_logs = []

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

        # ---------------- PART A: V4.5 INTRADAY ENGINE (9:30 AM - 2:30 PM) ----------------
        for idx in range(3, len(day_m5) - 3):
            if len(day_trades) >= MAX_SIGNALS_PER_DAY or sl_hits_today >= MAX_SL_PER_DAY:
                break
            if idx - last_entry_idx < GENERAL_COOLDOWN_CANDLES:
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
                if (
                    ema9_15m > ema21_15m
                    and ema9_5m > ema21_5m
                    and is_green
                    and close_in_candle_pct >= 68.0
                    and rel_vol >= 1.10
                    and last_5m["low"] <= ema9_5m + retest_buf
                    and 53 <= rsi_5m <= 69
                    and body <= atr_5m * 2.2
                ):
                    candidate = ("CE", "Momentum Scalp", sup_level, res_level)
                elif (
                    ema9_15m < ema21_15m
                    and ema9_5m < ema21_5m
                    and is_red
                    and close_in_candle_pct <= 32.0
                    and rel_vol >= 1.10
                    and last_5m["high"] >= ema9_5m - retest_buf
                    and 31 <= rsi_5m <= 47
                    and body <= atr_5m * 2.2
                ):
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

            if "CHoCH" in pattern:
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

            # Pullback Limit Zone Execution (EMA9 / 40% candle retracement within 2 candles)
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

            # Exact Calibrated Risk-Reward: 14-24 pt SL -> 25-36 pt T1 & 45-55 pt T2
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
            all_intraday_trades.append(trade)
            last_entry_idx = entry_idx
            if "LOSS" in outcome:
                sl_hits_today += 1
                hit_at = sl_idx if sl_idx is not None else entry_idx
                sl_block_until[side] = hit_at + SAME_SIDE_SL_COOLDOWN_CANDLES

        d_tot = len(day_trades)
        d_win = sum(1 for t in day_trades if "WIN" in t["outcome"])
        d_loss = d_tot - d_win
        d_acc = round((d_win / d_tot) * 100.0, 1) if d_tot > 0 else 0.0
        d_pnl = round(sum(t["pnl_pts"] for t in day_trades), 1)
        daily_stats.append((day_str, d_tot, d_win, d_loss, d_acc, d_pnl))

        # ---------------- PART B: 3:15 PM INSTITUTIONAL BTST SCANNER ----------------
        day_dt = datetime.strptime(day_str, "%Y-%m-%d").date()
        if day_dt.weekday() == 4:
            btst_logs.append({"date": day_str, "status": "SKIPPED", "strike": "-", "score": "-", "entry": "-", "outcome": "Friday Weekend Risk Blocked", "pnl_pts": 0.0})
        elif sl_hits_today >= MAX_SL_PER_DAY:
            btst_logs.append({"date": day_str, "status": "SKIPPED", "strike": "-", "score": "-", "entry": "-", "outcome": "Daily Max SL Lock Active", "pnl_pts": 0.0})
        else:
            btst_candles = [c for c in day_m5 if c["ts"].split("T")[-1][:5] <= "15:15"]
            ts_btst = btst_candles[-1]["ts"]
            h5_b = [c for c in m5_c if c["ts"] <= ts_btst][-80:]
            h15_b = [c for c in m15_c if c["ts"] <= ts_btst][-50:]
            h1h_b = [c for c in hour_c if c["ts"] <= ts_btst][-40:]

            spot_b = round(h5_b[-1]["close"], 2)
            day_high_b = max(c["high"] for c in btst_candles)
            day_low_b = min(c["low"] for c in btst_candles)
            close_pos_pct = round(((spot_b - day_low_b) / max(day_high_b - day_low_b, 1.0)) * 100.0, 1)

            c5_b = [c["close"] for c in h5_b]
            c15_b = [c["close"] for c in h15_b]
            c1h_b = [c["close"] for c in h1h_b]
            ema21_5_b = calc_ema(c5_b, 21)
            ema50_5_b = calc_ema(c5_b, 50)
            rsi_5_b = calc_rsi(c5_b, 14)
            ema9_15_b = calc_ema(c15_b, 9)
            ema21_15_b = calc_ema(c15_b, 21)
            ema9_1h_b = calc_ema(c1h_b, 9)
            ema21_1h_b = calc_ema(c1h_b, 21)

            day_fut_b = [c for c in fut_5m if c["ts"].startswith(day_str) and c["ts"] <= ts_btst and c["volume"] > 0]
            if day_fut_b:
                vwap_b = round(sum(((c["high"] + c["low"] + c["close"]) / 3.0) * c["volume"] for c in day_fut_b) / sum(c["volume"] for c in day_fut_b), 2)
                fut_close_b = round(day_fut_b[-1]["close"], 2)
                vols_b = [c["volume"] for c in day_fut_b]
                rel_vol_b = round(vols_b[-1] / (sum(vols_b[-10:]) / len(vols_b[-10:])), 2)
            else:
                vwap_b, fut_close_b, rel_vol_b = None, None, 1.0

            btst_side = None
            if (
                80.0 <= close_pos_pct <= 93.0
                and ema9_15_b > ema21_15_b
                and spot_b > ema21_5_b
                and 55 <= rsi_5_b <= 64
                and rel_vol_b >= 1.25
                and (vwap_b is None or fut_close_b >= vwap_b)
            ):
                btst_side = "CE"
            elif (
                7.0 <= close_pos_pct <= 20.0
                and ema9_15_b < ema21_15_b
                and spot_b < ema21_5_b
                and 36 <= rsi_5_b <= 45
                and rel_vol_b >= 1.25
                and (vwap_b is None or fut_close_b <= vwap_b)
            ):
                btst_side = "PE"

            if not btst_side:
                btst_logs.append({"date": day_str, "status": "NO_TRADE", "strike": "-", "score": "-", "entry": spot_b, "outcome": f"RangePos={close_pos_pct}%, RSI={rsi_5_b}", "pnl_pts": 0.0})
            else:
                b_score = 20
                b_score += 10 if ((btst_side == "CE" and ema9_1h_b > ema21_1h_b) or (btst_side == "PE" and ema9_1h_b < ema21_1h_b)) else 4
                b_score += 20
                b_score += 10 if (vwap_b is None or (btst_side == "CE" and fut_close_b >= vwap_b) or (btst_side == "PE" and fut_close_b <= vwap_b)) else -5
                b_score += 15 if ((btst_side == "CE" and spot_b > ema50_5_b) or (btst_side == "PE" and spot_b < ema50_5_b)) else 9
                b_score += 10
                b_score = max(0, min(100, b_score))

                if b_score < 84:
                    btst_logs.append({"date": day_str, "status": "NO_TRADE", "strike": "-", "score": f"{b_score}/100", "entry": spot_b, "outcome": f"Score {b_score} < 84", "pnl_pts": 0.0})
                else:
                    next_dates = [d for d in all_trading_dates if d > day_str]
                    next_day_m5 = [c for c in m5_c if c["ts"].startswith(next_dates[0])] if next_dates else []
                    b_trade = {"date": day_str, "status": "TRIGGERED", "side": btst_side, "strike": get_itm_strike(spot_b, btst_side, 100), "score": f"{b_score}/100", "entry": spot_b}
                    b_out, b_pnl = simulate_btst_outcome(b_trade, next_day_m5)
                    b_trade["outcome"] = b_out
                    b_trade["pnl_pts"] = b_pnl
                    btst_logs.append(b_trade)

    print(f"\n📋 TABLE 1: ALL V4.5 INTRADAY TRADES ({start_lbl} to {end_lbl})")
    print("-" * 108)
    print(f"{'Date':<11} | {'Time':<5} | {'Strike':<9} | {'Setup':<20} | {'Score':<7} | {'PB Entry':<9} | {'Result':<15} | {'Spot Pts'}")
    print("-" * 108)
    for t in all_intraday_trades:
        print(f"{t['date']:<11} | {t['time']:<5} | {t['strike']:<9} | {t['pattern']:<20} | {str(t['score']) + '/100':<7} | {t['entry']:<9} | {t['outcome']:<15} | {t['pnl_pts']:+} pts")
    print("-" * 108)

    print("\n📅 TABLE 2: DAY-WISE INTRADAY TRADES & ACCURACY SUMMARY (1-MONTH)")
    print("-" * 78)
    print(f"{'Date':<12} | {'Trades':<7} | {'Wins':<5} | {'Losses':<6} | {'Accuracy':<10} | {'Net Spot Pts'}")
    print("-" * 78)
    for d_str, d_tot, d_win, d_loss, d_acc, d_pnl in daily_stats:
        acc_str = f"{d_acc}%" if d_tot > 0 else "N/A"
        print(f"{d_str:<12} | {d_tot:<7} | {d_win:<5} | {d_loss:<6} | {acc_str:<10} | {d_pnl:+} pts")
    print("-" * 78)

    triggered_btst = [b for b in btst_logs if b["status"] == "TRIGGERED"]
    print(f"\n🌙 TABLE 3: 3:15 PM INSTITUTIONAL BTST TRIGGERED TRADES ({len(triggered_btst)} Triggered out of {len(btst_logs)} Days)")
    print("-" * 102)
    if triggered_btst:
        print(f"{'Date':<11} | {'Status':<10} | {'Deep ITM':<10} | {'Score':<7} | {'3:15 Entry':<10} | {'Next-Day 9:20 AM Result':<26} | {'Spot Pts'}")
        print("-" * 102)
        for b in triggered_btst:
            print(f"{b['date']:<11} | {b['status']:<10} | {str(b['strike']):<10} | {str(b['score']):<7} | {str(b['entry']):<10} | {b['outcome']:<26} | {b['pnl_pts']:+} pts")
    else:
        print("0 BTST setups met the strict 84+ score & non-Friday institutional closing filter.")
    print("-" * 102)

    setup_summary = {}
    for t in all_intraday_trades:
        p = t["pattern"].split(" (")[0]
        rec = setup_summary.setdefault(p, {"tot": 0, "win": 0, "pts": 0.0})
        rec["tot"] += 1
        if "WIN" in t["outcome"]:
            rec["win"] += 1
        rec["pts"] = round(rec["pts"] + t["pnl_pts"], 1)

    print("\n🧩 TABLE 4: SETUP-WISE 1-MONTH BREAKDOWN (V4.5)")
    print("-" * 68)
    print(f"{'Setup Type':<24} | {'Trades':<7} | {'Wins':<5} | {'Win-Rate':<10} | {'Net Spot Pts'}")
    print("-" * 68)
    for p_name, rec in sorted(setup_summary.items(), key=lambda x: x[1]["pts"], reverse=True):
        wr = round((rec["win"] / rec["tot"]) * 100.0, 1) if rec["tot"] > 0 else 0.0
        print(f"{p_name:<24} | {rec['tot']:<7} | {rec['win']:<5} | {wr}%{'':<5} | {rec['pts']:+} pts")
    print("-" * 68)

    intra_tot = len(all_intraday_trades)
    intra_win = sum(1 for t in all_intraday_trades if "WIN" in t["outcome"])
    intra_loss = intra_tot - intra_win
    intra_acc = round((intra_win / intra_tot) * 100.0, 1) if intra_tot > 0 else 0.0
    intra_pts = round(sum(t["pnl_pts"] for t in all_intraday_trades), 1)
    avg_trades = round(intra_tot / max(len(daily_stats), 1), 1)
    green_days = sum(1 for d in daily_stats if d[5] > 0)
    red_days = sum(1 for d in daily_stats if d[5] < 0)
    flat_days = len(daily_stats) - green_days - red_days

    btst_tot = len(triggered_btst)
    btst_win = sum(1 for b in triggered_btst if "WIN" in b["outcome"])
    btst_loss = btst_tot - btst_win
    btst_acc = f"{round((btst_win / btst_tot) * 100.0, 1)}%" if btst_tot > 0 else "N/A (0 Triggered)"
    btst_pts = round(sum(b["pnl_pts"] for b in triggered_btst), 1)
    total_pts = round(intra_pts + btst_pts, 1)

    print(f"\n🏆 OVERALL 1-MONTH V4.5 DATA-BACKED PERFORMANCE ({start_lbl} to {end_lbl} | {len(daily_stats)} Trading Days)")
    print(f"• Intraday Trades: {intra_tot} (Avg {avg_trades}/day) | Wins: {intra_win} | Losses: {intra_loss} | Accuracy: {intra_acc}%")
    print(f"• Day Scoreboard: {green_days} Green Days | {red_days} Red Days | {flat_days} No-Trade Days")
    print(f"• BTST Overnight Trades: {btst_tot} | Wins: {btst_win} | Losses: {btst_loss} | BTST Accuracy: {btst_acc}")
    print(f"• Combined Net Spot Points: {total_pts:+} pts (Intraday: {intra_pts:+} | BTST: {btst_pts:+})")
    print("=" * 112)


if __name__ == "__main__":
    run_v4_5_one_month_backtest()