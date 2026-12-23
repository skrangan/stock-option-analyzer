"""
api_v1_router.py - REST API v1 (/api/v1/*) matching the kash.sh Stock Analyzer spec.
Reuses stock_core.py and options_core.py directly so numbers never drift from the web UI.
Generates OpenAPI 3.1 contract directly from Pydantic models at GET /api/v1/openapi.json.
"""

from datetime import datetime, date
import json
import math
import re
import time
import uuid
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

import api_v1_auth as auth_v1
import api_v1_cache as cache_v1
import options_core as oc
import stock_core as sc

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
API_VERSION = "1.0.0"


# ---------------------------------------------------------------------------
# Uniform Error Class & Request Helpers (§4, §6)
# ---------------------------------------------------------------------------

class ApiV1Error(Exception):
    def __init__(self, status_code: int, code: str, message: str, detail: Optional[dict] = None, extra_headers: Optional[dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail or {}
        self.extra_headers = extra_headers or {}


def new_request_id() -> str:
    return "req_" + uuid.uuid4().hex[:16]


def error_response(code: str, message: str, status_code: int, request_id: str, detail: Optional[dict] = None, extra_headers: Optional[dict] = None) -> JSONResponse:
    headers = {"X-Request-Id": request_id}
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "detail": detail or {},
                "request_id": request_id,
            }
        },
        headers=headers,
    )


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or ""
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _round_opt(val: Any, dp: int = 2) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, dp)
    except Exception:
        return None


