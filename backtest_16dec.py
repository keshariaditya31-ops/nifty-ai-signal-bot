import json
import os
import urllib.request
from datetime import datetime, timezone, timedelta
from trident_engine import evaluate_trident_live

IST = timezone(timedelta(hours=5, minutes=30))
TARGET_DATE = "2026-12-16"


def fetch_1m_bars_yahoo(symbol="^NSEI", range_str="5d"):
    """Fetch 1m NIFTY bars from Yahoo Finance without touching Angel One API."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?interval=1m&range={range_str}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    result = data["chart"]["result"][0]
    timestamps = result.get("timestamp", [])
    quote = result["indicators"]["quote"][0]
    opens = quote.get("open", [])
    highs = quote.get("high", [])
    lows = quote.get("low", [])
    closes = quote.get("close", [])

    bars = []
    for ts, o, h, l, c in zip(timestamps, opens, highs, lows, closes):
        if o is None or h is None or l is None or c is None:
            continue
        dt_ist = datetime.fromtimestamp(ts, tz=IST)
        bars.append({
            "ts": dt_ist.strftime("%Y-%m-%d %H:%M:%S"),
            "open": round(float(o), 2),
            "high": round(float(h), 2),
            "low": round(float(l), 2),
            "close": round(float(c), 2),
        })
    return bars


def run_16dec_backtest():
    print(f"Fetching NIFTY 1m bars from Yahoo Finance for {TARGET_DATE} replay (Zero Angel One rate limit)...")
    try:
        bars_all = fetch_1m_bars_yahoo("^NSEI", range_str="5d")
    except Exception as e:
        print(f"❌ Yahoo Finance fetch error: {e}")
        return

    day_indices = [i for i, b in enumerate(bars_all) if b["ts"].startswith(TARGET_DATE)]
    print(f"✅ Total 1m bars fetched: {len(bars_all)} | {TARGET_DATE} bars: {len(day_indices)}")

    if not day_indices:
        print(f"⚠️ {TARGET_DATE} ke bars nahi mile. Available dates:")
        dates = sorted({b["ts"][:10] for b in bars_all})
        print("  ", dates)
        return

    trident_signals = []
    print("\n--- 🔱 TRIDENT S&R V1.0 REPLAY (every 3 min) ---")
    for idx in day_indices:
        bar_ts = bars_all[idx]["ts"]
        hhmm_str = bar_ts[11:16]
        hh, mm = int(hhmm_str[:2]), int(hhmm_str[3:5])
        if mm % 3 != 0:
            continue
        if (hh * 100 + mm) < 920 or (hh * 100 + mm) > 1515:
            continue

        slice_bars = bars_all[: idx + 1]
        try:
            # smart_api=None because dry_run=True doesn't need order/live option chain calls
            res = evaluate_trident_live(slice_bars, None, dry_run=True)
            status = res.get("status") if isinstance(res, dict) else str(res)
            if status in ("POTENTIAL_SETUP", "SIGNAL", "TRADE", "BUY", "SELL"):
                print(f"  🚨 [{hhmm_str}] {res}")
                trident_signals.append((hhmm_str, res))
            else:
                reason = res.get("reason", status) if isinstance(res, dict) else status
                print(f"  · [{hhmm_str}] {status} | {reason}")
        except Exception as e:
            print(f"  ⚠️ [{hhmm_str}] Error: {e}")

    print(f"\n📊 Trident V1.0 Signals on {TARGET_DATE}: {len(trident_signals)}")
    for t_time, s in trident_signals:
        print(f"   → {t_time}: {s}")


if __name__ == "__main__":
    import urllib.parse
    run_16dec_backtest()