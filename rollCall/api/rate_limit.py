"""
Per-token sliding-window rate limiter.

In-memory. A request carrying a real API token is bucketed by that token's
hash; everything else (no token, or a bearer that isn't a live token) is
bucketed by client IP, so unauthenticated floods share one bucket per IP and
are throttled aggressively.

State is lost on bot restart — acceptable for the protection level we
need here. If burst patterns become a real concern we move to Redis.
The window and per-window limit are env-configurable:

  REST_API_RATE_LIMIT_WINDOW_SECONDS=60   (default 60s)
  REST_API_RATE_LIMIT_MAX_REQUESTS=60     (default 60 requests / window)

Skips paths in `_BYPASS_PATHS` (currently /health and OpenAPI metadata).
"""

import hashlib
import logging
import os
import time
from collections import OrderedDict, deque
from typing import Deque, Dict

from fastapi import Request, status
from fastapi.responses import JSONResponse


_BYPASS_PATHS = (
    "/api/v1/health",
    "/api/v1/openapi.json",
    "/api/docs",
    "/api/redoc",
    "/docs/oauth2-redirect",
)


def _settings() -> tuple[int, int]:
    """(window_seconds, max_requests). Read every call so tests can mutate
    env between runs; cost is negligible vs the cost of a rate decision."""
    window = int(os.environ.get("REST_API_RATE_LIMIT_WINDOW_SECONDS", "60"))
    maxreq = int(os.environ.get("REST_API_RATE_LIMIT_MAX_REQUESTS", "60"))
    return window, maxreq


# Per-key timestamp deques, in least-recently-touched order (every request
# moves its key to the end). Each entry is a monotonic timestamp of a request;
# we trim from the left to drop entries older than the window.
_buckets: "OrderedDict[str, Deque[float]]" = OrderedDict()

# Hard ceiling on tracked keys. Past it the least recently seen key goes —
# that resets an idle client's counter, never an active flooder's (each of
# its requests moves it to the end), and keeps memory bounded however many
# source IPs show up.
_MAX_BUCKETS = 10_000

# Stale keys are swept at most once per window, not on every request: the old
# "sweep whenever >1000 keys" re-scanned the whole dict on EVERY request once
# 1000 clients were active inside one window — O(n) per request.
# -inf, not 0.0: time.monotonic() is seconds since boot, so on a host up
# for less than one window a 0.0 start meant no sweep at all in that window.
_last_sweep = [float('-inf')]

# Bearer hashes known to be live tokens -> monotonic time that knowledge
# expires. Only a VALID token earns its own bucket: keying on any bearer
# string let a client send a fresh random bearer per request and get a fresh
# bucket each time, bypassing the per-IP limit entirely.
_valid_tokens: Dict[str, float] = {}
_VALID_TOKEN_CACHE_SECONDS = 60
_VALID_TOKEN_CACHE_MAX = 4096


def reset_buckets_for_tests() -> None:
    """Test-only: clear all rate-limit state. Avoid mutating _buckets
    directly from tests so we can change the implementation freely."""
    _buckets.clear()
    _valid_tokens.clear()
    _last_sweep[0] = float('-inf')


def _is_valid_token(token_hash: str, now: float) -> bool:
    exp = _valid_tokens.get(token_hash)
    if exp is not None and exp > now:
        return True
    try:
        from db import lookup_api_token
        ok = lookup_api_token(token_hash) is not None
    except Exception:
        logging.warning("rate_limit: token lookup failed — bucketing by IP", exc_info=True)
        return False
    if ok:
        if len(_valid_tokens) >= _VALID_TOKEN_CACHE_MAX:
            _valid_tokens.clear()
        _valid_tokens[token_hash] = now + _VALID_TOKEN_CACHE_SECONDS
    return ok


