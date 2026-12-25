"""Rate limiting on the expensive compute endpoints (app/rate_limit.py).

The analysis, comparison, join, export, report and hypothesis routes do the
real dataframe work of the service. A caller must not be able to loop them
without a budget, and a crowd of callers must not be able to exhaust the worker
together. The budget is spent in middleware, before FastAPI reads the body, and
belongs to an address the caller cannot pick by changing X-Forwarded-For when no
trusted proxy is configured.

The limiter is in memory per process. These tests pin that: several simulated
clients share one process budget, and reset() clears it.
"""
import asyncio
import threading

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

try:
    from httpx import ASGITransport, AsyncClient
except ModuleNotFoundError:                      # this repo's dev requirements install httpx2
    pytest.importorskip("httpx2")
    from httpx2 import ASGITransport, AsyncClient

from app import body_limit
from app import main as main_module
from app import rate_limit
from app.rate_limit import ComputeRateLimitMiddleware, TieredSlidingWindowLimiter

HYPOTHESIS = {
    "group_column": "g",
    "outcome_column": "o",
    "group_a": "A",
    "group_b": "B",
    "groups": ["A"] * 5 + ["B"] * 5,
    "outcomes": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _request(client=("9.9.9.9", 1234), forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request({
        "type": "http", "method": "POST", "path": "/api/analyze", "headers": headers,
        "client": client, "server": ("testserver", 80), "scheme": "http", "query_string": b"",
    })


def _scope(path="/api/analyze", method="POST", client=("9.9.9.9", 1234), headers=None):
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path,
        "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": headers or [(b"content-type", b"application/json")],
        "client": client, "server": ("testserver", 80),
    }


async def _call_middleware(middleware, scope, received=None):
    sent = []

    async def receive():
        received.append(True)
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(scope, receive, send)
    return sent


# ---------------------------------------------------------------------------
# the tiered window itself
# ---------------------------------------------------------------------------
def test_client_and_global_budgets_both_limit():
    limiter = TieredSlidingWindowLimiter(client_limit=2, global_limit=3, window_seconds=60)
    assert limiter.check("a") == 0.0
    assert limiter.check("a") == 0.0
    assert limiter.check("a") > 0.0            # client budget spent
    assert limiter.check("b") == 0.0           # other client still has its own slot
    assert limiter.check("c") > 0.0            # global budget spent
    assert limiter.check("d") > 0.0            # global is exact: no new client gets in


def test_a_refused_request_records_nothing_in_either_window():
    limiter = TieredSlidingWindowLimiter(client_limit=1, global_limit=1, window_seconds=60)
    assert limiter.check("a") == 0.0
    assert limiter.check("a") > 0.0
    limiter.reset()
    assert len(limiter._clients) == 0
    assert len(limiter._global) == 0
    assert limiter.check("a") == 0.0


def test_the_window_rolls_and_refills():
    clock = Clock()
    limiter = TieredSlidingWindowLimiter(client_limit=2, global_limit=2, window_seconds=60, clock=clock)
    assert limiter.check("a") == 0.0
    assert limiter.check("a") == 0.0
    clock.now += 45
    assert limiter.check("a") == pytest.approx(15)
    assert limiter.check("b") == pytest.approx(15)
    clock.now += 16
    assert limiter.check("a") == 0.0
    assert limiter.check("b") == 0.0


def test_both_client_tables_are_bounded():
    limiter = TieredSlidingWindowLimiter(
        client_limit=1, global_limit=100, window_seconds=60, max_keys=2)
    for i in range(100):
        limiter.check(f"client-{i}")
    assert len(limiter._clients) <= 2
    assert len(limiter._global) <= 100


def test_concurrent_checks_spend_exactly_the_budget():
    limiter = TieredSlidingWindowLimiter(client_limit=5, global_limit=5, window_seconds=60)
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(20)

    def worker():
        barrier.wait()
        wait = limiter.check("same-client")
        with lock:
            results.append(wait)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(1 for wait in results if wait == 0.0) == 5
    assert sum(1 for wait in results if wait > 0.0) == 15


# ---------------------------------------------------------------------------
# who the budget belongs to
# ---------------------------------------------------------------------------
def test_forwarded_for_is_ignored_without_a_trusted_proxy():
    assert rate_limit.client_key(_request(forwarded="1.2.3.4")) == "9.9.9.9"
    assert rate_limit.client_key(_request(forwarded="5.6.7.8")) == "9.9.9.9"


def test_trusted_proxy_reads_from_the_right_not_the_caller_claim(monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 1)
    assert rate_limit.client_key(_request(forwarded="203.0.113.9")) == "203.0.113.9"
    # The caller wrote 1.2.3.4; the trusted proxy appended 203.0.113.9.
    assert rate_limit.client_key(_request(forwarded="1.2.3.4, 203.0.113.9")) == "203.0.113.9"
    assert rate_limit.client_key(_request(forwarded="9.8.7.6, 203.0.113.9")) == "203.0.113.9"


# ---------------------------------------------------------------------------
# the middleware covers every expensive route and refuses before the body
# ---------------------------------------------------------------------------
COMPUTE_PATHS = sorted(rate_limit.COMPUTE_PATHS)


@pytest.mark.parametrize("path", COMPUTE_PATHS)
def test_every_compute_path_is_limited(path):
    called = []

    async def app(scope, receive, send):
        called.append(True)
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = TieredSlidingWindowLimiter(1, 100, 60)
    middleware = ComputeRateLimitMiddleware(app, lambda: limiter)
    received = []
    first = asyncio.run(_call_middleware(middleware, _scope(path=path), received))
    second = asyncio.run(_call_middleware(middleware, _scope(path=path), received))

    assert first[0]["status"] == 200
    assert called == [True]
    assert second[0]["status"] == 429
    assert dict(second[0]["headers"])[b"retry-after"] == b"60"
    assert len(received) == 1       # the refused request never read its body


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH"])
def test_other_methods_are_not_charged(method):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = TieredSlidingWindowLimiter(1, 100, 60)
    middleware = ComputeRateLimitMiddleware(app, lambda: limiter)
    asyncio.run(_call_middleware(middleware, _scope(path="/api/analyze", method=method)))
    assert len(limiter._clients) == 0 and len(limiter._global) == 0


def test_a_post_to_a_non_compute_path_is_not_charged():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = TieredSlidingWindowLimiter(1, 100, 60)
    middleware = ComputeRateLimitMiddleware(app, lambda: limiter)
    asyncio.run(_call_middleware(middleware, _scope(path="/api/share")))
    assert len(limiter._clients) == 0 and len(limiter._global) == 0


def test_one_trailing_slash_spends_the_same_budget():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = TieredSlidingWindowLimiter(1, 100, 60)
    middleware = ComputeRateLimitMiddleware(app, lambda: limiter)
    first = asyncio.run(_call_middleware(middleware, _scope(path="/api/analyze")))
    second = asyncio.run(_call_middleware(middleware, _scope(path="/api/analyze/")))
    assert first[0]["status"] == 200 and second[0]["status"] == 429


def test_a_refused_compute_request_is_answered_without_reading_its_body(monkeypatch):
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(1, 100, 60))
    main_module._COMPUTE_LIMITER.check("9.9.9.9")

    sent = []

    async def receive():
        raise AssertionError("a refused compute request must not read its body")

    async def send(message):
        sent.append(message)

    scope = _scope(path="/api/export/pdf", headers=[
        (b"content-type", b"application/json"), (b"content-length", b"9000000")])
    asyncio.run(main_module.app(scope, receive, send))
    started = [m for m in sent if m["type"] == "http.response.start"]
    assert [m["status"] for m in started] == [429]
    headers = dict(started[0]["headers"])
    assert headers[b"retry-after"] == b"60"
    assert headers[b"cache-control"] == b"no-store"
    assert "Too many requests" in sent[-1]["body"].decode()


