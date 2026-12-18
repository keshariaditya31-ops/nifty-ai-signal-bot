import os
import requests
from dotenv import load_dotenv

load_dotenv()

bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def send_telegram_message(text, reply_to_message_id=None, return_message_id=False):
    """
    Sends a Telegram HTML message.
    - reply_to_message_id: threads updates (T1/T2/T3/SL) directly under the original trade card.
    - return_message_id: returns int message_id on success (else False/None).
    """
    if not bot_token or not chat_id:
        print("ERROR: .env file mein TELEGRAM_BOT_TOKEN ya TELEGRAM_CHAT_ID missing hai!")
        return None if return_message_id else False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_to_message_id:
        payload["reply_to_message_id"] = int(reply_to_message_id)
        payload["allow_sending_without_reply"] = True

    try:
        response = requests.post(url, json=payload, timeout=10)
        data = response.json()
        if data.get("ok"):
            msg_id = data.get("result", {}).get("message_id")
            print(f"SUCCESS! Telegram alert sent (msg_id={msg_id}).")
            if return_message_id:
                return msg_id
            return True
        else:
            print("FAILED! Telegram API error:", data)
            return None if return_message_id else False
    except Exception as e:
        print("ERROR sending Telegram message:", str(e))
        return None if return_message_id else False


def format_trade_alert(setup, ai_verdict=None):
    snap = setup.get("market_snapshot", {})
    direction = str(setup.get("direction", "CE")).upper()
    setup_type = setup.get("setup_type", "Setup")
    strike = str(setup.get("suggested_strike", setup.get("strike", "N/A"))).strip()
    entry_spot = setup.get("entry_spot", setup.get("spot", "N/A"))
    sl_spot = setup.get("stop_loss_spot", setup.get("sl", "N/A"))
    risk_pts = setup.get("risk_points", setup.get("sl_points", "N/A"))
    t1_spot = setup.get("target_1_spot", setup.get("target_1", "N/A"))
    t2_spot = setup.get("target_2_spot", setup.get("target_2", "N/A"))
    side_dots = "🟢🟢" if direction == "CE" else "🔴🔴"

    return (
        f"{side_dots} <b>BUY {strike}  [V7.7]</b> {side_dots}\n"
        f"⏱ <i>{snap.get('timestamp', 'N/A')}</i>\n\n"
        f"▶ <b>OPTION :</b> {strike}\n"
        f"📊 <b>SPOT   :</b> <code>{entry_spot}</code>\n"
        f"🛑 <b>SL     :</b> <code>{sl_spot}</code> (-{risk_pts} pts)\n"
        f"🎯 <b>T1     :</b> <code>{t1_spot}</code>\n"
        f"🎯 <b>T2     :</b> <code>{t2_spot}</code>\n\n"
        f"ℹ️ <i>{setup_type}</i>"
    )