def _int_opt(val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return int(f)
    except Exception:
        return None


def _normalize_ticker(raw: str) -> str:
    t = (raw or "").strip().upper()
    if not TICKER_RE.match(t):
        raise ApiV1Error(
            400,
            "invalid_request",
            f"Invalid ticker symbol format: '{raw}'.",
            {"fields": [{"field": "ticker", "reason": "Must match ^[A-Z][A-Z0-9.-]{0,9}$"}]},
        )
    return t


def _verdict_enum_outlook(label: str) -> str:
    mapping = {
        "Bullish": "bullish",
        "Moderately Bullish": "moderately_bullish",
        "Neutral / Rangebound": "neutral_rangebound",
        "Moderately Bearish": "moderately_bearish",
        "Bearish": "bearish",
    }
    if label in mapping:
        return mapping[label]
    clean = re.sub(r"[^a-z0-9]+", "_", (label or "neutral_rangebound").lower()).strip("_")
    return clean


def _verdict_enum_sim(label: str) -> Tuple[str, str]:
    up = (label or "").upper()
    if "UNFAVORABLE" in up:
        return "unfavorable", "UNFAVORABLE"
    if "FAVORABLE" in up:
        return "favorable", "FAVORABLE"
    return "speculative", "SPECULATIVE"


def _envelope_response(
    request: Request,
    data: dict,
    request_id: str,
    rate_headers: dict,
    ticker: Optional[str] = None,
    fetched_at: Optional[float] = None,
    cache_age_seconds: Optional[int] = None,
    stale: Optional[bool] = None,
    ttl: Optional[int] = None,
    status_code: int = 200,
) -> Response:
    meta: Dict[str, Any] = {
        "as_of": cache_v1.iso_ny(),
        "request_id": request_id,
    }
    if ticker is not None:
        meta["ticker"] = ticker
    if fetched_at is not None:
        meta["data_fetched_at"] = cache_v1.epoch_to_iso_ny(fetched_at)
    if cache_age_seconds is not None:
        meta["cache_age_seconds"] = cache_age_seconds
    if stale is not None:
        meta["stale"] = stale
    if ticker is not None:
        meta["market_status"] = cache_v1.get_market_status()
        meta["source"] = "kash.sh analyzer"

    body = {"data": data, "meta": meta}
    raw_bytes = json.dumps(body, separators=(",", ":"), default=str).encode("utf-8")
    headers = {"X-Request-Id": request_id, "Content-Type": "application/json"}
    headers.update(rate_headers)

    if ttl is not None and status_code == 200:
        etag_basis = json.dumps({"data": data, "data_fetched_at": meta.get("data_fetched_at")}, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        etag = cache_v1.compute_etag(etag_basis)
        headers["ETag"] = etag
        headers["Cache-Control"] = f"private, max-age={ttl}"
        inm = request.headers.get("if-none-match")
        if inm and inm.strip() == etag:
            return Response(status_code=304, headers=headers)

    return Response(content=raw_bytes, status_code=status_code, media_type="application/json", headers=headers)


# ---------------------------------------------------------------------------
# Pydantic Models (Source of truth for validation & OpenAPI 3.1)
# ---------------------------------------------------------------------------

class ErrorDetail(BaseModel):
    code: str
    message: str
    detail: Dict[str, Any] = Field(default_factory=dict)
    request_id: str


class ErrorEnvelope(BaseModel):
    error: ErrorDetail


class ResponseMeta(BaseModel):
    ticker: Optional[str] = None
    as_of: str
    data_fetched_at: Optional[str] = None
    cache_age_seconds: Optional[int] = None
    stale: Optional[bool] = None
    market_status: Optional[Literal["pre_market", "open", "after_hours", "closed", "halted"]] = None
    source: Optional[str] = None
    request_id: str


class HealthData(BaseModel):
    status: Literal["ok", "degraded", "down"]
    upstream: Literal["ok", "degraded", "down"]
    version: str


class SimulateOptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["call", "put"] = Field(description="Option contract direction ('call' or 'put'). Models buying 1 contract (100 shares).")
    expiry_date: str = Field(description="Expiration date YYYY-MM-DD from GET /api/v1/stocks/{ticker}/options/expirations.")
    strike: float = Field(gt=0, description="Free numeric strike price (> 0). Not restricted to listed strikes.")
    premium_per_share: float = Field(ge=0, description="Bid/premium paid per share in USD (>= 0).")


class GenericEnvelope(BaseModel):
    data: Dict[str, Any]
    meta: ResponseMeta


# ---------------------------------------------------------------------------
# Shared Service Layer (reused by both REST v1 and MCP server)
# ---------------------------------------------------------------------------

def svc_get_analysis(ticker: str, force_refresh: bool = False) -> Tuple[dict, float, int, bool, int]:
    key = f"v1_analysis:{ticker}"
    try:
        return cache_v1.get_with_swr(
            key=key,
            kind="headline",
            fetcher=lambda: sc.get_full_stock_analysis(ticker),
            force_refresh=force_refresh,
        )
    except ValueError as ve:
        raise ApiV1Error(404, "ticker_not_found", f"Unknown ticker: {ticker}") from ve
    except Exception as exc:
        msg = str(exc).lower()
        if any(p in msg for p in ("no trading data", "no valid historical", "delisted", "not found", "no data found", "no price data")):
            raise ApiV1Error(404, "ticker_not_found", f"Unknown ticker: {ticker}") from exc
        raise ApiV1Error(502, "upstream_error", "Market data provider failed and no cached snapshot is available.") from exc


def svc_format_headline(analysis: dict) -> dict:
    raw = analysis["raw"]
    growth = analysis.get("growth") or {}
    volume = analysis.get("volume") or {}
    quarterly = analysis.get("quarterly") or {}
    info = raw.get("info") or {}

    vol_latest = _int_opt(volume.get("current_volume"))
    vol_30d = _int_opt(volume.get("avg_volume_30d"))
    vol_vs_avg = None
    if vol_latest is not None and vol_30d and vol_30d > 0:
        vol_vs_avg = round(((vol_latest - vol_30d) / vol_30d) * 100.0, 1)

    next_earn = (quarterly.get("next_earnings") or {}) if quarterly.get("has_earnings_data") else {}
    next_earn_date = next_earn.get("date_iso")

    div_yield_pct = _round_opt(raw.get("dividend_yield"), 2)
    change_pct = _round_opt(raw.get("change_pct"), 2)

    return {
        "ticker": raw["symbol"],
        "name": raw.get("short_name"),
        "exchange": raw.get("exchange"),
        "currency": raw.get("currency") or "USD",
        "price": _round_opt(raw.get("current_price"), 2),
        "change": _round_opt(raw.get("change_abs"), 2),
        "change_pct": change_pct,
        "previous_close": _round_opt(raw.get("previous_close"), 2),
        "open": _round_opt(raw.get("open"), 2),
        "day_high": _round_opt(raw.get("day_high"), 2),
        "day_low": _round_opt(raw.get("day_low"), 2),
        "growth_pct": {
            "1d": change_pct,
            "1w": _round_opt((growth.get("1_week") or {}).get("growth_pct"), 2),
            "1m": _round_opt((growth.get("1_month") or {}).get("growth_pct"), 2),
            "3m": _round_opt((growth.get("3_month") or {}).get("growth_pct"), 2),
            "6m": _round_opt((growth.get("6_month") or {}).get("growth_pct"), 2),
            "ytd": _round_opt((growth.get("ytd") or {}).get("growth_pct"), 2),
            "1y": _round_opt((growth.get("1_year") or {}).get("growth_pct"), 2),
        },
        "volume": vol_latest,
        "avg_volume_30d": vol_30d,
        "volume_vs_avg_pct": vol_vs_avg,
        "market_cap": _int_opt(raw.get("market_cap")),
        "shares_outstanding": _int_opt(raw.get("shares_outstanding") or info.get("sharesOutstanding")),
        "valuation": {
            "pe_trailing": _round_opt(raw.get("trailing_pe"), 2),
            "pe_forward": _round_opt(raw.get("forward_pe"), 2),
            "peg": _round_opt(raw.get("peg_ratio"), 2),
            "price_to_sales": _round_opt(raw.get("price_to_sales") or info.get("priceToSalesTrailing12Months"), 2),
            "dividend_yield_pct": div_yield_pct,
        },
        "beta": _round_opt(raw.get("beta"), 2),
        "range_52w": {
            "low": _round_opt(raw.get("fifty_two_week_low"), 2),
            "high": _round_opt(raw.get("fifty_two_week_high"), 2),
            "position_pct": _round_opt(raw.get("fifty_two_week_position"), 1),
        },
        "next_earnings_date": next_earn_date,
    }


def svc_format_outlook(analysis: dict) -> dict:
    raw = analysis["raw"]
    out = analysis.get("outlook") or {}
    label = out.get("verdict") or "Neutral / Rangebound"
    raw_score = out.get("composite_score")
    norm_score = round(float(raw_score) / 100.0, 2) if raw_score is not None else None
    rec_key = (out.get("recommendation_key") or "").strip().lower().replace(" ", "_") or None

    data = {
        "ticker": raw["symbol"],
        "horizon": "2w",
        "verdict": _verdict_enum_outlook(label),
        "verdict_label": label,
        "score": norm_score,
        "score_raw": raw_score,
        "current_price": _round_opt(out.get("current_price"), 2),
        "target_price": _round_opt(out.get("projected_target_2w"), 2),
        "target_change_pct": _round_opt(out.get("expected_change_pct"), 2),
        "corridor": {
            "low": _round_opt(out.get("expected_range_lower"), 2),
            "high": _round_opt(out.get("expected_range_upper"), 2),
        },
        "volatility": {
            "realized_30d_pct": _round_opt(out.get("realized_30d_pct"), 2),
            "implied_pct": None,
            "expected_2w_pct": _round_opt(out.get("expected_volatility_2w_pct"), 2),
            "regime": out.get("volatility_regime") or "normal",
        },
        "consensus": {
            "analyst_rating": rec_key,
            "analyst_count": _int_opt(out.get("num_analysts")),
            "price_target_mean": _round_opt(out.get("target_mean"), 2),
            "price_target_high": _round_opt(out.get("target_high"), 2),
            "price_target_low": _round_opt(out.get("target_low"), 2),
        },
        "rationale": list(out.get("rationales") or []),
    }
    sigs = out.get("signals")
    if sigs:
        data["signals"] = sigs
    return data


def svc_format_earnings(analysis: dict) -> dict:
    raw = analysis["raw"]
    q = analysis.get("quarterly") or {}
    if not q.get("has_earnings_data"):
        return {
            "ticker": raw["symbol"],
            "next": None,
            "last": None,
            "history": [],
        }

    nxt = q.get("next_earnings")
    next_obj = None
    if nxt:
        next_obj = {
            "date": nxt.get("date_iso") or nxt.get("date"),
            "timing": nxt.get("timing_enum") or "unknown",
            "eps_estimate": _round_opt(nxt.get("eps_estimate"), 2),
            "revenue_estimate": None,
            "fiscal_quarter": None,
        }

    def _map_past(item: Optional[dict]) -> Optional[dict]:
        if not item:
            return None
        return {
            "date": item.get("date_iso") or item.get("date"),
            "timing": item.get("timing_enum") or "unknown",
            "eps_estimate": _round_opt(item.get("eps_estimate"), 2),
            "eps_reported": _round_opt(item.get("eps_reported"), 2),
            "eps_surprise_pct": _round_opt(item.get("surprise_pct"), 2),
            "revenue_estimate": None,
            "revenue_reported": None,
            "reaction_1d_pct": _round_opt(item.get("perf_1d_pct"), 2),
            "reaction_3d_pct": _round_opt(item.get("perf_3d_pct"), 2),
            "reaction_5d_pct": _round_opt(item.get("perf_1w_pct"), 2),
        }

    hist_rows = [_map_past(r) for r in (q.get("historical_earnings") or [])]
    return {
        "ticker": raw["symbol"],
        "next": next_obj,
        "last": _map_past(q.get("last_earnings")),
        "history": hist_rows,
    }


def svc_get_expirations(ticker: str, force_refresh: bool = False) -> Tuple[dict, float, int, bool, int]:
    analysis, _, _, _, _ = svc_get_analysis(ticker, force_refresh=False)
    curr_price = _round_opt(analysis["raw"]["current_price"], 2)

    key = f"v1_exp:{ticker}"
    try:
        raw_exp, ts, age, stale, ttl = cache_v1.get_with_swr(
            key=key,
            kind="expirations",
            fetcher=lambda: oc.get_available_expirations_detailed(ticker),
            force_refresh=force_refresh,
            invalidate_on_date_rollover=True,
        )
    except Exception as exc:
        raise ApiV1Error(502, "upstream_error", "Failed to fetch option expirations.") from exc

    today_d = cache_v1.now_ny().date()
    exp_list = raw_exp.get("expirations") or []
    entries = []
    for idx, e_str in enumerate(exp_list):
        try:
            dte = max(0, (datetime.strptime(e_str, "%Y-%m-%d").date() - today_d).days)
            label = f"{e_str} ({dte}d)"
        except Exception:
            dte = 0
            label = e_str
        entries.append({
            "expiry_date": e_str,
            "label": label,
            "days_to_expiry": dte,
            "is_default": idx == 0,
        })

    data = {
        "ticker": ticker,
        "underlying_price": curr_price,
        "default_expiry": exp_list[0] if exp_list else None,
        "source": raw_exp.get("source") or "listed_chain",
        "expirations": entries,
    }
    return data, ts, age, stale, ttl


def svc_get_options_summary(ticker: str, expiry: Optional[str] = None, all_expiries: bool = False, force_refresh: bool = False) -> Tuple[dict, float, int, bool, int]:
    analysis, _, _, _, _ = svc_get_analysis(ticker, force_refresh=False)
    curr_price = float(analysis["raw"]["current_price"])
    rv30 = analysis["outlook"].get("realized_30d_pct")

    exp_data, _, _, _, _ = svc_get_expirations(ticker, force_refresh=False)
    avail = [e["expiry_date"] for e in exp_data.get("expirations", [])]
    if not avail:
        raise ApiV1Error(404, "ticker_not_found", f"No option expirations found for {ticker}.")

    def _fetch_one(exp_str: str):
        key = f"v1_opt:{ticker}:{exp_str}"
        return cache_v1.get_with_swr(
            key=key,
            kind="options",
            fetcher=lambda: oc.compute_options_chain_summary(ticker, curr_price, exp_str, realized_vol_30d_pct=rv30),
            force_refresh=force_refresh,
        )

    if all_expiries:
        # Cap to nearest 6 expiries to protect e2-micro memory and Yahoo rate limits
        subset = avail[:6]
        items = []
        oldest_ts = time.time()
        max_age = 0
        any_stale = False
        ttl_val = 120
        for e_str in subset:
            s_data, ts, age, st, ttl_val = _fetch_one(e_str)
            items.append(s_data)
            oldest_ts = min(oldest_ts, ts)
            max_age = max(max_age, age)
            any_stale = any_stale or st
        return {
            "ticker": ticker,
            "underlying_price": _round_opt(curr_price, 2),
            "available_expiries": avail,
            "expiries": items,
        }, oldest_ts, max_age, any_stale, ttl_val

    target_exp = expiry.strip() if expiry else avail[0]
    if target_exp not in avail:
        raise ApiV1Error(
            400,
            "invalid_expiry",
            f"Expiry '{target_exp}' is not in the available expirations list for {ticker}.",
            {"available_expiries": avail},
        )

    summary, ts, age, stale, ttl = _fetch_one(target_exp)
    summary = dict(summary)
    summary["available_expiries"] = avail
    return summary, ts, age, stale, ttl


def svc_simulate_option(ticker: str, req: SimulateOptionRequest) -> Tuple[dict, float, int, bool]:
    analysis, ts, age, stale, _ = svc_get_analysis(ticker, force_refresh=False)
    curr_price = float(analysis["raw"]["current_price"])
    outlook = analysis["outlook"]

    exp_data, _, _, _, _ = svc_get_expirations(ticker, force_refresh=False)
    avail = [e["expiry_date"] for e in exp_data.get("expirations", [])]
    if req.expiry_date not in avail:
        raise ApiV1Error(
            400,
            "invalid_expiry",
            f"Expiry '{req.expiry_date}' is not in the available expirations list for {ticker}.",
            {"available_expiries": avail},
        )

    res = oc.analyze_option_trade(
        symbol=ticker,
        current_price=curr_price,
        option_type=req.type,
        strike=float(req.strike),
        bid_amount=float(req.premium_per_share),
        expiration_date_str=req.expiry_date,
        num_contracts=1,
        outlook=outlook,
    )

    verdict_enum, verdict_label = _verdict_enum_sim(res.get("verdict", ""))
    total_inv = _round_opt(res.get("total_investment"), 2)
    is_call = req.type == "call"
    max_profit_obj = (
        {"amount": None, "unbounded": True, "label": "Unlimited"}
        if is_call
        else {"amount": _round_opt(max(0.0, (req.strike - req.premium_per_share) * 100.0), 2), "unbounded": False, "label": res.get("max_profit_str")}
    )

    cd = res.get("curve_data") or {}
    prices = cd.get("prices") or []
    pnl_chart = {
        "x_axis": "underlying_price",
        "series": [
            {
                "name": "expiration",
                "label": "At expiration",
                "points": [{"underlying_price": p, "pnl_usd": v} for p, v in zip(prices, cd.get("pnl_exp") or [])],
            },
            {
                "name": "halfway",
                "label": "Halfway to expiration",
                "points": [{"underlying_price": p, "pnl_usd": v} for p, v in zip(prices, cd.get("pnl_halfway") or [])],
            },
            {
                "name": "today",
                "label": "Today",
                "points": [{"underlying_price": p, "pnl_usd": v} for p, v in zip(prices, cd.get("pnl_today") or [])],
            },
        ],
    }

    dvt = res.get("delta_vs_theta") or {}
    crossover = dvt.get("crossover_day_at_1pct")
    crossover_int = int(crossover) if isinstance(crossover, (int, float)) else None

    scenario_matrix = []
    for s in (res.get("scenarios") or []):
        val_sh = _round_opt(s.get("option_val_exp"), 2)
        val_ct = _round_opt((s.get("option_val_exp") or 0.0) * 100.0, 2)
        lbl = s.get("label") or ""
        scenario_matrix.append({
            "move_pct": _round_opt(s.get("stock_change_pct"), 1),
            "stock_price": _round_opt(s.get("stock_price"), 2),
            "option_value_per_share": val_sh,
            "option_value_per_contract": val_ct,
            "net_pnl_usd": _round_opt(s.get("pnl_exp_dollar"), 2),
            "roi_pct": _round_opt(s.get("roi_exp_pct"), 1),
            "benchmark_pnl_usd": None,
            "benchmark_roi_pct": None,
            "benchmark_label": lbl or "-",
        })

    out_label = outlook.get("verdict") or "Neutral / Rangebound"
    greeks = res.get("greeks") or {}

    data = {
        "ticker": ticker,
        "type": req.type,
        "expiry_date": req.expiry_date,
        "days_to_expiry": res.get("dte"),
        "strike": _round_opt(req.strike, 2),
        "premium_per_share": _round_opt(req.premium_per_share, 2),
        "premium_source": "provided",
        "contracts": 1,
        "contract_multiplier": 100,
        "underlying_price": _round_opt(curr_price, 2),
        "outlook_context": {
            "verdict": _verdict_enum_outlook(out_label),
            "verdict_label": out_label,
            "target_price": _round_opt(outlook.get("projected_target_2w"), 2),
        },
        "recommendation": {
            "verdict": verdict_enum,
            "verdict_label": verdict_label,
            "score": res.get("verdict_score"),
            "score_min": -100,
            "score_max": 100,
            "decision_factors": res.get("decision_factors") or [],
            "friction_warnings": res.get("friction_warnings") or [],
        },
        "total_investment": total_inv,
        "breakeven": _round_opt(res.get("breakeven_price"), 2),
        "breakeven_move_pct": _round_opt(res.get("move_to_breakeven_pct"), 2),
        "max_profit": max_profit_obj,
        "max_loss": {"amount": total_inv, "unbounded": False, "label": f"${total_inv:,.2f}" if total_inv is not None else None},
        "probability_of_profit_pct": _round_opt(res.get("pop"), 1),
        "daily_theta_usd": _round_opt(greeks.get("theta_daily_total"), 2),
        "daily_theta_per_share": _round_opt(greeks.get("theta_per_share"), 4),
        "expected_swing_pct": _round_opt(res.get("expected_move_pct"), 1),
        "pnl_chart": pnl_chart,
        "delta_theta": {
            "daily_hurdle_usd": _round_opt(dvt.get("daily_hurdle_dollar"), 2),
            "daily_hurdle_pct": _round_opt(dvt.get("daily_hurdle_pct"), 2),
            "delta_power_usd_per_1_move": _round_opt(dvt.get("delta_gain_per_point"), 2),
            "trounce_crossover_day": crossover_int,
            "series": res.get("delta_theta_daily_series") or [],
            "ui_paths": {
                "sim_days": dvt.get("sim_days") or [],
                "sim_theta_only": dvt.get("sim_theta_only") or [],
                "sim_move_05pct": dvt.get("sim_move_05pct") or [],
                "sim_move_1pct": dvt.get("sim_move_1pct") or [],
                "sim_move_2pct": dvt.get("sim_move_2pct") or [],
            },
        },
        "scenario_matrix": scenario_matrix,
        "assumptions": res.get("assumptions") or {},
    }
    return data, ts, age, stale


def svc_batch_scan(tickers_list: List[str]) -> List[dict]:
    from concurrent.futures import ThreadPoolExecutor

    def _one(sym: str) -> dict:
        try:
            t = _normalize_ticker(sym)
            analysis, _, _, stale, _ = svc_get_analysis(t, force_refresh=False)
            raw = analysis["raw"]
            out = analysis["outlook"]
            q = analysis["quarterly"]
            nxt = (q.get("next_earnings") or {}) if q.get("has_earnings_data") else {}
            return {
                "ticker": raw["symbol"],
                "price": _round_opt(raw.get("current_price"), 2),
                "change_pct": _round_opt(raw.get("change_pct"), 2),
                "verdict": _verdict_enum_outlook(out.get("verdict", "")),
                "target_price": _round_opt(out.get("projected_target_2w"), 2),
                "next_earnings_date": nxt.get("date_iso"),
                "stale": stale,
            }
        except ApiV1Error as e:
            return {"ticker": sym.strip().upper(), "error": {"code": e.code, "message": e.message}}
        except Exception:
            return {"ticker": sym.strip().upper(), "error": {"code": "upstream_error", "message": f"Failed to fetch {sym}."}}

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(_one, tickers_list))


# ---------------------------------------------------------------------------
# Auth & Rate Limit Guard
# ---------------------------------------------------------------------------

def authorize_api_v1(request: Request, required_scope: str, is_refresh: bool = False) -> Tuple[dict, dict]:
    # Never honour keys supplied in query parameters (§3.1, §15.2)
    plaintext, err = auth_v1.extract_api_key_headers(dict(request.headers))
    if err:
        raise ApiV1Error(400, "invalid_request", err)
    if not plaintext:
        raise ApiV1Error(
            401,
            "unauthorized",
            "API key required. Pass Authorization: Bearer kash_live_... (or X-API-Key header). Issue a free key at https://kash.sh/stocks/.",
        )

    record = auth_v1.lookup_api_key(plaintext)
    if not record:
        raise ApiV1Error(401, "unauthorized", "Invalid or revoked API key.")

    scopes = record.get("scopes") or []
    if required_scope not in scopes:
        raise ApiV1Error(
            403,
            "insufficient_scope",
            f"This API key lacks required scope '{required_scope}'.",
            {"required_scope": required_scope, "granted_scopes": scopes},
        )

    allowed, rl_headers, _ = auth_v1.check_rate_limit(record, _client_ip(request), is_refresh=is_refresh)
    if not allowed:
        raise ApiV1Error(
            429,
            "rate_limited",
            "Rate limit exceeded. Honour the Retry-After header before retrying.",
            extra_headers=rl_headers,
        )
    return record, rl_headers


# ---------------------------------------------------------------------------
# FastAPI Router & Health Probe
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/api/v1", tags=["kash.sh Stock Analyzer API v1"])

_health_cache: Dict[str, Any] = {"ts": 0.0, "upstream": "ok"}


def _probe_upstream() -> str:
    now = time.time()
    if now - _health_cache["ts"] < 30:
        return _health_cache["upstream"]
    try:
        import yfinance as yf
        fi = yf.Ticker("SPY").fast_info
        p = fi["lastPrice"]
        status = "ok" if p is not None and float(p) > 0 else "degraded"
    except Exception:
        status = "down"
    _health_cache["ts"] = now
    _health_cache["upstream"] = status
    return status


@router.get("/health", summary="Liveness and upstream status (public)")
def v1_health(request: Request):
    rid = new_request_id()
    up = _probe_upstream()
    overall = "ok" if up == "ok" else ("degraded" if up == "degraded" else "degraded")
    code = 200 if up != "down" else 503
    return JSONResponse(
        status_code=code,
        content={
            "data": {"status": overall, "upstream": up, "version": API_VERSION},
            "meta": {"as_of": cache_v1.iso_ny(), "request_id": rid},
        },
        headers={"X-Request-Id": rid},
    )


@router.get("/stocks", summary="Batch watchlist summary (max 25 tickers)")
def v1_batch_stocks(request: Request, tickers: str = Query(..., description="Comma-separated ticker symbols (max 25).")):
    t0 = time.time()
    rid = new_request_id()
    key_rec = None
    try:
        key_rec, rl_headers = authorize_api_v1(request, "stocks:read")
        raw_items = [x.strip().upper() for x in (tickers or "").split(",") if x.strip()]
        # De-duplicate preserving order
        seen = set()
        deduped = []
        for s in raw_items:
            if s not in seen:
                seen.add(s)
                deduped.append(s)
        if not deduped:
            raise ApiV1Error(400, "invalid_request", "Provide at least one ticker in 'tickers'.")
        if len(deduped) > 25:
            raise ApiV1Error(400, "invalid_request", f"Maximum 25 tickers per batch request (got {len(deduped)}).")

        results = svc_batch_scan(deduped)
        resp = _envelope_response(request, {"results": results}, rid, rl_headers)
        auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks", ",".join(deduped)[:16], resp.status_code, int((time.time() - t0) * 1000), rid)
        return resp
    except ApiV1Error as e:
        if key_rec:
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks", None, e.status_code, int((time.time() - t0) * 1000), rid)
        return error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)


