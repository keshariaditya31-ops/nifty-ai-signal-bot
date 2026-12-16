import time
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from strategy_engine import connect_angel
from trident_engine import evaluate_trident_live
import cloud_runner

load_dotenv()
IST = timezone(timedelta(hours=5, minutes=30))


def fetch_recent_1m_spot(smart_api, days_back=5):
    now_ist = datetime.now(IST)
    start_ist = now_ist - timedelta(days=days_back)
    params = {
        "exchange": "NSE",
        "symboltoken": "99926000",
        "interval": "ONE_MINUTE",
        "fromdate": start_ist.strftime("%Y-%m-%d 09:15"),
        "todate": now_ist.strftime("%Y-%m-%d %H:%M"),
    }
    resp = smart_api.getCandleData(params)
    if isinstance(resp, dict) and resp.get("status") and resp.get("data"):
        return [
            {
                "ts": str(r[0]).replace("T", " ")[:19],
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
            }
            for r in resp["data"]
        ]
    raise RuntimeError(f"Candle fetch failed: {resp}")


def next_boundary_sleep():
    """Sleep until 1.5 seconds after the next 3m or 5m market candle close."""
    now = datetime.now(IST)
    anchor = now.replace(hour=9, minute=15, second=0, microsecond=0)
    if now < anchor:
        wait = (anchor - now).total_seconds() + 1.5
        return max(1.0, wait)

    elapsed_sec = (now - anchor).total_seconds()
    cur_min = int(elapsed_sec // 60)

    # Find next minute divisible by 3 or 5
    nxt = cur_min + 1
    while (nxt % 3 != 0) and (nxt % 5 != 0):
        nxt += 1

    target_dt = anchor + timedelta(minutes=nxt, seconds=1, microseconds=500000)
    return max(0.5, (target_dt - now).total_seconds())


def main():
    print("=================================================================")
    print(" DUAL-ENGINE ZERO-DELAY RUNNER (<= 5 SEC) | V7.7 + TRIDENT V1.0 ")
    print("=================================================================")
    api = connect_angel()
    print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] Angel One SmartAPI Connected!")

    while True:
        now = datetime.now(IST)
        hhmm = now.hour * 100 + now.minute

        if now.weekday() >= 5 or hhmm > 1528:
            print(f"[{now.strftime('%H:%M:%S')}] Market closed for the day. Exiting runner.")
            break

        if hhmm < 918:
            sleep_s = next_boundary_sleep()
            print(f"[{now.strftime('%H:%M:%S')}] Waiting for first 3m candle close at 09:18 ({sleep_s:.1f}s)...")
            time.sleep(sleep_s)
            continue

        t0 = time.time()
        anchor = now.replace(hour=9, minute=15, second=0, microsecond=0)
        mins_since_open = int((now - anchor).total_seconds() // 60)

        # 1. Run TRIDENT V1.0 on every 3m close
        if mins_since_open % 3 == 0:
            try:
                bars_1m = fetch_recent_1m_spot(api, days_back=5)
                res_tri = evaluate_trident_live(bars_1m, smart_api=api, dry_run=False)
                lat = time.time() - t0
                print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] TRIDENT (3m) -> {res_tri.get('status')} ({lat:.2f}s)")
            except Exception as e:
                print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] TRIDENT Error: {e} — Reconnecting...")
                try:
                    api = connect_angel()
                except Exception:
                    pass

        # 2. Run V7.7 on every 5m close
        if mins_since_open % 5 == 0:
            try:
                t1 = time.time()
                cloud_runner.run_once()
                lat5 = time.time() - t1
                print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] V7.7    (5m) -> Done ({lat5:.2f}s)")
            except Exception as e:
                print(f"[{datetime.now(IST).strftime('%H:%M:%S')}] V7.7 Error: {e}")

        time.sleep(next_boundary_sleep())


if __name__ == "__main__":
    main()
