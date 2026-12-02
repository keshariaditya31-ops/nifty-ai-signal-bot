import os
from dotenv import load_dotenv
from dhanhq import DhanContext, dhanhq

# .env file se credentials load karein
load_dotenv()

client_id = os.getenv("DHAN_CLIENT_ID")
access_token = os.getenv("DHAN_ACCESS_TOKEN")

if not client_id or not access_token:
    print("ERROR: .env file mein Client ID ya Access Token nahi mila!")
else:
    print("Connecting to Dhan...")
    dhan_context = DhanContext(client_id, access_token)
    dhan = dhanhq(dhan_context)
    
    # Free Trading API ka use karke fund limit check karna (Connection test)
    response = dhan.get_fund_limits()
    
    if response.get("status") == "success":
        print("SUCCESS! Dhan API successfully connected.")
        data = response.get("data", {})
        print(f"Available Balance: Rs. {data.get('availabelBalance', 'N/A')}")
    else:
        print("FAILED! Connection mein dikkat aayi:")
        print(response)