@router.get("/stocks/{ticker}", summary="Headline price, growth, volume, and valuation")
def v1_get_stock(request: Request, ticker: str, refresh: bool = Query(False)):
    t0 = time.time()
    rid = new_request_id()
    key_rec = None
    sym = ticker.upper()
    try:
        key_rec, rl_headers = authorize_api_v1(request, "stocks:read", is_refresh=refresh)
        sym = _normalize_ticker(ticker)
        analysis, ts, age, stale, ttl = svc_get_analysis(sym, force_refresh=refresh)
        resp = _envelope_response(request, svc_format_headline(analysis), rid, rl_headers, sym, ts, age, stale, ttl)
        auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}", sym, resp.status_code, int((time.time() - t0) * 1000), rid)
        return resp
    except ApiV1Error as e:
        if key_rec:
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}", sym, e.status_code, int((time.time() - t0) * 1000), rid)
        return error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)


@router.get("/stocks/{ticker}/outlook", summary="Proprietary 2-week outlook verdict, target & corridor")
def v1_get_outlook(request: Request, ticker: str, refresh: bool = Query(False)):
    t0 = time.time()
    rid = new_request_id()
    key_rec = None
    sym = ticker.upper()
    try:
        key_rec, rl_headers = authorize_api_v1(request, "stocks:read", is_refresh=refresh)
        sym = _normalize_ticker(ticker)
        analysis, ts, age, stale, ttl = svc_get_analysis(sym, force_refresh=refresh)
        resp = _envelope_response(request, svc_format_outlook(analysis), rid, rl_headers, sym, ts, age, stale, cache_v1.get_ttl("outlook"))
        auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/outlook", sym, resp.status_code, int((time.time() - t0) * 1000), rid)
        return resp
    except ApiV1Error as e:
        if key_rec:
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/outlook", sym, e.status_code, int((time.time() - t0) * 1000), rid)
        return error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)