def _bucket_key(request: Request, now: float = None) -> str:
    """
    Choose a bucket key. Middleware runs before FastAPI dependencies so
    request.state.api_token is never set here. Instead, read the
    Authorization header directly: a bearer that is a live API token gets its
    own isolated bucket; anything else — no header, or a bearer we don't
    recognise — shares the client IP's bucket.
    """
    if now is None:
        now = time.monotonic()
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        raw = auth[7:].strip()
        if raw:
            from db import _hash_token
            if _is_valid_token(_hash_token(raw), now):
                return "token:" + hashlib.sha256(raw.encode()).hexdigest()[:24]
    # A signed-in web visitor (a validly SIGNED identity token — HMAC and
    # expiry only, no database) gets a bucket of their own. Otherwise
    # everyone behind one address shares one: a group on the same Wi-Fi or
    # mobile carrier NAT opening the page together after the panel goes up
    # hit 60/min in a few page loads. A forged or random token fails the
    # signature and stays on the IP bucket, so it buys nothing.
    idt = request.headers.get("X-Identity-Token", "")
    if idt:
        try:
            from api.identity import _verify
            uid = _verify(idt, None)
        except Exception:
            uid = None
        if uid is not None:
            return f"user:{uid}"
    client = request.client
    return f"ip:{client.host if client else 'unknown'}"


def _sweep(cutoff: float) -> None:
    """Drop keys with no request inside the window. LRU order puts the stale
    ones at the front, so this stops at the first live key."""
    while _buckets:
        k, dq = next(iter(_buckets.items()))
        if dq and dq[-1] >= cutoff:
            break
        del _buckets[k]


def _record_usage(request: Request, status_code: int, started: float) -> None:
    """Per-key usage for the Integrations dashboard (services/api_usage) —
    counted here, the outermost API layer, so a 429 counts too."""
    try:
        from db import _hash_token
        from services import api_usage
        raw = request.headers.get("Authorization", "")[7:].strip()
        api_usage.record(_hash_token(raw), api_usage.route_label(request), status_code,
                         (time.monotonic() - started) * 1000)
    except Exception:
        pass


async def rate_limit_middleware(request: Request, call_next):
    """ASGI middleware: enforce per-bucket sliding window."""
    if request.url.path.startswith("/api/"):
        from services import traffic
        traffic.count("rest")   # "API hits" (services/traffic.py) — an in-memory increment
    if request.url.path in _BYPASS_PATHS:
        return await call_next(request)

    window, maxreq = _settings()
    now = time.monotonic()
    cutoff = now - window

    if now - _last_sweep[0] >= window:
        _sweep(cutoff)
        _last_sweep[0] = now

    key = _bucket_key(request, now)
    bucket = _buckets.get(key)
    if bucket is None:
        bucket = deque()
        _buckets[key] = bucket
        while len(_buckets) > _MAX_BUCKETS:
            _buckets.popitem(last=False)
    else:
        _buckets.move_to_end(key)

    # Trim expired entries (entries older than `window` seconds ago).
    while bucket and bucket[0] < cutoff:
        bucket.popleft()

    if len(bucket) >= maxreq:
        from api.partner_gateway import request_id_for
        if key.startswith("token:"):
            _record_usage(request, 429, now)
        # Oldest entry in the bucket dictates how soon the client can retry.
        retry_after = max(1, int(bucket[0] + window - now) + 1)
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "error": "rateLimitExceeded",
                # A partner (its own API key) reads the numbers; a person on
                # the web page — a vote, a sign-in — reads plain words: the
                # page shows `detail` as it is. Same code and headers either way.
                "detail": (f"Rate limit: {maxreq} requests / {window}s. Retry after {retry_after}s."
                           if key.startswith("token:") else
                           f"Lots of people are using this right now — try again in {retry_after}s."),
                "request_id": request_id_for(request),
            },
            headers={"Retry-After": str(retry_after),
                     "X-Request-Id": request_id_for(request),
                     "X-RateLimit-Limit": str(maxreq),
                     "X-RateLimit-Remaining": "0",
                     "X-RateLimit-Reset": str(retry_after)},
        )

    bucket.append(now)
    remaining = max(0, maxreq - len(bucket))
    reset = max(1, int(bucket[0] + window - now) + 1)
    response = await call_next(request)
    if key.startswith("token:"):
        _record_usage(request, response.status_code, now)
    # Partners pace themselves from these (docs/API.md): the limit, what's
    # left in the current window, and seconds until the oldest call ages out.
    if request.url.path.startswith("/api/"):
        response.headers["X-RateLimit-Limit"] = str(maxreq)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        response.headers["X-RateLimit-Reset"] = str(reset)
    return response
