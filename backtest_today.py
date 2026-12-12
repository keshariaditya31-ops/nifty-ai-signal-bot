import os
from datetime import datetime, timezone, timedelta
import strategy_engine as se

IST = timezone(timedelta(hours=5, minutes=30))
TARGET_DATE = "2026-12-11"  # Friday, 11 Dec 2026


def load_env_if_present():
    """Loads .env file if Angel One credentials aren't already in terminal env."""
    if os.path.exists(".env"):
        with open(".env", "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def parse_ts(ts_str):
    """Parses Angel One / Yahoo ISO timestamp to timezone-aware IST datetime."""
    clean = ts_str.replace("Z", "+00:00")
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def run_today_backtest():
    load_env_if_present()

    print("🔌 Connecting to Angel One SmartAPI (with Yahoo backup fallback)...")
    try:
        smart_api = se.connect_angel()
        print("✅ Angel One Connected!\n")
    except Exception as e:
        print(f"⚠️ Angel One login skipped ({e}), using Yahoo Backup Feed...\n")
        smart_api = None

    # 1. Fetch full historical candles once (zero rate-limit issues during replay)
    daily_all, _, _ = se.fetch_candles(smart_api, "NSE", se.NIFTY_SPOT_TOKEN, "ONE_DAY", 12, allow_backup=True)
    hour_all, _, _ = se.fetch_candles(smart_api, "NSE", se.NIFTY_SPOT_TOKEN, "ONE_HOUR", 8, allow_backup=True)
    m15_all, _, _ = se.fetch_candles(smart_api, "NSE", se.NIFTY_SPOT_TOKEN, "FIFTEEN_MINUTE", 5, allow_backup=True)
    m5_all, src_5m, _ = se.fetch_candles(smart_api, "NSE", se.NIFTY_SPOT_TOKEN, "FIVE_MINUTE", 3, allow_backup=True)

    fut_token, fut_sym = se.get_nearest_nifty_fut_token()
    fut_5m_all = []
    if fut_token and smart_api:
        fut_5m_all, _, _ = se.fetch_candles(smart_api, "NFO", fut_token, "FIVE_MINUTE", 3, allow_backup=False)

    print(f"📡 Data Feed: {src_5m} | Total 5m candles fetched: {len(m5_all)} | Futures: {fut_sym or 'N/A'}")

    # Filter today's 5m candles (9:15 AM to 3:25 PM IST)
    today_candles = [c for c in m5_all if c["ts"].startswith(TARGET_DATE)]
    if not today_candles:
        print(f"❌ No candles found for {TARGET_DATE}. Check date or data feed.")
        return

    print(f"📅 Replaying {len(today_candles)} candles for {TARGET_DATE} (V4.8 Engine)...\n")
    print(f"{'TIME (IST)':<10} | {'SPOT':<9} | {'STATUS':<11} | {'DIR':<4} | {'SCORE':<5} | {'SETUP / REASON'}")
    print("-" * 95)

    # Save originals before monkey-patching
    orig_datetime = se.datetime
    orig_fetch = se.fetch_candles

    signals_found = []
    near_misses = []

    # Simulate evaluation at the close of each 5m candle (candle_start + 5 mins)
    for candle in today_candles:
        candle_start = parse_ts(candle["ts"])
        sim_now = candle_start + timedelta(minutes=5)

        if sim_now.hour < 9 or (sim_now.hour == 9 and sim_now.minute < 30):
            continue
        if sim_now.hour > 15 or (sim_now.hour == 15 and sim_now.minute > 25):
            continue

        # Slice historical candles strictly up to sim_now (no look-ahead bias!)
        def mock_fetch(api, exch, token, interval, days, allow_backup=True, _now=sim_now):
            if exch == "NFO":
                pool = fut_5m_all
                dur = timedelta(minutes=5)
            elif interval == "ONE_DAY":
                # Keep previous completed days + today's partial candle
                sliced = [c for c in daily_all if c["ts"][:10] <= TARGET_DATE]
                return sliced, "REPLAY", ""
            elif interval == "ONE_HOUR":
                pool = hour_all
                dur = timedelta(hours=1)
            elif interval == "FIFTEEN_MINUTE":
                pool = m15_all
                dur = timedelta(minutes=15)
            else:
                pool = m5_all
                dur = timedelta(minutes=5)

            # Closed candles up to _now + 1 active dummy candle (since evaluate_nifty_setup slices [:-1])
            closed = [c for c in pool if parse_ts(c["ts"]) + dur <= _now]
            if closed:
                sliced = closed + [closed[-1]]
            else:
                sliced = []
            return sliced, "REPLAY", ""

        class MockDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return sim_now if tz else sim_now.replace(tzinfo=None)

        se.datetime = MockDateTime
        se.fetch_candles = mock_fetch

        try:
            res = se.evaluate_nifty_setup(smart_api, mode="INTRADAY")
        except Exception as e:
            print(f"{sim_now.strftime('%H:%M'):<10} | {'ERR':<9} | {'CRASH':<11} | {'-':<4} | {'-':<5} | {e}")
            continue
        finally:
            se.datetime = orig_datetime
            se.fetch_candles = orig_fetch

        status = res.get("status", "UNKNOWN")
        spot = res.get("spot", candle["close"])
        score = res.get("score", res.get("confidence", "-"))
        direction = res.get("direction", res.get("side", "-"))
        reason = res.get("setup_name") or res.get("pattern") or res.get("reason", "")

        t_str = sim_now.strftime("%H:%M")

        if status not in ("NO_TRADE", "BLOCKED", "ERROR"):
            signals_found.append((t_str, spot, res))
            print(f"🔥 {t_str:<7} | {spot:<9} | {status:<11} | {direction:<4} | {str(score):<5} | {reason}")
        else:
            # Highlight high-score near misses (70+) or 11:35 candle
            try:
                num_score = float(score)
            except Exception:
                num_score = 0
            if num_score >= 70 or t_str == "11:35":
                near_misses.append((t_str, spot, score, reason))
                print(f"⚠️ {t_str:<7} | {spot:<9} | {status:<11} | {direction:<4} | {str(score):<5} | {reason}")
            else:
                print(f"   {t_str:<7} | {spot:<9} | {status:<11} | {direction:<4} | {str(score):<5} | {reason[:55]}")

    print("\n" + "=" * 95)
    print(f"📊 BACKTEST SUMMARY FOR {TARGET_DATE}:")
    print(f"   • Total Valid Signals Triggered: {len(signals_found)}")
    for t_str, spot, res in signals_found:
        print(f"     ✅ [{t_str} IST] Spot: {spot} | Dir: {res.get('direction', res.get('side'))} | "
              f"Score: {res.get('score', res.get('confidence'))} | Strike: {res.get('strike', 'N/A')} | "
              f"Entry: {res.get('entry', 'N/A')} | SL: {res.get('sl', 'N/A')} | T1: {res.get('target1', res.get('t1', 'N/A'))}")
    print("=" * 95)


if __name__ == "__main__":
    run_today_backtest()