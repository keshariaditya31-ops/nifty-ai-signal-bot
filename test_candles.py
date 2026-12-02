import os
import pyotp
from datetime import datetime, timedelta
from dotenv import load_dotenv
from SmartApi import SmartConnect

load_dotenv()

api_key = os.getenv("ANGEL_API_KEY")
client_id = os.getenv("ANGEL_CLIENT_ID")
mpin = os.getenv("ANGEL_MPIN")
totp_secret = os.getenv("ANGEL_TOTP_SECRET", "").strip().replace(" ", "")

def connect_angel():
    smartApi = SmartConnect(api_key=api_key)
    totp = pyotp.TOTP(totp_secret).now()
    data = smartApi.generateSession(client_id, mpin, totp)
    if not data.get("status"):
        raise Exception(f"Login Failed: {data}")
    return smartApi

def fetch_candles(smartApi, interval, days_back=5):
    to_date = datetime.now()
    from_date = to_date - timedelta(days=days_back)
    
    params = {
        "exchange": "NSE",
        "symboltoken": "99926000",  # NIFTY 50 Index Token
        "interval": interval,
        "fromdate": from_date.strftime("%Y-%m-%d 09:15"),
        "todate": to_date.strftime("%Y-%m-%d %H:%M")
    }
    
    response = smartApi.getCandleData(params)
    if response.get("status") and response.get("data"):
        return response["data"]  # List of [Timestamp, Open, High, Low, Close, Volume]
    else:
        print(f"Error fetching {interval} data:", response)
        return []

if __name__ == "__main__":
    print("Connecting to Angel One...")
    smartApi = connect_angel()
    
    print("\n1. Last 5 Candles (5-Minute):")
    candles_5m = fetch_candles(smartApi, "FIVE_MINUTE", days_back=5)
    for c in candles_5m[-5:]:
        print(f"Time: {c[0][:16]} | O: {c[1]} | H: {c[2]} | L: {c[3]} | C: {c[4]}")
        
    print("\n2. Last 5 Candles (15-Minute):")
    candles_15m = fetch_candles(smartApi, "FIFTEEN_MINUTE", days_back=7)
    for c in candles_15m[-5:]:
        print(f"Time: {c[0][:16]} | O: {c[1]} | H: {c[2]} | L: {c[3]} | C: {c[4]}")

    print("\n3. Previous Day High & Low:")
    candles_1d = fetch_candles(smartApi, "ONE_DAY", days_back=7)
    if len(candles_1d) >= 2:
        today_str = datetime.now().strftime("%Y-%m-%d")
        prev_day = candles_1d[-2] if today_str in str(candles_1d[-1][0]) else candles_1d[-1]
        print(f"Date: {prev_day[0][:10]} | PDH (High): {prev_day[2]} | PDL (Low): {prev_day[3]} | Close: {prev_day[4]}")