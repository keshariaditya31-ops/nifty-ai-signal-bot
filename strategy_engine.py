from datetime import datetime, time
import pytz

IST = pytz.timezone("Asia/Kolkata")


def get_atm_strike(spot_price: float) -> int:
    return int(round(spot_price / 50.0) * 50)


def is_within_trading_hours(now_ist: datetime) -> bool:
    current_t = now_ist.time()
    return time(9, 30) <= current_t <= time(15, 0)


def evaluate_setup(
    candles_5m: list,
    candles_15m: list,
    ind_5m: dict,
    ind_15m: dict,
    pdh: float,
    pdl: float,
    now_ist: datetime = None,
) -> dict:
    if now_ist is None:
        now_ist = datetime.now(IST)

    if not is_within_trading_hours(now_ist):
        return {
            "status": "NO_TRADE",
            "reason": f"Outside trading window (9:30 AM - 3:00 PM IST). Current: {now_ist.strftime('%H:%M')}",
        }

    if len(candles_5m) < 8 or len(candles_15m) < 4:
        return {"status": "NO_TRADE", "reason": "Insufficient candle history"}

    last_5m = candles_5m[-1]
    prev_1_5m = candles_5m[-2]
    prev_4_5m = candles_5m[-5:-1]
    swing_window = candles_5m[-8:-1]

    spot = last_5m["close"]
    c_open = last_5m["open"]
    c_high = last_5m["high"]
    c_low = last_5m["low"]

    body = abs(spot - c_open)
    total_range = max(c_high - c_low, 0.1)
    lower_wick = min(spot, c_open) - c_low
    upper_wick = c_high - max(spot, c_open)

    # Filter out dead sideways candles (< 5 pts total range or < 3.5 pts body)
    if total_range < 5.0 or body < 3.5:
        return {
            "status": "NO_TRADE",
            "reason": f"Low momentum/doji candle (Range: {total_range:.1f}, Body: {body:.1f}) at {spot}",
        }

    ema9_5m = ind_5m["ema9"]
    ema21_5m = ind_5m["ema21"]
    rsi_5m = ind_5m["rsi"]
    vwap_5m = ind_5m["vwap"]

    ema9_15m = ind_15m["ema9"]
    ema21_15m = ind_15m["ema21"]
    rsi_15m = ind_15m["rsi"]

    recent_high_4 = max(c["high"] for c in prev_4_5m)
    recent_low_4 = min(c["low"] for c in prev_4_5m)
    swing_high_7 = max(c["high"] for c in swing_window)
    swing_low_7 = min(c["low"] for c in swing_window)

    is_green = spot > c_open
    is_red = spot < c_open

    # 15m Trend Context
    trend_15m_bull = (ema9_15m > ema21_15m) and (rsi_15m >= 50)
    trend_15m_bear = (ema9_15m < ema21_15m) and (rsi_15m <= 50)

    # =========================================================================
    # BULLISH (CE) SETUPS — Strict Price Action + Indicator Confirmation
    # =========================================================================
    # 1. Trend Breakout CE: 15m Bullish + 5m EMA9 > EMA21 + Close above 4-candle high
    ce_trend_breakout = (
        trend_15m_bull
        and is_green
        and (ema9_5m > ema21_5m)
        and (spot > recent_high_4)
        and (48 <= rsi_5m <= 74)
    )

    # 2. Fast 5m Momentum Scalp CE: 5m EMA9 > EMA21 + Close above 4-candle high + Strong RSI
    ce_momentum_scalp = (
        (not trend_15m_bull)
        and is_green
        and (ema9_5m > ema21_5m)
        and (spot > recent_high_4)
        and (spot > ema9_5m)
        and (50 <= rsi_5m <= 72)
    )

    # 3. Support Bounce / Reversal Scalp CE (e.g., double bottom / swing low rejection)
    near_swing_support = min(c_low, prev_1_5m["low"]) <= (swing_low_7 + 12.0)
    bull_rejection_signal = (lower_wick >= body * 0.6) or (body >= 8.0 and spot > prev_1_5m["high"])
    ce_support_bounce = (
        is_green
        and near_swing_support
        and bull_rejection_signal
        and (spot > ema9_5m)
        and (36 <= rsi_5m <= 62)
    )

    if ce_trend_breakout or ce_momentum_scalp or ce_support_bounce:
        if ce_trend_breakout:
            mode_label = "Trend Continuation Breakout"
        elif ce_momentum_scalp:
            mode_label = "5m Momentum Breakout Scalp"
        else:
            mode_label = "Support Bounce Reversal Scalp"

        strike = get_atm_strike(spot)
        sl_pts = 20.0
        sl_price = round(spot - sl_pts, 2)
        t1_price = round(spot + 25.0, 2)
        t2_price = round(spot + 40.0, 2)

        reasons = [
            f"Setup Type: {mode_label}",
            f"5m Close: {spot:.1f} above 5m EMA9 ({ema9_5m:.1f}) | 5m EMA21: {ema21_5m:.1f}",
            f"Swing Support/High Context: Low {swing_low_7:.1f} / High {recent_high_4:.1f}",
            f"5m RSI: {rsi_5m:.1f} | 15m RSI: {rsi_15m:.1f} | VWAP: {vwap_5m:.1f}",
        ]

        return {
            "status": "POTENTIAL_SETUP",
            "direction": "CE",
            "strike": f"NIFTY {strike} CE",
            "spot": spot,
            "sl": sl_price,
            "sl_pts": sl_pts,
            "target_1": t1_price,
            "target_2": t2_price,
            "reasons": reasons,
            "indicators": {
                "15m_ema9": ema9_15m,
                "15m_ema21": ema21_15m,
                "15m_rsi": rsi_15m,
                "5m_ema9": ema9_5m,
                "5m_ema21": ema21_5m,
                "5m_rsi": rsi_5m,
                "5m_vwap": vwap_5m,
                "pdh": pdh,
                "pdl": pdl,
            },
        }

    # =========================================================================
    # BEARISH (PE) SETUPS — Strict Price Action + Indicator Confirmation
    # =========================================================================
    # 1. Trend Breakdown PE: 15m Bearish + 5m EMA9 < EMA21 + Close below 4-candle low
    pe_trend_breakdown = (
        trend_15m_bear
        and is_red
        and (ema9_5m < ema21_5m)
        and (spot < recent_low_4)
        and (26 <= rsi_5m <= 52)
    )

    # 2. Fast 5m Momentum Breakdown Scalp PE: 5m EMA9 < EMA21 + Close below 4-candle low
    pe_momentum_scalp = (
        (not trend_15m_bear)
        and is_red
        and (ema9_5m < ema21_5m)
        and (spot < recent_low_4)
        and (spot < ema9_5m)
        and (28 <= rsi_5m <= 50)
    )

    # 3. Resistance Rejection / Pullback Exhaustion PE (e.g., rejection red candle at swing high)
    near_swing_resistance = max(c_high, prev_1_5m["high"]) >= (swing_high_7 - 12.0)
    bear_rejection_signal = (upper_wick >= body * 0.6) or (body >= 8.0 and spot < prev_1_5m["low"])
    pe_resistance_rejection = (
        is_red
        and near_swing_resistance
        and bear_rejection_signal
        and (spot < ema9_5m)
        and (38 <= rsi_5m <= 68)
    )

    if pe_trend_breakdown or pe_momentum_scalp or pe_resistance_rejection:
        if pe_trend_breakdown:
            mode_label = "Trend Continuation Breakdown"
        elif pe_momentum_scalp:
            mode_label = "5m Momentum Breakdown Scalp"
        else:
            mode_label = "Resistance Rejection Reversal Scalp"

        strike = get_atm_strike(spot)
        sl_pts = 20.0
        sl_price = round(spot + sl_pts, 2)
        t1_price = round(spot - 25.0, 2)
        t2_price = round(spot - 40.0, 2)

        reasons = [
            f"Setup Type: {mode_label}",
            f"5m Close: {spot:.1f} below 5m EMA9 ({ema9_5m:.1f}) | 5m EMA21: {ema21_5m:.1f}",
            f"Swing Resistance/Low Context: High {swing_high_7:.1f} / Low {recent_low_4:.1f}",
            f"5m RSI: {rsi_5m:.1f} | 15m RSI: {rsi_15m:.1f} | VWAP: {vwap_5m:.1f}",
        ]

        return {
            "status": "POTENTIAL_SETUP",
            "direction": "PE",
            "strike": f"NIFTY {strike} PE",
            "spot": spot,
            "sl": sl_price,
            "sl_pts": sl_pts,
            "target_1": t1_price,
            "target_2": t2_price,
            "reasons": reasons,
            "indicators": {
                "15m_ema9": ema9_15m,
                "15m_ema21": ema21_15m,
                "15m_rsi": rsi_15m,
                "5m_ema9": ema9_5m,
                "5m_ema21": ema21_5m,
                "5m_rsi": rsi_5m,
                "5m_vwap": vwap_5m,
                "pdh": pdh,
                "pdl": pdl,
            },
        }

    return {
        "status": "NO_TRADE",
        "reason": f"No clean breakout/support/resistance trigger (Spot: {spot}, 5m RSI: {rsi_5m:.1f}, 15m RSI: {rsi_15m:.1f})",
    }