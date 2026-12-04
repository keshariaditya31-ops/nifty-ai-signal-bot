import time
import json
import urllib.request
from datetime import datetime, timezone, timedelta
from option_greeks import evaluate_option_greeks

IST = timezone(timedelta(hours=5, minutes=30))
SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"

_SCRIP_CACHE = None


def _load_nifty_options_master():
    global _SCRIP_CACHE
    if _SCRIP_CACHE is not None:
        return _SCRIP_CACHE

    req = urllib.request.urlopen(SCRIP_MASTER_URL, timeout=15)
    instruments = json.loads(req.read().decode("utf-8"))
    today = datetime.now(IST).date()

    nifty_opts = []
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
                    nifty_opts.append({
                        "expiry_date": exp_date,
                        "expiry_str": item["expiry"],
                        "strike": strike_val,
                        "type": opt_type,
                        "token": str(item["token"]),
                        "symbol": item["symbol"],
                    })
            except Exception:
                continue

    _SCRIP_CACHE = nifty_opts
    return nifty_opts


def get_expiry_bucket(opts, min_dte=0):
    """Selects nearest expiry with at least min_dte days to expiry (use min_dte=1 or 2 for BTST)."""
    today = datetime.now(IST).date()
    expiries = sorted({o["expiry_date"] for o in opts if (o["expiry_date"] - today).days >= min_dte})
    if not expiries:
        expiries = sorted({o["expiry_date"] for o in opts})
    return expiries[0] if expiries else None


def analyze_option_chain_and_greeks(smart_api, spot, side, mode="INTRADAY"):
    """
    Fetches live Option Chain (ATM +/- 4 strikes) in ONE batch call, computes PCR,
    OI walls, selects optimal ITM strike, and runs Black-Scholes Greeks audit.
    """
    try:
        opts = _load_nifty_options_master()
        if not opts:
            return {"available": False, "reason": "Scrip master empty"}

        # For BTST, avoid 0-DTE / next-day expiry; pick >= 2 DTE to protect against overnight Theta
        min_dte = 2 if mode == "BTST" else 0
        target_exp = get_expiry_bucket(opts, min_dte=min_dte)
        if not target_exp:
            return {"available": False, "reason": "No valid expiry found"}

        atm = round(spot / 50) * 50
        strikes_needed = {atm + (i * 50) for i in range(-4, 5)}

        chain_items = [
            o for o in opts
            if o["expiry_date"] == target_exp and o["strike"] in strikes_needed
        ]
        if not chain_items:
            return {"available": False, "reason": "No chain tokens for ATM range"}

        token_list = [o["token"] for o in chain_items]
        time.sleep(1.2)
        market_resp = smart_api.getMarketData("FULL", {"NFO": token_list})

        if not isinstance(market_resp, dict) or not market_resp.get("status"):
            return {"available": False, "reason": f"MarketData failed: {market_resp}"}

        fetched = (market_resp.get("data") or {}).get("fetched") or []
        by_token = {str(row.get("symbolToken")): row for row in fetched}

        ce_oi_map, pe_oi_map = {}, {}
        quote_map = {}

        for o in chain_items:
            row = by_token.get(o["token"], {})
            ltp = float(row.get("ltp") or 0.0)
            oi = int(row.get("opnInterest") or 0)
            vol = int(row.get("tradeVolume") or 0)
            quote_map[(o["strike"], o["type"])] = {
                "symbol": o["symbol"],
                "token": o["token"],
                "strike": o["strike"],
                "type": o["type"],
                "ltp": ltp,
                "oi": oi,
                "volume": vol,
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

        # Select 1-step ITM for Intraday, 2-step Deep ITM for BTST
        step = 100 if mode == "BTST" else 50
        chosen_strike = (atm - step) if side == "CE" else (atm + step)
        chosen = quote_map.get((chosen_strike, side)) or quote_map.get((atm, side))

        if not chosen or chosen["ltp"] <= 0:
            return {"available": False, "reason": "Chosen strike LTP unavailable"}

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

        # OI Bias Check
        oi_aligned = (side == "CE" and pcr >= 0.85 and call_wall > spot) or (
            side == "PE" and pcr <= 1.15 and put_wall < spot
        )

        return {
            "available": True,
            "expiry": target_exp.strftime("%d %b %Y"),
            "trading_symbol": chosen["symbol"],
            "strike_label": f"{chosen['strike']} {side}",
            "option_ltp": chosen["ltp"],
            "option_oi": chosen["oi"],
            "option_vol": chosen["volume"],
            "pcr": pcr,
            "call_wall": call_wall,
            "put_wall": put_wall,
            "oi_aligned": oi_aligned,
            "greeks": greeks_audit,
        }
    except Exception as e:
        return {"available": False, "reason": f"Option chain error: {e}"}