@router.get("/stocks/{ticker}/earnings", summary="Next/last earnings, EPS surprise & post-earnings reactions")
def v1_get_earnings(request: Request, ticker: str, refresh: bool = Query(False)):
    t0 = time.time()
    rid = new_request_id()
    key_rec = None
    sym = ticker.upper()
    try:
        key_rec, rl_headers = authorize_api_v1(request, "stocks:read", is_refresh=refresh)
        sym = _normalize_ticker(ticker)
        analysis, ts, age, stale, _ = svc_get_analysis(sym, force_refresh=refresh)
        resp = _envelope_response(request, svc_format_earnings(analysis), rid, rl_headers, sym, ts, age, stale, cache_v1.get_ttl("earnings"))
        auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/earnings", sym, resp.status_code, int((time.time() - t0) * 1000), rid)
        return resp
    except ApiV1Error as e:
        if key_rec:
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/earnings", sym, e.status_code, int((time.time() - t0) * 1000), rid)
        return error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)


@router.get("/stocks/{ticker}/options/expirations", summary="Simulator expiration dropdown dates and source")
def v1_get_expirations(request: Request, ticker: str, refresh: bool = Query(False)):
    t0 = time.time()
    rid = new_request_id()
    key_rec = None
    sym = ticker.upper()
    try:
        key_rec, rl_headers = authorize_api_v1(request, "options:read", is_refresh=refresh)
        sym = _normalize_ticker(ticker)
        data, ts, age, stale, ttl = svc_get_expirations(sym, force_refresh=refresh)
        resp = _envelope_response(request, data, rid, rl_headers, sym, ts, age, stale, ttl)
        auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/options/expirations", sym, resp.status_code, int((time.time() - t0) * 1000), rid)
        return resp
    except ApiV1Error as e:
        if key_rec:
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/options/expirations", sym, e.status_code, int((time.time() - t0) * 1000), rid)
        return error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)