# ---------------------------------------------------------------------------
# through the real endpoints
# ---------------------------------------------------------------------------
def test_a_real_compute_endpoint_is_limited(client, monkeypatch):
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(2, 100, 60))

    assert client.post("/api/hypothesis-test", json=HYPOTHESIS).status_code == 200
    assert client.post("/api/hypothesis-test", json=HYPOTHESIS).status_code == 200
    refused = client.post("/api/hypothesis-test", json=HYPOTHESIS)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    assert refused.json()["detail"].startswith("Too many requests. Try again in ")


def test_a_malformed_body_is_refused_by_the_budget_not_by_validation(client, monkeypatch):
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(1, 100, 60))

    assert client.post("/api/hypothesis-test", json={}).status_code == 422
    refused = client.post("/api/hypothesis-test", json=HYPOTHESIS)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1


def test_an_oversized_body_is_refused_by_the_budget_before_the_size_cap(client, monkeypatch):
    monkeypatch.setattr(body_limit, "MAX_BODY_BYTES", 1024)
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(1, 100, 60))

    oversized = {"file_name": "d.csv", "v2": {"pad": "x" * 4096}}
    assert client.post("/api/export/pdf", json=oversized).status_code == 413
    assert client.post("/api/export/pdf", json=oversized).status_code == 429


