"""
options_core.py - Options analytics, Black-Scholes Greeks, Probability of Profit (PoP),
and "Should I Buy This Option?" decision modeling.
Designed to be 100% pickle-serializable for caching with Streamlit.
"""

import yfinance as yf
import pandas as pd
import numpy as np
from scipy.stats import norm
from datetime import datetime, date, timedelta

def generate_standard_expirations() -> list:
    """
    Generate realistic CBOE standard equity options expiration Fridays:
    - Weekly Fridays for the next 6 weeks
    - Monthly 3rd Fridays for the next 12 months
    """
    today = date.today()
    expirations = []
    
    # 1. Weekly Fridays for next 6 weeks
    days_to_friday = (4 - today.weekday()) % 7
    if days_to_friday == 0:  # If today is Friday, start next Friday
        days_to_friday = 7
    next_friday = today + timedelta(days=days_to_friday)
    
    for i in range(6):
        f = next_friday + timedelta(weeks=i)
        expirations.append(f.strftime('%Y-%m-%d'))
        
    # 2. Monthly third Fridays for next 12 months
    for m_offset in range(1, 13):
        year = today.year + (today.month + m_offset - 1) // 12
        month = (today.month + m_offset - 1) % 12 + 1
        first_day = date(year, month, 1)
        d_to_fri = (4 - first_day.weekday()) % 7
        first_fri = first_day + timedelta(days=d_to_fri)
        third_fri = first_fri + timedelta(weeks=2)
        s = third_fri.strftime('%Y-%m-%d')
        if s not in expirations:
            expirations.append(s)
            
    expirations.sort()
    return expirations

def get_available_expirations_detailed(symbol: str) -> dict:
    """
    Fetch available option expiration dates plus source indicator:
    'listed_chain' when real CBOE/Yahoo expiries were retrieved,
    or 'generated_tenors' when falling back to standard schedule.
    """
    try:
        ticker = yf.Ticker(symbol.strip().upper())
        opts = ticker.options
        if opts and len(opts) > 0:
            today_str = date.today().strftime('%Y-%m-%d')
            future_opts = [e for e in opts if e >= today_str]
            if len(future_opts) > 0:
                return {"expirations": list(future_opts), "source": "listed_chain"}
    except Exception:
        pass
    return {"expirations": generate_standard_expirations(), "source": "generated_tenors"}


def get_available_expirations(symbol: str) -> list:
    """
    Fetch list of available option expiration date strings (YYYY-MM-DD) for a ticker.
    Gracefully falls back to the standard CBOE market expiration schedule if market API is throttled.
    """
    return get_available_expirations_detailed(symbol)["expirations"]

def get_option_chain_data(symbol: str, expiration_date: str) -> dict:
    """
    Fetch calls and puts option chain for a given expiration date.
    Returns clean dictionaries and lists without any unpicklable objects.
    """
    try:
        ticker = yf.Ticker(symbol.strip().upper())
        chain = ticker.option_chain(expiration_date)
        
        calls_df = chain.calls.copy() if chain.calls is not None else pd.DataFrame()
        puts_df = chain.puts.copy() if chain.puts is not None else pd.DataFrame()
        
        # Standardize columns
        cols = ['strike', 'bid', 'ask', 'lastPrice', 'impliedVolatility', 'volume', 'openInterest', 'inTheMoney']
        
        calls_clean = []
        if not calls_df.empty:
            for _, row in calls_df.iterrows():
                calls_clean.append({
                    "strike": float(row.get("strike", 0)),
                    "bid": float(row.get("bid", 0) or 0),
                    "ask": float(row.get("ask", 0) or 0),
                    "lastPrice": float(row.get("lastPrice", 0) or 0),
                    "iv": float(row.get("impliedVolatility", 0) or 0),
                    "volume": int(row.get("volume", 0) or 0) if pd.notna(row.get("volume")) else 0,
                    "oi": int(row.get("openInterest", 0) or 0) if pd.notna(row.get("openInterest")) else 0,
                    "itm": bool(row.get("inTheMoney", False))
                })
                
        puts_clean = []
        if not puts_df.empty:
            for _, row in puts_df.iterrows():
                puts_clean.append({
                    "strike": float(row.get("strike", 0)),
                    "bid": float(row.get("bid", 0) or 0),
                    "ask": float(row.get("ask", 0) or 0),
                    "lastPrice": float(row.get("lastPrice", 0) or 0),
                    "iv": float(row.get("impliedVolatility", 0) or 0),
                    "volume": int(row.get("volume", 0) or 0) if pd.notna(row.get("volume")) else 0,
                    "oi": int(row.get("openInterest", 0) or 0) if pd.notna(row.get("openInterest")) else 0,
                    "itm": bool(row.get("inTheMoney", False))
                })
                
        all_strikes = sorted(list(set([c["strike"] for c in calls_clean] + [p["strike"] for p in puts_clean])))
        
        return {
            "symbol": symbol.upper(),
            "expiration": expiration_date,
            "calls": calls_clean,
            "puts": puts_clean,
            "strikes": all_strikes,
            "has_data": len(all_strikes) > 0
        }
    except Exception as e:
        return {
            "symbol": symbol.upper(),
            "expiration": expiration_date,
            "calls": [],
            "puts": [],
            "strikes": [],
            "has_data": False,
            "error": str(e)
        }

