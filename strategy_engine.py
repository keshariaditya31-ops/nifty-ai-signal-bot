import os
import math
import time
import urllib.request
import json
from datetime import datetime, timezone, timedelta
import pyotp
from SmartApi import SmartConnect
from option_chain_analyzer import analyze_option_chain_and_greeks

IST = timezone(timedelta(hours=5, minutes=30))
NIFTY_SPOT_TOKEN = "99926000"
SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


def connect_angel():
    api_key = os.environ.get("ANGEL_API_KEY")
    client_code = os.environ.get("ANGEL_CLIENT_ID") or os.environ.get("ANGEL_CLIENT_CODE")
    mpin = os.environ.get("ANGEL_MPIN") or os.environ.get("ANGEL_PASSWORD")
    totp_secret = os.environ.get("ANGEL_TOTP_SECRET")

    smart_api = SmartConnect(api_key=api_key)
    totp = pyotp.TOTP(totp_secret).now()
    session = smart_api.generateSession(client_code, mpin, totp)
    if not session.get("status"):
        raise RuntimeError(f"Angel One Login Failed: {session.get('message')}")
    return smart_api


def get_nearest_nifty_fut_token():
    """Fetches current month NIFTY futures token from Angel Scrip Master for real volume & VWAP."""
    try:
        req = urllib.request.urlopen(SCRIP_MASTER_URL, timeout=10)
        instruments = json.loads(req.read().decode("utf-8"))
        today = datetime.now(IST).date()
        nifty_futs = []
        for item in instruments:
            if item.get("exch_seg") == "NFO" and item.get("instrumenttype") == "FUTIDX" and item.get("name") == "NIFTY":
                try:
                    exp = datetime.strptime(item["expiry"], "%d%b%Y").date()
                    if exp >= today:
                        nifty_futs.append((exp, item["token"], item["symbol"]))
                except Exception:
                    continue
        if nifty_futs:
            nifty_futs.sort(key=lambda x: x[0])
            return nifty_futs[0][1], nifty_futs[0][2]
    except Exception as e:
        print(f"Futures token lookup skipped: {e}")
    return None, None


def fetch_candles(smart_api, exchange, token, interval, days_back):
    now_ist = datetime.now(IST)
    from_dt = (now_ist - timedelta(days=days_back)).strftime("%Y-%m-%d 09:15")
    to_dt = now_ist.strftime("%Y-%m-%d %H:%M")
    params = {
        "exchange": exchange,
        "symboltoken": token,
        "interval": interval,
        "fromdate": from_dt,
        "todate": to_dt,
    }
    resp = {}
    for attempt in range(6):
        time.sleep(1.5)
        try:
            resp = smart_api.getCandleData(params)
            if isinstance(resp, dict) and resp.get("status"):
                break
            msg = str(resp.get("message", "")) if isinstance(resp, dict) else ""
            if "exceeding access rate" in msg.lower() and attempt < 5:
                time.sleep(3.0 * (attempt + 1))
                continue
            break
        except Exception as e:
            if "exceeding access rate" in str(e).lower() and attempt < 5:
                time.sleep(3.0 * (attempt + 1))
                continue
            raise

    raw = resp.get("data") or []
    candles = []
    for row in raw:
        candles.append({
            "ts": row[0],
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]) if len(row) > 5 else 0.0,
        })
    return candles


def calc_ema(values, period):
    if len(values) < period:
        return values[-1] if values else 0.0
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return round(ema, 2)


def calc_rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(diff, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-diff, 0.0)) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)


def calc_atr(candles, period=14):
    if len(candles) < period + 1:
        return 15.0
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return round(atr, 2)


def calc_intraday_vwap(fut_candles, today_prefix):
    today_c = [c for c in fut_candles if c["ts"].startswith(today_prefix) and c["volume"] > 0]
    if not today_c:
        return None, 1.0
    cum_pv = sum(((c["high"] + c["low"] + c["close"]) / 3.0) * c["volume"] for c in today_c)
    cum_vol = sum(c["volume"] for c in today_c)
    vwap = round(cum_pv / cum_vol, 2) if cum_vol > 0 else None
    vols = [c["volume"] for c in today_c]
    avg_vol = sum(vols[-10:]) / len(vols[-10:]) if vols else 1.0
    rel_vol = round(vols[-1] / avg_vol, 2) if avg_vol > 0 else 1.0
    return vwap, rel_vol