@router.get("/stocks/{ticker}/options", summary="Path A chain summary: ATM Greeks, IV, Expected Move, Max Pain, P/C Ratio, GEX")
def v1_get_options(
    request: Request,
    ticker: str,
    expiry: Optional[str] = Query(None, description="Specific YYYY-MM-DD expiry from /options/expirations."),
    expiries: Optional[str] = Query(None, description="Set to 'all' for nearest 6 expiries summaries."),
    refresh: bool = Query(False),
):
    t0 = time.time()
    rid = new_request_id()
    key_rec = None
    sym = ticker.upper()
    try:
        key_rec, rl_headers = authorize_api_v1(request, "options:read", is_refresh=refresh)
        sym = _normalize_ticker(ticker)
        data, ts, age, stale, ttl = svc_get_options_summary(sym, expiry=expiry, all_expiries=(expiries == "all"), force_refresh=refresh)
        resp = _envelope_response(request, data, rid, rl_headers, sym, ts, age, stale, ttl)
        auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/options", sym, resp.status_code, int((time.time() - t0) * 1000), rid)
        return resp
    except ApiV1Error as e:
        if key_rec:
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/options", sym, e.status_code, int((time.time() - t0) * 1000), rid)
        return error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)


@router.post("/stocks/{ticker}/options/simulate", summary="Simulate buying 1 long option contract (verdict, P&L chart, Delta-Theta, scenario matrix)")
def v1_simulate_option(request: Request, ticker: str, body: SimulateOptionRequest):
    t0 = time.time()
    rid = new_request_id()
    key_rec = None
    sym = ticker.upper()
    try:
        key_rec, rl_headers = authorize_api_v1(request, "options:simulate")
        sym = _normalize_ticker(ticker)
        data, ts, age, stale = svc_simulate_option(sym, body)
        resp = _envelope_response(request, data, rid, rl_headers, sym, ts, age, stale, ttl=None)
        auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/options/simulate", sym, resp.status_code, int((time.time() - t0) * 1000), rid)
        return resp
    except ApiV1Error as e:
        if key_rec:
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], "/api/v1/stocks/{ticker}/options/simulate", sym, e.status_code, int((time.time() - t0) * 1000), rid)
        return error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)