def black_scholes_pricing(S: float, K: float, T: float, r: float, sigma: float, option_type: str = 'call') -> dict:
    """
    Calculate theoretical option price and Greeks using the Black-Scholes-Merton model.
    """
    option_type = option_type.lower()
    if T <= 0.0001:
        # At expiration
        if option_type == 'call':
            val = max(0.0, S - K)
            delta = 1.0 if S > K else 0.0
        else:
            val = max(0.0, K - S)
            delta = -1.0 if S < K else 0.0
        return {
            "price": val,
            "delta": delta,
            "gamma": 0.0,
            "theta": 0.0,
            "vega": 0.0,
            "rho": 0.0
        }

    sigma = max(0.05, min(3.0, sigma)) # Clamp reasonable IV
    d1 = (np.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
    d2 = d1 - sigma * np.sqrt(T)

    if option_type == 'call':
        price = S * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2)
        delta = float(norm.cdf(d1))
        # Daily theta ($ / calendar day)
        theta = float((- (S * norm.pdf(d1) * sigma) / (2 * np.sqrt(T)) - r * K * np.exp(-r * T) * norm.cdf(d2)) / 365.0)
        rho = float((K * T * np.exp(-r * T) * norm.cdf(d2)) / 100.0)
    else:
        price = K * np.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)
        delta = float(norm.cdf(d1) - 1.0)
        theta = float((- (S * norm.pdf(d1) * sigma) / (2 * np.sqrt(T)) + r * K * np.exp(-r * T) * norm.cdf(-d2)) / 365.0)
        rho = float((-K * T * np.exp(-r * T) * norm.cdf(-d2)) / 100.0)

    gamma = float(norm.pdf(d1) / (S * sigma * np.sqrt(T)))
    vega = float((S * norm.pdf(d1) * np.sqrt(T)) / 100.0) # $ change per 1% change in IV

    return {
        "price": max(0.0, float(price)),
        "delta": delta,
        "gamma": gamma,
        "theta": theta,
        "vega": vega,
        "rho": rho
    }


