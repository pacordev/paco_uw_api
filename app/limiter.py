"""Shared slowapi Limiter, in its own module rather than app.main so route modules
(app/quotes.py) can import it for @limiter.limit(...) without circularly importing
app.main, which in turn imports those route modules for their routers.

In-memory storage (slowapi's default, no storage_uri set) is the right call for
now: Render's free tier runs a single instance, so there's no state to share
across processes. If this ever moves to a paid tier with multiple instances,
in-memory limits stop being accurate (each instance would enforce its own count)
and this would need a shared backend (e.g. Redis) instead.
"""

import os

from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.abuse_log import log_rate_limit_exceeded


# Name of the request header our own edge proxy sets to the real client IP, overwriting
# whatever the caller sent. Only a header like that is safe to key rate limits on - a normal
# X-Forwarded-For isn't, since Render keeps what the client put in it and just appends to the
# end, so the first entry is whatever the caller says it is (they could send a new fake one on
# every request and never hit a limit). Render's edge sets True-Client-IP itself, and it sets
# RENDER=true in the environment, so that's the default there. Anywhere else the default is
# no header at all: nobody in front of us to trust, so we use the socket's address.
# CLIENT_IP_HEADER overrides it ("" turns it off).
_IP_HEADER = os.environ.get(
    "CLIENT_IP_HEADER", "true-client-ip" if os.environ.get("RENDER") else ""
).strip().lower()


def _client_ip(request: Request) -> str:
    if _IP_HEADER:
        trusted = request.headers.get(_IP_HEADER, "").split(",")[0].strip()
        if trusted:
            return trusted
        # The header should always be there behind our proxy. If it somehow isn't, fall back
        # to the old X-Forwarded-For behavior (spoofable, but no worse than before) instead
        # of the socket address, which behind Render is the proxy's - that would put every
        # caller into one shared bucket.
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


# default_limits applies to every route unless a route sets its own @limiter.limit(...)
# (which overrides rather than stacks, per slowapi's override_defaults=True default) -
# this catches GET /products and GET /products/{code}/questions too, cheap scraping
# protection with a generous enough ceiling that no real client hits it.
#
# RATE_LIMIT_ENABLED off by default in tests (tests/conftest.py sets it "false") - the
# contract tests in Phase F create a lot of quotes back-to-back through TestClient, which
# all share one IP bucket ("testclient", since there's no real proxy setting
# X-Forwarded-For), and that's testing something completely different from rate limiting.
_enabled = os.environ.get("RATE_LIMIT_ENABLED", "true").lower() not in ("false", "0")
limiter = Limiter(
    key_func=_client_ip, default_limits=["60/minute"], headers_enabled=True, enabled=_enabled
)


def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    # match the {"detail": ...} shape every other error response on this API uses,
    # instead of slowapi's default {"error": ...}. _inject_headers is "private" but
    # it's the pattern slowapi's own docs point to for a custom handler - it's what
    # adds Retry-After/X-RateLimit-* instead of reimplementing that logic here.
    log_rate_limit_exceeded(request, ip=_client_ip(request), limit=str(exc.detail))
    response = JSONResponse(status_code=429, content={"detail": f"Rate limit exceeded: {exc.detail}"})
    return request.app.state.limiter._inject_headers(response, request.state.view_rate_limit)
