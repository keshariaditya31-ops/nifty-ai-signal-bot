import os
import json
import urllib.request
import urllib.error


GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-flash-latest",
    "gemini-1.5-flash",
]


def validate_signal_with_gemini(setup):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key or not setup or setup.get("status") != "POTENTIAL_SETUP":
        return {
            "decision": "REJECT",
            "strongest_for": "N/A",
            "strongest_against": "Missing API key or incomplete market data",
            "technical_reasons": [],
            "risk_warning": "Incomplete data — auto-rejected",
        }

    prompt = f"""
You are an institutional NIFTY Options Technical Trade Auditor.
Do NOT invent a new trade or recalculate the technical score. Audit the candidate setup below for weaknesses, chase risk, and room to target.

CANDIDATE SETUP:
{json.dumps(setup, indent=2)}

AUDIT RULES:
1. Return decision as strictly one of: "PASS", "REJECT", or "WAIT".
  - "PASS": Structure, momentum, and room to Target 1 are clean and entry is not overextended.
  - "WAIT": Setup is forming near a key level, but needs retest or next candle confirmation before entering.
  - "REJECT": Significant weakness, chasing extended move, poor room before PDH/PDL/S-R, or conflicting structure.
2. Identify the strongest reason FOR the trade, strongest reason AGAINST, 3 concise bullet reasons, and 1 specific Risk Warning (e.g., nearby resistance/support or volatility).

Respond ONLY in valid JSON with this exact schema:
{{
  "decision": "PASS",
  "strongest_for": "string",
  "strongest_against": "string",
  "technical_reasons": ["reason 1", "reason 2", "reason 3"],
  "risk_warning": "string"
}}
"""

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.15, "responseMimeType": "application/json"},
    }

    last_error = "Unknown error"
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            text = body["candidates"][0]["content"]["parts"][0]["text"]
            result = json.loads(text)
            decision = str(result.get("decision", "REJECT")).upper()
            if decision not in ("PASS", "REJECT", "WAIT"):
                decision = "REJECT"
            result["decision"] = decision
            return result
        except urllib.error.HTTPError as e:
            err_detail = ""
            try:
                err_detail = e.read().decode("utf-8")[:160]
            except Exception:
                pass
            last_error = f"HTTP {e.code} ({model}): {err_detail or e.reason}"
            if e.code in (404, 429, 503):
                continue
            break
        except Exception as e:
            last_error = f"{model}: {e}"
            continue

    return {
        "decision": "REJECT",
        "strongest_for": "N/A",
        "strongest_against": f"Gemini audit error: {last_error}",
        "technical_reasons": [],
        "risk_warning": "AI validation failed — auto-rejected for safety",
    }