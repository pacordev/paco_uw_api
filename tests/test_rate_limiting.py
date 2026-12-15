"""Rate limiting is disabled for the rest of the suite (see conftest.py) since the other
tests fire many requests back-to-back and would trip it for reasons that have nothing to do
with abuse. This file re-enables it just for its own assertions, using a distinct
True-Client-IP per test so it doesn't share a bucket with anything else, then turns it back
off in a finally so the rest of the suite is unaffected regardless of pass/fail here.
"""

from contextlib import contextmanager
from typing import Iterator

from fastapi.testclient import TestClient

from app.main import fastapi_app


@contextmanager
def _rate_limiting_enabled(client: TestClient) -> Iterator[None]:
    # client.app is app.main's exported `app`, which is wrapped by MaxBodySizeMiddleware
    # (see app/body_limit.py) and no longer has FastAPI's .state directly - fastapi_app is
    # the underlying instance that still does.
    fastapi_app.state.limiter.enabled = True
    try:
        yield
    finally:
        fastapi_app.state.limiter.enabled = False


def test_quote_creation_is_rate_limited_per_ip(client: TestClient) -> None:
    headers = {"True-Client-IP": "203.0.113.5"}  # POST /quotes is limited to 10/minute

    with _rate_limiting_enabled(client):
        for _ in range(10):
            resp = client.post(
                "/quotes", headers=headers, json={"product_code": "LIFE_SIMPLE"}
            )
            assert resp.status_code == 201

        blocked = client.post(
            "/quotes", headers=headers, json={"product_code": "LIFE_SIMPLE"}
        )
        assert blocked.status_code == 429
        assert "Rate limit exceeded" in blocked.json()["detail"]
        assert "Retry-After" in blocked.headers


def test_rate_limit_is_scoped_per_ip_not_global(client: TestClient) -> None:
    with _rate_limiting_enabled(client):
        # a different IP gets its own bucket - not blocked by the previous test's requests
        resp = client.post(
            "/quotes",
            headers={"True-Client-IP": "203.0.113.99"},
            json={"product_code": "LIFE_SIMPLE"},
        )
        assert resp.status_code == 201


def test_questions_endpoint_is_limited_to_20_a_minute(client: TestClient) -> None:
    # GET /products/{code}/questions also takes an optional X-Admin-Key, so it gets the same
    # 20/minute ceiling as the admin endpoints instead of the looser app-wide default
    headers = {"True-Client-IP": "203.0.113.77"}

    with _rate_limiting_enabled(client):
        for _ in range(20):
            assert client.get("/products/LIFE_SIMPLE/questions", headers=headers).status_code == 200

        blocked = client.get("/products/LIFE_SIMPLE/questions", headers=headers)
        assert blocked.status_code == 429


def test_spoofed_x_forwarded_for_doesnt_dodge_the_limit(client: TestClient) -> None:
    # the real client IP comes from the proxy's own header; a caller rotating fake
    # X-Forwarded-For values on every request must still land in one bucket
    with _rate_limiting_enabled(client):
        for i in range(10):
            resp = client.post(
                "/quotes",
                headers={"True-Client-IP": "203.0.113.150", "X-Forwarded-For": f"198.51.100.{i}"},
                json={"product_code": "LIFE_SIMPLE"},
            )
            assert resp.status_code == 201

        blocked = client.post(
            "/quotes",
            headers={"True-Client-IP": "203.0.113.150", "X-Forwarded-For": "198.51.100.200"},
            json={"product_code": "LIFE_SIMPLE"},
        )
        assert blocked.status_code == 429


def test_without_the_proxy_header_x_forwarded_for_is_still_the_fallback(
    client: TestClient, monkeypatch
) -> None:
    # behind Render the header is always there; if it ever isn't, we keep the old behavior
    # rather than lumping every caller into one bucket
    from app.limiter import _client_ip

    class FakeRequest:
        def __init__(self, headers: dict[str, str]) -> None:
            self.headers = headers
            self.client = type("C", (), {"host": "10.0.0.1"})()

    assert _client_ip(FakeRequest({"x-forwarded-for": "203.0.113.8, 10.1.1.1"})) == "203.0.113.8"
    assert _client_ip(FakeRequest({"true-client-ip": "203.0.113.9", "x-forwarded-for": "6.6.6.6"})) == "203.0.113.9"


def test_with_no_trusted_header_configured_forwarded_headers_are_ignored(monkeypatch) -> None:
    # local/dev default: nothing in front of us to trust, so key on the socket address
    from app import limiter

    class FakeRequest:
        headers = {"x-forwarded-for": "6.6.6.6", "true-client-ip": "7.7.7.7"}
        client = type("C", (), {"host": "10.0.0.1"})()

    monkeypatch.setattr(limiter, "_IP_HEADER", "")
    assert limiter._client_ip(FakeRequest()) == "10.0.0.1"
