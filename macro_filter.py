import json
import urllib.request
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

INDIA_MACRO_WINDOWS = {
    "2026-12-04": ("10:00", "12:30", "RBI MPC Policy Decision"),
    "2027-02-01": ("09:15", "15:30", "Union Budget Day"),
    "2027-02-05": ("10:00", "12:30", "RBI MPC Policy Decision"),
}


def get_todays_macro_events():
    """Fetches today's High-Impact USD/INR events from Forex Factory + India schedule."""
    now_ist = datetime.now(IST)
    today_str = now_ist.strftime("%Y-%m-%d")
    events = []

    if today_str in INDIA_MACRO_WINDOWS:
        s, e, label = INDIA_MACRO_WINDOWS[today_str]
        events.append({"title": label, "start": s, "end": e, "impact": "High"})

    try:
        req = urllib.request.Request(
            FF_CALENDAR_URL,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        for item in data:
            if item.get("impact") != "High":
                continue
            if item.get("country") not in ("USD", "INR"):
                continue
            raw_date = item.get("date", "")
            if not raw_date:
                continue
            dt_ist = datetime.fromisoformat(raw_date).astimezone(IST)
            if dt_ist.strftime("%Y-%m-%d") == today_str:
                start_dt = dt_ist - timedelta(minutes=30)
                end_dt = dt_ist + timedelta(minutes=30)
                events.append({
                    "title": f"{item.get('country')} - {item.get('title')}",
                    "start": start_dt.strftime("%H:%M"),
                    "end": end_dt.strftime("%H:%M"),
                    "impact": "High",
                })
    except Exception:
        pass

    return events


def check_macro_blackout(cached_events=None):
    """Returns (is_blocked: bool, reason: str, events: list)."""
    now_ist = datetime.now(IST)
    cur_hhmm = now_ist.strftime("%H:%M")
    events = cached_events if cached_events is not None else get_todays_macro_events()

    for ev in events:
        if ev["start"] <= cur_hhmm <= ev["end"]:
            return True, f"Macro Blackout ({ev['title']} | {ev['start']}–{ev['end']} IST)", events

    return False, "", events


def check_overnight_btst_risk(cached_events=None):
    """Checks if holding overnight BTST is risky (Friday weekend decay or major overnight US/India event)."""
    now_ist = datetime.now(IST)
    if now_ist.weekday() == 4:  # Friday
        return True, "Friday Weekend Gap & 2-Day Theta Decay Risk"

    events = cached_events if cached_events is not None else get_todays_macro_events()
    for ev in events:
        if ev["start"] >= "17:00":
            return True, f"Overnight High-Impact Event ({ev['title']} at {ev['start']} IST)"

    return False, "Clear Overnight Window"