def build_v1_openapi_schema() -> dict:
    """
    Generate OpenAPI 3.1.0 contract directly from the FastAPI v1 router and Pydantic models.
    Includes required definitional conventions from spec §5, §10, and §17.
    """
    tmp_app = FastAPI(
        title="kash.sh Stock & Options Analyzer API",
        version=API_VERSION,
        description=(
            "Token-authenticated JSON API mirroring https://kash.sh/stocks/ with explicit freshness metadata.\n\n"
            "**Conventions & Model Definitions:**\n"
            "- **Auth:** `Authorization: Bearer kash_live_...` or `X-API-Key` header. Never pass keys in URLs. Issue free keys at https://kash.sh/stocks/.\n"
            "- **Outlook verdict enum (§5.3):** `bullish` (>=50), `moderately_bullish` (20..49), `neutral_rangebound` (-19..19), `moderately_bearish` (-49..-20), `bearish` (<=-50). `score` is normalized -1..+1 (`score_raw` is -100..+100).\n"
            "- **Earnings reactions (§5.4):** After-close reports (>=15:30 ET) compare post-report sessions vs earnings-day close; before-open reports compare earnings-day close vs prior session close. Revenue & fiscal quarter are currently `null`.\n"
            "- **Options chain summary (§5.5, Path A):** Per-share Black-Scholes-Merton Greeks (theta per calendar day, vega per 1 vol point, rho per 1% rate move). GEX unit is `usd_per_1pct_move` (calls positive, puts negative: `(call_gamma*call_oi - put_gamma*put_oi)*100*S^2*0.01`). `iv_rank_pct` and `iv_percentile_pct` are `null` (Yahoo lacks 1Y IV history).\n"
            "- **Expirations (§5.6):** `source` indicates `listed_chain` (real CBOE/Yahoo expiries) or `generated_tenors` (fallback weekly/monthly Friday schedule).\n"
            "- **Simulator (§5.7):** Models buying 1 contract (100 shares) using Black-Scholes-Merton (`volatility_used_pct=28.0`, `risk_free_rate_pct=4.5`, `dividend_yield_pct=0.0`, `PoP=N(d2_be)`, `expected_swing=sigma*sqrt(T)`). Verdict enum: `favorable` (>=40), `speculative` (0..39), `unfavorable` (<0). Scenario matrix `benchmark_label` mirrors the UI row marker (`Breakeven`, `Current Price`, `Strike Price`, `-`). Delta-theta `series` holds underlying price & IV constant across days.\n"
            "- **MCP server:** Streamable HTTP at `https://kash.sh/mcp` using the same API key."
        ),
        servers=[{"url": "https://kash.sh", "description": "Production"}],
    )
    tmp_app.include_router(router)
    schema = get_openapi(
        title=tmp_app.title,
        version=tmp_app.version,
        openapi_version="3.1.0",
        description=tmp_app.description,
        routes=tmp_app.routes,
        servers=[{"url": "https://kash.sh"}],
    )
    schema.setdefault("components", {}).setdefault("securitySchemes", {})["KashApiKey"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "kash_live_<token>",
        "description": "Member API key generated at https://kash.sh/stocks/",
    }
    schema["security"] = [{"KashApiKey": []}]
    return schema


_cached_openapi: Optional[dict] = None


@router.get("/openapi.json", include_in_schema=False)
def v1_openapi():
    global _cached_openapi
    if _cached_openapi is None:
        _cached_openapi = build_v1_openapi_schema()
    return JSONResponse(content=_cached_openapi)
