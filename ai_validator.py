import os
import json
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

api_key = os.getenv("GEMINI_API_KEY")

SYSTEM_PROMPT = """
You are a strict, conservative intraday NIFTY options technical analyst acting as a second-opinion risk filter.
You will receive a JSON object containing a potential trade setup detected by a rule-based Python engine.

STRICT RULES:
1. NEVER invent or assume missing prices, volume, or indicators. Rely ONLY on the provided JSON data.
2. Evaluate trend alignment (15m vs 5m), RSI momentum (avoid overextended entries), distance to PDH/PDL (avoid buying right into resistance or selling right into support), and risk/reward quality.
3. If the setup looks weak, stretched, or risky, you MUST reject it.
4. Respond ONLY in valid JSON format with exact keys:
   {
     "decision": "PASS" or "REJECT",
     "confidence": "HIGH" or "MEDIUM" or "LOW",
     "reasoning": "Max 2 short, crisp sentences explaining why.",
     "risk_warning": "1 short warning for the manual trader."
   }
"""

def validate_setup_with_ai(setup_data):
    if not api_key:
        return {
            "decision": "REJECT",
            "confidence": "LOW",
            "reasoning": "GEMINI_API_KEY missing in .env file.",
            "risk_warning": "Check API key configuration."
        }

    client = genai.Client(api_key=api_key)

    try:
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=f"Evaluate this NIFTY intraday setup and return JSON only:\n{json.dumps(setup_data, indent=2)}",
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.0,
                response_mime_type="application/json"
            )
        )

        return json.loads(response.text.strip())

    except Exception as e:
        return {
            "decision": "REJECT",
            "confidence": "LOW",
            "reasoning": f"Gemini API error: {str(e)}",
            "risk_warning": "AI validation failed; defaulting to NO TRADE."
        }

if __name__ == "__main__":
    # Dummy test setup (taaki bina live setup ke AI ka response check kar sakein)
    sample_setup = {
        "status": "POTENTIAL_SETUP",
        "direction": "CE (Bullish)",
        "suggested_strike": "NIFTY 25950 CE",
        "entry_spot": 25965.0,
        "stop_loss_spot": 25940.0,
        "target_1_spot": 26002.5,
        "target_2_spot": 26027.5,
        "risk_points": 25.0,
        "conditions_met": [
            "15m Trend Bullish (EMA9 > EMA21 & RSI > 52)",
            "5m Price above VWAP & EMA9 > EMA21",
            "5m Breakout above 25958.0",
            "Healthy Momentum (RSI 61.5)"
        ],
        "market_snapshot": {
            "spot_price": 25965.0,
            "pdh": 26077.15,
            "pdl": 25864.35,
            "5m": {"ema9": 25950.2, "ema21": 25938.4, "rsi14": 61.5, "vwap": 25941.0},
            "15m": {"ema9": 25945.0, "ema21": 25930.1, "rsi14": 58.2}
        }
    }

    print("Sending sample setup to Gemini AI for validation...")
    verdict = validate_setup_with_ai(sample_setup)
    print(json.dumps(verdict, indent=2))