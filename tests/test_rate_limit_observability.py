"""Observability tests for the rate limiters: metrics, logs and health status.

Memory-backend tests run anywhere. Redis metrics, failure categories, circuit
transitions, recovery and readiness tests use a real Redis server
(``DATALENS_TEST_REDIS_URL``) with the same skip/required policy as
``tests/test_distributed_rate_limit.py``. Each Redis test uses a unique key
prefix and deletes only keys under that prefix.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import time
import uuid

import pytest
import redis
import redis.asyncio as redis_asyncio
from fastapi import HTTPException
from starlette.requests import Request

from app import main as main_module
from app import rate_limit
from app.rate_limit import (
    LIMITER_ROLE_COMPUTE,
    LIMITER_ROLE_SHARE_CREATE,
    LIMITER_ROLE_SHARE_READ,
    ComputeRateLimitMiddleware,
    RateLimitUnavailable,
    RedisSlidingWindowLimiter,
    RedisTieredSlidingWindowLimiter,
    ShareCreateRateLimitMiddleware,
    SlidingWindowLimiter,
    TieredSlidingWindowLimiter,
)

SECRET_CLIENT_IP = "198.51.100.77"
SECRET_FORWARDED = "203.0.113.55"
SECRET_COOKIE = "datalens_client=super-secret-session-token"
SECRET_AUTH = "Bearer super-secret-bearer-token"
SECRET_BODY = "TOP-SECRET-UPLOAD-CONTENT"
CLEAN_V2 = {
    "profile": {"columns": ["Region", "Sales"]},
    "filterable_data": {"available": True, "rows": [{"Region": "West", "Sales": 10}]},
}
SAFE_LIMITERS = {"share_create", "share_read", "compute", "other"}
SAFE_BACKENDS = {"memory", "redis", "other"}
SAFE_OUTCOMES = {"allowed", "rejected_429", "rejected_503"}


# ---------------------------------------------------------------------------
# fixtures and helpers
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def redis_url():
    url = os.environ.get("DATALENS_TEST_REDIS_URL")
    if not url:
        if os.environ.get("DATALENS_TEST_REDIS_REQUIRED") == "1":
            pytest.fail(
                "DATALENS_TEST_REDIS_URL is required when "
                "DATALENS_TEST_REDIS_REQUIRED=1; missing configuration must fail."
            )
        pytest.skip("DATALENS_TEST_REDIS_URL is not set; real Redis tests are skipped locally")
    try:
        client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        client.ping()
        client.close()
    except Exception as exc:  # noqa: BLE001 - fail with a clear connection error
        pytest.fail(f"Cannot connect to Redis for observability tests: {exc}")
    return url


@pytest.fixture
def admin(redis_url):
    client = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
    yield client
    client.close()


@pytest.fixture
def prefix(redis_url):
    value = f"datalens:test:{uuid.uuid4().hex[:12]}"
    yield value
    cleanup = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
    try:
        keys = list(cleanup.scan_iter(match=f"{{{value}:*", count=500))
        if keys:
            cleanup.delete(*keys)
    finally:
        cleanup.close()


@pytest.fixture(autouse=True)
def clean_metrics():
    rate_limit.reset_metrics()
    yield


@pytest.fixture
def limiter_factory(prefix, redis_url):
    created = []
    counter = {"n": 0}

    def factory(kind="tiered", *, role=LIMITER_ROLE_COMPUTE, url=None, **kwargs):
        counter["n"] += 1
        namespace = kwargs.pop("namespace", f"{prefix}:{kind}-{counter['n']}")
        if kind == "tiered":
            limiter = RedisTieredSlidingWindowLimiter(
                kwargs.pop("client_limit", 100),
                kwargs.pop("global_limit", 100),
                kwargs.pop("window_seconds", 60.0),
                url or redis_url,
                namespace=namespace,
                role=role,
                **kwargs,
            )
        else:
            limiter = RedisSlidingWindowLimiter(
                kwargs.pop("limit", 100),
                kwargs.pop("window_seconds", 60.0),
                url or redis_url,
                namespace=namespace,
                role=role,
                **kwargs,
            )
        created.append(limiter)
        return limiter

    yield factory
    for limiter in created:
        try:
            asyncio.run(limiter.aclose())
        except Exception:
            try:
                limiter.close()
            except Exception:
                pass


def _closed_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _scope(path="/api/analyze", method="POST", client=(SECRET_CLIENT_IP, 1234), headers=None):
    base_headers = [
        (b"content-type", b"application/json"),
        (b"cookie", SECRET_COOKIE.encode()),
        (b"authorization", SECRET_AUTH.encode()),
        (b"x-forwarded-for", SECRET_FORWARDED.encode()),
    ]
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers if headers is not None else base_headers,
        "client": client,
        "server": ("testserver", 80),
    }


async def _call_middleware(middleware, scope):
    sent = []

    async def receive():
        return {"type": "http.request", "body": SECRET_BODY.encode(), "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(scope, receive, send)
    return sent


def _dummy_app(calls=None):
    async def app(scope, receive, send):
        if calls is not None:
            calls.append(True)
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


def _samples(snapshot, kind, name, **labels):
    matches = []
    for sample in snapshot[kind]:
        if sample["name"] != name:
            continue
        if all(sample["labels"].get(key) == value for key, value in labels.items()):
            matches.append(sample)
    return matches


def _counter(snapshot, name, **labels):
    return sum(sample["value"] for sample in _samples(snapshot, "counters", name, **labels))


def _histogram(snapshot, name, **labels):
    samples = _samples(snapshot, "histograms", name, **labels)
    assert len(samples) == 1, samples
    return samples[0]


def _log_text(caplog):
    return "\n".join(record.getMessage() for record in caplog.records)


def _event_records(caplog, event):
    needle = f"event={event}"
    return [record for record in caplog.records if needle in record.getMessage()]


def _keys(admin, prefix):
    return list(admin.scan_iter(match=f"{{{prefix}:*", count=500))


def _assert_safe_metric_labels(snapshot):
    for sample in snapshot["counters"] + snapshot["histograms"]:
        labels = sample["labels"]
        if "backend" in labels:
            assert labels["backend"] in SAFE_BACKENDS
        if "limiter" in labels:
            assert labels["limiter"] in SAFE_LIMITERS
        if "outcome" in labels:
            assert labels["outcome"] in SAFE_OUTCOMES
        for key, value in labels.items():
            assert key in {
                "backend",
                "limiter",
                "outcome",
                "category",
                "operation",
                "transition",
            }
            assert SECRET_CLIENT_IP not in value
            assert SECRET_FORWARDED not in value
            assert "http" not in value
            assert "/" not in value
            assert "client-" not in value


# ---------------------------------------------------------------------------
# memory backend metrics and logs
# ---------------------------------------------------------------------------
def test_memory_allowed_and_429_metrics_and_logs_only_rejections(caplog):
    limiter = SlidingWindowLimiter(1, 60, role=LIMITER_ROLE_SHARE_CREATE)
    middleware = ShareCreateRateLimitMiddleware(_dummy_app(), lambda: limiter)
    scope = _scope(path="/api/share")

    async def scenario():
        return await asyncio.gather(
            _call_middleware(middleware, scope),
            _call_middleware(middleware, scope),
        )

    with caplog.at_level(logging.INFO, logger="app.rate_limit"):
        first, second = asyncio.run(scenario())

    statuses = sorted([first[0]["status"], second[0]["status"]])
    assert statuses == [200, 429]
    refused = first if first[0]["status"] == 429 else second
    assert dict(refused[0]["headers"])[b"retry-after"] == b"60"
    assert json.loads(refused[-1]["body"])["detail"].startswith("Too many requests. Try again in ")

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="share_create",
        outcome="allowed",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="share_create",
        outcome="rejected_429",
    ) == 1
    assert _samples(snapshot, "counters", "rate_limit_requests_total", outcome="rejected_503") == []
    assert snapshot["histograms"] == []          # memory backend has no Redis latency metric

    rejected = _event_records(caplog, "request_rejected")
    assert len(rejected) == 1
    message = rejected[0].getMessage()
    assert "backend=memory" in message
    assert "limiter=share_create" in message
    assert "outcome=rejected_429" in message
    assert "reason=budget_exceeded" in message
    assert _event_records(caplog, "request_allowed") == []     # successful requests stay quiet

    text = _log_text(caplog)
    for secret in (
        SECRET_CLIENT_IP,
        SECRET_FORWARDED,
        "super-secret-session-token",
        "super-secret-bearer-token",
        SECRET_BODY,
        "/api/share",
    ):
        assert secret not in text


def test_memory_compute_and_share_read_record_metrics():
    compute = TieredSlidingWindowLimiter(1, 100, 60, role=LIMITER_ROLE_COMPUTE)
    middleware = ComputeRateLimitMiddleware(_dummy_app(), lambda: compute)
    scope = _scope()

    async def scenario():
        return [
            (await _call_middleware(middleware, scope))[0]["status"],
            (await _call_middleware(middleware, scope))[0]["status"],
        ]

    assert asyncio.run(scenario()) == [200, 429]
    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="compute",
        outcome="allowed",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="compute",
        outcome="rejected_429",
    ) == 1

    rate_limit.reset_metrics()
    share_read = SlidingWindowLimiter(1, 60, role=LIMITER_ROLE_SHARE_READ)
    request = Request(_scope(path="/api/share/token", method="GET"))
    main_module._enforce_rate_limit(share_read, request, LIMITER_ROLE_SHARE_READ)
    with pytest.raises(HTTPException) as exc:
        main_module._enforce_rate_limit(share_read, request, LIMITER_ROLE_SHARE_READ)
    assert exc.value.status_code == 429
    assert exc.value.detail.startswith("Too many requests. Try again in ")

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="share_read",
        outcome="allowed",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="share_read",
        outcome="rejected_429",
    ) == 1


# ---------------------------------------------------------------------------
# real Redis metrics, failures and circuit breaker
# ---------------------------------------------------------------------------
def test_redis_allowed_429_latency_and_bounded_cardinality(limiter_factory, caplog):
    limiter = limiter_factory(
        "tiered",
        role=LIMITER_ROLE_COMPUTE,
        client_limit=1,
        global_limit=100,
        window_seconds=60.0,
    )
    middleware = ComputeRateLimitMiddleware(_dummy_app(), lambda: limiter)

    with caplog.at_level(logging.WARNING, logger="app.rate_limit"):
        async def scenario():
            same = _scope()
            statuses = [
                (await _call_middleware(middleware, same))[0]["status"],
                (await _call_middleware(middleware, same))[0]["status"],
            ]
            for index in range(25):
                scope = _scope(client=(f"192.0.2.{index + 1}", 5000))
                statuses.append((await _call_middleware(middleware, scope))[0]["status"])
            return statuses

        statuses = asyncio.run(scenario())

    assert statuses[:2] == [200, 429]
    assert statuses[2:] == [200] * 25

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="allowed",
    ) == 26
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="rejected_429",
    ) == 1
    histogram = _histogram(
        snapshot,
        "rate_limit_redis_command_latency_seconds",
        backend="redis",
        limiter="compute",
    )
    assert histogram["count"] == 27
    assert histogram["sum"] > 0.0
    assert set(histogram["labels"]) == {"backend", "limiter"}
    bucket_counts = [bucket["count"] for bucket in histogram["buckets"]]
    assert bucket_counts == sorted(bucket_counts)
    assert bucket_counts[-1] == histogram["count"]

    # Many distinct clients and headers must not create new label sets or leak data.
    assert len(snapshot["counters"]) == 2
    assert len(snapshot["histograms"]) == 1
    _assert_safe_metric_labels(snapshot)
    serialized = json.dumps(snapshot)
    for secret in (
        SECRET_CLIENT_IP,
        SECRET_FORWARDED,
        "192.0.2.",
        "super-secret-session-token",
        "super-secret-bearer-token",
        SECRET_BODY,
        "/api/",
    ):
        assert secret not in serialized

    rejected = _event_records(caplog, "request_rejected")
    assert len(rejected) == 1
    message = rejected[0].getMessage()
    assert "backend=redis" in message and "limiter=compute" in message
    text = _log_text(caplog)
    for secret in (SECRET_CLIENT_IP, SECRET_FORWARDED, "192.0.2.", SECRET_COOKIE, SECRET_AUTH, SECRET_BODY):
        assert secret not in text


def test_client_index_exhaustion_metric_and_safe_log(limiter_factory, caplog):
    limiter = limiter_factory(
        "tiered",
        role=LIMITER_ROLE_COMPUTE,
        client_limit=1,
        global_limit=100,
        window_seconds=60.0,
        max_keys=2,
    )
    with caplog.at_level(logging.WARNING, logger="app.rate_limit"):
        assert limiter.check("client-1") == 0.0
        assert limiter.check("client-2") == 0.0
        assert limiter.check("client-3") > 0.0          # client index is full
        assert limiter.check("client-1") > 0.0          # ordinary per-client refusal

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="allowed",
    ) == 2
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="rejected_429",
    ) == 2
    assert _counter(
        snapshot,
        "rate_limit_client_index_exhausted_total",
        backend="redis",
        limiter="compute",
    ) == 1

    exhaustion_logs = _event_records(caplog, "client_index_exhausted")
    assert len(exhaustion_logs) == 1
    message = exhaustion_logs[0].getMessage()
    assert "backend=redis" in message and "limiter=compute" in message
    rejections = [record.getMessage() for record in _event_records(caplog, "request_rejected")]
    assert len(rejections) == 2
    assert sum("reason=client_index_exhausted" in line for line in rejections) == 1
    assert sum("reason=budget_exceeded" in line for line in rejections) == 1
    text = _log_text(caplog)
    for raw_client in ("client-1", "client-2", "client-3"):
        assert raw_client not in text


def test_redis_script_failure_category_circuit_open_and_safe_log(limiter_factory, admin, caplog):
    limiter = limiter_factory(
        "tiered",
        role=LIMITER_ROLE_COMPUTE,
        client_limit=5,
        global_limit=10,
        window_seconds=60.0,
        retry_seconds=5.0,
    )
    digest = hashlib.sha256(b"client-a").hexdigest()
    bad_key = limiter._key(digest)
    admin.set(bad_key, "not-a-sorted-set")

    with caplog.at_level(logging.INFO, logger="app.rate_limit"):
        with pytest.raises(RateLimitUnavailable) as exc:
            limiter.check("client-a")

        assert exc.value.error_category == "script"
        assert limiter.circuit_state == "open"

        # While the circuit is open, the next request fails closed immediately
        # without another Redis command or another failure/latency sample.
        with pytest.raises(RateLimitUnavailable) as second:
            limiter.check("client-a")
        assert second.value.error_category == "circuit_open"

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_redis_failures_total",
        backend="redis",
        limiter="compute",
        category="script",
        operation="script",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_circuit_breaker_transitions_total",
        backend="redis",
        limiter="compute",
        transition="open",
    ) == 1
    assert _histogram(
        snapshot,
        "rate_limit_redis_command_latency_seconds",
        backend="redis",
        limiter="compute",
    )["count"] == 1
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="allowed",
    ) == 0

    failures = _event_records(caplog, "redis_failure")
    assert len(failures) == 1
    failure_message = failures[0].getMessage()
    assert "backend=redis" in failure_message
    assert "limiter=compute" in failure_message
    assert "error_category=script" in failure_message
    assert "operation=script" in failure_message
    transitions = _event_records(caplog, "circuit_breaker_transition")
    assert len(transitions) == 1
    assert "transition=open" in transitions[0].getMessage()

    text = _log_text(caplog)
    for secret in ("WRONGTYPE", "not-a-sorted-set", digest, bad_key, "127.0.0.1", "redis://"):
        assert secret not in text


def test_redis_connection_failure_503_metric_and_safe_log(limiter_factory, caplog):
    port = _closed_port()
    bad_url = f"redis://:super-secret-password@127.0.0.1:{port}/0"
    limiter = limiter_factory(
        "tiered",
        role=LIMITER_ROLE_COMPUTE,
        url=bad_url,
        timeout_seconds=0.1,
        retry_seconds=0.2,
        unavailable_retry_after_seconds=7,
    )
    middleware = ComputeRateLimitMiddleware(_dummy_app(), lambda: limiter)
    scope = _scope()

    with caplog.at_level(logging.INFO, logger="app.rate_limit"):
        first = asyncio.run(_call_middleware(middleware, scope))
        second = asyncio.run(_call_middleware(middleware, scope))

    assert first[0]["status"] == 503
    assert second[0]["status"] == 503
    headers = dict(first[0]["headers"])
    assert headers[b"retry-after"] == b"7"
    assert headers[b"cache-control"] == b"no-store"
    body = first[-1]["body"].decode()
    assert json.loads(body)["detail"] == rate_limit.UNAVAILABLE_DETAIL
    for secret in ("redis", "127.0.0.1", str(port), "super-secret-password", "ConnectionError"):
        assert secret not in body

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="rejected_503",
    ) == 2
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="allowed",
    ) == 0
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="rejected_429",
    ) == 0
    assert _counter(
        snapshot,
        "rate_limit_redis_failures_total",
        backend="redis",
        limiter="compute",
        category="connection",
        operation="script",
    ) == 1
    assert _histogram(
        snapshot,
        "rate_limit_redis_command_latency_seconds",
        backend="redis",
        limiter="compute",
    )["count"] == 1
    assert _counter(
        snapshot,
        "rate_limit_circuit_breaker_transitions_total",
        backend="redis",
        limiter="compute",
        transition="open",
    ) == 1

    unavailable = _event_records(caplog, "request_unavailable")
    assert len(unavailable) == 2
    messages = [record.getMessage() for record in unavailable]
    assert sum("error_category=connection" in line for line in messages) == 1
    assert sum("error_category=circuit_open" in line for line in messages) == 1
    assert len(_event_records(caplog, "redis_failure")) == 1
    assert len(_event_records(caplog, "circuit_breaker_transition")) == 1

    text = _log_text(caplog)
    for secret in ("super-secret-password", bad_url, "127.0.0.1", str(port), "ConnectionRefused", "Traceback"):
        assert secret not in text


def test_redis_timeout_retry_and_recovery_transitions_real_redis(limiter_factory, admin, caplog):
    limiter = limiter_factory(
        "tiered",
        role=LIMITER_ROLE_COMPUTE,
        client_limit=5,
        global_limit=10,
        window_seconds=60.0,
        timeout_seconds=0.1,
        retry_seconds=0.2,
    )
    assert limiter.check("client") == 0.0

    with caplog.at_level(logging.INFO, logger="app.rate_limit"):
        admin.execute_command("CLIENT", "PAUSE", "350", "ALL")
        with pytest.raises(RateLimitUnavailable) as exc:
            limiter.check("client")
        assert exc.value.error_category == "timeout"
        assert limiter.circuit_state == "open"

        time.sleep(0.55)
        try:
            admin.execute_command("CLIENT", "UNPAUSE")
        except redis.RedisError:
            pass
        assert limiter.check("client") == 0.0
        assert limiter.circuit_state == "closed"

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_redis_failures_total",
        backend="redis",
        limiter="compute",
        category="timeout",
        operation="script",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_circuit_breaker_transitions_total",
        backend="redis",
        limiter="compute",
        transition="open",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_circuit_breaker_transitions_total",
        backend="redis",
        limiter="compute",
        transition="retry",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_circuit_breaker_transitions_total",
        backend="redis",
        limiter="compute",
        transition="recovery",
    ) == 1
    assert _histogram(
        snapshot,
        "rate_limit_redis_command_latency_seconds",
        backend="redis",
        limiter="compute",
    )["count"] == 3
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="allowed",
    ) == 2

    transitions = [record.getMessage() for record in _event_records(caplog, "circuit_breaker_transition")]
    assert len(transitions) == 3
    assert sum("transition=open" in line for line in transitions) == 1
    assert sum("transition=retry" in line for line in transitions) == 1
    assert sum("transition=recovery" in line for line in transitions) == 1


def test_failed_initialization_metric_and_safe_log_with_retry_real_redis(limiter_factory, monkeypatch, caplog):
    limiter = limiter_factory(
        "tiered",
        role=LIMITER_ROLE_COMPUTE,
        client_limit=5,
        global_limit=10,
        window_seconds=60.0,
    )
    real_async_register = redis_asyncio.Redis.register_script
    attempts = {"count": 0}

    def flaky_register(client, script):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError(
                "simulated failure redis://:super-secret-password@127.0.0.1:6379/0"
            )
        return real_async_register(client, script)

    monkeypatch.setattr(redis_asyncio.Redis, "register_script", flaky_register)

    with caplog.at_level(logging.ERROR, logger="app.rate_limit"):
        with pytest.raises(RuntimeError):
            limiter.check("client")
        assert limiter._clients_state is None
        assert limiter.check("client") == 0.0

    snapshot = rate_limit.metrics_snapshot()
    assert _counter(
        snapshot,
        "rate_limit_redis_initialization_failures_total",
        backend="redis",
        limiter="compute",
        category="script_registration",
    ) == 1
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="redis",
        limiter="compute",
        outcome="allowed",
    ) == 1
    init_logs = _event_records(caplog, "redis_initialization_failed")
    assert len(init_logs) == 1
    message = init_logs[0].getMessage()
    assert "backend=redis" in message
    assert "limiter=compute" in message
    assert "error_category=script_registration" in message
    text = _log_text(caplog)
    for secret in ("simulated failure", "super-secret-password", "127.0.0.1", "redis://"):
        assert secret not in text


# ---------------------------------------------------------------------------
# health and readiness endpoints
# ---------------------------------------------------------------------------
def test_health_memory_is_ready_and_health_checks_do_not_spend_budget(client, metrics_auth, monkeypatch):
    create = SlidingWindowLimiter(1, 60, role=LIMITER_ROLE_SHARE_CREATE)
    read = SlidingWindowLimiter(5, 60, role=LIMITER_ROLE_SHARE_READ)
    compute = TieredSlidingWindowLimiter(1, 100, 60, role=LIMITER_ROLE_COMPUTE)
    monkeypatch.setattr(main_module, "_SHARE_CREATE_LIMITER", create)
    monkeypatch.setattr(main_module, "_SHARE_READ_LIMITER", read)
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", compute)

    assert client.get("/api/health").json() == {
        "status": "ok",
        "max_file_mb": main_module.MAX_FILE_SIZE_MB,
    }
    ready = client.get("/api/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "ready"
    diag = body["limiter"]
    assert diag["backend"] == "memory"
    assert diag["operational"] is True
    assert diag["redis_reachable"] is None
    assert diag["circuit_breaker"] == "not_applicable"
    assert diag["error_category"] is None
    assert {entry["limiter"] for entry in diag["limiters"]} == {"share_create", "share_read", "compute"}

    metrics = client.get("/api/health/metrics", headers=metrics_auth)
    assert metrics.status_code == 200
    assert metrics.headers["cache-control"] == "no-store"
    assert metrics.json() == {"rate_limit": {"counters": [], "histograms": []}}

    # Repeated health calls must not touch the limiter or its budget.
    for _ in range(3):
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/health/ready").status_code == 200
        assert client.get("/api/health/metrics", headers=metrics_auth).status_code == 200
    assert client.get("/api/health/metrics", headers=metrics_auth).json()["rate_limit"]["counters"] == []

    payload = {"file_name": "d.csv", "kpis": {}, "v2": CLEAN_V2}
    assert client.post("/api/share", json=payload).status_code == 200
    assert client.post("/api/share", json=payload).status_code == 429

    served = client.get("/api/health/metrics", headers=metrics_auth)
    assert served.status_code == 200
    counters = served.json()["rate_limit"]["counters"]
    by_outcome = {
        sample["labels"]["outcome"]: sample["value"]
        for sample in counters
        if sample["name"] == "rate_limit_requests_total"
        and sample["labels"]["limiter"] == "share_create"
    }
    assert by_outcome == {"allowed": 1, "rejected_429": 1}


def test_health_redis_outage_keeps_liveness_and_hides_details(client, metrics_auth, limiter_factory, monkeypatch, caplog):
    port = _closed_port()
    bad_url = f"redis://:super-secret-password@127.0.0.1:{port}/0"
    create = limiter_factory(
        "simple", role=LIMITER_ROLE_SHARE_CREATE, url=bad_url, limit=10,
        timeout_seconds=0.1, retry_seconds=0.1,
    )
    read = limiter_factory(
        "simple", role=LIMITER_ROLE_SHARE_READ, url=bad_url, limit=10,
        timeout_seconds=0.1, retry_seconds=0.1,
    )
    compute = limiter_factory(
        "tiered", role=LIMITER_ROLE_COMPUTE, url=bad_url, client_limit=10,
        global_limit=100, timeout_seconds=0.1, retry_seconds=0.1,
    )
    monkeypatch.setattr(main_module, "_SHARE_CREATE_LIMITER", create)
    monkeypatch.setattr(main_module, "_SHARE_READ_LIMITER", read)
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", compute)

    with caplog.at_level(logging.INFO, logger="app.rate_limit"):
        live = client.get("/api/health")
        ready = client.get("/api/health/ready")
        metrics = client.get("/api/health/metrics", headers=metrics_auth)

    # Liveness never depends on Redis availability.
    assert live.status_code == 200
    assert live.json()["status"] == "ok"

    assert ready.status_code == 503
    body = ready.json()
    assert body["status"] == "not_ready"
    diag = body["limiter"]
    assert diag["backend"] == "redis"
    assert diag["operational"] is False
    assert diag["redis_reachable"] is False
    assert diag["circuit_breaker"] == "closed"        # PING does not open the circuit
    assert diag["error_category"] in {"connection", "timeout"}
    assert all(entry["circuit_breaker"] == "closed" for entry in diag["limiters"])

    assert metrics.status_code == 200
    assert metrics.json() == {"rate_limit": {"counters": [], "histograms": []}}

    combined = ready.text + metrics.text
    for secret in (
        "super-secret-password",
        "redis://",
        "127.0.0.1",
        str(port),
        "ConnectionRefused",
        "Traceback",
        "redis.exceptions",
    ):
        assert secret not in combined
    # Readiness probes are side-effect free for logs too: no noisy limiter logs.
    assert _log_text(caplog) == ""
    assert create.circuit_state == "closed" and read.circuit_state == "closed"
    assert compute.circuit_state == "closed"


def test_health_redis_ready_outage_and_recovery_real_redis(
    client, metrics_auth, limiter_factory, admin, prefix, monkeypatch
):
    create = limiter_factory(
        "simple", role=LIMITER_ROLE_SHARE_CREATE, limit=5, timeout_seconds=0.1, retry_seconds=0.2
    )
    read = limiter_factory(
        "simple", role=LIMITER_ROLE_SHARE_READ, limit=5, timeout_seconds=0.1, retry_seconds=0.2
    )
    compute = limiter_factory(
        "tiered",
        role=LIMITER_ROLE_COMPUTE,
        client_limit=10,
        global_limit=100,
        timeout_seconds=0.1,
        retry_seconds=0.2,
    )
    monkeypatch.setattr(main_module, "_SHARE_CREATE_LIMITER", create)
    monkeypatch.setattr(main_module, "_SHARE_READ_LIMITER", read)
    monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", compute)

    ready = client.get("/api/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "ready"
    diag = body["limiter"]
    assert diag["backend"] == "redis"
    assert diag["operational"] is True
    assert diag["redis_reachable"] is True
    assert diag["circuit_breaker"] == "closed"
    assert diag["error_category"] is None

    # Health calls do not create rate-limit keys, do not spend budgets and do
    # not add request/latency metrics.
    for _ in range(3):
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/health/ready").status_code == 200
        assert client.get("/api/health/metrics", headers=metrics_auth).status_code == 200
    assert _keys(admin, prefix) == []
    assert client.get("/api/health/metrics", headers=metrics_auth).json() == {
        "rate_limit": {"counters": [], "histograms": []}
    }
    assert compute.check("health-client") == 0.0
    assert compute.check("health-client") == 0.0

    # Real outage: pause Redis long enough to hit the script timeout. The
    # circuit opens and readiness reports 503 while liveness stays 200.
    try:
        admin.execute_command("CLIENT", "PAUSE", "450", "ALL")
        with pytest.raises(RateLimitUnavailable) as exc:
            compute.check("outage-client")
        assert exc.value.error_category == "timeout"
        assert compute.circuit_state == "open"

        outage = client.get("/api/health/ready")
        assert outage.status_code == 503
        outage_diag = outage.json()["limiter"]
        assert outage_diag["backend"] == "redis"
        assert outage_diag["operational"] is False
        assert outage_diag["redis_reachable"] is False
        assert outage_diag["circuit_breaker"] == "open"
        assert outage_diag["error_category"] == "timeout"
        assert client.get("/api/health").status_code == 200

        time.sleep(0.55)
        try:
            admin.execute_command("CLIENT", "UNPAUSE")
        except redis.RedisError:
            pass

        # After the cooldown the next request will probe; Redis PING succeeds,
        # so readiness recovers without waiting for protected traffic.
        recovered = client.get("/api/health/ready")
        assert recovered.status_code == 200
        recovered_diag = recovered.json()["limiter"]
        assert recovered_diag["operational"] is True
        assert recovered_diag["redis_reachable"] is True
        assert recovered_diag["circuit_breaker"] == "half_open"

        assert compute.check("outage-client") == 0.0
        assert compute.circuit_state == "closed"
        final = client.get("/api/health/ready")
        assert final.status_code == 200
        assert final.json()["limiter"]["circuit_breaker"] == "closed"
    finally:
        try:
            admin.execute_command("CLIENT", "UNPAUSE")
        except redis.RedisError:
            pass


# ---------------------------------------------------------------------------
# bounded metric cardinality under diverse client input
# ---------------------------------------------------------------------------
def test_metric_cardinality_stays_bounded_across_many_clients_paths_and_headers(caplog):
    limiter = SlidingWindowLimiter(2, 60, role=LIMITER_ROLE_COMPUTE)
    middleware = ComputeRateLimitMiddleware(_dummy_app(), lambda: limiter)
    paths = sorted(rate_limit.COMPUTE_PATHS)
    clients = [f"198.51.100.{index}" for index in range(1, 41)]

    with caplog.at_level(logging.WARNING, logger="app.rate_limit"):
        async def scenario():
            statuses = []
            for round_index in range(3):
                for index, client_ip in enumerate(clients):
                    scope = _scope(
                        path=paths[(index + round_index) % len(paths)],
                        client=(client_ip, 4000 + index),
                        headers=[
                            (b"content-type", b"application/json"),
                            (b"x-forwarded-for", f"203.0.113.{index}".encode()),
                            (b"cookie", f"datalens_client=session-{index}".encode()),
                            (b"authorization", f"Bearer token-{index}".encode()),
                        ],
                    )
                    sent = await _call_middleware(middleware, scope)
                    statuses.append(sent[0]["status"])
            return statuses

        statuses = asyncio.run(scenario())

    assert statuses.count(200) == 80
    assert statuses.count(429) == 40

    snapshot = rate_limit.metrics_snapshot()
    assert len(snapshot["counters"]) == 2
    assert snapshot["histograms"] == []
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="compute",
        outcome="allowed",
    ) == 80
    assert _counter(
        snapshot,
        "rate_limit_requests_total",
        backend="memory",
        limiter="compute",
        outcome="rejected_429",
    ) == 40
    _assert_safe_metric_labels(snapshot)
    serialized = json.dumps(snapshot)
    for secret in ("198.51.100.", "203.0.113.", "session-", "token-", "/api/", SECRET_BODY):
        assert secret not in serialized

    text = _log_text(caplog)
    rejections = _event_records(caplog, "request_rejected")
    assert len(rejections) == 40
    for secret in ("198.51.100.", "203.0.113.", "session-", "token-", "/api/", SECRET_BODY):
        assert secret not in text
