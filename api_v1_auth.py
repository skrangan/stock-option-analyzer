"""
api_v1_auth.py - API key issuance, SHA-256 verification, revocation, scopes,
token-bucket rate limiting (owner keys exempt / unlimited), and async audit logging.
Backed by existing self-hosted PostgreSQL database (DATABASE_URL).
"""

import hashlib
import os
import secrets
import threading
import time
from typing import Dict, List, Optional, Tuple

try:
    import psycopg2
    import psycopg2.extras
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False

DATABASE_URL = os.environ.get("DATABASE_URL", "")
OWNER_EMAILS = {
    e.strip().lower()
    for e in os.environ.get("OWNER_EMAILS", "saiskrangan@gmail.com,skrangan@ymail.com").split(",")
    if e.strip()
}

VALID_SCOPES = ["stocks:read", "options:read", "options:simulate", "alerts:write"]
DEFAULT_SCOPES = ["stocks:read", "options:read", "options:simulate"]
MAX_MEMBER_ACTIVE_KEYS = 5
DEFAULT_RPM = 60
BURST_PER_SEC = 20
REFRESH_RPM = 10
IP_RPM = 120

_key_cache_lock = threading.RLock()
_key_cache: Dict[str, Tuple[float, Optional[dict]]] = {}  # key_hash -> (expires_epoch, row_or_none)
_KEY_CACHE_TTL = 30.0

_rl_lock = threading.Lock()
# Simple sliding-window / bucket trackers
_key_min_windows: Dict[str, List[float]] = {}
_key_sec_windows: Dict[str, List[float]] = {}
_key_refresh_windows: Dict[str, List[float]] = {}
_ip_min_windows: Dict[str, List[float]] = {}


def _get_conn():
    if not HAS_PSYCOPG2:
        raise RuntimeError("psycopg2-binary is not installed on the server")
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg2.connect(DATABASE_URL)


def hash_api_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def is_owner_email(email: Optional[str]) -> bool:
    return bool(email and email.strip().lower() in OWNER_EMAILS)


def invalidate_key_cache(key_hash: Optional[str] = None):
    with _key_cache_lock:
        if key_hash is None:
            _key_cache.clear()
        else:
            _key_cache.pop(key_hash, None)


def create_api_key(user_id: str, user_email: str, label: str, scopes: Optional[List[str]] = None) -> dict:
    clean_label = (label or "Agent API Key").strip()[:80]
    requested_scopes = scopes if scopes is not None else list(DEFAULT_SCOPES)
    clean_scopes = [s for s in requested_scopes if s in VALID_SCOPES]
    if not clean_scopes:
        raise ValueError(f"At least one valid scope required: {', '.join(VALID_SCOPES)}")

    owner = is_owner_email(user_email)
    rate_limit_rpm = 1000000 if owner else DEFAULT_RPM
    rate_limit_exempt = owner
    daily_soft_cap = 1000000 if owner else 10000

    plaintext = "kash_live_" + secrets.token_urlsafe(32)
    key_prefix = plaintext[:18]
    key_hash = hash_api_key(plaintext)

    conn = _get_conn()
    try:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                if not owner:
                    cur.execute(
                        "SELECT COUNT(*)::int AS cnt FROM public.api_keys WHERE user_id = %s AND revoked_at IS NULL",
                        (user_id,),
                    )
                    cnt = cur.fetchone()["cnt"]
                    if cnt >= MAX_MEMBER_ACTIVE_KEYS:
                        raise PermissionError(
                            f"Active API key limit reached ({MAX_MEMBER_ACTIVE_KEYS}). Revoke an old key before creating a new one."
                        )

                cur.execute(
                    """
                    INSERT INTO public.api_keys
                      (user_id, label, key_prefix, key_hash, scopes, rate_limit_rpm, rate_limit_exempt, daily_soft_cap)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id::text, label, key_prefix, scopes, rate_limit_rpm, rate_limit_exempt, daily_soft_cap, created_at, last_used_at, revoked_at
                    """,
                    (user_id, clean_label, key_prefix, key_hash, clean_scopes, rate_limit_rpm, rate_limit_exempt, daily_soft_cap),
                )
                row = dict(cur.fetchone())
        row["plaintext_key"] = plaintext
        return row
    finally:
        conn.close()


def list_api_keys(user_id: str) -> List[dict]:
    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id::text, label, key_prefix, scopes, rate_limit_rpm, rate_limit_exempt, daily_soft_cap,
                       created_at, last_used_at, revoked_at
                FROM public.api_keys
                WHERE user_id = %s
                ORDER BY created_at DESC
                """,
                (user_id,),
            )
            return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def revoke_api_key(user_id: str, key_id: str) -> bool:
    conn = _get_conn()
    try:
        with conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    """
                    UPDATE public.api_keys
                    SET revoked_at = NOW()
                    WHERE id = %s::uuid AND user_id = %s AND revoked_at IS NULL
                    RETURNING key_hash
                    """,
                    (key_id, user_id),
                )
                row = cur.fetchone()
        if row:
            invalidate_key_cache(row["key_hash"])
            return True
        return False
    finally:
        conn.close()


def lookup_api_key(plaintext: str) -> Optional[dict]:
    if not plaintext or not (plaintext.startswith("kash_live_") or plaintext.startswith("kash_test_")):
        return None
    key_hash = hash_api_key(plaintext)
    now = time.time()

    with _key_cache_lock:
        cached = _key_cache.get(key_hash)
        if cached and cached[0] > now:
            row = cached[1]
            if row and row.get("revoked_at") is None:
                return row
            return None

    conn = _get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT k.id::text, k.user_id, k.label, k.key_prefix, k.scopes,
                       k.rate_limit_rpm, k.rate_limit_exempt, k.daily_soft_cap,
                       k.revoked_at, p.email
                FROM public.api_keys k
                JOIN public.profiles p ON p.id = k.user_id
                WHERE k.key_hash = %s
                """,
                (key_hash,),
            )
            row = cur.fetchone()
            record = dict(row) if row else None
    finally:
        conn.close()

    with _key_cache_lock:
        _key_cache[key_hash] = (now + _KEY_CACHE_TTL, record)

    if not record or record.get("revoked_at") is not None:
        return None
    return record


