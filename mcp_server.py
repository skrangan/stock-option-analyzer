"""
mcp_server.py - Streamable HTTP Model Context Protocol (MCP) endpoint at /mcp.
Thin wrapper calling the exact same service layer, API key auth, scopes, and rate limits
as /api/v1/*. Zero duplicated calculations or separate logic.
"""

import json
import time
from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

import api_v1_auth as auth_v1
import api_v1_cache as cache_v1
import api_v1_router as v1

router = APIRouter(tags=["MCP Server"])

MCP_TOOLS = [
    {
        "name": "analyze_stock",
        "description": (
            "Fetch headline price, growth, volume, valuation, AND kash.sh's proprietary 2-week outlook "
            "(verdict, score, target, corridor, rationale) for one US ticker. Check meta.stale & meta.data_fetched_at; "
            "verdicts are kash.sh's model outputs, not financial advice."
        ),
        "scope": "stocks:read",
        "inputSchema": {
            "type": "object",
            "properties": {"ticker": {"type": "string", "description": "US stock/ETF symbol, e.g. MSFT"}},
            "required": ["ticker"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stock_outlook",
        "description": (
            "Fetch kash.sh's proprietary 2-week outlook verdict, score, price target, expected corridor, "
            "volatility regime, signals, and analyst consensus. Respect meta.stale; report as kash.sh model output."
        ),
        "scope": "stocks:read",
        "inputSchema": {
            "type": "object",
            "properties": {"ticker": {"type": "string", "description": "US stock/ETF symbol, e.g. MSFT"}},
            "required": ["ticker"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stock_earnings",
        "description": (
            "Fetch next/last earnings date, EPS estimate vs reported, surprise %, and 1d/3d/5d post-earnings "
            "price reactions (up to 8 quarters). Respect meta.stale."
        ),
        "scope": "stocks:read",
        "inputSchema": {
            "type": "object",
            "properties": {"ticker": {"type": "string", "description": "US stock/ETF symbol, e.g. MSFT"}},
            "required": ["ticker"],
            "additionalProperties": False,
        },
    },
    {
        "name": "options_expirations",
        "description": (
            "List available option expiration dates (and whether they are listed_chain or generated_tenors) "
            "for a ticker. Call this first before simulate_option or options_summary."
        ),
        "scope": "options:read",
        "inputSchema": {
            "type": "object",
            "properties": {"ticker": {"type": "string", "description": "US stock/ETF symbol, e.g. MSFT"}},
            "required": ["ticker"],
            "additionalProperties": False,
        },
    },
    {
        "name": "options_summary",
        "description": (
            "Fetch Path A options chain analytics: ATM Greeks, chain ATM IV, Expected Move, Max Pain, "
            "Put/Call Ratio (volume & OI), Dealer GEX (usd_per_1pct_move), and chain buy/sell premium verdict. "
            "iv_rank_pct and iv_percentile_pct are null (no 1Y IV history in Yahoo). Respect meta.stale."
        ),
        "scope": "options:read",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "US stock/ETF symbol, e.g. MSFT"},
                "expiry": {"type": "string", "description": "Optional YYYY-MM-DD expiry from options_expirations."},
            },
            "required": ["ticker"],
            "additionalProperties": False,
        },
    },
    {
        "name": "simulate_option",
        "description": (
            "Simulate buying 1 long option contract (100 shares) using kash.sh's exact 4 UI inputs "
            "(type, expiry_date, strike, premium_per_share). Returns the site's recommendation verdict/score/"
            "decision factors/friction warnings, breakeven, PoP, daily theta, P&L curves, Delta-vs-Theta, "
            "and -20%..+20% scenario matrix. Model output only — not financial advice."
        ),
        "scope": "options:simulate",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "US stock/ETF symbol, e.g. MSFT"},
                "type": {"type": "string", "enum": ["call", "put"]},
                "expiry_date": {"type": "string", "description": "Expiry YYYY-MM-DD from options_expirations."},
                "strike": {"type": "number", "exclusiveMinimum": 0, "description": "Free numeric strike > 0."},
                "premium_per_share": {"type": "number", "minimum": 0, "description": "Bid/premium per share USD."},
            },
            "required": ["ticker", "type", "expiry_date", "strike", "premium_per_share"],
            "additionalProperties": False,
        },
    },
    {
        "name": "watchlist_scan",
        "description": (
            "Batch scan up to 25 tickers in one call, returning price, change_pct, 2-week verdict, "
            "target_price, next_earnings_date, and per-item stale flag."
        ),
        "scope": "stocks:read",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tickers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 25,
                    "description": "Array of up to 25 ticker symbols.",
                }
            },
            "required": ["tickers"],
            "additionalProperties": False,
        },
    },
]

