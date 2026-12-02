import os
from datetime import datetime, time, timezone, timedelta
import pyotp
from SmartApi import SmartConnect
from dotenv import load_dotenv

load_dotenv()

IST = timezone(timedelta(hours=5, minutes=30))
NIFTY_TOKEN = "99926000"  # NSE NIFTY 50 Spot Index


def connect_angel():
    api_key = os.getenv("ANGEL_API_KEY")
    client_code = os.getenv("ANGEL_CLIENT_CODE")
    password = os.getenv("ANGEL_PASSWORD")
    totp_secret = os.getenv("ANGEL_TOTP_SECRET")

    smartApi = SmartConnect(api_key=api_key)
    totp = pyotp.TOTP(totp_secret).now()
    session = smartApi.generateSession(client_code, password, totp)

    if not session or not session.get("status"):
        raise RuntimeError(f"Angel One Login Failed: {session}")
    return smartApi


def fetch_candles(smartApi, interval: str, days_back: int = 2):
    now_ist = datetime.now(IST)
    from_dt = now_ist - timedelta(days=days_back)
    params = {
        "exchange": "NSE",
        "symboltoken": NIFTY_TOKEN,
        "interval": interval,
        "fromdate": from_dt.strftime("%Y-%m-%d 09:15"),
        "todate": now_ist.strftime("%Y-%m-%d %H:%M"),
    }
    res = smartApi.getCandleData(params)
    if res and res.get("status") and res.get("data"):
        return res["data"]
    return []


def get_itm_strike(spot_price: float, direction: str) -> int:
    atm = int(round(spot_price / 50.0) * 50)
    if direction == "CE":
        return atm - 50  # 1-step ITM Call (e.g., 25650 spot -> 25600 CE)
    return atm + 50  # 1-step ITM Put (e.g., 25650 spot -> 25700 PE)


def calc_ema(values: list, period: int) -> float:
    if not values:
        return 0.0
    if len(values) < period:
        return round(sum(values) / len(values), 2)
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = (v * k) + (ema * (1 - k))
    return round(ema, 2)


