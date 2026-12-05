import os
import time
import json
import urllib.request
from datetime import datetime, timezone, timedelta
from option_greeks import evaluate_option_greeks

IST = timezone(timedelta(hours=5, minutes=30))
SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
SCRIP_CACHE_FILE = "scrip_master_cache.json"


def _load_nifty_options_master():
    """Loads NIFTY OPTIDX tokens with daily disk cache to avoid repeated heavy downloads."""
    today = datetime.now(IST).date()
    today_str = today.strftime("%Y-%m-%d")

    if os.path.exists(SCRIP_CACHE_FILE):
        try:
            with open(SCRIP_CACHE_FILE, "r") as f:
                cached = json.load(f)
            if cached.get("date") == today_str and cached.get("items"):
                restored = []
                for o in cached["items"]:
                    o_copy = dict(o)
                    o_copy["expiry_date"] = datetime.strptime(o["expiry_iso"], "%Y-%m-%d").date()
                    restored.append(o_copy)
                return restored
        except Exception:
            pass

    req = urllib.request.Request(SCRIP_MASTER_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        instruments = json.loads(resp.read().decode("utf-8"))

    nifty_opts = []
    serializable = []
    for item in instruments:
        if (
            item.get("exch_seg") == "NFO"
            and item.get("instrumenttype") == "OPTIDX"
            and item.get("name") == "NIFTY"
        ):
            try:
                exp_date = datetime.strptime(item["expiry"], "%d%b%Y").date()
                if exp_date >= today:
                    strike_val = round(float(item["strike"]) / 100.0)
                    opt_type = "CE" if item["symbol"].endswith("CE") else "PE"
                    rec = {
                        "expiry_date": exp_date,
                        "expiry_iso": exp_date.strftime("%Y-%m-%d"),
                        "expiry_str": item["expiry"],
                        "strike": strike_val,
                        "type": opt_type,
                        "token": str(item["token"]),
                        "symbol": item["symbol"],
                    }
                    nifty_opts.append(rec)
                    serializable.append({k: v for k, v in rec.items() if k != "expiry_date"})
            except Exception:
                continue

    try:
        with open(SCRIP_CACHE_FILE, "w") as f:
            json.dump({"date": today_str, "items": serializable}, f)
    except Exception:
        pass

    return nifty_opts


def get_expiry_bucket(opts, min_dte=0):
    today = datetime.now(IST).date()
    expiries = sorted({o["expiry_date"] for o in opts if (o["expiry_date"] - today).days >= min_dte})
    if not expiries:
        expiries = sorted({o["expiry_date"] for o in opts})
    return expiries[0] if expiries else None


def _extract_bid_ask_spread(row):
    """Safely extracts Bid-Ask spread from Angel One FULL market depth."""
    try:
        depth = row.get("depth") or {}
        buys = depth.get("buy") or []
        sells = depth.get("sell") or []
        if buys and sells:
            best_bid = float(buys[0].get("price") or 0.0)
            best_ask = float(sells[0].get("price") or 0.0)
            if best_bid > 0 and best_ask >= best_bid:
                return round(best_ask - best_bid, 2)
    except Exception:
        pass
    return 0.0


def analyze_option_chain_and_greeks(smart_api, spot, side, mode="INTRADAY"):
    """
    Fetches live Option Chain (ATM +/- 4 strikes) in ONE batch call with rate-limit retry,
    checks Bid-Ask Spread Guard (<= 1.5 pts), computes PCR, OI walls, DTE & Black-Scholes Greeks.
    """
    try:
        opts = _load_nifty_options_master()
        if not opts:
            return {"available": False, "reason": "Scrip master empty"}

        today = datetime.now(IST).date()
        min_dte = 2 if mode == "BTST" else 0
        target_exp = get_expiry_bucket(opts, min_dte=min_dte)
        if not target_exp:
            return {"available": False, "reason": "No valid expiry found"}

        dte_days = max((target_exp - today).days, 0)
        atm = round(spot / 50) * 50
        strikes_needed = {atm + (i * 50) for i in range(-4, 5)}

        chain_items = [
            o for o in opts
            if o["expiry_date"] == target_exp and o["strike"] in strikes_needed
        ]
        if not chain_items:
            return {"available": False, "reason": "No chain tokens for ATM range"}

        token_list = [o["token"] for o in chain_items]
        market_resp = {}
        for attempt in range(4):
            time.sleep(1.6 + attempt * 1.5)
            try:
                market_resp = smart_api.getMarketData("FULL", {"NFO": token_list})
                if isinstance(market_resp, dict) and market_resp.get("status"):
                    break
                msg = str(market_resp.get("message", "")).lower() if isinstance(market_resp, dict) else ""
                if "exceeding access rate" in msg and attempt < 3:
                    continue
                break
            except Exception as e:
                if "exceeding access rate" in str(e).lower() and attempt < 3:
                    continue
                raise

        if not isinstance(market_resp, dict) or not market_resp.get("status"):
            return {"available": False, "reason": "MarketData temporarily unavailable"}

        fetched = (market_resp.get("data") or {}).get("fetched") or []
        by_token = {str(row.get("symbolToken")): row for row in fetched}

        ce_oi_map, pe_oi_map = {}, {}
        quote_map = {}

        for o in chain_items:
            row = by_token.get(o["token"], {})
            ltp = float(row.get("ltp") or 0.0)
            oi = int(row.get("opnInterest") or 0)
            vol = int(row.get("tradeVolume") or 0)
            spread = _extract_bid_ask_spread(row)
            quote_map[(o["strike"], o["type"])] = {
                "symbol": o["symbol"],
                "token": o["token"],
                "strike": o["strike"],
                "type": o["type"],
                "ltp": ltp,
                "oi": oi,
                "volume": vol,
                "spread": spread,
            }
            if o["type"] == "CE":
                ce_oi_map[o["strike"]] = oi
            else:
                pe_oi_map[o["strike"]] = oi

        total_ce_oi = sum(ce_oi_map.values())
        total_pe_oi = sum(pe_oi_map.values())
        pcr = round(total_pe_oi / max(total_ce_oi, 1), 2)

        call_wall = max(ce_oi_map.items(), key=lambda x: x[1])[0] if ce_oi_map else atm + 100
        put_wall = max(pe_oi_map.items(), key=lambda x: x[1])[0] if pe_oi_map else atm - 100

        step = 100 if mode == "BTST" else 50
        chosen_strike = (atm - step) if side == "CE" else (atm + step)
        chosen = quote_map.get((chosen_strike, side)) or quote_map.get((atm, side))

        if not chosen or chosen["ltp"] <= 0:
            return {"available": False, "reason": "Chosen strike LTP unavailable"}

        # Hard Spread Guard (<= 1.5 pts)
        if chosen["spread"] > 1.5:
            return {
                "available": True,
                "spread_blocked": True,
                "strike_label": f"{chosen['strike']} {side}",
                "spread": chosen["spread"],
                "greeks": {"passed": False, "warnings": [f"Wide Bid-Ask Spread ({chosen['spread']} pts > 1.5)"]},
            }

        expiry_dt_ist = datetime(
            target_exp.year, target_exp.month, target_exp.day, 15, 30, tzinfo=IST
        )
        greeks_audit = evaluate_option_greeks(
            spot=spot,
            strike=chosen["strike"],
            ltp=chosen["ltp"],
            expiry_dt_ist=expiry_dt_ist,
            option_type=side,
            mode=mode,
        )

        oi_aligned = (side == "CE" and pcr >= 0.85 and call_wall > spot) or (
            side == "PE" and pcr <= 1.15 and put_wall < spot
        )

        return {
            "available": True,
            "spread_blocked": False,
            "expiry": target_exp.strftime("%d %b %Y"),
            "dte_days": dte_days,
            "trading_symbol": chosen["symbol"],
            "strike_label": f"{chosen['strike']} {side}",
            "option_ltp": chosen["ltp"],
            "spread": chosen["spread"],
            "option_oi": chosen["oi"],
            "option_vol": chosen["volume"],
            "pcr": pcr,
            "call_wall": call_wall,
            "put_wall": put_wall,
            "oi_aligned": oi_aligned,
            "greeks": greeks_audit,
        }
    except Exception as e:
        return {"available": False, "reason": f"Option chain skipped: {e}"}