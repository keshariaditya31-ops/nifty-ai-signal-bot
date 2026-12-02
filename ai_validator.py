import os
import json
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

api_key = os.getenv("GEMINI_API_KEY")

SYSTEM_PROMPT = """
You are a strict, disciplined intraday NIFTY options scalping analyst acting as a second-opinion risk filter.
You will receive a JSON object containing a potential trade setup detected by a rule-based Python engine.

STRICT RULES:
1. NEVER invent or assume missing prices, volume, or indicators. Rely ONLY on the provided JSON data.
2. Evaluate the setup according to its `setup_type`:
   - For Trend Continuation Breakout/Breakdown: verify 15m and 5m alignment and healthy RSI momentum.
   - For 5m Momentum Breakout/Breakdown Scalp: verify strong 5m EMA9/EMA21 momentum and room to move before PDH/PDL.
   - For Support Bounce / Resistance Rejection Reversal Scalp: allow counter-15m reversals ONLY if 5m price action rejects swing support/resistance cleanly and RSI is not already exhausted.
3. Reject if buying right below PDH resistance, selling right above PDL support, or chasing overextended RSI (>74 for CE, <26 for PE).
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
            "risk_warning": "Check API key configuration.",
        }

    client = genai.Client(api_key=api_key)

    try:
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=f"Evaluate this NIFTY intraday setup and return JSON only:\n{json.dumps(setup_data, indent=2)}",
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.0,
                response_mime_type="application/json",
            ),
        )

        raw_text = (response.text or "").strip()
        parsed = json.loads(raw_text)

        if not isinstance(parsed, dict):
            raise ValueError("AI response is not a JSON object")

        decision = str(parsed.get("decision", "REJECT")).strip().upper()
        if decision not in {"PASS", "REJECT"}:
            decision = "REJECT"

        confidence = str(parsed.get("confidence", "LOW")).strip().upper()
        if confidence not in {"HIGH", "MEDIUM", "LOW"}:
            confidence = "LOW"

        reasoning = str(parsed.get("reasoning", "")).strip() or "No reasoning provided by AI."
        risk_warning = str(parsed.get("risk_warning", "")).strip() or "Follow strict spot SL."

        return {
            "decision": decision,
            "confidence": confidence,
            "reasoning": reasoning,
            "risk_warning": risk_warning,
        }

    except Exception as e:
        return {
            "decision": "REJECT",
            "confidence": "LOW",
            "reasoning": f"Gemini validation error: {str(e)}",
            "risk_warning": "AI validation failed; defaulting to NO TRADE.",
        }


if __name__ == "__main__":
    sample_setup = {
        "status": "POTENTIAL_SETUP",
        "direction": "CE",
        "setup_type": "Support Bounce Reversal Scalp",
        "suggested_strike": "NIFTY 25900 CE",
        "entry_spot": 25965.0,
        "stop_loss_spot": 25945.0,
        "target_1_spot": 25990.0,
        "target_2_spot": 26005.0,
        "risk_points": 20.0,
        "conditions_met": [
            "Setup Type: Support Bounce Reversal Scalp",
            "5m Close (25965.0) > 5m EMA9 (25950.2) | 5m EMA21: 25938.4",
            "5m RSI: 54.5 | 15m RSI: 49.2 | VWAP: 25941.0",
        ],
        "market_snapshot": {
            "spot_price": 25965.0,
            "pdh": 26077.15,
            "pdl": 25864.35,
            "5m": {"ema9": 25950.2, "ema21": 25938.4, "rsi": 54.5, "vwap": 25941.0},
            "15m": {"ema9": 25945.0, "ema21": 25930.1, "rsi": 49.2},
        },
    }

    print("Sending sample setup to Gemini AI for validation...")
    verdict = validate_setup_with_ai(sample_setup)
    print(json.dumps(verdict, indent=2))