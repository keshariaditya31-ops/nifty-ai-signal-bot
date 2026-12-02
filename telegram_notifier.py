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
        "parse_mode": "HTML",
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
    snap = setup.get("market_snapshot", {})
    ind_5m = snap.get("5m", {})
    ind_15m = snap.get("15m", {})

    rsi_15m = ind_15m.get("rsi14", ind_15m.get("rsi", snap.get("15m_rsi", "N/A")))
    rsi_5m = ind_5m.get("rsi14", ind_5m.get("rsi", snap.get("5m_rsi", "N/A")))

    ema9_15m = ind_15m.get("ema9", snap.get("15m_ema9", "N/A"))
    ema21_15m = ind_15m.get("ema21", snap.get("15m_ema21", "N/A"))
    ema9_5m = ind_5m.get("ema9", snap.get("5m_ema9", "N/A"))
    ema21_5m = ind_5m.get("ema21", snap.get("5m_ema21", "N/A"))
    vwap_5m = ind_5m.get("vwap", snap.get("5m_vwap", "N/A"))

    conditions = setup.get("conditions_met", setup.get("reasons", []))
    conditions_text = "\n".join([f"• {c}" for c in conditions])

    direction = str(setup.get("direction", "N/A")).upper()
    setup_type = setup.get("setup_type", "Hybrid Scalp Setup")
    strike = setup.get("suggested_strike", setup.get("strike", "N/A"))
    entry_spot = setup.get("entry_spot", setup.get("spot", "N/A"))
    sl_spot = setup.get("stop_loss_spot", setup.get("sl", "N/A"))
    risk_pts = setup.get("risk_points", setup.get("sl_points", "N/A"))
    t1_spot = setup.get("target_1_spot", setup.get("target_1", "N/A"))
    t2_spot = setup.get("target_2_spot", setup.get("target_2", "N/A"))
    rr = setup.get("risk_reward", "1:1.25 / 1:2.0")

    decision = ai_verdict.get("decision", "PASS")
    confidence = ai_verdict.get("confidence", "MEDIUM")
    reasoning = ai_verdict.get("reasoning", "Setup validated by AI.")
    risk_warning = ai_verdict.get("risk_warning", "Follow strict spot SL.")

    message = (
        f"🚨 <b>NIFTY — VALID {direction} SETUP</b>\n"
        f"⚡ <b>Mode:</b> {setup_type}\n"
        f"🕒 <b>Time:</b> {snap.get('timestamp', 'N/A')}\n"
        f"📍 <b>Spot Price:</b> {snap.get('spot_price', entry_spot)}\n\n"
        f"🎯 <b>Suggested Strike (1-Step ITM):</b> <code>{strike}</code>\n"
        f"🟢 <b>Entry Zone (Spot):</b> {entry_spot}\n"
        f"🛑 <b>Stop Loss (Spot):</b> {sl_spot} ({risk_pts} pts)\n"
        f"💰 <b>Target 1:</b> {t1_spot}\n"
        f"💰 <b>Target 2:</b> {t2_spot}\n"
        f"⚖️ <b>Risk/Reward:</b> {rr}\n\n"
        f"📊 <b>Indicators:</b>\n"
        f"• 15m EMA9/21: {ema9_15m} / {ema21_15m} | RSI: {rsi_15m}\n"
        f"• 5m EMA9/21: {ema9_5m} / {ema21_5m} | RSI: {rsi_5m}\n"
        f"• 5m VWAP: {vwap_5m} | PDH: {snap.get('pdh', 'N/A')} | PDL: {snap.get('pdl', 'N/A')}\n\n"
        f"✅ <b>Conditions Met:</b>\n{conditions_text}\n\n"
        f"🤖 <b>AI Review ({decision} — {confidence}):</b>\n"
        f"{reasoning}\n\n"
        f"⚠️ <b>Risk Warning:</b> {risk_warning}\n"
        f"👉 <i>Review manually on Dhan before execution.</i>"
    )
    return message


if __name__ == "__main__":
    sample_setup = {
        "direction": "CE",
        "setup_type": "Support Bounce Reversal Scalp",
        "suggested_strike": "NIFTY 25900 CE",
        "entry_spot": 25965.0,
        "stop_loss_spot": 25945.0,
        "target_1_spot": 25990.0,
        "target_2_spot": 26005.0,
        "risk_points": 20.0,
        "risk_reward": "1:1.25 / 1:2.0",
        "conditions_met": [
            "Setup Type: Support Bounce Reversal Scalp",
            "5m Close (25965.0) > 5m EMA9 (25950.2) | 5m EMA21: 25938.4",
            "5m RSI: 54.5 | 15m RSI: 49.2 | VWAP: 25941.0",
        ],
        "market_snapshot": {
            "timestamp": "2026-12-02 10:25:00+05:30",
            "spot_price": 25965.0,
            "pdh": 26077.15,
            "pdl": 25864.35,
            "5m": {"ema9": 25950.2, "ema21": 25938.4, "rsi": 54.5, "vwap": 25941.0},
            "15m": {"ema9": 25945.0, "ema21": 25930.1, "rsi": 49.2},
        },
    }
    sample_ai = {
        "decision": "PASS",
        "confidence": "HIGH",
        "reasoning": "Clean bullish rejection from swing support with healthy 5m EMA momentum.",
        "risk_warning": "Strict SL if 5m candle closes below 25945.",
    }

    alert_text = format_trade_alert(sample_setup, sample_ai)
    send_telegram_message(alert_text)