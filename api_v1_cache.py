"""
api_v1_cache.py - Market-hours aware Stale-While-Revalidate cache with
bounded memory, upstream concurrency throttling, and restart-safe JSON snapshots.
"""

from collections import OrderedDict
from datetime import datetime, time as dtime
import hashlib
import json
import os
import pickle
import base64
import threading
import time
from typing import Any, Callable, Optional, Tuple
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
MAX_CACHE_ENTRIES = 150
SNAPSHOT_PATH = os.environ.get("KASH_SNAPSHOT_PATH", "/tmp/kash_stocks_v1_snapshots.json")

_lock = threading.RLock()
_upstream_semaphore = threading.Semaphore(4)
_cache: "OrderedDict[str, dict]" = OrderedDict()
_refreshing: set = set()


def now_ny() -> datetime:
    return datetime.now(NY_TZ)


def iso_ny(dt: Optional[datetime] = None) -> str:
    if dt is None:
        dt = now_ny()
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=NY_TZ)
    else:
        dt = dt.astimezone(NY_TZ)
    return dt.isoformat(timespec="seconds")


def get_market_status(now: Optional[datetime] = None) -> str:
    """
    Returns one of: pre_market, open, after_hours, closed.
    Uses America/New_York regular NYSE session hours (Mon-Fri 09:30-16:00).
    """
    dt = (now or now_ny()).astimezone(NY_TZ)
    if dt.weekday() >= 5:
        return "closed"
    t = dt.time()
    if dtime(4, 0) <= t < dtime(9, 30):
        return "pre_market"
    if dtime(9, 30) <= t < dtime(16, 0):
        return "open"
    if dtime(16, 0) <= t < dtime(20, 0):
        return "after_hours"
    return "closed"


def is_market_open() -> bool:
    return get_market_status() == "open"


def get_ttl(kind: str) -> int:
    open_now = is_market_open()
    if kind in ("headline", "batch", "analysis"):
        return 60 if open_now else 900
    if kind == "outlook":
        return 300 if open_now else 3600
    if kind == "options":
        return 120 if open_now else 1800
    if kind == "expirations":
        return 3600 if open_now else 21600
    if kind == "earnings":
        return 3600 if open_now else 21600
    return 90


def _persist_snapshot_async():
    """Persist lightweight summary-safe cache entries to disk in background (no large DataFrames)."""
    def _write():
        try:
            with _lock:
                export = {}
                for k, v in list(_cache.items())[-100:]:
                    if k.startswith("v1_exp:") or k.startswith("v1_opt:"):
                        export[k] = {
                            "fetched_at": v["fetched_at"],
                            "market_date": v["market_date"],
                            "data": v["data"],
                        }
            tmp = SNAPSHOT_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(export, f)
            os.replace(tmp, SNAPSHOT_PATH)
        except Exception:
            pass

    threading.Thread(target=_write, daemon=True).start()


def _load_snapshots():
    if not os.path.exists(SNAPSHOT_PATH):
        return
    try:
        with open(SNAPSHOT_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            with _lock:
                for k, v in raw.items():
                    if isinstance(v, dict) and "fetched_at" in v and "data" in v:
                        _cache[k] = {
                            "fetched_at": float(v["fetched_at"]),
                            "market_date": v.get("market_date", ""),
                            "data": v["data"],
                        }
    except Exception:
        pass


_load_snapshots()


def _evict_if_needed():
    while len(_cache) > MAX_CACHE_ENTRIES:
        _cache.popitem(last=False)


def _store(key: str, data: Any, fetched_at: float):
    with _lock:
        _cache[key] = {
            "fetched_at": fetched_at,
            "market_date": now_ny().strftime("%Y-%m-%d"),
            "data": data,
        }
        _cache.move_to_end(key)
        _evict_if_needed()
    if key.startswith("v1_exp:") or key.startswith("v1_opt:"):
        _persist_snapshot_async()


def _run_fetch(key: str, fetcher: Callable[[], Any]) -> Tuple[Any, float]:
    acquired = _upstream_semaphore.acquire(timeout=15)
    if not acquired:
        raise RuntimeError("Upstream fetch queue busy")
    try:
        data = fetcher()
        ts = time.time()
        _store(key, data, ts)
        return data, ts
    finally:
        _upstream_semaphore.release()


def _refresh_in_background(key: str, fetcher: Callable[[], Any]):
    with _lock:
        if key in _refreshing:
            return
        _refreshing.add(key)

    def _worker():
        try:
            _run_fetch(key, fetcher)
        except Exception:
            pass
        finally:
            with _lock:
                _refreshing.discard(key)

    threading.Thread(target=_worker, daemon=True).start()


def get_with_swr(
    key: str,
    kind: str,
    fetcher: Callable[[], Any],
    force_refresh: bool = False,
    invalidate_on_date_rollover: bool = False,
) -> Tuple[Any, float, int, bool, int]:
    """
    Returns (data, fetched_at_epoch, cache_age_seconds, stale, ttl_seconds).
    - Respects ?refresh=true unless cache age < 30s.
    - Uses stale-while-revalidate when past TTL.
    - On upstream error with cached data, returns stale copy (stale=True).
    - Raises upstream exception only when nothing is cached.
    """
    ttl = get_ttl(kind)
    now_ts = time.time()
    today_ny = now_ny().strftime("%Y-%m-%d")

    with _lock:
        entry = _cache.get(key)
        if entry:
            _cache.move_to_end(key)

    if entry is not None:
        age = max(0, int(now_ts - entry["fetched_at"]))
        rolled_over = invalidate_on_date_rollover and entry.get("market_date") != today_ny
        is_expired = age >= ttl or rolled_over

        # Caller asked for refresh and cached entry is >= 30s old -> synchronous refresh
        if force_refresh and age >= 30:
            try:
                data, ts = _run_fetch(key, fetcher)
                return data, ts, 0, False, ttl
            except Exception:
                return entry["data"], entry["fetched_at"], age, True, ttl

        # Past TTL -> serve stale immediately and refresh in background
        if is_expired:
            _refresh_in_background(key, fetcher)
            return entry["data"], entry["fetched_at"], age, True, ttl

        return entry["data"], entry["fetched_at"], age, False, ttl

    # Cold cache: wait synchronously for upstream
    data, ts = _run_fetch(key, fetcher)
    return data, ts, 0, False, ttl


def get_cached_entry_info(key: str) -> Optional[dict]:
    with _lock:
        entry = _cache.get(key)
        if not entry:
            return None
        return dict(entry)


def compute_etag(payload_bytes: bytes) -> str:
    return '"' + hashlib.sha256(payload_bytes).hexdigest()[:24] + '"'


def epoch_to_iso_ny(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=NY_TZ).isoformat(timespec="seconds")