def detect_market_structure(candles):
    if len(candles) < 8:
        return "RANGE"
    recent = candles[-8:]
    mid = len(recent) // 2
    first_h = max(c["high"] for c in recent[:mid])
    second_h = max(c["high"] for c in recent[mid:])
    first_l = min(c["low"] for c in recent[:mid])
    second_l = min(c["low"] for c in recent[mid:])
    if second_h > first_h and second_l > first_l:
        return "BULLISH_HH_HL"
    if second_h < first_h and second_l < first_l:
        return "BEARISH_LH_LL"
    return "CONSOLIDATION"


def get_itm_strike(spot, side, step=50):
    atm = round(spot / 50) * 50
    return f"{atm - step} CE" if side == "CE" else f"{atm + step} PE"


def _compute_option_levels(oc_data, spot_sl_pts, spot_t1_pts, spot_t2_pts):
    """Projects Option Premium Entry, SL, T1, T2 using live Option LTP & Delta."""
    if not oc_data or not oc_data.get("available"):
        return None
    ltp = oc_data["option_ltp"]
    abs_delta = max(abs(oc_data["greeks"]["delta"]), 0.45)
    opt_sl = round(max(ltp - (spot_sl_pts * abs_delta), ltp * 0.65), 1)
    opt_t1 = round(ltp + (spot_t1_pts * abs_delta), 1)
    opt_t2 = round(ltp + (spot_t2_pts * abs_delta), 1)
    return {
        "symbol": oc_data["trading_symbol"],
        "expiry": oc_data["expiry"],
        "entry": ltp,
        "sl": opt_sl,
        "t1": opt_t1,
        "t2": opt_t2,
    }


