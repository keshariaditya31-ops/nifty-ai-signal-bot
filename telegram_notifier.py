import os
import requests
from dotenv import load_dotenv

load_dotenv()

bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

def send_telegram_message(text):
    if not bot_token or not chat_id:
        print("ERROR: .env file mein TELEGRAM_BOT_TOKEN ya TELEGRAM_CHAT_ID missing hai!")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML"
    }

    try:
        response = requests.post(url, json=payload, timeout=10)
        data = response.json()
        if data.get("ok"):
            print("SUCCESS! Telegram alert sent to your phone.")
            return True
        else:
            print("FAILED! Telegram API error:", data)
            return False
    except Exception as e:
        print("ERROR sending Telegram message:", str(e))
        return False

def format_trade_alert(setup, ai_verdict):
    snap = setup["market_snapshot"]
    ind_5m = snap["5m"]
    ind_15m = snap["15m"]
    conditions_text = "\n".join([f"• {c}" for c in setup["conditions_met"]])

    message = (
        f"🚨 <b>NIFTY — VALID {setup['direction'].upper()} SETUP</b>\n"
        f"🕒 <b>Time:</b> {snap['timestamp']}\n"
        f"📍 <b>Spot Price:</b> {snap['spot_price']}\n\n"
        f"🎯 <b>Suggested Strike:</b> <code>{setup['suggested_strike']}</code>\n"
        f"🟢 <b>Entry Zone (Spot):</b> {setup['entry_spot']}\n"
        f"🛑 <b>Stop Loss (Spot):</b> {setup['stop_loss_spot']} ({setup['risk_points']} pts)\n"
        f"💰 <b>Target 1:</b> {setup['target_1_spot']}\n"
        f"💰 <b>Target 2:</b> {setup['target_2_spot']}\n"
        f"⚖️ <b>Risk/Reward:</b> {setup['risk_reward']}\n\n"
        f"📊 <b>Indicators:</b>\n"
        f"• 15m EMA9/21: {ind_15m['ema9']} / {ind_15m['ema21']} | RSI: {ind_15m['rsi14']}\n"
        f"• 5m EMA9/21: {ind_5m['ema9']} / {ind_5m['ema21']} | RSI: {ind_5m['rsi14']}\n"
        f"• 5m VWAP: {ind_5m['vwap']} | PDH: {snap['pdh']} | PDL: {snap['pdl']}\n\n"
        f"✅ <b>Conditions Met:</b>\n{conditions_text}\n\n"
        f"🤖 <b>AI Review ({ai_verdict['decision']} — {ai_verdict['confidence']}):</b>\n"
        f"{ai_verdict['reasoning']}\n\n"
        f"⚠️ <b>Risk Warning:</b> {ai_verdict['risk_warning']}\n"
        f"👉 <i>Review manually on Dhan before execution.</i>"
    )
    return message

if __name__ == "__main__":
    sample_setup = {
        "direction": "CE (Bullish)",
        "suggested_strike": "NIFTY 25950 CE",
        "entry_spot": 25965.0,
        "stop_loss_spot": 25940.0,
        "target_1_spot": 26002.5,
        "target_2_spot": 26027.5,
        "risk_points": 25.0,
        "risk_reward": "1:1.5 / 1:2.5",
        "conditions_met": [
            "15m Trend Bullish (EMA9 > EMA21 & RSI > 52)",
            "5m Price above VWAP & EMA9 > EMA21",
            "5m Breakout above 25958.0"
        ],
        "market_snapshot": {
            "timestamp": "2026-12-02 10:25",
            "spot_price": 25965.0,
            "pdh": 26077.15,
            "pdl": 25864.35,
            "5m": {"ema9": 25950.2, "ema21": 25938.4, "rsi14": 61.5, "vwap": 25941.0},
            "15m": {"ema9": 25945.0, "ema21": 25930.1, "rsi14": 58.2}
        }
    }
    sample_ai = {
        "decision": "PASS",
        "confidence": "HIGH",
        "reasoning": "Aligned 15m and 5m bullish structure with healthy RSI momentum.",
        "risk_warning": "Strict SL if 5m closes below VWAP."
    }

    alert_text = format_trade_alert(sample_setup, sample_ai)
    send_telegram_message(alert_text)