def compute_options_chain_summary(
    symbol: str,
    current_price: float,
    expiration_date: str,
    realized_vol_30d_pct: float = None,
    chain: dict = None,
) -> dict:
    """
    Path A Chain Summary computed from real listed option chain quotes:
    ATM Greeks (delta, gamma, theta, vega, rho), ATM IV, Expected Move (ATM straddle mid / fallback IV*sqrt(T)),
    Max Pain, Put/Call Ratio (volume & OI), Dealer GEX (usd_per_1pct_move, calls positive / puts negative),
    and chain-level Buy/Sell Premium verdict vs 30-day realized volatility.
    IV Rank & IV Percentile remain None because Yahoo Finance does not provide a 1-year historical IV series.
    """
    symbol_u = symbol.strip().upper()
    if chain is None:
        chain = get_option_chain_data(symbol_u, expiration_date)

    today_d = date.today()
    try:
        exp_dt = datetime.strptime(expiration_date, "%Y-%m-%d").date()
        dte = max(0, (exp_dt - today_d).days)
    except Exception:
        dte = 0
    T = max(dte, 0.25) / 365.0
    r = 0.045

    calls = chain.get("calls") or []
    puts = chain.get("puts") or []
    strikes = chain.get("strikes") or []

    if not strikes or (not calls and not puts) or current_price <= 0:
        return {
            "ticker": symbol_u,
            "underlying_price": round(float(current_price), 2) if current_price else None,
            "expiry": expiration_date,
            "days_to_expiry": dte,
            "available": False,
            "unavailable_reason": "no_listed_option_chain_data",
            "implied_volatility_pct": None,
            "iv_rank_pct": None,
            "iv_percentile_pct": None,
            "expected_move": None,
            "max_pain": None,
            "put_call_ratio": None,
            "gex": None,
            "atm_greeks": None,
            "verdict": None,
            "verdict_label": None,
            "verdict_rationale": [],
        }

    call_by_k = {c["strike"]: c for c in calls}
    put_by_k = {p["strike"]: p for p in puts}

    # ATM Strike
    atm_strike = min(strikes, key=lambda k: abs(k - current_price))
    atm_call = call_by_k.get(atm_strike)
    atm_put = put_by_k.get(atm_strike)

    iv_samples = []
    if atm_call and atm_call.get("iv", 0) > 0.05:
        iv_samples.append(atm_call["iv"])
    if atm_put and atm_put.get("iv", 0) > 0.05:
        iv_samples.append(atm_put["iv"])
    atm_iv = float(np.mean(iv_samples)) if iv_samples else 0.28
    atm_iv_pct = round(atm_iv * 100.0, 2)

    call_iv = atm_call["iv"] if (atm_call and atm_call.get("iv", 0) > 0.05) else atm_iv
    put_iv = atm_put["iv"] if (atm_put and atm_put.get("iv", 0) > 0.05) else atm_iv
    bs_call = black_scholes_pricing(current_price, atm_strike, T, r, call_iv, "call")
    bs_put = black_scholes_pricing(current_price, atm_strike, T, r, put_iv, "put")

    def _round_greeks(g: dict) -> dict:
        return {
            "delta": round(g["delta"], 4),
            "gamma": round(g["gamma"], 4),
            "theta": round(g["theta"], 4),
            "vega": round(g["vega"], 4),
            "rho": round(g["rho"], 4),
        }

    # Expected Move: ATM straddle mid-price, fallback to sigma * sqrt(T)
    def _mid_or_last(opt: dict) -> float:
        if not opt:
            return 0.0
        b = float(opt.get("bid") or 0)
        a = float(opt.get("ask") or 0)
        if b > 0 and a > 0:
            return (b + a) / 2.0
        return float(opt.get("lastPrice") or 0)

    straddle_mid = _mid_or_last(atm_call) + _mid_or_last(atm_put)
    if straddle_mid > 0:
        exp_move_amt = straddle_mid
        exp_move_method = "atm_straddle_mid"
    else:
        exp_move_amt = current_price * atm_iv * np.sqrt(T)
        exp_move_method = "iv_sqrt_t"

    exp_move_pct = (exp_move_amt / current_price) * 100.0
    expected_move = {
        "amount": round(exp_move_amt, 2),
        "pct": round(exp_move_pct, 2),
        "low": round(max(0.0, current_price - exp_move_amt), 2),
        "high": round(current_price + exp_move_amt, 2),
        "method": exp_move_method,
    }

    # Put / Call Ratio
    total_call_vol = sum(int(c.get("volume") or 0) for c in calls)
    total_put_vol = sum(int(p.get("volume") or 0) for p in puts)
    total_call_oi = sum(int(c.get("oi") or 0) for c in calls)
    total_put_oi = sum(int(p.get("oi") or 0) for p in puts)

    put_call_ratio = {
        "volume": round(total_put_vol / total_call_vol, 2) if total_call_vol > 0 else None,
        "open_interest": round(total_put_oi / total_call_oi, 2) if total_call_oi > 0 else None,
    }

    # Max Pain (strike minimizing total intrinsic payout to option holders)
    max_pain_strike = None
    if (total_call_oi + total_put_oi) > 0:
        best_payout = None
        for settle_k in strikes:
            payout = 0.0
            for c in calls:
                oi = int(c.get("oi") or 0)
                if oi > 0 and settle_k > c["strike"]:
                    payout += (settle_k - c["strike"]) * oi * 100.0
            for p in puts:
                oi = int(p.get("oi") or 0)
                if oi > 0 and p["strike"] > settle_k:
                    payout += (p["strike"] - settle_k) * oi * 100.0
            if best_payout is None or payout < best_payout:
                best_payout = payout
                max_pain_strike = round(float(settle_k), 2)

    # Dealer GEX (usd_per_1pct_move): calls positive, puts negative
    # GEX_k = (call_gamma * call_oi - put_gamma * put_oi) * 100 * S^2 * 0.01
    net_gex = 0.0
    call_wall_strike = None
    call_wall_gex = -1.0
    put_wall_strike = None
    put_wall_gex = -1.0
    gex_by_strike = []

    for k in strikes:
        c = call_by_k.get(k)
        p = put_by_k.get(k)
        c_oi = int(c.get("oi") or 0) if c else 0
        p_oi = int(p.get("oi") or 0) if p else 0
        c_sigma = float(c["iv"]) if (c and c.get("iv", 0) > 0.01) else atm_iv
        p_sigma = float(p["iv"]) if (p and p.get("iv", 0) > 0.01) else atm_iv
        c_g = black_scholes_pricing(current_price, k, T, r, c_sigma, "call")["gamma"] * c_oi * 100.0 * (current_price ** 2) * 0.01 if c_oi > 0 else 0.0
        p_g = black_scholes_pricing(current_price, k, T, r, p_sigma, "put")["gamma"] * p_oi * 100.0 * (current_price ** 2) * 0.01 if p_oi > 0 else 0.0
        net_k = c_g - p_g
        net_gex += net_k
        gex_by_strike.append((float(k), net_k))
        if c_g > call_wall_gex and c_oi > 0:
            call_wall_gex = c_g
            call_wall_strike = round(float(k), 2)
        if p_g > put_wall_gex and p_oi > 0:
            put_wall_gex = p_g
            put_wall_strike = round(float(k), 2)

    # Approximate GEX flip level where cumulative net GEX changes sign near spot
    flip_level = None
    cum = 0.0
    prev_k, prev_cum = None, None
    for k, val in sorted(gex_by_strike, key=lambda x: x[0]):
        cum += val
        if prev_cum is not None and ((prev_cum < 0 <= cum) or (prev_cum > 0 >= cum)):
            if flip_level is None or abs(k - current_price) < abs(flip_level - current_price):
                flip_level = round((prev_k + k) / 2.0, 2)
        prev_k, prev_cum = k, cum

    gex_regime = "positive" if net_gex > 0 else ("negative" if net_gex < 0 else "neutral")
    gex = {
        "net": round(net_gex, 2),
        "unit": "usd_per_1pct_move",
        "regime": gex_regime,
        "flip_level": flip_level,
        "largest_call_wall": call_wall_strike,
        "largest_put_wall": put_wall_strike,
    }

    # Chain-level Buy/Sell Premium verdict vs 30d Realized Volatility
    verdict_rationale = []
    if realized_vol_30d_pct and realized_vol_30d_pct > 0:
        ratio = atm_iv_pct / realized_vol_30d_pct
        if ratio >= 1.15:
            verdict = "sell_premium"
            verdict_label = "Sell Premium"
            verdict_rationale.append(f"ATM IV ({atm_iv_pct:.1f}%) trades {((ratio - 1)*100):.0f}% rich vs 30d realized volatility ({realized_vol_30d_pct:.1f}%).")
        elif ratio <= 0.85:
            verdict = "buy_premium"
            verdict_label = "Buy Premium"
            verdict_rationale.append(f"ATM IV ({atm_iv_pct:.1f}%) trades {((1 - ratio)*100):.0f}% cheap vs 30d realized volatility ({realized_vol_30d_pct:.1f}%).")
        else:
            verdict = "neutral"
            verdict_label = "Neutral"
            verdict_rationale.append(f"ATM IV ({atm_iv_pct:.1f}%) is roughly in line with 30d realized volatility ({realized_vol_30d_pct:.1f}%).")
    else:
        verdict = "neutral"
        verdict_label = "Neutral"
        verdict_rationale.append(f"ATM IV is {atm_iv_pct:.1f}%; 30d realized volatility benchmark unavailable.")

    if max_pain_strike is not None:
        dist_pct = ((max_pain_strike - current_price) / current_price) * 100.0
        verdict_rationale.append(f"Max pain sits at ${max_pain_strike:.2f} ({dist_pct:+.1f}% vs spot) for {expiration_date}.")

    return {
        "ticker": symbol_u,
        "underlying_price": round(float(current_price), 2),
        "expiry": expiration_date,
        "days_to_expiry": dte,
        "available": True,
        "unavailable_reason": None,
        "implied_volatility_pct": atm_iv_pct,
        "iv_rank_pct": None,
        "iv_percentile_pct": None,
        "expected_move": expected_move,
        "max_pain": max_pain_strike,
        "put_call_ratio": put_call_ratio,
        "gex": gex,
        "atm_greeks": {
            "strike": round(float(atm_strike), 2),
            "call": _round_greeks(bs_call),
            "put": _round_greeks(bs_put),
        },
        "verdict": verdict,
        "verdict_label": verdict_label,
        "verdict_rationale": verdict_rationale,
    }