_TOOL_SCOPES = {t["name"]: t["scope"] for t in MCP_TOOLS}


def _rpc_ok(rpc_id: Any, result: dict, extra_headers: dict = None) -> JSONResponse:
    return JSONResponse(
        content={"jsonrpc": "2.0", "id": rpc_id, "result": result},
        headers=extra_headers or {},
    )


def _rpc_err(rpc_id: Any, code: int, message: str, data: dict = None, status_code: int = 200, extra_headers: dict = None) -> JSONResponse:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return JSONResponse(
        status_code=status_code,
        content={"jsonrpc": "2.0", "id": rpc_id, "error": err},
        headers=extra_headers or {},
    )


@router.get("/mcp")
def mcp_info():
    return JSONResponse(
        content={
            "name": "kash.sh Stock & Options Analyzer MCP",
            "transport": "streamable-http",
            "endpoint": "https://kash.sh/mcp",
            "auth": "Authorization: Bearer kash_live_... (issue free key at https://kash.sh/stocks/)",
            "openapi": "https://kash.sh/api/v1/openapi.json",
            "tools": [t["name"] for t in MCP_TOOLS],
        }
    )


@router.post("/mcp")
async def mcp_handle(request: Request):
    t0 = time.time()
    rid = v1.new_request_id()

    try:
        payload = await request.json()
    except Exception:
        return _rpc_err(None, -32700, "Invalid JSON payload", status_code=400, extra_headers={"X-Request-Id": rid})

    if not isinstance(payload, dict):
        return _rpc_err(None, -32600, "Invalid JSON-RPC request", status_code=400, extra_headers={"X-Request-Id": rid})

    rpc_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}

    if method == "notifications/initialized":
        return JSONResponse(status_code=202, content={}, headers={"X-Request-Id": rid})

    if method == "ping":
        return _rpc_ok(rpc_id, {}, {"X-Request-Id": rid})

    # Authenticate API key (allow initialize / tools/list with any valid key; enforce scope on tools/call)
    try:
        plaintext, err = auth_v1.extract_api_key_headers(dict(request.headers))
        if err:
            raise v1.ApiV1Error(400, "invalid_request", err)
        if not plaintext:
            raise v1.ApiV1Error(401, "unauthorized", "API key required. Pass Authorization: Bearer kash_live_...")
        key_rec = auth_v1.lookup_api_key(plaintext)
        if not key_rec:
            raise v1.ApiV1Error(401, "unauthorized", "Invalid or revoked API key.")
    except v1.ApiV1Error as e:
        return v1.error_response(e.code, e.message, e.status_code, rid, e.detail, e.extra_headers)

    if method == "initialize":
        proto = params.get("protocolVersion") or "2025-03-26"
        return _rpc_ok(
            rpc_id,
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "kash-stock-analyzer", "version": v1.API_VERSION},
            },
            {"X-Request-Id": rid},
        )

    if method == "tools/list":
        public_tools = [
            {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
            for t in MCP_TOOLS
        ]
        return _rpc_ok(rpc_id, {"tools": public_tools}, {"X-Request-Id": rid})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in _TOOL_SCOPES:
            return _rpc_err(rpc_id, -32602, f"Unknown tool: {name}", extra_headers={"X-Request-Id": rid})

        try:
            req_scope = _TOOL_SCOPES[name]
            key_rec, rl_headers = v1.authorize_api_v1(request, req_scope)
            headers = {"X-Request-Id": rid, **rl_headers}

            if name == "analyze_stock":
                sym = v1._normalize_ticker(args.get("ticker", ""))
                analysis, ts, age, stale, _ = v1.svc_get_analysis(sym)
                result_obj = {
                    "data": {**v1.svc_format_headline(analysis), "outlook": v1.svc_format_outlook(analysis)},
                    "meta": {"ticker": sym, "as_of": cache_v1.iso_ny(), "data_fetched_at": cache_v1.epoch_to_iso_ny(ts), "cache_age_seconds": age, "stale": stale, "market_status": cache_v1.get_market_status(), "source": "kash.sh analyzer", "request_id": rid},
                }
            elif name == "stock_outlook":
                sym = v1._normalize_ticker(args.get("ticker", ""))
                analysis, ts, age, stale, _ = v1.svc_get_analysis(sym)
                result_obj = {
                    "data": v1.svc_format_outlook(analysis),
                    "meta": {"ticker": sym, "as_of": cache_v1.iso_ny(), "data_fetched_at": cache_v1.epoch_to_iso_ny(ts), "cache_age_seconds": age, "stale": stale, "market_status": cache_v1.get_market_status(), "source": "kash.sh analyzer", "request_id": rid},
                }
            elif name == "stock_earnings":
                sym = v1._normalize_ticker(args.get("ticker", ""))
                analysis, ts, age, stale, _ = v1.svc_get_analysis(sym)
                result_obj = {
                    "data": v1.svc_format_earnings(analysis),
                    "meta": {"ticker": sym, "as_of": cache_v1.iso_ny(), "data_fetched_at": cache_v1.epoch_to_iso_ny(ts), "cache_age_seconds": age, "stale": stale, "market_status": cache_v1.get_market_status(), "source": "kash.sh analyzer", "request_id": rid},
                }
            elif name == "options_expirations":
                sym = v1._normalize_ticker(args.get("ticker", ""))
                data, ts, age, stale, _ = v1.svc_get_expirations(sym)
                result_obj = {
                    "data": data,
                    "meta": {"ticker": sym, "as_of": cache_v1.iso_ny(), "data_fetched_at": cache_v1.epoch_to_iso_ny(ts), "cache_age_seconds": age, "stale": stale, "market_status": cache_v1.get_market_status(), "source": "kash.sh analyzer", "request_id": rid},
                }
            elif name == "options_summary":
                sym = v1._normalize_ticker(args.get("ticker", ""))
                data, ts, age, stale, _ = v1.svc_get_options_summary(sym, expiry=args.get("expiry"))
                result_obj = {
                    "data": data,
                    "meta": {"ticker": sym, "as_of": cache_v1.iso_ny(), "data_fetched_at": cache_v1.epoch_to_iso_ny(ts), "cache_age_seconds": age, "stale": stale, "market_status": cache_v1.get_market_status(), "source": "kash.sh analyzer", "request_id": rid},
                }
            elif name == "simulate_option":
                sym = v1._normalize_ticker(args.get("ticker", ""))
                sim_args = {k: v for k, v in args.items() if k != "ticker"}
                try:
                    sim_req = v1.SimulateOptionRequest(**sim_args)
                except ValidationError as ve:
                    raise v1.ApiV1Error(400, "invalid_request", "Invalid simulate_option arguments.", {"fields": ve.errors()})
                data, ts, age, stale = v1.svc_simulate_option(sym, sim_req)
                result_obj = {
                    "data": data,
                    "meta": {"ticker": sym, "as_of": cache_v1.iso_ny(), "data_fetched_at": cache_v1.epoch_to_iso_ny(ts), "cache_age_seconds": age, "stale": stale, "market_status": cache_v1.get_market_status(), "source": "kash.sh analyzer", "request_id": rid},
                }
            elif name == "watchlist_scan":
                tickers_in = args.get("tickers")
                if not isinstance(tickers_in, list) or not tickers_in:
                    raise v1.ApiV1Error(400, "invalid_request", "tickers must be a non-empty array.")
                if len(tickers_in) > 25:
                    raise v1.ApiV1Error(400, "invalid_request", f"Maximum 25 tickers allowed (got {len(tickers_in)}).")
                seen = set()
                deduped = []
                for x in tickers_in:
                    s = str(x).strip().upper()
                    if s and s not in seen:
                        seen.add(s)
                        deduped.append(s)
                results = v1.svc_batch_scan(deduped)
                result_obj = {"data": {"results": results}, "meta": {"as_of": cache_v1.iso_ny(), "request_id": rid}}
            else:
                raise v1.ApiV1Error(400, "invalid_request", f"Unhandled tool: {name}")

            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], f"/mcp:{name}", str(args.get("ticker") or "")[:16] or None, 200, int((time.time() - t0) * 1000), rid)
            return _rpc_ok(
                rpc_id,
                {"content": [{"type": "text", "text": json.dumps(result_obj)}], "isError": False},
                headers,
            )
        except v1.ApiV1Error as e:
            err_payload = {"error": {"code": e.code, "message": e.message, "detail": e.detail, "request_id": rid}}
            auth_v1.record_audit_log_async(key_rec["id"], key_rec["user_id"], f"/mcp:{name}", str(args.get("ticker") or "")[:16] or None, e.status_code, int((time.time() - t0) * 1000), rid)
            return _rpc_ok(
                rpc_id,
                {"content": [{"type": "text", "text": json.dumps(err_payload)}], "isError": True},
                {"X-Request-Id": rid, **e.extra_headers},
            )

    return _rpc_err(rpc_id, -32601, f"Method not found: {method}", extra_headers={"X-Request-Id": rid})