def evaluate_nifty_setup(smart_api, mode="INTRADAY"):
    """
    V3 Institutional Engine:
    - mode="INTRADAY": 9:15 AM - 3:09 PM intraday momentum/breakout/reversal + Greeks + OI
    - mode="BTST": 3:10 PM - 3:25 PM institutional closing strength + Deep ITM Greeks + OI
    """
    now_ist = datetime.now(IST)
    today_prefix = now_ist.strftime("%Y-%m-%d")

    daily_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_DAY", 10)
    hour_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_HOUR", 7)
    m15_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIFTEEN_MINUTE", 4)
    m5_c = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIVE_MINUTE", 2)

    m5_closed = m5_c[:-1] if len(m5_c) > 2 else m5_c
    if len(m5_closed) < 25 or len(daily_c) < 2:
        return {"status": "NO_TRADE", "reason": "Insufficient historical candle data"}

    prev_day = daily_c[-2] if daily_c[-1]["ts"].startswith(today_prefix) else daily_c[-1]
    pdh = round(prev_day["high"], 2)
    pdl = round(prev_day["low"], 2)
    pdc = round(prev_day["close"], 2)

    last_5m = m5_closed[-1]
    prev_5m = m5_closed[-2]
    spot = round(last_5m["close"], 2)

    fut_token, fut_sym = get_nearest_nifty_fut_token()
    vwap, rel_vol = None, 1.0
    if fut_token:
        fut_5m = fetch_candles(smart_api, "NFO", fut_token, "FIVE_MINUTE", 2)
        fut_closed = fut_5m[:-1] if len(fut_5m) > 2 else fut_5m
        vwap, rel_vol = calc_intraday_vwap(fut_closed, today_prefix)

    closes_5m = [c["close"] for c in m5_closed]
    closes_15m = [c["close"] for c in (m15_c[:-1] if len(m15_c) > 2 else m15_c)]
    closes_1h = [c["close"] for c in (hour_c[:-1] if len(hour_c) > 2 else hour_c)]

    ema9_5m = calc_ema(closes_5m, 9)
    ema21_5m = calc_ema(closes_5m, 21)
    ema50_5m = calc_ema(closes_5m, 50)
    rsi_5m = calc_rsi(closes_5m, 14)
    atr_5m = calc_atr(m5_closed, 14)

    ema9_15m = calc_ema(closes_15m, 9)
    ema21_15m = calc_ema(closes_15m, 21)
    ema9_1h = calc_ema(closes_1h, 9)
    ema21_1h = calc_ema(closes_1h, 21)

    struct_5m = detect_market_structure(m5_closed)
    struct_15m = detect_market_structure(m15_c[:-1] if len(m15_c) > 2 else m15_c)
    struct_1h = detect_market_structure(hour_c[:-1] if len(hour_c) > 2 else hour_c)

    today_5m = [c for c in m5_closed if c["ts"].startswith(today_prefix)] or m5_closed[-20:]
    day_high = round(max(c["high"] for c in today_5m), 2)
    day_low = round(min(c["low"] for c in today_5m), 2)
    day_range = max(day_high - day_low, 1.0)
    close_pos_pct = round(((spot - day_low) / day_range) * 100.0, 1)

    swing_window = m5_closed[-21:-1]
    swing_high = round(max(c["high"] for c in swing_window), 2)
    swing_low = round(min(c["low"] for c in swing_window), 2)

    body = abs(last_5m["close"] - last_5m["open"])
    upper_wick = last_5m["high"] - max(last_5m["open"], last_5m["close"])
    lower_wick = min(last_5m["open"], last_5m["close"]) - last_5m["low"]
    is_green = last_5m["close"] > last_5m["open"]
    is_red = last_5m["close"] < last_5m["open"]

    candidate = None
    res_level = max(pdh, swing_high) if spot >= swing_high - 15 else swing_high
    sup_level = min(pdl, swing_low) if spot <= swing_low + 15 else swing_low

    # ================= MODE A: INSTITUTIONAL BTST SCANNER (3:10 - 3:25 PM) =================
    if mode == "BTST":
        # Bullish BTST: Closing in top 22% of day range + 15m/5m bullish + strong RSI
        if (
            close_pos_pct >= 78.0
            and ema9_15m > ema21_15m
            and spot > ema21_5m
            and 55 <= rsi_5m <= 74
            and (vwap is None or spot >= vwap - 10)
        ):
            candidate = ("CE", "Institutional Closing Strength BTST", sup_level, res_level)
        # Bearish BTST: Closing in bottom 22% of day range + 15m/5m bearish + weak RSI
        elif (
            close_pos_pct <= 22.0
            and ema9_15m < ema21_15m
            and spot < ema21_5m
            and 26 <= rsi_5m <= 45
            and (vwap is None or spot <= vwap + 10)
        ):
            candidate = ("PE", "Institutional Closing Breakdown BTST", sup_level, res_level)

        if not candidate:
            return {
                "status": "NO_TRADE",
                "spot": spot,
                "pdh": pdh,
                "pdl": pdl,
                "pdc": pdc,
                "reason": f"BTST Filter: Day Range Pos={close_pos_pct}% (needs >=78% or <=22%), 15m={'Bull' if ema9_15m > ema21_15m else 'Bear'}, RSI={rsi_5m}",
            }

    # ================= MODE B: INTRADAY OPTIONS KING SCANNER =================
    else:
        if is_green and last_5m["close"] > res_level and prev_5m["close"] <= res_level and body <= atr_5m * 2.2:
            candidate = ("CE", "Breakout Confirmation", sup_level, res_level)
        elif is_red and last_5m["close"] < sup_level and prev_5m["close"] >= sup_level and body <= atr_5m * 2.2:
            candidate = ("PE", "Breakdown Confirmation", sup_level, res_level)
        elif is_green and prev_5m["close"] > res_level and last_5m["low"] <= res_level + 4 and last_5m["close"] > res_level:
            candidate = ("CE", "Breakout Retest", sup_level, res_level)
        elif is_red and prev_5m["close"] < sup_level and last_5m["high"] >= sup_level - 4 and last_5m["close"] < sup_level:
            candidate = ("PE", "Breakdown Retest", sup_level, res_level)

        if not candidate:
            if ema9_15m > ema21_15m and ema9_5m > ema21_5m and is_green and last_5m["low"] <= ema9_5m + 3 and 52 <= rsi_5m <= 70:
                candidate = ("CE", "Momentum Scalp (Trend Aligned)", sup_level, res_level)
            elif ema9_15m < ema21_15m and ema9_5m < ema21_5m and is_red and last_5m["high"] >= ema9_5m - 3 and 30 <= rsi_5m <= 48:
                candidate = ("PE", "Momentum Scalp (Trend Aligned)", sup_level, res_level)

        if not candidate:
            near_sup = abs(last_5m["low"] - pdl) <= 12 or abs(last_5m["low"] - swing_low) <= 10
            near_res = abs(last_5m["high"] - pdh) <= 12 or abs(last_5m["high"] - swing_high) <= 10
            if near_sup and is_green and lower_wick >= body * 1.1 and rsi_5m < 45:
                candidate = ("CE", "Support Reversal", sup_level, res_level)
            elif near_res and is_red and upper_wick >= body * 1.1 and rsi_5m > 55:
                candidate = ("PE", "Resistance Reversal", sup_level, res_level)

        if not candidate:
            return {
                "status": "NO_TRADE",
                "spot": spot,
                "pdh": pdh,
                "pdl": pdl,
                "pdc": pdc,
                "reason": f"5m={struct_5m}, 15m={'Bull' if ema9_15m > ema21_15m else 'Bear'}, RSI={rsi_5m}, RelVol={rel_vol}x — no clean trigger",
            }

    side, pattern, nearest_sup, nearest_res = candidate

    # --- LIVE OPTION CHAIN & BLACK-SCHOLES GREEKS AUDIT ---
    oc_data = analyze_option_chain_and_greeks(smart_api, spot, side, mode=mode)
    if oc_data.get("available") and not oc_data["greeks"]["passed"]:
        g_warn = "; ".join(oc_data["greeks"]["warnings"])
        return {
            "status": "NO_TRADE",
            "spot": spot,
            "pdh": pdh,
            "pdl": pdl,
            "pdc": pdc,
            "reason": f"Greeks Filter Rejected ({oc_data['strike_label']}): {g_warn}",
        }

    # --- DYNAMIC ATR + STRUCTURE SL ---
    raw_sl_dist = max(14.0, min(32.0, round(atr_5m * 1.4, 1)))
    if mode == "BTST":
        raw_sl_dist = max(25.0, min(45.0, round(atr_5m * 2.0, 1)))

    if side == "CE":
        struct_sl = round(min(last_5m["low"], prev_5m["low"]) - 3.0, 2)
        sl_dist = max(14.0, min(32.0, round(spot - struct_sl, 2))) if (mode == "INTRADAY" and 14 <= (spot - struct_sl) <= 32) else raw_sl_dist
        sl = round(spot - sl_dist, 2)
        t1 = round(spot + max(25.0, round(sl_dist * 1.5, 1)), 2)
        t2 = round(spot + max(45.0, round(sl_dist * 2.3, 1)), 2)
        t3 = round(spot + max(85.0, round(sl_dist * 4.0, 1)), 2)
        room = round((oc_data["call_wall"] if oc_data.get("available") else pdh) - spot, 1)
    else:
        struct_sl = round(max(last_5m["high"], prev_5m["high"]) + 3.0, 2)
        sl_dist = max(14.0, min(32.0, round(struct_sl - spot, 2))) if (mode == "INTRADAY" and 14 <= (struct_sl - spot) <= 32) else raw_sl_dist
        sl = round(spot + sl_dist, 2)
        t1 = round(spot - max(25.0, round(sl_dist * 1.5, 1)), 2)
        t2 = round(spot - max(45.0, round(sl_dist * 2.3, 1)), 2)
        t3 = round(spot - max(85.0, round(sl_dist * 4.0, 1)), 2)
        room = round(spot - (oc_data["put_wall"] if oc_data.get("available") else pdl), 1)

    room = max(room, 25.0) if room > 0 else 15.0

    # --- 100-POINT V3 INSTITUTIONAL QUALITY SCORE ---
    score = 0
    # 1. Higher-Timeframe Trend (20 pts)
    if (side == "CE" and ema9_1h > ema21_1h and ema9_15m > ema21_15m) or (side == "PE" and ema9_1h < ema21_1h and ema9_15m < ema21_15m):
        score += 20
    elif (side == "CE" and ema9_15m > ema21_15m) or (side == "PE" and ema9_15m < ema21_15m):
        score += 14
    else:
        score += 6

    # 2. Market Structure (15 pts)
    if (side == "CE" and struct_5m == "BULLISH_HH_HL") or (side == "PE" and struct_5m == "BEARISH_LH_LL"):
        score += 15
    else:
        score += 9

    # 3. Entry Confirmation / Closing Strength (15 pts)
    score += 15

    # 4. Momentum / RSI + EMA50 (15 pts)
    if (side == "CE" and spot > ema50_5m and 52 <= rsi_5m <= 74) or (side == "PE" and spot < ema50_5m and 26 <= rsi_5m <= 48):
        score += 15
    else:
        score += 9

    # 5. Live Option Chain OI & PCR Alignment (15 pts)
    if oc_data.get("available"):
        score += 15 if oc_data.get("oi_aligned") else 8
    else:
        score += 10

    # 6. Option Greeks Efficiency (10 pts)
    if oc_data.get("available"):
        abs_d = abs(oc_data["greeks"]["delta"])
        t_burn = oc_data["greeks"]["theta_burn_pct"]
        score += 10 if (abs_d >= 0.55 and t_burn <= 8.0) else 6
    else:
        score += 7

    # 7. Volume + S/R Room (10 pts)
    score += 10 if (rel_vol >= 1.1 and room >= 35) else 6

    tier = "Institutional A+" if score >= 82 else ("Strong" if score >= 72 else "Weak")

    if score < 72:
        return {
            "status": "NO_TRADE",
            "spot": spot,
            "pdh": pdh,
            "pdl": pdl,
            "pdc": pdc,
            "reason": f"{pattern} ({side}) scored {score}/100 (<72 V3 threshold)",
        }

    strike_label = oc_data["strike_label"] if oc_data.get("available") else get_itm_strike(spot, side, 100 if mode == "BTST" else 50)
    opt_levels = _compute_option_levels(oc_data, sl_dist, abs(t1 - spot), abs(t2 - spot))
    rr_t1 = round(abs(t1 - spot) / sl_dist, 2)

    return {
        "status": "POTENTIAL_SETUP",
        "mode": mode,
        "side": side,
        "pattern": pattern,
        "strike": strike_label,
        "spot": spot,
        "sl": sl,
        "sl_points": sl_dist,
        "target_1": t1,
        "target_2": t2,
        "target_3": t3,
        "rr_ratio": f"1:{rr_t1}",
        "score": score,
        "score_tier": tier,
        "pdh": pdh,
        "pdl": pdl,
        "pdc": pdc,
        "nearest_sup": nearest_sup,
        "nearest_res": nearest_res,
        "room_points": room,
        "close_pos_pct": close_pos_pct,
        "option_chain": oc_data if oc_data.get("available") else None,
        "option_levels": opt_levels,
        "indicators": {
            "ema9_5m": ema9_5m,
            "ema21_5m": ema21_5m,
            "ema50_5m": ema50_5m,
            "ema9_15m": ema9_15m,
            "ema21_15m": ema21_15m,
            "ema9_1h": ema9_1h,
            "ema21_1h": ema21_1h,
            "rsi_5m": rsi_5m,
            "atr_5m": atr_5m,
            "fut_vwap": vwap,
            "fut_symbol": fut_sym,
            "rel_volume": rel_vol,
            "struct_5m": struct_5m,
            "struct_15m": struct_15m,
            "struct_1h": struct_1h,
        },
        "recent_5m_candles": m5_closed[-5:],
    }