def analyze_option_trade(
    symbol: str,
    current_price: float,
    option_type: str,
    strike: float,
    bid_amount: float,
    expiration_date_str: str,
    num_contracts: int = 1,
    custom_iv: float = None,
    outlook: dict = None
) -> dict:
    """
    Comprehensive evaluation of an option purchase:
    - Breakeven price and % move required
    - Total cost and max profit / max loss
    - Greeks and daily theta burn
    - Probability of Profit (PoP)
    - "Should I Buy This Option?" Verdict (Favorable / Speculative / Unfavorable) with rationale
    - Full P&L matrix and curve across stock prices at expiration, today, and halfway
    """
    option_type = option_type.lower()
    contracts = max(1, int(num_contracts))
    shares_controlled = contracts * 100
    
    # Cost and Risk
    cost_per_share = float(bid_amount)
    total_investment = cost_per_share * shares_controlled
    max_loss = total_investment
    max_loss_pct = -100.0

    # Expiration date & DTE
    try:
        exp_dt = datetime.strptime(expiration_date_str, "%Y-%m-%d").date()
    except Exception:
        exp_dt = date.today()
        
    today = date.today()
    dte = max(0, (exp_dt - today).days)
    T = max(dte, 0.25) / 365.0
    r = 0.045 # Current risk-free treasury rate ~4.5%

    # Default IV if none passed
    sigma = custom_iv if (custom_iv and custom_iv > 0.01) else 0.28

    # Breakeven & Directional Move
    if option_type == 'call':
        breakeven_price = strike + cost_per_share
        move_req_dollar = breakeven_price - current_price
        move_req_pct = ((breakeven_price - current_price) / current_price) * 100.0
        max_profit = float('inf')
        max_profit_str = "Unlimited"
        max_profit_pct_str = "Unlimited"
        
        # Probability of Profit: P(S_T > Breakeven)
        d2_be = (np.log(current_price / breakeven_price) + (r - 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
        pop = float(norm.cdf(d2_be) * 100.0)
    else:
        breakeven_price = max(0.0, strike - cost_per_share)
        move_req_dollar = current_price - breakeven_price
        move_req_pct = ((current_price - breakeven_price) / current_price) * 100.0
        max_profit = (strike - cost_per_share) * shares_controlled
        max_profit_str = f"${max_profit:,.2f}"
        max_profit_pct = ((strike - cost_per_share) / cost_per_share) * 100.0 if cost_per_share > 0 else 0
        max_profit_pct_str = f"{max_profit_pct:+.1f}%"
        
        # Probability of Profit: P(S_T < Breakeven)
        d2_be = (np.log(current_price / breakeven_price) + (r - 0.5 * sigma ** 2) * T) / (sigma * np.sqrt(T))
        pop = float((1.0 - norm.cdf(d2_be)) * 100.0)

    # Black-Scholes Greeks
    bs_now = black_scholes_pricing(current_price, strike, T, r, sigma, option_type)
    daily_theta_per_share = bs_now["theta"]
    daily_theta_total = daily_theta_per_share * shares_controlled

    # Expected Move over DTE: sigma * sqrt(T)
    expected_move_pct = sigma * np.sqrt(T) * 100.0
    expected_move_dollar = current_price * (expected_move_pct / 100.0)

    # ------------------ DELTA TROUNCES THETA ENGINE ------------------
    abs_delta = abs(bs_now["delta"])
    abs_theta_daily = abs(daily_theta_per_share)
    daily_hurdle_dollar = (abs_theta_daily / abs_delta) if abs_delta > 1e-4 else 0.0
    daily_hurdle_pct = (daily_hurdle_dollar / current_price) * 100.0 if current_price > 0 else 0.0
    
    delta_gain_per_point = abs_delta * shares_controlled
    daily_theta_cost = abs(daily_theta_total)
    trounce_ratio = (delta_gain_per_point / daily_theta_cost) if daily_theta_cost > 1e-4 else 1.0
    
    # Day-by-Day Progression Simulation (from Day 0 to Expiration)
    sim_days_count = max(1, min(dte, 45))
    sim_days = list(range(0, sim_days_count + 1))
    
    sim_theta_only = []    # Stock flat (pure Theta decay)
    sim_move_05pct = []    # Stock moves +0.5%/day in favorable direction
    sim_move_1pct = []     # Stock moves +1.0%/day in favorable direction
    sim_move_2pct = []     # Stock moves +2.0%/day in favorable direction
    delta_theta_daily_series = []
    
    direction_sign = 1.0 if option_type == 'call' else -1.0
    crossover_day = None
    
    for t in sim_days:
        rem_dte = max(0.001, dte - t)
        rem_T = rem_dte / 365.0
        
        # Path 0: Flat stock (pure Theta decay)
        bs_flat = black_scholes_pricing(current_price, strike, rem_T, r, sigma, option_type)
        pnl_flat = (bs_flat["price"] - cost_per_share) * shares_controlled
        sim_theta_only.append(round(pnl_flat, 2))
        delta_theta_daily_series.append({
            "day": t,
            "date": (today + timedelta(days=t)).strftime("%Y-%m-%d"),
            "delta_usd_per_1_move": round(abs(bs_flat["delta"]) * shares_controlled, 2),
            "theta_usd_per_day": round(bs_flat["theta"] * shares_controlled, 2),
        })
        
        # Path 1: Moderate move (+0.5%/day)
        p_05 = current_price * (1.0 + direction_sign * 0.005 * t)
        bs_05 = black_scholes_pricing(p_05, strike, rem_T, r, sigma, option_type)
        pnl_05 = (bs_05["price"] - cost_per_share) * shares_controlled
        sim_move_05pct.append(round(pnl_05, 2))
        
        # Path 2: Strong move (+1.0%/day)
        p_1 = current_price * (1.0 + direction_sign * 0.01 * t)
        bs_1 = black_scholes_pricing(p_1, strike, rem_T, r, sigma, option_type)
        pnl_1 = (bs_1["price"] - cost_per_share) * shares_controlled
        sim_move_1pct.append(round(pnl_1, 2))
        if crossover_day is None and pnl_1 > 0 and t > 0:
            crossover_day = t
            
        # Path 3: Aggressive move (+2.0%/day)
        p_2 = current_price * (1.0 + direction_sign * 0.02 * t)
        bs_2 = black_scholes_pricing(p_2, strike, rem_T, r, sigma, option_type)
        pnl_2 = (bs_2["price"] - cost_per_share) * shares_controlled
        sim_move_2pct.append(round(pnl_2, 2))

    delta_vs_theta = {
        "daily_hurdle_dollar": round(daily_hurdle_dollar, 2),
        "daily_hurdle_pct": round(daily_hurdle_pct, 2),
        "delta_gain_per_point": round(delta_gain_per_point, 2),
        "daily_theta_burn": round(daily_theta_cost, 2),
        "trounce_ratio": round(trounce_ratio, 1),
        "crossover_day_at_1pct": crossover_day if crossover_day is not None else "N/A",
        "sim_days": [f"Day {d}" for d in sim_days],
        "sim_theta_only": sim_theta_only,
        "sim_move_05pct": sim_move_05pct,
        "sim_move_1pct": sim_move_1pct,
        "sim_move_2pct": sim_move_2pct,
        "takeaway": (
            f"Stock must move at least {'+' if option_type == 'call' else '-'}${daily_hurdle_dollar:.2f}/day "
            f"({daily_hurdle_pct:.2f}%/day) for Delta gains to trounce daily Theta erosion. "
            f"Every $1.00 move yields ${delta_gain_per_point:.2f} in Delta profit, neutralizing {trounce_ratio:.1f} days of Theta decay."
        )
    }

    # ------------------ "SHOULD I BUY THIS OPTION?" DECISION ENGINE ------------------
    score = 0
    rationales = []
    warnings = []
    decision_factors = []
    friction_warnings = []

    # 1. Alignment with 2-week outlook
    stock_verdict = outlook.get("verdict", "Neutral") if outlook else "Neutral"
    if option_type == 'call':
        if "Bullish" in stock_verdict:
            score += 35
            msg = f"✅ Directional alignment: Call option aligns with the stock's {stock_verdict} outlook."
            rationales.append(msg)
            decision_factors.append({"code": "trend_alignment", "title": "Trend alignment", "assessment": "positive", "detail": msg, "points": 35})
        elif "Bearish" in stock_verdict:
            score -= 40
            msg = f"⚠️ Trend Conflict: You are buying a Call, but the stock's 2-week outlook is {stock_verdict}."
            warnings.append(msg)
            decision_factors.append({"code": "trend_alignment", "title": "Trend alignment", "assessment": "negative", "detail": msg, "points": -40})
            friction_warnings.append({"code": "trend_conflict", "severity": "high", "message": msg})
        else:
            score += 5
            msg = f"ℹ️ Stock outlook is Neutral ({stock_verdict}), requiring strong catalyst for Call upside."
            rationales.append(msg)
            decision_factors.append({"code": "trend_alignment", "title": "Trend alignment", "assessment": "neutral", "detail": msg, "points": 5})
    else: # put
        if "Bearish" in stock_verdict:
            score += 35
            msg = f"✅ Directional alignment: Put option aligns with the stock's {stock_verdict} outlook."
            rationales.append(msg)
            decision_factors.append({"code": "trend_alignment", "title": "Trend alignment", "assessment": "positive", "detail": msg, "points": 35})
        elif "Bullish" in stock_verdict:
            score -= 40
            msg = f"⚠️ Trend Conflict: You are buying a Put, but the stock's 2-week outlook is {stock_verdict}."
            warnings.append(msg)
            decision_factors.append({"code": "trend_alignment", "title": "Trend alignment", "assessment": "negative", "detail": msg, "points": -40})
            friction_warnings.append({"code": "trend_conflict", "severity": "high", "message": msg})
        else:
            score += 5
            msg = f"ℹ️ Stock outlook is Neutral ({stock_verdict}), requiring significant downside catalyst for Put."
            rationales.append(msg)
            decision_factors.append({"code": "trend_alignment", "title": "Trend alignment", "assessment": "neutral", "detail": msg, "points": 5})

    # 2. Probability of Profit (PoP)
    if pop >= 48:
        score += 30
        msg = f"✅ High statistical probability of profit ({pop:.1f}% chance of exceeding breakeven)."
        rationales.append(msg)
        decision_factors.append({"code": "probability_of_profit", "title": "Probability of profit", "assessment": "positive", "detail": msg, "points": 30})
    elif pop >= 35:
        score += 15
        msg = f"⚖️ Moderate probability of profit ({pop:.1f}%). Requires reasonable follow-through."
        rationales.append(msg)
        decision_factors.append({"code": "probability_of_profit", "title": "Probability of profit", "assessment": "neutral", "detail": msg, "points": 15})
    elif pop >= 20:
        score -= 10
        msg = f"⚠️ Low probability of profit ({pop:.1f}%). Low odds of reaching breakeven (${breakeven_price:.2f})."
        warnings.append(msg)
        decision_factors.append({"code": "probability_of_profit", "title": "Probability of profit", "assessment": "warning", "detail": msg, "points": -10})
        friction_warnings.append({"code": "low_probability_of_profit", "severity": "medium", "message": msg})
    else:
        score -= 30
        msg = f"🚨 Very low probability of profit ({pop:.1f}%). Functioning like an out-of-the-money lottery ticket."
        warnings.append(msg)
        decision_factors.append({"code": "probability_of_profit", "title": "Probability of profit", "assessment": "negative", "detail": msg, "points": -30})
        friction_warnings.append({"code": "very_low_probability_of_profit", "severity": "high", "message": msg})

    # 3. Required Move vs Expected Market Move
    if move_req_pct <= expected_move_pct * 0.75:
        score += 20
        msg = f"✅ Realistic breakeven hurdle: Needs a {move_req_pct:+.1f}% move, well within the expected {expected_move_pct:.1f}% market swing."
        rationales.append(msg)
        decision_factors.append({"code": "breakeven_hurdle", "title": "Breakeven hurdle vs expected swing", "assessment": "positive", "detail": msg, "points": 20})
    elif move_req_pct <= expected_move_pct * 1.3:
        score += 5
        msg = f"⚖️ Achievable breakeven hurdle: Needs a {move_req_pct:+.1f}% move vs expected {expected_move_pct:.1f}% swing."
        rationales.append(msg)
        decision_factors.append({"code": "breakeven_hurdle", "title": "Breakeven hurdle vs expected swing", "assessment": "neutral", "detail": msg, "points": 5})
    else:
        score -= 25
        msg = f"⚠️ High hurdle: Requires {move_req_pct:+.1f}% move to break even, exceeding the expected {expected_move_pct:.1f}% market move."
        warnings.append(msg)
        decision_factors.append({"code": "breakeven_hurdle", "title": "Breakeven hurdle vs expected swing", "assessment": "negative", "detail": msg, "points": -25})
        friction_warnings.append({"code": "high_breakeven_hurdle", "severity": "medium", "message": msg})

    # 4. Theta Decay & Days to Expiration
    if dte <= 2:
        score -= 30
        msg = f"🚨 Extreme Theta risk: Only {dte} days to expiration. Daily time decay will aggressively destroy option value."
        warnings.append(msg)
        decision_factors.append({"code": "theta_decay", "title": "Theta decay & time runway", "assessment": "negative", "detail": msg, "points": -30})
        friction_warnings.append({"code": "extreme_theta_risk", "severity": "high", "message": msg})
    elif dte <= 7:
        score -= 15
        msg = f"⚠️ High Theta decay: {dte} DTE. Position loses approximately ${abs(daily_theta_total):.2f}/day in time decay."
        warnings.append(msg)
        decision_factors.append({"code": "theta_decay", "title": "Theta decay & time runway", "assessment": "warning", "detail": msg, "points": -15})
        friction_warnings.append({"code": "high_theta_decay", "severity": "medium", "message": msg})
    elif dte >= 21:
        score += 15
        msg = f"✅ Ample runway: {dte} DTE gives the underlying stock sufficient time to move without rapid theta burn."
        rationales.append(msg)
        decision_factors.append({"code": "theta_decay", "title": "Theta decay & time runway", "assessment": "positive", "detail": msg, "points": 15})
    else:
        msg = f"ℹ️ Manageable DTE ({dte} days), with daily theta erosion of approximately ${abs(daily_theta_total):.2f}/day."
        rationales.append(msg)
        decision_factors.append({"code": "theta_decay", "title": "Theta decay & time runway", "assessment": "neutral", "detail": msg, "points": 0})

    # Score Verdict
    score = max(-100, min(100, score))
    if score >= 40:
        verdict = "FAVORABLE (Consider Buying)"
        verdict_icon = "🟢"
        verdict_color = "#059669"
        summary_text = "Favorable technical and statistical setup. The option aligns with current market momentum with reasonable odds of reaching breakeven."
    elif score >= 0:
        verdict = "SPECULATIVE (Proceed with Caution)"
        verdict_icon = "🟡"
        verdict_color = "#D97706"
        summary_text = "Mixed setup. Potential reward exists, but hurdle to profitability or theta decay presents elevated risk. Keep position size small."
    else:
        verdict = "UNFAVORABLE (High Risk / Avoid)"
        verdict_icon = "🔴"
        verdict_color = "#DC2626"
        summary_text = "Unfavorable risk/reward profile. Trend contradiction, low probability of profit, or extreme time decay make buying this option high-risk."

    # ------------------ P&L SCENARIOS TABLE ------------------
    pct_steps = [-20, -15, -10, -5, 0, 5, 10, 15, 20]
    # Add breakeven step if not already close
    scenarios = []
    prices_to_test = [current_price * (1 + p / 100.0) for p in pct_steps]
    prices_to_test.append(breakeven_price)
    prices_to_test.append(strike)
    prices_to_test = sorted(list(set([round(p, 2) for p in prices_to_test])))

    for p in prices_to_test:
        stock_chg_pct = ((p - current_price) / current_price) * 100.0
        
        # Value at expiration
        if option_type == 'call':
            val_at_exp = max(0.0, p - strike)
        else:
            val_at_exp = max(0.0, strike - p)
            
        pnl_exp_dollar = (val_at_exp - cost_per_share) * shares_controlled
        roi_exp_pct = (pnl_exp_dollar / total_investment) * 100.0 if total_investment > 0 else 0
        
        # Value today (T)
        bs_today = black_scholes_pricing(p, strike, T, r, sigma, option_type)
        pnl_today_dollar = (bs_today["price"] - cost_per_share) * shares_controlled
        roi_today_pct = (pnl_today_dollar / total_investment) * 100.0 if total_investment > 0 else 0
        
        is_be = abs(p - breakeven_price) < 0.05
        is_curr = abs(p - current_price) < 0.05
        
        label = ""
        if is_be:
            label = "Breakeven"
        elif is_curr:
            label = "Current Price"
        elif p == strike:
            label = "Strike Price"

        scenarios.append({
            "stock_price": p,
            "stock_change_pct": stock_chg_pct,
            "option_val_exp": val_at_exp,
            "pnl_exp_dollar": pnl_exp_dollar,
            "roi_exp_pct": roi_exp_pct,
            "pnl_today_dollar": pnl_today_dollar,
            "roi_today_pct": roi_today_pct,
            "label": label
        })

    # ------------------ P&L CURVE DATA (PLOTLY) ------------------
    p_min = max(1.0, current_price * 0.70)
    p_max = current_price * 1.30
    curve_prices = np.linspace(p_min, p_max, 100)
    
    curve_pnl_exp = []
    curve_pnl_halfway = []
    curve_pnl_today = []
    
    half_T = T * 0.5
    for p in curve_prices:
        # At expiration
        if option_type == 'call':
            v_exp = max(0.0, p - strike)
        else:
            v_exp = max(0.0, strike - p)
        curve_pnl_exp.append((v_exp - cost_per_share) * shares_controlled)
        
        # Halfway
        bs_half = black_scholes_pricing(p, strike, half_T, r, sigma, option_type)
        curve_pnl_halfway.append((bs_half["price"] - cost_per_share) * shares_controlled)
        
        # Today
        bs_tod = black_scholes_pricing(p, strike, T, r, sigma, option_type)
        curve_pnl_today.append((bs_tod["price"] - cost_per_share) * shares_controlled)

    return {
        "symbol": symbol.upper(),
        "option_type": option_type.upper(),
        "strike": strike,
        "bid_amount": cost_per_share,
        "num_contracts": contracts,
        "shares_controlled": shares_controlled,
        "current_price": current_price,
        "expiration_date": expiration_date_str,
        "dte": dte,
        "total_investment": total_investment,
        "breakeven_price": round(breakeven_price, 2),
        "move_to_breakeven_pct": round(move_req_pct, 2),
        "move_to_breakeven_dollar": round(move_req_dollar, 2),
        "max_loss": total_investment,
        "max_loss_pct": max_loss_pct,
        "max_profit_str": max_profit_str,
        "max_profit_pct_str": max_profit_pct_str,
        "pop": round(pop, 1),
        "iv": round(sigma * 100, 1),
        "greeks": {
            "delta": round(bs_now["delta"], 3),
            "gamma": round(bs_now["gamma"], 4),
            "theta_per_share": round(daily_theta_per_share, 3),
            "theta_daily_total": round(daily_theta_total, 2),
            "vega": round(bs_now["vega"], 3),
            "rho": round(bs_now["rho"], 3)
        },
        "expected_move_pct": round(expected_move_pct, 1),
        "verdict": verdict,
        "verdict_icon": verdict_icon,
        "verdict_color": verdict_color,
        "verdict_score": score,
        "summary_text": summary_text,
        "rationales": rationales,
        "warnings": warnings,
        "decision_factors": decision_factors,
        "friction_warnings": friction_warnings,
        "assumptions": {
            "volatility_used_pct": round(sigma * 100.0, 2),
            "risk_free_rate_pct": round(r * 100.0, 2),
            "dividend_yield_pct": 0.0,
            "pricing_model": "black_scholes_merton",
            "probability_method": "black_scholes_lognormal_d2_at_breakeven",
            "expected_swing_method": "sigma_sqrt_t"
        },
        "delta_theta_daily_series": delta_theta_daily_series,
        "scenarios": scenarios,
        "curve_data": {
            "prices": [round(p, 2) for p in curve_prices],
            "pnl_exp": [round(val, 2) for val in curve_pnl_exp],
            "pnl_halfway": [round(val, 2) for val in curve_pnl_halfway],
            "pnl_today": [round(val, 2) for val in curve_pnl_today]
        },
        "delta_vs_theta": delta_vs_theta
    }
