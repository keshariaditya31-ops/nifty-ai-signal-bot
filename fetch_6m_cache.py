import os
import json
import time
import urllib.request
from datetime import datetime, timedelta
from dotenv import load_dotenv
from SmartApi import SmartConnect
import pyotp

load_dotenv()

CACHE_FILE = "nifty_6m_cache.json"
DAYS_BACK = 185
CHUNK_DAYS = 25


def login_smartapi():
    api_key = os.getenv("ANGEL_API_KEY") or os.getenv("API_KEY")
    client_code = os.getenv("ANGEL_CLIENT_CODE") or os.getenv("CLIENT_CODE")
    pin = os.getenv("ANGEL_PIN") or os.getenv("PIN") or os.getenv("PASSWORD")
    totp_secret = os.getenv("ANGEL_TOTP_SECRET") or os.getenv("TOTP_SECRET")

    if not api_key:
        api_key = input("Enter ANGEL_API_KEY: ").strip()
    if not client_code:
        client_code = input("Enter ANGEL_CLIENT_CODE: ").strip()
    if not pin:
        pin = input("Enter ANGEL_PIN (4-digit): ").strip()
    if not totp_secret:
        totp_secret = input("Enter ANGEL_TOTP_SECRET: ").strip()

    obj = SmartConnect(api_key=api_key)
    totp = pyotp.TOTP(totp_secret).now()
    data = obj.generateSession(client_code, pin, totp)
    if not data or not data.get("status"):
        raise RuntimeError(f"Angel One Login Failed: {data}")
    print("Angel One SmartAPI Login Successful!")
    return obj


def get_nearest_nifty_fut_token():
    url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
    print("Fetching Angel One Scrip Master for active NIFTY Futures token...")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            instruments = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"Warning: Could not download Scrip Master ({e}), skipping NFO futures.")
        return None, None

    if not isinstance(instruments, list):
        return None, None

    today = datetime.now().date()
    fut_candidates = []
    for item in instruments:
        if not isinstance(item, dict):
            continue
        if (
            item.get("exch_seg") == "NFO"
            and item.get("instrumenttype") == "FUTIDX"
            and item.get("name") == "NIFTY"
        ):
            exp_str = item.get("expiry", "")
            try:
                exp_dt = datetime.strptime(exp_str, "%d%b%Y").date()
                if exp_dt >= today:
                    fut_candidates.append((exp_dt, item["token"], item["symbol"]))
            except Exception:
                continue

    if not fut_candidates:
        return None, None
    fut_candidates.sort(key=lambda x: x[0])
    _, token, symbol = fut_candidates[0]
    print(f"Matched Active Futures Contract: {symbol} (Token: {token})")
    return token, symbol


def fetch_chunked_candles(obj, exchange, symbol_token, interval="FIVE_MINUTE", days_back=185):
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=days_back)
    all_rows = {}

    cur_start = start_dt
    while cur_start < end_dt:
        cur_end = min(end_dt, cur_start + timedelta(days=CHUNK_DAYS))
        params = {
            "exchange": exchange,
            "symboltoken": str(symbol_token),
            "interval": interval,
            "fromdate": cur_start.strftime("%Y-%m-%d 09:15"),
            "todate": cur_end.strftime("%Y-%m-%d 15:30"),
        }
        print(f"Fetching {exchange}:{symbol_token} | {params['fromdate']} -> {params['todate']} ...")
        try:
            resp = obj.getCandleData(params)
            if resp and resp.get("status") and resp.get("data"):
                for r in resp["data"]:
                    ts_clean = r[0].replace("T", " ")[:19]
                    all_rows[ts_clean] = {
                        "ts": ts_clean,
                        "open": float(r[1]),
                        "high": float(r[2]),
                        "low": float(r[3]),
                        "close": float(r[4]),
                        "volume": int(r[5]),
                    }
        except Exception as e:
            print(f"  Warning on chunk {params['fromdate']}: {e}")

        time.sleep(0.45)
        cur_start = cur_end + timedelta(days=1)

    return [all_rows[k] for k in sorted(all_rows.keys())]


def main():
    obj = login_smartapi()

    nse_5m = fetch_chunked_candles(obj, "NSE", "99926000", "FIVE_MINUTE", DAYS_BACK)

    fut_token, fut_symbol = get_nearest_nifty_fut_token()
    nfo_5m = []
    if fut_token:
        nfo_5m = fetch_chunked_candles(obj, "NFO", fut_token, "FIVE_MINUTE", DAYS_BACK)

    sessions = sorted(list({b["ts"][:10] for b in nse_5m}))
    first_day = sessions[0] if sessions else None
    last_day = sessions[-1] if sessions else None

    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "days_count": len(sessions),
        "first_day": first_day,
        "last_day": last_day,
        "fut_symbol": fut_symbol,
        "nse_5m": nse_5m,
        "nfo_5m": nfo_5m,
    }
    with open(CACHE_FILE, "w") as f:
        json.dump(payload, f)

    print("\n" + "=" * 80)
    print(f"SUCCESS: Saved {len(nse_5m)} NSE bars & {len(nfo_5m)} NFO bars across {len(sessions)} sessions")
    print(f"Range: {first_day} to {last_day} -> {CACHE_FILE}")
    print("=" * 80)


if __name__ == "__main__":
    main()