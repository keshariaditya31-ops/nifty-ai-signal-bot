import math
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))
RISK_FREE_RATE = 0.065


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black_scholes_price_and_greeks(spot, strike, t_years, iv, option_type="CE", r=RISK_FREE_RATE):
    """Calculates theoretical option price, Delta, Gamma, Theta (per day), and Vega."""
    t = max(t_years, 1.0 / (365.0 * 24.0 * 60.0))
    sigma = max(iv, 0.05)

    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)

    if option_type.upper() == "CE":
        price = spot * _norm_cdf(d1) - strike * math.exp(-r * t) * _norm_cdf(d2)
        delta = _norm_cdf(d1)
        theta_annual = (
            -(spot * _norm_pdf(d1) * sigma) / (2.0 * math.sqrt(t))
            - r * strike * math.exp(-r * t) * _norm_cdf(d2)
        )
    else:
        price = strike * math.exp(-r * t) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
        theta_annual = (
            -(spot * _norm_pdf(d1) * sigma) / (2.0 * math.sqrt(t))
            + r * strike * math.exp(-r * t) * _norm_cdf(-d2)
        )

    gamma = _norm_pdf(d1) / (spot * sigma * math.sqrt(t))
    vega = (spot * _norm_pdf(d1) * math.sqrt(t)) / 100.0
    theta_daily = theta_annual / 365.0

    return {
        "theo_price": round(price, 2),
        "delta": round(delta, 3),
        "gamma": round(gamma, 5),
        "theta_daily": round(theta_daily, 2),
        "vega": round(vega, 2),
    }


def implied_volatility(market_price, spot, strike, t_years, option_type="CE", r=RISK_FREE_RATE):
    """Solves Implied Volatility (IV %) from live option LTP using bisection."""
    if market_price <= 0.5:
        return 14.0
    low, high = 0.03, 1.50
    for _ in range(40):
        mid = 0.5 * (low + high)
        est = black_scholes_price_and_greeks(spot, strike, t_years, mid, option_type, r)["theo_price"]
        if est < market_price:
            low = mid
        else:
            high = mid
    return round(0.5 * (low + high) * 100.0, 2)


def get_time_to_expiry_years(expiry_dt_ist):
    now_ist = datetime.now(IST)
    diff_sec = max((expiry_dt_ist - now_ist).total_seconds(), 300.0)
    return diff_sec / (365.0 * 24.0 * 3600.0)


def evaluate_option_greeks(spot, strike, ltp, expiry_dt_ist, option_type="CE", mode="INTRADAY"):
    """Full institutional Greeks audit for Intraday & BTST trades."""
    t_years = get_time_to_expiry_years(expiry_dt_ist)
    iv_pct = implied_volatility(ltp, spot, strike, t_years, option_type)
    greeks = black_scholes_price_and_greeks(spot, strike, t_years, iv_pct / 100.0, option_type)

    abs_delta = abs(greeks["delta"])
    theta_burn_pct = round((abs(greeks["theta_daily"]) / max(ltp, 1.0)) * 100.0, 2)

    warnings = []
    passed = True

    if mode == "INTRADAY":
        if abs_delta < 0.45:
            passed = False
            warnings.append(f"Low Delta ({abs_delta}) — OTM trap")
        if theta_burn_pct > 12.0:
            passed = False
            warnings.append(f"Extreme Theta Decay ({theta_burn_pct}%/day)")
        if iv_pct > 24.0:
            warnings.append(f"Elevated IV ({iv_pct}%) — risk of IV crush")
    elif mode == "BTST":
        if abs_delta < 0.62:
            passed = False
            warnings.append(f"BTST requires Deep ITM Delta >= 0.62 (got {abs_delta})")
        if theta_burn_pct > 7.5:
            passed = False
            warnings.append(f"Overnight Theta burn too high ({theta_burn_pct}%/day)")

    return {
        "passed": passed,
        "iv_pct": iv_pct,
        "delta": greeks["delta"],
        "gamma": greeks["gamma"],
        "theta_daily": greeks["theta_daily"],
        "vega": greeks["vega"],
        "theta_burn_pct": theta_burn_pct,
        "warnings": warnings,
    }