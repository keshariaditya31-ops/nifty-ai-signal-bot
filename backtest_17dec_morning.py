import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
TARGET_DATE = "2026-12-17"
START_HHMM = "09:30"
END_HHMM = "12:15"


def fetch_yahoo_1m(symbol="^NSEI", range_str="5d"):
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(symbol)}?interval=1m&range={range_str}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    res = data["chart"]["result"][0]
    timestamps = res.get("timestamp", [])
    q = res["indicators"]["quote"][0]

    bars = []
    for ts, o, h, l, c in zip(
        timestamps, q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", [])
    ):
        if None in (o, h, l, c):
            continue
        dt_ist = datetime.fromtimestamp(ts, tz=IST)
        bars.append({
            "ts": dt_ist.strftime("%Y-%m-%d %H:%M:%S"),
            "date": dt_ist.strftime("%Y-%m-%d"),
            "hhmm": dt_ist.strftime("%H:%M"),
            "open": round(float(o), 2),
            "high": round(float(h), 2),
            "low": round(float(l), 2),
            "close": round(float(c), 2),
        })
    return bars


def run_trident_replay(all_bars):
    print("\n" + "=" * 60)
    print(f"🔱 TRIDENT S&R V1.0 REPLAY ({TARGET_DATE} | {START_HHMM}–{END_HHMM})")
    print("=" * 60)
    try:
        from trident_engine import evaluate_trident_live
    except Exception as e:
        print(f"⚠️ Could not import trident_engine: {e}")
        return

    signals = []
    status_counts = {}
    today_indices = [
        i for i, b in enumerate(all_bars)
        if b["date"] == TARGET_DATE and START_HHMM <= b["hhmm"] <= END_HHMM
    ]

    if not today_indices:
        print("No 1m bars found for today's window.")
        return

    for idx in today_indices:
        b = all_bars[idx]
        # Har 3 minute par live scan simulate karo
        minute = int(b["hhmm"].split(":")[1])
        if minute % 3 != 0:
            continue

        window_bars = [
            {k: v for k, v in x.items() if k in ("ts", "open", "high", "low", "close")}
            for x in all_bars[: idx + 1]
        ]
        try:
            res = evaluate_trident_live(window_bars, None, dry_run=True)
            status = res.get("status", "UNKNOWN") if isinstance(res, dict) else str(res)
            reason = res.get("reason", status) if isinstance(res, dict) else status
        except Exception as e:
            status = "ERR"
            reason = str(e)[:80]

        status_counts[reason] = status_counts.get(reason, 0) + 1
        if status == "SIGNAL":
            signals.append((b["hhmm"], b["close"], reason))
            print(f"  🚨 [{b['hhmm']}] SPOT {b['close']} -> SIGNAL | {reason}")

    print(f"\nTotal Scans: {sum(status_counts.values())} | Signals: {len(signals)}")
    print("Top Reasons / Statuses:")
    for k, v in sorted(status_counts.items(), key=lambda x: -x[1])[:6]:
        print(f"  • {k}: {v} times")


def run_v77_summary(all_bars):
    print("\n" + "=" * 60)
    print(f"👑 V7.7 MORNING WINDOW SUMMARY ({TARGET_DATE} | {START_HHMM}–{END_HHMM})")
    print("=" * 60)
    today_bars = [
        b for b in all_bars
        if b["date"] == TARGET_DATE and START_HHMM <= b["hhmm"] <= END_HHMM
    ]
    if not today_bars:
        print("No bars found.")
        return

    high_bar = max(today_bars, key=lambda x: x["high"])
    low_bar = min(today_bars, key=lambda x: x["low"])
    print(f"  • Open ({today_bars[0]['hhmm']}): {today_bars[0]['open']}")
    print(f"  • High ({high_bar['hhmm']}): {high_bar['high']}")
    print(f"  • Low  ({low_bar['hhmm']}): {low_bar['low']}")
    print(f"  • Close ({today_bars[-1]['hhmm']}): {today_bars[-1]['close']}")
    print(f"  • Total Range: {round(high_bar['high'] - low_bar['low'], 2)} pts")
    print("  • Note: V7.7 ke exact live audit reasons Telegram (10:01, 11:01, 12:01) se match karke dekh sakte ho.")


if __name__ == "__main__":
    print("Fetching 5d 1m NIFTY (^NSEI) data from Yahoo Finance...")
    bars = fetch_yahoo_1m("^NSEI", range_str="5d")
    print(f"Loaded {len(bars)} total 1m bars.")
    run_v77_summary(bars)
    run_trident_replay(bars)