def _check_window(store: Dict[str, List[float]], bucket_id: str, limit: int, window_sec: float, now: float) -> Tuple[bool, int, int]:
    """Returns (allowed, remaining, reset_epoch_sec)."""
    cutoff = now - window_sec
    hits = [t for t in store.get(bucket_id, []) if t > cutoff]
    reset_ts = int((hits[0] + window_sec) if hits else (now + window_sec))
    if len(hits) >= limit:
        store[bucket_id] = hits
        return False, 0, reset_ts
    hits.append(now)
    store[bucket_id] = hits
    return True, max(0, limit - len(hits)), reset_ts


def check_rate_limit(key_record: Optional[dict], client_ip: str, is_refresh: bool = False) -> Tuple[bool, dict, int]:
    """
    Checks per-IP and per-key limits. Owner/exempt keys bypass all limits.
    Returns (allowed, headers_dict, retry_after_sec).
    """
    now = time.time()
    reset_default = int(now + 60)

    if key_record and key_record.get("rate_limit_exempt"):
        return True, {
            "X-RateLimit-Limit": "1000000",
            "X-RateLimit-Remaining": "999999",
            "X-RateLimit-Reset": str(reset_default),
            "X-RateLimit-Policy": "unlimited",
        }, 0

    with _rl_lock:
        # Per-IP limit
        ip_ok, ip_rem, ip_reset = _check_window(_ip_min_windows, client_ip or "unknown", IP_RPM, 60.0, now)
        if not ip_ok:
            retry = max(1, ip_reset - int(now))
            return False, {
                "X-RateLimit-Limit": str(IP_RPM),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(ip_reset),
                "Retry-After": str(retry),
            }, retry

        if not key_record:
            return True, {
                "X-RateLimit-Limit": str(IP_RPM),
                "X-RateLimit-Remaining": str(ip_rem),
                "X-RateLimit-Reset": str(ip_reset),
            }, 0

        kid = key_record["id"]
        rpm = int(key_record.get("rate_limit_rpm") or DEFAULT_RPM)

        sec_ok, _, sec_reset = _check_window(_key_sec_windows, kid, BURST_PER_SEC, 1.0, now)
        if not sec_ok:
            return False, {
                "X-RateLimit-Limit": str(rpm),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(sec_reset),
                "Retry-After": "1",
            }, 1

        if is_refresh:
            ref_ok, _, ref_reset = _check_window(_key_refresh_windows, kid, REFRESH_RPM, 60.0, now)
            if not ref_ok:
                retry = max(1, ref_reset - int(now))
                return False, {
                    "X-RateLimit-Limit": str(REFRESH_RPM),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(ref_reset),
                    "Retry-After": str(retry),
                }, retry

        min_ok, min_rem, min_reset = _check_window(_key_min_windows, kid, rpm, 60.0, now)
        if not min_ok:
            retry = max(1, min_reset - int(now))
            return False, {
                "X-RateLimit-Limit": str(rpm),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(min_reset),
                "Retry-After": str(retry),
            }, retry

        return True, {
            "X-RateLimit-Limit": str(rpm),
            "X-RateLimit-Remaining": str(min_rem),
            "X-RateLimit-Reset": str(min_reset),
        }, 0


def record_audit_log_async(
    key_id: Optional[str],
    user_id: Optional[str],
    endpoint: str,
    ticker: Optional[str],
    status_code: int,
    latency_ms: int,
    request_id: str,
):
    def _write():
        try:
            conn = _get_conn()
            try:
                with conn:
                    with conn.cursor() as cur:
                        if key_id:
                            cur.execute(
                                "UPDATE public.api_keys SET last_used_at = NOW() WHERE id = %s::uuid",
                                (key_id,),
                            )
                        cur.execute(
                            """
                            INSERT INTO public.api_audit_logs
                              (key_id, user_id, endpoint, ticker, status_code, latency_ms, request_id)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                key_id,
                                user_id,
                                endpoint[:120],
                                ticker[:16] if ticker else None,
                                int(status_code),
                                int(latency_ms),
                                request_id[:64],
                            ),
                        )
            finally:
                conn.close()
        except Exception:
            pass

    threading.Thread(target=_write, daemon=True).start()


def extract_api_key_headers(headers: dict) -> Tuple[Optional[str], Optional[str]]:
    """
    Extracts API key from Authorization: Bearer ... and X-API-Key.
    Never reads query params. Returns (key, error_message).
    """
    lower = {k.lower(): v for k, v in headers.items()}
    auth_h = (lower.get("authorization") or "").strip()
    x_key = (lower.get("x-api-key") or "").strip()

    bearer_key = None
    if auth_h:
        if auth_h.lower().startswith("bearer "):
            bearer_key = auth_h[7:].strip()
        else:
            return None, "Authorization header must use Bearer scheme."

    if bearer_key and x_key and bearer_key != x_key:
        return None, "Authorization and X-API-Key headers were both provided with different values."

    chosen = bearer_key or x_key or None
    return chosen, None
