import os
import pyotp
from dotenv import load_dotenv
from SmartApi import SmartConnect

# .env file se credentials load karein
load_dotenv()

api_key = os.getenv("ANGEL_API_KEY")
client_id = os.getenv("ANGEL_CLIENT_ID")
mpin = os.getenv("ANGEL_MPIN")
totp_secret = os.getenv("ANGEL_TOTP_SECRET")

if not all([api_key, client_id, mpin, totp_secret]):
    print("ERROR: .env file mein Angel One ki saari 4 values check karein!")
else:
    print("Connecting to Angel One SmartAPI...")
    smartApi = SmartConnect(api_key=api_key)
    
    # TOTP secret key se automatic 6-digit OTP generate karna
    totp = pyotp.TOTP(totp_secret).now()
    
    # Login session banana
    data = smartApi.generateSession(client_id, mpin, totp)
    
    if data.get("status"):
        print("SUCCESS! Angel One SmartAPI successfully connected.")
        
        # NIFTY 50 Index ka Live Price (LTP) check karna
        # NSE par NIFTY 50 ka symbol token "99926000" hota hai
        ltp_data = smartApi.ltpData("NSE", "Nifty 50", "99926000")
        
        if ltp_data.get("status"):
            nifty_price = ltp_data["data"]["ltp"]
            print(f"NIFTY 50 Live Price (LTP): {nifty_price}")
        else:
            print("LTP fetch karne mein dikkat aayi:", ltp_data)
    else:
        print("FAILED! Login error:")
        print(data)