def test_multiple_clients_have_separate_budgets(monkeypatch):
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(1, 100, 60))
    first = TestClient(main_module.app, client=("10.0.0.1", 50000))
    second = TestClient(main_module.app, client=("10.0.0.2", 50000))

    assert first.post("/api/hypothesis-test", json=HYPOTHESIS).status_code == 200
    assert first.post("/api/hypothesis-test", json=HYPOTHESIS).status_code == 429
    assert second.post("/api/hypothesis-test", json=HYPOTHESIS).status_code == 200


def test_global_budget_stops_a_crowd_of_clients(monkeypatch):
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(5, 2, 60))
    first = TestClient(main_module.app, client=("10.0.0.1", 50000))
    second = TestClient(main_module.app, client=("10.0.0.2", 50000))
    third = TestClient(main_module.app, client=("10.0.0.3", 50000))

    assert first.post("/api/hypothesis-test", json=HYPOTHESIS).status_code == 200
    assert second.post("/api/hypothesis-test", json=HYPOTHESIS).status_code == 200
    refused = third.post("/api/hypothesis-test", json=HYPOTHESIS)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1


def test_spoofed_forwarded_for_does_not_buy_a_new_budget(monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 0)
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(1, 100, 60))
    client = TestClient(main_module.app, client=("10.0.0.1", 50000))

    assert client.post(
        "/api/hypothesis-test", json=HYPOTHESIS, headers={"X-Forwarded-For": "1.1.1.1"}
    ).status_code == 200
    refused = client.post(
        "/api/hypothesis-test", json=HYPOTHESIS, headers={"X-Forwarded-For": "2.2.2.2"}
    )
    assert refused.status_code == 429


def test_a_trusted_proxy_uses_the_appended_address_and_ignores_the_left_claim(monkeypatch):
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 1)
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(1, 100, 60))
    client = TestClient(main_module.app, client=("10.0.0.1", 50000))

    assert client.post(
        "/api/hypothesis-test", json=HYPOTHESIS,
        headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.9"},
    ).status_code == 200
    refused = client.post(
        "/api/hypothesis-test", json=HYPOTHESIS,
        headers={"X-Forwarded-For": "2.2.2.2, 203.0.113.9"},
    )
    assert refused.status_code == 429


def test_concurrent_compute_requests_share_the_budget_exactly(monkeypatch):
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", TieredSlidingWindowLimiter(3, 100, 60))

    async def scenario():
        transport = ASGITransport(app=main_module.app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            responses = await asyncio.gather(*[
                client.post("/api/hypothesis-test", json=HYPOTHESIS) for _ in range(12)
            ])
        return [r.status_code for r in responses]

    statuses = asyncio.run(scenario())
    assert statuses.count(200) == 3
    assert statuses.count(429) == 9
