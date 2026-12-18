import os
import time
import urllib.request
import json
from datetime import datetime, timezone, timedelta
import pyotp
from SmartApi import SmartConnect
from option_chain_analyzer import analyze_option_chain_and_greeks
from sr_zone_engine import ZoneEngine
from market_regime import MarketRegimeEngine
from v77_engine import V77Engine

IST = timezone(timedelta(hours=5, minutes=30))
NIFTY_SPOT_TOKEN = "99926000"
SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
FUT_CACHE_FILE = "nifty_fut_cache.json"
DAILY_CACHE_FILE = "nifty_daily_cache.json"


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
            with open(FUT_CACHE_FILE, "r", encoding="utf-8") as f:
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
            if not isinstance(item, dict):
                continue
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
                with open(FUT_CACHE_FILE, "w", encoding="utf-8") as f:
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
        "FIVE_MINUTE": ("5m", "10d"),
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
                "ts": dt_ist.strftime("%Y-%m-%d %H:%M:%S"),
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
    for attempt in range(3):
        time.sleep(2.5 + attempt * 1.5)
        try:
            resp = smart_api.getCandleData(params)
            if isinstance(resp, dict) and resp.get("status") and resp.get("data"):
                break
            msg = str(resp.get("message", "")) if isinstance(resp, dict) else ""
            code = str(resp.get("errorcode", "")) if isinstance(resp, dict) else ""
            last_err = f"{code}:{msg}".strip(":") or "Empty response"
            if ("exceeding access rate" in msg.lower() or not resp.get("data")) and attempt < 2:
                time.sleep(4.0 * (attempt + 1))
                continue
            break
        except Exception as e:
            last_err = str(e)
            if attempt < 2:
                time.sleep(4.0 * (attempt + 1))
                continue

    raw = (resp.get("data") if isinstance(resp, dict) else None) or []
    candles = []
    for row in raw:
        ts_clean = str(row[0]).replace("T", " ")[:19]
        candles.append({
            "ts": ts_clean,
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
            print(f"[{interval}] Angel One throttled ({last_err}) -> Yahoo Backup Feed ({len(yf_candles)} candles)")
            return yf_candles, "YAHOO_BACKUP", f"Angel One {interval} throttled ({last_err})"

    return candles, "FAILED", f"Angel One {interval} failed ({last_err})"


def get_daily_candles_cached(smart_api, today_prefix):
    """Fetches ONE_DAY candles once per trading day and caches locally to avoid API rate limits."""
    if os.path.exists(DAILY_CACHE_FILE):
        try:
            with open(DAILY_CACHE_FILE, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if cached.get("date") == today_prefix and len(cached.get("candles", [])) >= 2:
                return cached["candles"], cached.get("source", "ANGEL_ONE"), ""
        except Exception:
            pass

    daily_c, src_1d, err_1d = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "ONE_DAY", 10, allow_backup=True)
    if len(daily_c) >= 2:
        try:
            with open(DAILY_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump({"date": today_prefix, "source": src_1d, "candles": daily_c}, f)
        except Exception:
            pass
    return daily_c, src_1d, err_1d


def _build_fut_vwap_map(fut_candles):
    """Computes intraday Futures VWAP alignment and time-of-day relative volume."""
    fut_map = {}
    cur_d, cpv, cv = None, 0.0, 0
    tod_vols = {}
    for b in sorted(fut_candles, key=lambda x: x["ts"]):
        d = b["ts"][:10]
        hhmm = b["ts"][11:16]
        if d != cur_d:
            cur_d, cpv, cv = d, 0.0, 0
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        v = max(1.0, float(b.get("volume", 0.0)))
        cpv += tp * v
        cv += v
        hist = tod_vols.get(hhmm, [])
        avg_v = (sum(hist[-10:]) / len(hist[-10:])) if hist else v
        rel_vol = round(v / max(1.0, avg_v), 2)
        tod_vols.setdefault(hhmm, []).append(v)
        fut_map[b["ts"]] = (b["close"] >= (cpv / cv), rel_vol)
    return fut_map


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
    abs_delta = max(abs(greeks.get("delta", 0.55)), 0.45)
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


def evaluate_nifty_setup(
    smart_api,
    mode="INTRADAY",
    persisted_state=None,
    preloaded_m5_candles=None,
    preloaded_source=None,
):
    """
    NIFTY OPTIONS KING V7.7 Production Strategy Engine:
    - Multi-day S&R Zone Engine (Zero look-ahead) + PDH/PDL + ORB (09:15-09:45)
    - Market Structure & Regime Router (15m/5m Alignment, Efficiency Ratio, ADX, ATR)
    - V7.7 Liquidity Sweep & Fakeout Reclaim + Zone Flip Retest Engine
    - Dual-Feed Reliability: Angel One Primary + Yahoo Finance (^NSEI) Automatic Backup
    - Shared Feed Support: Reuses preloaded 5m candles from Trident when available
    """
    now_ist = datetime.now(IST)
    today_prefix = now_ist.strftime("%Y-%m-%d")

    daily_c, src_1d, err_1d = get_daily_candles_cached(smart_api, today_prefix)
    if preloaded_m5_candles and len(preloaded_m5_candles) >= 40:
        m5_c = preloaded_m5_candles
        src_5m = preloaded_source or "ANGEL_ONE"
        err_5m = ""
    else:
        m5_c, src_5m, err_5m = fetch_candles(smart_api, "NSE", NIFTY_SPOT_TOKEN, "FIVE_MINUTE", 6, allow_backup=True)

    sources_used = {src_1d, src_5m}
    data_source = "YAHOO_BACKUP" if "YAHOO_BACKUP" in sources_used else ("FAILED" if "FAILED" in sources_used else "ANGEL_ONE")
    api_warnings = [w for w in [err_1d, err_5m] if w]
    api_warning_str = " | ".join(api_warnings[:2]) if api_warnings else ""

    # Deduplicate and sort closed 5m candles
    seen_ts = set()
    m5_all = []
    for c in sorted(m5_c, key=lambda x: x["ts"]):
        if c["ts"] not in seen_ts:
            seen_ts.add(c["ts"])
            m5_all.append(c)

    # Drop currently forming 5m bar if its end timestamp is still in the future
    m5_closed = []
    for c in m5_all:
        try:
            bar_end = datetime.strptime(c["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST) + timedelta(minutes=5)
            if bar_end <= now_ist + timedelta(seconds=10):
                m5_closed.append(c)
        except Exception:
            m5_closed.append(c)

    if len(m5_closed) < 40 or len(daily_c) < 2:
        return {
            "status": "NO_TRADE",
            "version": V77Engine.VERSION,
            "data_source": "FAILED",
            "api_warning": api_warning_str or "Insufficient historical candle data",
            "reason": f"Insufficient historical candle data ({api_warning_str})",
        }

    prev_day = daily_c[-2] if daily_c[-1]["ts"].startswith(today_prefix) else daily_c[-1]
    pdh = round(prev_day["high"], 2)
    pdl = round(prev_day["low"], 2)
    pdc = round(prev_day["close"], 2)
    spot = round(m5_closed[-1]["close"], 2)

    fut_token, _ = get_nearest_nifty_fut_token()
    fut_map = {}
    if fut_token:
        fut_5m, _, _ = fetch_candles(smart_api, "NFO", fut_token, "FIVE_MINUTE", 2, allow_backup=False)
        fut_map = _build_fut_vwap_map(fut_5m)

    # Replay warm-up history through ZoneEngine, MarketRegimeEngine & V77Engine
    z_eng = ZoneEngine()
    r_eng = MarketRegimeEngine()
    v77 = V77Engine()
    if persisted_state:
        v77.load_persisted_state(persisted_state)

    recent_bars = []
    z_snap = None
    r_snap = None

    for b in m5_closed[:-1]:
        v77.update_session_levels(b)
        z_snap = z_eng.update(b)
        r_snap = r_eng.update(b, z_snap["atr5"])
        recent_bars.append(b)
        if len(recent_bars) > 10:
            recent_bars.pop(0)

    latest_bar = m5_closed[-1]
    v77.update_session_levels(latest_bar)
    z_snap = z_eng.update(latest_bar)
    r_snap = r_eng.update(latest_bar, z_snap["atr5"])
    recent_bars.append(latest_bar)
    if len(recent_bars) > 10:
        recent_bars.pop(0)

    vwap_bull, rel_vol = fut_map.get(latest_bar["ts"], (None, 1.0))
    sig = v77.evaluate(
        bar=latest_bar,
        recent_bars=recent_bars,
        z_snap=z_snap,
        r_snap=r_snap,
        fut_vwap_bull=vwap_bull,
        rel_vol=rel_vol,
    )
    updated_v77_state = v77.export_persisted_state()

    if sig.get("status") != "SIGNAL":
        return {
            "status": "NO_TRADE",
            "version": V77Engine.VERSION,
            "spot": spot,
            "pdh": pdh,
            "pdl": pdl,
            "pdc": pdc,
            "data_source": data_source,
            "api_warning": api_warning_str,
            "reason": sig.get("reason", "No V7.7 trigger"),
            "v77_state": updated_v77_state,
        }

    side = sig["side"]
    entry_spot = sig["entry"]
    sl_dist = sig["sl_dist"]
    t1_dist = round(abs(sig["t1"] - entry_spot), 2)
    t2_dist = round(abs(sig["t2"] - entry_spot), 2)

    oc_data = analyze_option_chain_and_greeks(smart_api, entry_spot, side, mode=mode)
    strike_label = (
        oc_data["strike_label"]
        if oc_data.get("available")
        else get_itm_strike(entry_spot, side, 50)
    )
    opt_levels = _compute_option_levels(oc_data, sl_dist, t1_dist, t2_dist)

    rec_lots = sig["rec_lots"]
    if opt_levels and opt_levels.get("entry") and opt_levels.get("sl"):
        live_opt_sl_pts = max(5.0, opt_levels["entry"] - opt_levels["sl"])
        rec_lots = max(1, int(2000.0 // (live_opt_sl_pts * 75)))

    rr_t1 = round(t1_dist / max(1.0, sl_dist), 2)
    score = sig["score"]
    tier = "Institutional A+" if score >= 75 else "High-Conviction"

    return {
        "status": "POTENTIAL_SETUP",
        "version": V77Engine.VERSION,
        "mode": mode,
        "session_window": sig.get("regime", "INTRADAY"),
        "side": side,
        "pattern": f"⭐ {sig['setup']} ({sig['zone_id']})",
        "setup_code": sig["setup"],
        "zone_id": sig["zone_id"],
        "strike": strike_label,
        "spot": entry_spot,
        "trigger_close": spot,
        "max_chase": sig["max_chase"],
        "valid_until_sec": sig["valid_until_sec"],
        "sl": sig["sl"],
        "sl_points": sl_dist,
        "target_1": sig["t1"],
        "target_2": sig["t2"],
        "target_3": sig["t2"],
        "t2_ok": sig.get("t2_ok", True),
        "active_stage": sig.get("active_stage", 2),
        "room_pts": sig.get("room_pts", 999.0),
        "rr_ratio": f"1:{rr_t1}",
        "score": score,
        "score_tier": tier,
        "rec_lots": rec_lots,
        "is_expiry": sig["is_expiry"],
        "pdh": pdh,
        "pdl": pdl,
        "pdc": pdc,
        "data_source": data_source,
        "api_warning": api_warning_str,
        "option_chain": oc_data if oc_data.get("available") else None,
        "option_levels": opt_levels,
        "v77_state": updated_v77_state,
    }