def calc_rsi(closes: list, period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = ((avg_gain * (period - 1)) + gains[i]) / period
        avg_loss = ((avg_loss * (period - 1)) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


# Aliases for backtest.py compatibility
calculate_ema = calc_ema
calculate_rsi = calc_rsi


def calc_intraday_vwap_proxy(candles_5m: list) -> float:
    today_prefix = candles_5m[-1][0][:10]
    today_candles = [c for c in candles_5m if c[0].startswith(today_prefix)]
    if not today_candles:
        today_candles = candles_5m[-20:]

    cum_pv = 0.0
    cum_vol = 0.0
    for c in today_candles:
        typical = (c[2] + c[3] + c[4]) / 3.0
        vol = c[5] if c[5] and c[5] > 0 else (abs(c[2] - c[3]) + 1.0)
        cum_pv += typical * vol
        cum_vol += vol

    return round(cum_pv / cum_vol, 2) if cum_vol > 0 else round(candles_5m[-1][4], 2)


def filter_closed_5m_candles(candles_5m: list, now_ist: datetime) -> list:
    """Drops the last candle if its 5-minute bar has not finished closing yet."""
    if not candles_5m:
        return candles_5m
    try:
        last_ts_str = candles_5m[-1][0]
        candle_start = datetime.fromisoformat(last_ts_str)
        if candle_start.tzinfo is None:
            candle_start = candle_start.replace(tzinfo=IST)
        candle_close_time = candle_start + timedelta(minutes=5)
        if now_ist < candle_close_time:
            return candles_5m[:-1]
    except Exception:
        pass
    return candles_5m


def evaluate_market(candles_5m: list, candles_15m: list, candles_1d: list, check_time: bool = True) -> dict:
    now_ist = datetime.now(IST)
    if check_time:
        t = now_ist.time()
        if not (time(9, 30) <= t <= time(15, 0)):
            return {
                "status": "NO_TRADE",
                "reason": f"Outside trading hours (9:30 AM - 3:00 PM IST): {now_ist.strftime('%H:%M')}",
                "market_snapshot": {},
            }

    # Ensure only fully closed 5m candles are evaluated
    closed_5m = filter_closed_5m_candles(candles_5m, now_ist)

    if len(closed_5m) < 22 or len(candles_15m) < 10:
        return {
            "status": "NO_TRADE",
            "reason": "Insufficient closed candles for indicator calculation",
            "market_snapshot": {},
        }

    last_c = closed_5m[-1]
    prev_1 = closed_5m[-2]
    prev_4 = closed_5m[-5:-1]
    swing_7 = closed_5m[-8:-1]

    ts = last_c[0]
    c_open, c_high, c_low, spot = float(last_c[1]), float(last_c[2]), float(last_c[3]), float(last_c[4])

    closes_5m = [float(c[4]) for c in closed_5m]
    closes_15m = [float(c[4]) for c in candles_15m]

    ema9_5m = calc_ema(closes_5m, 9)
    ema21_5m = calc_ema(closes_5m, 21)
    rsi_5m = calc_rsi(closes_5m, 14)
    vwap_5m = calc_intraday_vwap_proxy(closed_5m)

    ema9_15m = calc_ema(closes_15m, 9)
    ema21_15m = calc_ema(closes_15m, 21)
    rsi_15m = calc_rsi(closes_15m, 14)

    pdh = round(float(candles_1d[-2][2]), 2) if len(candles_1d) >= 2 else round(max(float(c[2]) for c in closed_5m), 2)
    pdl = round(float(candles_1d[-2][3]), 2) if len(candles_1d) >= 2 else round(min(float(c[3]) for c in closed_5m), 2)

    # Supports both flat keys and nested 5m/15m dicts for 100% compatibility
    snapshot = {
        "timestamp": ts,
        "spot_price": spot,
        "15m_ema9": ema9_15m,
        "15m_ema21": ema21_15m,
        "15m_rsi": rsi_15m,
        "5m_ema9": ema9_5m,
        "5m_ema21": ema21_5m,
        "5m_rsi": rsi_5m,
        "5m_vwap": vwap_5m,
        "pdh": pdh,
        "pdl": pdl,
        "5m": {
            "ema9": ema9_5m,
            "ema21": ema21_5m,
            "rsi": rsi_5m,
            "vwap": vwap_5m,
        },
        "15m": {
            "ema9": ema9_15m,
            "ema21": ema21_15m,
            "rsi": rsi_15m,
        },
    }

    body = abs(spot - c_open)
    total_range = max(c_high - c_low, 0.1)
    lower_wick = min(spot, c_open) - c_low
    upper_wick = c_high - max(spot, c_open)

    if total_range < 5.0 or body < 3.5:
        return {
            "status": "NO_TRADE",
            "reason": f"Low momentum/doji candle (Range: {total_range:.1f}, Body: {body:.1f})",
            "market_snapshot": snapshot,
        }

    recent_high_4 = max(float(c[2]) for c in prev_4)
    recent_low_4 = min(float(c[3]) for c in prev_4)
    swing_high_7 = max(float(c[2]) for c in swing_7)
    swing_low_7 = min(float(c[3]) for c in swing_7)

    is_green = spot > c_open
    is_red = spot < c_open

    trend_15m_bull = (ema9_15m > ema21_15m) and (rsi_15m >= 50)
    trend_15m_bear = (ema9_15m < ema21_15m) and (rsi_15m <= 50)

    # ---------------- BULLISH (CE) SETUPS ----------------
    ce_trend_breakout = (
        trend_15m_bull
        and is_green
        and (ema9_5m > ema21_5m)
        and (spot > recent_high_4)
        and (48 <= rsi_5m <= 74)
    )

    ce_momentum_scalp = (
        (not trend_15m_bull)
        and is_green
        and (ema9_5m > ema21_5m)
        and (spot > recent_high_4)
        and (spot > ema9_5m)
        and (50 <= rsi_5m <= 72)
    )

    near_swing_support = min(c_low, float(prev_1[3])) <= (swing_low_7 + 12.0)
    bull_rejection_signal = (lower_wick >= body * 0.6) or (body >= 8.0 and spot > float(prev_1[2]))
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

        strike = get_itm_strike(spot, "CE")
        sl_pts = 20.0
        sl_price = round(spot - sl_pts, 2)
        t1_price = round(spot + 25.0, 2)
        t2_price = round(spot + 40.0, 2)

        return {
            "status": "POTENTIAL_SETUP",
            "direction": "CE",
            "bias": "BULLISH",
            "setup_type": mode_label,
            "suggested_strike": f"NIFTY {strike} CE",
            "strike": f"NIFTY {strike} CE",
            "entry_spot": spot,
            "spot": spot,
            "stop_loss_spot": sl_price,
            "sl": sl_price,
            "sl_points": sl_pts,
            "sl_pts": sl_pts,
            "risk_points": sl_pts,
            "target_1": t1_price,
            "target_1_spot": t1_price,
            "target_2": t2_price,
            "target_2_spot": t2_price,
            "risk_reward": "1:1.25 / 1:2.0",
            "conditions_met": [
                f"Setup Type: {mode_label}",
                f"5m Close ({spot:.1f}) > 5m EMA9 ({ema9_5m:.1f}) | 5m EMA21: {ema21_5m:.1f}",
                f"Swing Support {swing_low_7:.1f} / 4-Candle High {recent_high_4:.1f}",
                f"5m RSI: {rsi_5m:.1f} | 15m RSI: {rsi_15m:.1f} | VWAP: {vwap_5m:.1f}",
            ],
            "market_snapshot": snapshot,
            "indicators": snapshot,
        }

    # ---------------- BEARISH (PE) SETUPS ----------------
    pe_trend_breakdown = (
        trend_15m_bear
        and is_red
        and (ema9_5m < ema21_5m)
        and (spot < recent_low_4)
        and (26 <= rsi_5m <= 52)
    )

    pe_momentum_scalp = (
        (not trend_15m_bear)
        and is_red
        and (ema9_5m < ema21_5m)
        and (spot < recent_low_4)
        and (spot < ema9_5m)
        and (28 <= rsi_5m <= 50)
    )

    near_swing_resistance = max(c_high, float(prev_1[2])) >= (swing_high_7 - 12.0)
    bear_rejection_signal = (upper_wick >= body * 0.6) or (body >= 8.0 and spot < float(prev_1[3]))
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

        strike = get_itm_strike(spot, "PE")
        sl_pts = 20.0
        sl_price = round(spot + sl_pts, 2)
        t1_price = round(spot - 25.0, 2)
        t2_price = round(spot - 40.0, 2)

        return {
            "status": "POTENTIAL_SETUP",
            "direction": "PE",
            "bias": "BEARISH",
            "setup_type": mode_label,
            "suggested_strike": f"NIFTY {strike} PE",
            "strike": f"NIFTY {strike} PE",
            "entry_spot": spot,
            "spot": spot,
            "stop_loss_spot": sl_price,
            "sl": sl_price,
            "sl_points": sl_pts,
            "sl_pts": sl_pts,
            "risk_points": sl_pts,
            "target_1": t1_price,
            "target_1_spot": t1_price,
            "target_2": t2_price,
            "target_2_spot": t2_price,
            "risk_reward": "1:1.25 / 1:2.0",
            "conditions_met": [
                f"Setup Type: {mode_label}",
                f"5m Close ({spot:.1f}) < 5m EMA9 ({ema9_5m:.1f}) | 5m EMA21: {ema21_5m:.1f}",
                f"Swing Resistance {swing_high_7:.1f} / 4-Candle Low {recent_low_4:.1f}",
                f"5m RSI: {rsi_5m:.1f} | 15m RSI: {rsi_15m:.1f} | VWAP: {vwap_5m:.1f}",
            ],
            "market_snapshot": snapshot,
            "indicators": snapshot,
        }

    return {
        "status": "NO_TRADE",
        "reason": f"No clean breakout/support/resistance trigger (5m RSI: {rsi_5m:.1f}, 15m RSI: {rsi_15m:.1f})",
        "market_snapshot": snapshot,
    }