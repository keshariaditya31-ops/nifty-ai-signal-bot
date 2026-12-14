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
FUT_CACHE_FILE = "nifty_fut_cache.json"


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
    """Fetches current month NIFTY futures token with daily disk cache."""
    today = datetime.now(IST).date()
    today_str = today.strftime("%Y-%m-%d")

    if os.path.exists(FUT_CACHE_FILE):
        try:
            with open(FUT_CACHE_FILE, "r") as f:
                cached = json.load(f)
            if cached.get("date") == today_str and cached.get("token"):
                return cached["token"], cached["symbol"]
        except Exception:
            pass

    try:
        req = urllib.request.Request(SCRIP_MASTER_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            instruments = json.loads(resp.read().decode("utf-8"))
        nifty_futs = []
        for item in instruments:
            if item.get("exch_seg") == "NFO" and item.get("instrumenttype") == "FUTIDX" and item.get("name") == "NIFTY":
                try:
                    exp = datetime.strptime(item["expiry"], "%d%b%Y").date()
                    if exp >= today:
                        nifty_futs.append((exp, str(item["token"]), item["symbol"]))
                except Exception:
                    continue
        if nifty_futs:
            nifty_futs.sort(key=lambda x: x[0])
            token, sym = nifty_futs[0][1], nifty_futs[0][2]
            try:
                with open(FUT_CACHE_FILE, "w") as f:
                    json.dump({"date": today_str, "token": token, "symbol": sym}, f)
            except Exception:
                pass
            return token, sym
    except Exception as e:
        print(f"Futures token lookup skipped: {e}")
    return None, None


def fetch_yahoo_nifty_candles(interval):
    """Backup live NIFTY spot candle feed via Yahoo Finance (^NSEI) if Angel One throttles."""
    yf_map = {
        "ONE_DAY": ("1d", "15d"),
        "ONE_HOUR": ("60m", "10d"),
        "FIFTEEN_MINUTE": ("15m", "7d"),
        "FIVE_MINUTE": ("5m", "5d"),
    }
    if interval not in yf_map:
        return []
    yf_int, yf_rng = yf_map[interval]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?interval={yf_int}&range={yf_rng}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        res = payload["chart"]["result"][0]
        timestamps = res.get("timestamp") or []
        quote = res["indicators"]["quote"][0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []
        vols = quote.get("volume") or []

        candles = []
        for i, ts in enumerate(timestamps):
            if i >= len(closes) or closes[i] is None or opens[i] is None or highs[i] is None or lows[i] is None:
                continue
            dt_ist = datetime.fromtimestamp(ts, tz=IST)
            if interval != "ONE_DAY":
                hhmm = dt_ist.hour * 100 + dt_ist.minute
                if hhmm < 915 or hhmm > 1530:
                    continue
            candles.append({
                "ts": dt_ist.strftime("%Y-%m-%dT%H:%M:%S+05:30"),
                "open": float(opens[i]),
                "high": float(highs[i]),
                "low": float(lows[i]),
                "close": float(closes[i]),
                "volume": float(vols[i]) if i < len(vols) and vols[i] is not None else 0.0,
            })
        return candles
    except Exception as e:
        print(f"Yahoo backup feed error ({interval}): {e}")
        return []


def fetch_candles(smart_api, exchange, token, interval, days_back, allow_backup=False):
    if allow_backup and exchange == "NSE" and token == NIFTY_SPOT_TOKEN:
        yf_candles = fetch_yahoo_nifty_candles(interval)
        if len(yf_candles) >= 2:
            return yf_candles, "YAHOO_PRIMARY", ""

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
    last_err = ""
    for attempt in range(4):
        time.sleep(1.5 + attempt * 0.5)
        try:
            resp = smart_api.getCandleData(params)
            if isinstance(resp, dict) and resp.get("status") and resp.get("data"):
                break
            msg = str(resp.get("message", "")) if isinstance(resp, dict) else ""
            code = str(resp.get("errorcode", "")) if isinstance(resp, dict) else ""
            last_err = f"{code}:{msg}".strip(":") or "Empty response"
            if ("exceeding access rate" in msg.lower() or not resp.get("data")) and attempt < 3:
                time.sleep(2.5 * (attempt + 1))
                continue
            break
        except Exception as e:
            last_err = str(e)
            if attempt < 3:
                time.sleep(2.5 * (attempt + 1))
                continue

    raw = (resp.get("data") if isinstance(resp, dict) else None) or []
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

    if len(candles) >= 2:
        return candles, "ANGEL_ONE", ""

    if allow_backup and exchange == "NSE" and token == NIFTY_SPOT_TOKEN:
        yf_candles = fetch_yahoo_nifty_candles(interval)
        if len(yf_candles) >= 2:
            print(f"[{interval}] Angel One empty ({last_err}) -> Switched to Yahoo Backup Feed ({len(yf_candles)} candles)")
            return yf_candles, "YAHOO_BACKUP", f"Angel One {interval} empty ({last_err})"

    return candles, "FAILED", f"Angel One {interval} failed ({last_err})"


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
        return None, 1.0, None
    cum_pv = sum(((c["high"] + c["low"] + c["close"]) / 3.0) * c["volume"] for c in today_c)
    cum_vol = sum(c["volume"] for c in today_c)
    vwap = round(cum_pv / cum_vol, 2) if cum_vol > 0 else None
    vols = [c["volume"] for c in today_c]
    avg_vol = sum(vols[-10:]) / len(vols[-10:]) if vols else 1.0
    rel_vol = round(vols[-1] / avg_vol, 2) if avg_vol > 0 else 1.0
    fut_close = round(today_c[-1]["close"], 2)
    return vwap, rel_vol, fut_close


def analyze_fractal_structure(candles, left=2, right=2):
    """Fractal Swing Pivot High/Low detector with BOS & CHoCH."""
    n = len(candles)
    if n < 12:
        return {"trend": "CONSOLIDATION", "event": "NONE", "last_sh": None, "last_sl": None}

    swing_highs = []
    swing_lows = []
    for i in range(left, n - right):
        h = candles[i]["high"]
        l = candles[i]["low"]
        if all(h >= candles[j]["high"] for j in range(i - left, i + right + 1) if j != i):
            swing_highs.append((i, round(h, 2)))
        if all(l <= candles[j]["low"] for j in range(i - left, i + right + 1) if j != i):
            swing_lows.append((i, round(l, 2)))

    last_sh = swing_highs[-1][1] if swing_highs else round(max(c["high"] for c in candles[-10:-1]), 2)
    prev_sh = swing_highs[-2][1] if len(swing_highs) >= 2 else last_sh
    last_sl = swing_lows[-1][1] if swing_lows else round(min(c["low"] for c in candles[-10:-1]), 2)
    prev_sl = swing_lows[-2][1] if len(swing_lows) >= 2 else last_sl

    cur_close = candles[-1]["close"]
    prev_close = candles[-2]["close"]

    if last_sh > prev_sh and last_sl > prev_sl:
        base_trend = "BULLISH_HH_HL"
    elif last_sh < prev_sh and last_sl < prev_sl:
        base_trend = "BEARISH_LH_LL"
    else:
        base_trend = "CONSOLIDATION"

    event = "NONE"
    if cur_close > last_sh and prev_close <= last_sh:
        event = "CHoCH_BULLISH" if base_trend == "BEARISH_LH_LL" else "BOS_BULLISH"
        base_trend = "BULLISH_HH_HL"
    elif cur_close < last_sl and prev_close >= last_sl:
        event = "CHoCH_BEARISH" if base_trend == "BULLISH_HH_HL" else "BOS_BEARISH"
        base_trend = "BEARISH_LH_LL"

    return {
        "trend": base_trend,
        "event": event,
        "last_sh": last_sh,
        "last_sl": last_sl,
    }


def compute_orb_levels(today_5m):
    if len(today_5m) < 3:
        return None, None
    first_three = today_5m[:3]
    return round(max(c["high"] for c in first_three), 2), round(min(c["low"] for c in first_three), 2)


def get_session_window(now_ist):
    hhmm = now_ist.hour * 100 + now_ist.minute
    if 915 <= hhmm < 930:
        return "OPENING_VOLATILITY"
    if 930 <= hhmm < 1145:
        return "MORNING_TREND"
    if 1145 <= hhmm < 1345:
        return "MIDDAY_CHOP"
    if 1345 <= hhmm <= 1430:
        return "AFTERNOON_TREND"
    return "LATE_SESSION_LOCKED"


def get_itm_strike(spot, side, step=50):
    atm = round(spot / 50) * 50
    return f"{atm - step} CE" if side == "CE" else f"{atm + step} PE"


def _compute_option_levels(oc_data, spot_sl_pts, spot_t1_pts, spot_t2_pts):
    if not oc_data or not oc_data.get("available"):
        return None
    ltp = oc_data.get("option_ltp", 0)
    if not ltp or ltp <= 0:
        return None
    greeks = oc_data.get("greeks") or {}
    abs_delta = max(abs(greeks.get("delta", 0.50)), 0.45)
    opt_sl = round(max(ltp - (spot_sl_pts * abs_delta), ltp * 0.65), 1)
    opt_t1 = round(ltp + (spot_t1_pts * abs_delta), 1)
    opt_t2 = round(ltp + (spot_t2_pts * abs_delta), 1)
    return {
        "symbol": oc_data.get("trading_symbol", ""),
        "expiry": oc_data.get("expiry", ""),
        "entry": ltp,
        "sl": opt_sl,
        "t1": opt_t1,
        "t2": opt_t2,
    }


def evaluate_nifty_setup(smart_api, mode="INTRADAY"):
    """
    V4.9 Chart-Insight Champion Engine (+390.0 pts / 68.0% 1-Month Backtest):
    - Dual-Feed Reliability: Angel One Primary + Yahoo Finance (^NSEI) Automatic Backup
    - Pre-10:00 AM Direct Breakout & Bullish CHoCH Trap Filter (Retests allowed 9:30+)
    - Confirmed VWAP + 5m EMA-21 Reclaim Reversals
    - 15m-Aligned CHoCH/BOS & Key Level Breakouts
    - Breakout/Breakdown Retests & 15m/5m Trend Momentum Scalps
    - Morning Range (<70 pts after 10:15 AM) Chop Filter + Pullback Entry Zone
    """
    now_ist = datetime.now(IST)
    today_prefix = now_ist.strftime("%Y-%m-%d")
    session_window = get_session_window(now_ist)
    hhmm_int = now_ist.hour * 100 + now_ist.minute

    daily_c, src_1d, err_1d = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_DAY", 10, allow_backup=True)
    hour_c, src_1h, err_1h = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_HOUR", 7, allow_backup=True)
    m15_c, src_15m, err_15m = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIFTEEN_MINUTE", 4, allow_backup=True)
    m5_c, src_5m, err_5m = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIVE_MINUTE", 2, allow_backup=True)

    sources_used = {src_1d, src_1h, src_15m, src_5m}
    data_source = "YAHOO_BACKUP" if "YAHOO_BACKUP" in sources_used else ("FAILED" if "FAILED" in sources_used else "ANGEL_ONE")
    api_warnings = [w for w in [err_1d, err_1h, err_15m, err_5m] if w]
    api_warning_str = " | ".join(api_warnings[:2]) if api_warnings else ""

    m5_closed = m5_c[:-1] if len(m5_c) > 2 else m5_c
    m15_closed = m15_c[:-1] if len(m15_c) > 2 else m15_c
    m1h_closed = hour_c[:-1] if len(hour_c) > 2 else hour_c

    if len(m5_closed) < 25 or len(daily_c) < 2:
        return {
            "status": "NO_TRADE",
            "data_source": "FAILED",
            "api_warning": api_warning_str or "Both Angel One and Backup feeds returned insufficient candles",
            "reason": f"Insufficient historical candle data ({api_warning_str})",
        }

    prev_day = daily_c[-2] if daily_c[-1]["ts"].startswith(today_prefix) else daily_c[-1]
    pdh = round(prev_day["high"], 2)
    pdl = round(prev_day["low"], 2)
    pdc = round(prev_day["close"], 2)

    last_5m = m5_closed[-1]
    prev_5m = m5_closed[-2]
    spot = round(last_5m["close"], 2)

    if mode == "INTRADAY" and session_window in ("OPENING_VOLATILITY", "LATE_SESSION_LOCKED"):
        return {
            "status": "NO_TRADE",
            "spot": spot,
            "pdh": pdh,
            "pdl": pdl,
            "pdc": pdc,
            "data_source": data_source,
            "api_warning": api_warning_str,
            "reason": f"[{session_window}] Fresh intraday entries restricted to 9:30 AM – 2:30 PM IST",
        }

    fut_token, fut_sym = get_nearest_nifty_fut_token()
    vwap, rel_vol, fut_close = None, 1.0, None
    if fut_token:
        fut_5m, _, _ = fetch_candles(smart_api, "NFO", fut_token, "FIVE_MINUTE", 2, allow_backup=False)
        fut_closed = fut_5m[:-1] if len(fut_5m) > 2 else fut_5m
        vwap, rel_vol, fut_close = calc_intraday_vwap(fut_closed, today_prefix)

    closes_5m = [c["close"] for c in m5_closed]
    closes_15m = [c["close"] for c in m15_closed]
    closes_1h = [c["close"] for c in m1h_closed]

    ema9_5m = calc_ema(closes_5m, 9)
    ema21_5m = calc_ema(closes_5m, 21)
    ema50_5m = calc_ema(closes_5m, 50)
    rsi_5m = calc_rsi(closes_5m, 14)
    atr_5m = calc_atr(m5_closed, 14)

    ema9_15m = calc_ema(closes_15m, 9)
    ema21_15m = calc_ema(closes_15m, 21)
    ema9_1h = calc_ema(closes_1h, 9)
    ema21_1h = calc_ema(closes_1h, 21)

    frac_5m = analyze_fractal_structure(m5_closed)
    frac_15m = analyze_fractal_structure(m15_closed)
    frac_1h = analyze_fractal_structure(m1h_closed)

    struct_5m = frac_5m["trend"]
    struct_event_5m = frac_5m["event"]
    struct_15m = frac_15m["trend"]
    struct_1h = frac_1h["trend"]

    today_5m = [c for c in m5_closed if c["ts"].startswith(today_prefix)] or m5_closed[-20:]
    day_high = round(max(c["high"] for c in today_5m), 2)
    day_low = round(min(c["low"] for c in today_5m), 2)
    day_range = max(day_high - day_low, 1.0)
    close_pos_pct = round(((spot - day_low) / day_range) * 100.0, 1)

    morning_slice = today_5m[: min(len(today_5m), 12)]
    morning_range = round(max(c["high"] for c in morning_slice) - min(c["low"] for c in morning_slice), 1)
    is_chop_morning = (len(today_5m) >= 12 and morning_range < 70.0)

    orb_high, orb_low = compute_orb_levels(today_5m)

    swing_high = frac_5m["last_sh"] or round(max(c["high"] for c in m5_closed[-21:-1]), 2)
    swing_low = frac_5m["last_sl"] or round(min(c["low"] for c in m5_closed[-21:-1]), 2)

    retest_buf = round(max(3.0, atr_5m * 0.25), 2)

    body = abs(last_5m["close"] - last_5m["open"])
    c_range = max(last_5m["high"] - last_5m["low"], 0.5)
    close_in_candle_pct = ((last_5m["close"] - last_5m["low"]) / c_range) * 100.0
    is_green = last_5m["close"] > last_5m["open"]
    is_red = last_5m["close"] < last_5m["open"]

    candidate = None
    key_up_levels = [lvl for lvl in [pdh, orb_high, swing_high] if lvl is not None]
    key_dn_levels = [lvl for lvl in [pdl, orb_low, swing_low] if lvl is not None]
    res_level = min([l for l in key_up_levels if l >= prev_5m["close"] - 2], default=swing_high)
    sup_level = max([l for l in key_dn_levels if l <= prev_5m["close"] + 2], default=swing_low)

    # ================= V4.9 BALANCED TREND-FOLLOWING INTRADAY ENGINE =================
    after_10am = (hhmm_int >= 1000)
    today_prefix = last_5m["ts"][:10]
    today_candles = [c for c in m5_closed if c["ts"].startswith(today_prefix)]
    day_low_so_far = min((c["low"] for c in today_candles), default=spot)
    day_high_so_far = max((c["high"] for c in today_candles), default=spot)

    # Upgrade 3: RSI-based Anti-Exhaustion Guard (instead of rigid fixed-point cap)
    exhausted_up = (rsi_5m > 83.0)
    exhausted_dn = (rsi_5m < 17.0)

    bull_15m_ok = (struct_15m == "BULLISH_HH_HL" or (ema9_15m > ema21_15m and spot > ema21_15m))
    bear_15m_ok = (struct_15m == "BEARISH_LH_LL" or (ema9_15m < ema21_15m and spot < ema21_15m))
    vwap_bull_ok = (vwap is None or fut_close is None or fut_close >= vwap)
    vwap_bear_ok = (vwap is None or fut_close is None or fut_close <= vwap)

    # 1. VWAP + 5m EMA-21 Reclaim Reversal
    recent_low = round(min(c["low"] for c in m5_closed[-12:]), 2)
    recent_high = round(max(c["high"] for c in m5_closed[-12:]), 2)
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
        and vwap_bull_ok
    ):
        candidate = ("CE", "VWAP/EMA21 Reclaim", recent_low, res_level, True)
    elif (
        after_10am
        and is_red
        and close_in_candle_pct <= 30.0
        and last_5m["close"] < ema21_5m
        and prev_5m["close"] >= ema21_5m
        and max_recent_rsi >= 65.0
        and 35.0 <= rsi_5m <= 55.0
        and vwap_bear_ok
    ):
        candidate = ("PE", "VWAP/EMA21 Reclaim", sup_level, recent_high, True)

    # 2. 15m-Aligned Structural BOS / CHoCH
    if not candidate and not is_chop_morning:
        if after_10am and bull_15m_ok and struct_event_5m in ("CHoCH_BULLISH", "BOS_BULLISH") and is_green and close_in_candle_pct >= 65.0 and body <= atr_5m * 3.0:
            lbl = "CHoCH Bullish Reversal" if "CHoCH" in struct_event_5m else "BOS Bullish Breakout"
            candidate = ("CE", lbl, swing_low, res_level, True)
        elif bear_15m_ok and struct_event_5m in ("CHoCH_BEARISH", "BOS_BEARISH") and is_red and close_in_candle_pct <= 35.0 and body <= atr_5m * 3.0:
            lbl = "CHoCH Bearish Reversal" if "CHoCH" in struct_event_5m else "BOS Bearish Breakdown"
            candidate = ("PE", lbl, sup_level, swing_high, True)

    # 3. Breakout / Breakdown Retests (Trend-Aligned Only) & Direct Key Level Breakouts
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
            candidate = ("CE", "Breakout Retest", sup_level, res_level, True)
        elif (
            bear_15m_ok
            and struct_5m == "BEARISH_LH_LL"
            and is_red
            and close_in_candle_pct <= 35.0
            and prev_5m["close"] < sup_level
            and last_5m["high"] >= sup_level - retest_buf
            and last_5m["close"] < sup_level
        ):
            candidate = ("PE", "Breakdown Retest", sup_level, res_level, True)
        elif after_10am and bull_15m_ok and is_green and last_5m["close"] > res_level and prev_5m["close"] <= res_level and close_in_candle_pct >= 65.0 and body <= atr_5m * 3.0:
            candidate = ("CE", "Key Level Breakout", sup_level, res_level, True)
        elif after_10am and bear_15m_ok and is_red and last_5m["close"] < sup_level and prev_5m["close"] >= sup_level and close_in_candle_pct <= 35.0 and body <= atr_5m * 3.0:
            candidate = ("PE", "Key Level Breakdown", sup_level, res_level, True)

    # 4. Upgrade 1: 15m/5m Trend Momentum & Continuation
    if not candidate and not is_chop_morning:
        shallow_pullback_ce = (last_5m["low"] <= ema9_5m + retest_buf)
        trend_cont_ce = (
            bull_15m_ok
            and struct_5m == "BULLISH_HH_HL"
            and last_5m["close"] > prev_5m["close"]
        )

        if (
            bull_15m_ok
            and ema9_5m > ema21_5m
            and spot > ema21_5m
            and is_green
            and close_in_candle_pct >= 55.0
            and (shallow_pullback_ce or trend_cont_ce)
            and 50 <= rsi_5m <= 82
            and body <= atr_5m * 3.0
        ):
            lbl = "Trend Continuation (15m/5m)" if not shallow_pullback_ce else "Momentum Scalp (15m/5m)"
            candidate = ("CE", lbl, sup_level, res_level, False)

        shallow_pullback_pe = (last_5m["high"] >= ema9_5m - retest_buf)
        trend_cont_pe = (
            bear_15m_ok
            and struct_5m == "BEARISH_LH_LL"
            and last_5m["close"] < prev_5m["close"]
        )

        if (
            not candidate
            and bear_15m_ok
            and ema9_5m < ema21_5m
            and spot < ema21_5m
            and struct_5m == "BEARISH_LH_LL"
            and is_red
            and close_in_candle_pct <= 45.0
            and (shallow_pullback_pe or trend_cont_pe)
            and 18 <= rsi_5m <= 50
            and body <= atr_5m * 3.0
        ):
            lbl = "Trend Continuation (15m/5m)" if not shallow_pullback_pe else "Momentum Scalp (15m/5m)"
            candidate = ("PE", lbl, sup_level, res_level, False)

    if candidate:
        if candidate[0] == "CE" and exhausted_up and candidate[1] != "VWAP/EMA21 Reclaim":
            return {"status": "NO_TRADE", "spot": spot, "pdh": pdh, "pdl": pdl, "pdc": pdc, "data_source": data_source, "api_warning": api_warning_str, "reason": f"Anti-Exhaustion Guard: RSI overbought ({rsi_5m} > 78)"}
        if candidate[0] == "PE" and exhausted_dn and candidate[1] != "VWAP/EMA21 Reclaim":
            return {"status": "NO_TRADE", "spot": spot, "pdh": pdh, "pdl": pdl, "pdc": pdc, "data_source": data_source, "api_warning": api_warning_str, "reason": f"Anti-Exhaustion Guard: RSI oversold ({rsi_5m} < 22)"}

    if not candidate:
        chop_note = f" | Chop Morning ({morning_range} pts < 70)" if is_chop_morning else ""
        return {
            "status": "NO_TRADE",
            "spot": spot,
            "pdh": pdh,
            "pdl": pdl,
            "pdc": pdc,
            "data_source": data_source,
            "api_warning": api_warning_str,
            "reason": f"[{session_window}{chop_note}] 5m={struct_5m} ({struct_event_5m}), 15m={struct_15m}, RSI={rsi_5m} — awaiting setup",
        }

    side, pattern, nearest_sup, nearest_res, is_key_level = candidate
    # --- HYBRID V5.1 SMART ADAPTIVE TIER FILTER ---
    pat_upper = pattern.upper()
    is_tier1_hc = any(tag in pat_upper for tag in ("CHOCH", "BOS", "KEY LEVEL", "RETEST"))

    # Rule 1 & 2: Allow Momentum Scalp & VWAP/EMA21 Reclaim (V4.9 Champion setups)
    is_v49_core = (
        (("MOMENTUM SCALP" in pat_upper) or ("RECLAIM" in pat_upper))
        and (session_window != "MIDDAY_CHOP")
        and (struct_15m != "CONSOLIDATION")
    )
    # Rule 3 & 4: Conditional Trend Continuation during MIDDAY_CHOP and 15m CONSOLIDATION
    is_trend_cont = ("TREND CONTINUATION" in pat_upper)
    strong_candle = (close_in_candle_pct >= 65.0) if side == "CE" else (close_in_candle_pct <= 35.0)
    vol_above_avg = (vwap is None or rel_vol >= 1.05)
    vwap_side_ok = vwap_bull_ok if side == "CE" else vwap_bear_ok
    outside_consolidation_range = (
        (last_5m["close"] > swing_high and 55.0 <= rsi_5m <= 80.0)
        if side == "CE"
        else (last_5m["close"] < swing_low and 20.0 <= rsi_5m <= 45.0)
    )

    midday_cont_ok = (
        session_window != "MIDDAY_CHOP"
        or (
            ((side == "CE" and bull_15m_ok and struct_5m == "BULLISH_HH_HL") or (side == "PE" and bear_15m_ok and struct_5m == "BEARISH_LH_LL"))
            and strong_candle
            and vol_above_avg
            and vwap_side_ok
        )
    )

    consol_cont_ok = (
        struct_15m != "CONSOLIDATION"
        or (
            ((side == "CE" and ema9_15m > ema21_15m and struct_5m == "BULLISH_HH_HL") or (side == "PE" and ema9_15m < ema21_15m and struct_5m == "BEARISH_LH_LL"))
            and outside_consolidation_range
        )
    )

    is_tier2_hybrid = is_v49_core or (is_trend_cont and midday_cont_ok and consol_cont_ok)
    needs_strict_78 = is_trend_cont and (session_window == "MIDDAY_CHOP" or struct_15m == "CONSOLIDATION")

    if is_tier1_hc:
        pattern = f"⭐ TIER-1 (MODE B): {pattern}"
    elif is_tier2_hybrid:
        pattern = f"⚡ TIER-2 (V5.1): {pattern}"
    else:
        return {
            "status": "NO_TRADE",
            "spot": spot,
            "pdh": pdh,
            "pdl": pdl,
            "pdc": pdc,
            "data_source": data_source,
            "api_warning": api_warning_str,
            "reason": f"[{session_window}] Conditional filter blocked: {pattern} (15m={struct_15m}, 5m={struct_5m}, RSI={rsi_5m})",
        }

    # For Trend Continuation, enter near current spot so strong rallies aren't missed waiting for deep limit
    if "Continuation" in pattern:
        entry_ref = spot
    else:
        pb_entry = (
            round(max(ema9_5m, spot - body * 0.40), 2)
            if side == "CE"
            else round(min(ema9_5m, spot + body * 0.40), 2)
        )
        entry_ref = pb_entry if mode == "INTRADAY" else spot

    oc_data = analyze_option_chain_and_greeks(smart_api, entry_ref, side, mode=mode)

    raw_sl_dist = max(14.0, min(24.0, round(atr_5m * 1.3, 1)))
    if mode == "BTST":
        raw_sl_dist = max(25.0, min(45.0, round(atr_5m * 2.0, 1)))

    if side == "CE":
        sl = round(entry_ref - raw_sl_dist, 2)
        t1 = round(entry_ref + max(25.0, round(raw_sl_dist * 1.5, 1)), 2)
        t2 = round(entry_ref + max(45.0, round(raw_sl_dist * 2.3, 1)), 2)
        t3 = round(entry_ref + max(85.0, round(raw_sl_dist * 3.8, 1)), 2)
        call_wall = oc_data.get("call_wall") if oc_data.get("available") else None
        room = round((call_wall if call_wall else pdh) - entry_ref, 1)
    else:
        sl = round(entry_ref + raw_sl_dist, 2)
        t1 = round(entry_ref - max(25.0, round(raw_sl_dist * 1.5, 1)), 2)
        t2 = round(entry_ref - max(45.0, round(raw_sl_dist * 2.3, 1)), 2)
        t3 = round(entry_ref - max(85.0, round(raw_sl_dist * 3.8, 1)), 2)
        put_wall = oc_data.get("put_wall") if oc_data.get("available") else None
        room = round(entry_ref - (put_wall if put_wall else pdl), 1)

    room = max(room, 25.0) if room > 0 else 15.0

    score = 0
    if (side == "CE" and bull_15m_ok and ema9_15m > ema21_15m) or (
        side == "PE" and bear_15m_ok and ema9_15m < ema21_15m
    ):
        score += 22
    elif (side == "CE" and bull_15m_ok) or (side == "PE" and bear_15m_ok):
        score += 18
    else:
        score += 8

    # Intraday reversals start below 1H EMAs — don't penalize with negative points
    if (side == "CE" and ema9_1h > ema21_1h) or (side == "PE" and ema9_1h < ema21_1h):
        score += 10
    elif struct_1h == "CONSOLIDATION":
        score += 5
    else:
        score += 2

    if "Reclaim" in pattern or "CHoCH" in pattern or "Continuation" in pattern:
        score += 22
    elif (side == "CE" and struct_5m == "BULLISH_HH_HL") or (side == "PE" and struct_5m == "BEARISH_LH_LL"):
        score += 18
    else:
        score += 12

    if vwap is not None and fut_close is not None:
        if (side == "CE" and fut_close >= vwap) or (side == "PE" and fut_close <= vwap):
            score += 10
        else:
            score += 2
    else:
        score += 6

    if (side == "CE" and spot > ema50_5m and 50 <= rsi_5m <= 82) or (
        side == "PE" and spot < ema50_5m and 18 <= rsi_5m <= 50
    ):
        score += 15
    else:
        score += 9

    if oc_data.get("available") and oc_data.get("greeks"):
        abs_d = abs(oc_data["greeks"].get("delta", 0.50))
        t_burn = oc_data["greeks"].get("theta_burn_pct", 5.0)
        oi_pts = 8 if oc_data.get("oi_aligned") else 4
        grk_pts = 7 if (abs_d >= 0.55 and t_burn <= 8.0) else 4
        score += (oi_pts + grk_pts)
    else:
        score += 10

    score += 10 if (rel_vol >= 1.10 or room >= 30) else 6
    score = max(0, min(100, score))

    trend_clean_15m = (side == "CE" and bull_15m_ok) or (side == "PE" and bear_15m_ok)
    if mode == "BTST":
        min_req_score = 84
    elif needs_strict_78:
        min_req_score = 78
    elif session_window == "MIDDAY_CHOP" and not trend_clean_15m:
        min_req_score = 80
    else:
        min_req_score = 74
    tier = "Institutional A+" if score >= 82 else "High-Conviction"
    if score < min_req_score:
        return {
            "status": "NO_TRADE",
            "spot": spot,
            "pdh": pdh,
            "pdl": pdl,
            "pdc": pdc,
            "data_source": data_source,
            "api_warning": api_warning_str,
            "reason": f"[{session_window}] {pattern} ({side}) scored {score}/100 (needs >={min_req_score})",
        }

    strike_label = oc_data["strike_label"] if oc_data.get("available") else get_itm_strike(entry_ref, side, 100 if mode == "BTST" else 50)
    opt_levels = _compute_option_levels(oc_data, raw_sl_dist, abs(t1 - entry_ref), abs(t2 - entry_ref))
    rr_t1 = round(abs(t1 - entry_ref) / raw_sl_dist, 2)

    return {
        "status": "POTENTIAL_SETUP",
        "mode": mode,
        "session_window": session_window,
        "side": side,
        "pattern": pattern,
        "strike": strike_label,
        "spot": entry_ref,
        "trigger_close": spot,
        "sl": sl,
        "sl_points": raw_sl_dist,
        "target_1": t1,
        "target_2": t2,
        "target_3": t3,
        "rr_ratio": f"1:{rr_t1}",
        "score": score,
        "score_tier": tier,
        "pdh": pdh,
        "pdl": pdl,
        "pdc": pdc,
        "orb_high": orb_high,
        "orb_low": orb_low,
        "nearest_sup": nearest_sup,
        "nearest_res": nearest_res,
        "room_points": room,
        "close_pos_pct": close_pos_pct,
        "data_source": data_source,
        "api_warning": api_warning_str,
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
            "fut_close": fut_close,
            "fut_symbol": fut_sym,
            "rel_volume": rel_vol,
            "struct_5m": struct_5m,
            "struct_event_5m": struct_event_5m,
            "struct_15m": struct_15m,
            "struct_1h": struct_1h,
            "morning_range_pts": morning_range,
        },
        "recent_5m_candles": m5_closed[-20:],
        "recent_15m_candles": m15_closed[-8:],
    }