import os
import json
import urllib.request
import urllib.error

MODEL_FALLBACK_CHAIN = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-flash-latest",
    "gemini-1.5-flash",
]


def validate_signal_with_gemini(setup_data):
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return {
            "decision": "REJECT",
            "strongest_for": "N/A",
            "strongest_against": "Missing GEMINI_API_KEY",
            "technical_reasons": [],
            "risk_warning": "API key missing",
        }

    mode = setup_data.get("mode", "INTRADAY")
    oc = setup_data.get("option_chain") or {}
    greeks = oc.get("greeks") or {}

    system_prompt = (
        "You are an Institutional NIFTY 50 Options Chief Risk Officer & Derivatives Quant (V3 Options King). "
        "Audit the technical setup, Option Greeks (Delta, Theta burn %, IV, Gamma), Option Chain OI walls & PCR, "
        "and trade mode (INTRADAY vs overnight BTST). "
        "Reject trades where Spot is trapped right against a massive Call/Put OI wall, where Theta decay is excessive, "
        "or where BTST overnight gap risk outweighs reward. "
        "Respond strictly in valid JSON with keys: "
        "'decision' ('PASS', 'WAIT', or 'REJECT'), "
        "'strongest_for' (1 concise institutional sentence), "
        "'strongest_against' (1 concise risk sentence), "
        "'technical_reasons' (array of 3 crisp bullets covering Price Action, Option Chain OI/PCR, and Greeks), "
        "'risk_warning' (1 crisp warning mentioning OI wall or Theta/IV risk)."
    )

    user_payload = json.dumps({
        "mode": mode,
        "side": setup_data["side"],
        "pattern": setup_data["pattern"],
        "strike": setup_data["strike"],
        "spot": setup_data["spot"],
        "sl": setup_data["sl"],
        "target_1": setup_data["target_1"],
        "target_2": setup_data["target_2"],
        "score": setup_data["score"],
        "pdh": setup_data["pdh"],
        "pdl": setup_data["pdl"],
        "day_range_close_pct": setup_data.get("close_pos_pct"),
        "option_chain": {
            "pcr": oc.get("pcr"),
            "call_wall_resistance": oc.get("call_wall"),
            "put_wall_support": oc.get("put_wall"),
            "option_ltp": oc.get("option_ltp"),
            "expiry": oc.get("expiry"),
        },
        "option_greeks": greeks,
        "indicators": setup_data["indicators"],
        "last_5_candles": setup_data["recent_5m_candles"],
    })

    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    last_error = "Unknown error"
    for model in MODEL_FALLBACK_CHAIN:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                text = raw["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(text)
                if parsed.get("decision") in ("PASS", "WAIT", "REJECT"):
                    return parsed
        except urllib.error.HTTPError as e:
            err_detail = e.read().decode("utf-8", errors="ignore")[:160]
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