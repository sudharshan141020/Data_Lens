"""Live Redis-backed rate-limit tests.

These tests need a real Redis server (``DATALENS_TEST_REDIS_URL``). They are
skipped locally when no URL is configured; CI sets the URL and
``DATALENS_TEST_REDIS_REQUIRED=1`` so a missing or broken Redis service fails
instead of silently skipping. A real Redis server is used for all shared
counter, expiry, concurrency and multiple-process checks; no mocked Redis
counts as evidence.

Every test uses its own key prefix and deletes only keys under that prefix.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import redis
import redis.asyncio as redis_asyncio
from fastapi import HTTPException
from starlette.requests import Request

from app import main as main_module
from app import rate_limit
from app.rate_limit import (
    ComputeRateLimitMiddleware,
    RateLimitConfigurationError,
    RateLimitUnavailable,
    RedisSlidingWindowLimiter,
    RedisTieredSlidingWindowLimiter,
    ShareCreateRateLimitMiddleware,
    SlidingWindowLimiter,
    TieredSlidingWindowLimiter,
    build_limiters,
    load_rate_limit_config,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HYPOTHESIS = {
    "group_column": "g",
    "outcome_column": "o",
    "group_a": "A",
    "group_b": "B",
    "groups": ["A"] * 5 + ["B"] * 5,
    "outcomes": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
}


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
        pytest.fail(f"Cannot connect to Redis for rate-limit tests: {exc}")
    return url


@pytest.fixture
def prefix(redis_url):
    value = f"datalens:test:{uuid.uuid4().hex[:12]}"
    yield value
    admin = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
    try:
        keys = list(admin.scan_iter(match=f"{{{value}:*", count=500))
        if keys:
            admin.delete(*keys)
    finally:
        admin.close()


@pytest.fixture
def redis_limiters(redis_url, prefix):
    """Factory for real Redis limiters; closes their clients after the test."""
    created = []

    def tiered(client_limit, global_limit, window_seconds=60.0, **kwargs):
        namespace = kwargs.pop("namespace", f"{prefix}:compute")
        url = kwargs.pop("url", redis_url)
        limiter = RedisTieredSlidingWindowLimiter(
            client_limit,
            global_limit,
            window_seconds,
            url,
            namespace=namespace,
            **kwargs,
        )
        created.append(limiter)
        return limiter

    def simple(limit, window_seconds=60.0, **kwargs):
        namespace = kwargs.pop("namespace", f"{prefix}:share")
        limiter = RedisSlidingWindowLimiter(
            limit,
            window_seconds,
            redis_url,
            namespace=namespace,
            **kwargs,
        )
        created.append(limiter)
        return limiter

    tiered.simple = simple
    yield tiered
    for limiter in created:
        try:
            asyncio.run(limiter.aclose())
        except Exception:
            try:
                limiter.close()
            except Exception:
                pass


@pytest.fixture
def admin(redis_url):
    client = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
    yield client
    client.close()


def _scope(path="/api/analyze", method="POST", client=("9.9.9.9", 1234), headers=None):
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
        "headers": headers or [(b"content-type", b"application/json")],
        "client": client,
        "server": ("testserver", 80),
    }


async def _call_middleware(middleware, scope, received=None):
    sent = []

    async def receive():
        if received is not None:
            received.append(True)
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    await middleware(scope, receive, send)
    return sent


def _keys(admin, prefix):
    return list(admin.scan_iter(match=f"{{{prefix}:*", count=500))


def _post_json(port, path, payload, headers=None):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def _wait_for_health(port, process, timeout=20):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            output = process.stdout.read() if process.stdout else ""
            raise AssertionError(f"API process exited early: {output}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
                if response.status == 200:
                    return
        except Exception as exc:  # noqa: BLE001 - process may still be starting
            last_error = exc
        time.sleep(0.1)
    raise AssertionError(f"API on port {port} did not become healthy: {last_error}")


# ---------------------------------------------------------------------------
# configuration: explicit, validated and secret-safe
# ---------------------------------------------------------------------------
def test_default_backend_is_memory_when_redis_is_not_configured(monkeypatch):
    monkeypatch.delenv("DATALENS_RATE_LIMIT_BACKEND", raising=False)
    monkeypatch.delenv("DATALENS_RATE_LIMIT_REDIS_URL", raising=False)
    config = load_rate_limit_config()
    assert config.backend == "memory"
    assert config.redis_url is None

    share_create, share_read, compute = build_limiters(config)
    assert isinstance(share_create, SlidingWindowLimiter)
    assert isinstance(share_read, SlidingWindowLimiter)
    assert isinstance(compute, TieredSlidingWindowLimiter)


def test_redis_configuration_loads_all_settings(monkeypatch):
    monkeypatch.setenv("DATALENS_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_URL", "redis://:secret@example.test:6380/4")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_KEY_PREFIX", "datalens:test-prefix")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_MAX_CLIENTS", "321")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS", "0.25")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS", "0.75")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS", "9")

    config = load_rate_limit_config()
    assert config.backend == "redis"
    assert config.redis_url == "redis://:secret@example.test:6380/4"
    assert config.key_prefix == "datalens:test-prefix"
    assert config.max_clients == 321
    assert config.redis_timeout_seconds == 0.25
    assert config.redis_retry_seconds == 0.75
    assert config.unavailable_retry_after_seconds == 9


@pytest.mark.parametrize(
    "settings",
    [
        {"DATALENS_RATE_LIMIT_BACKEND": "memcached"},
        {"DATALENS_RATE_LIMIT_BACKEND": "redis"},
        {"DATALENS_RATE_LIMIT_BACKEND": "redis", "DATALENS_RATE_LIMIT_REDIS_URL": "http://localhost:6379/0"},
        {"DATALENS_RATE_LIMIT_BACKEND": "redis", "DATALENS_RATE_LIMIT_REDIS_URL": "redis://:topsecret@/0"},
        {"DATALENS_RATE_LIMIT_BACKEND": "redis", "DATALENS_RATE_LIMIT_REDIS_URL": "redis://:topsecret@localhost:notaport/0"},
        {
            "DATALENS_RATE_LIMIT_BACKEND": "redis",
            "DATALENS_RATE_LIMIT_REDIS_URL": "redis://localhost:6379/0",
            "DATALENS_RATE_LIMIT_KEY_PREFIX": "bad prefix*",
        },
        {
            "DATALENS_RATE_LIMIT_BACKEND": "redis",
            "DATALENS_RATE_LIMIT_REDIS_URL": "redis://localhost:6379/0",
            "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0",
        },
        {
            "DATALENS_RATE_LIMIT_BACKEND": "redis",
            "DATALENS_RATE_LIMIT_REDIS_URL": "redis://localhost:6379/0",
            "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "nope",
        },
        {
            "DATALENS_RATE_LIMIT_BACKEND": "redis",
            "DATALENS_RATE_LIMIT_REDIS_URL": "redis://localhost:6379/0",
            "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "0",
        },
        {"DATALENS_RATE_LIMIT_MAX_CLIENTS": "-1"},
    ],
)
def test_invalid_or_missing_configuration_fails_closed(monkeypatch, settings):
    for name in (
        "DATALENS_RATE_LIMIT_BACKEND",
        "DATALENS_RATE_LIMIT_REDIS_URL",
        "DATALENS_RATE_LIMIT_KEY_PREFIX",
        "DATALENS_RATE_LIMIT_MAX_CLIENTS",
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(RateLimitConfigurationError) as exc:
        load_rate_limit_config()
    assert "topsecret" not in str(exc.value)


def test_invalid_redis_config_stops_app_import_and_hides_the_secret():
    env = os.environ.copy()
    env["DATALENS_RATE_LIMIT_BACKEND"] = "redis"
    env["DATALENS_RATE_LIMIT_REDIS_URL"] = "redis://:do-not-print-this@/0"
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "DATALENS_RATE_LIMIT_REDIS_URL" in result.stderr
    assert "do-not-print-this" not in result.stderr


# ---------------------------------------------------------------------------
# cold-start initialization is atomic for concurrent sync and async callers
# ---------------------------------------------------------------------------
def test_cold_start_concurrent_sync_and_async_callers_see_complete_state(
    redis_limiters, monkeypatch, prefix
):
    limiter = redis_limiters(100, 100, 60.0, namespace=f"{prefix}:cold-start")
    assert limiter._clients_state is None                 # completely uninitialized

    # Bypass the circuit-state lock so every caller can reach _ensure_clients
    # and contend directly on cold-start initialization.
    limiter._check_circuit = lambda: None

    real_sync_from_url = redis.Redis.from_url
    real_async_from_url = redis_asyncio.Redis.from_url
    real_sync_register = redis.Redis.register_script
    real_async_register = redis_asyncio.Redis.register_script

    sync_from_url_calls = []
    async_from_url_calls = []
    sync_registrations = []
    async_registrations = []
    results = []
    results_lock = threading.Lock()
    errors = []
    errors_lock = threading.Lock()
    hook_lock = threading.Lock()
    first_registration = {"seen": False}
    entered = {"count": 0}
    enough_entered = threading.Event()

    num_sync = 4
    num_async = 4
    expected_contenders = num_sync + 1  # all sync callers plus the first async caller
    barrier = threading.Barrier(num_sync + num_async)
    original_ensure = limiter._ensure_clients

    def tracked_ensure():
        with hook_lock:
            entered["count"] += 1
            if entered["count"] >= expected_contenders:
                enough_entered.set()
        return original_ensure()

    limiter._ensure_clients = tracked_ensure

    def sync_from_url(cls, url, **kwargs):
        sync_from_url_calls.append(url)
        return real_sync_from_url.__func__(cls, url, **kwargs)

    def async_from_url(cls, url, **kwargs):
        async_from_url_calls.append(url)
        return real_async_from_url.__func__(cls, url, **kwargs)

    def sync_register(client, script):
        script_obj = real_sync_register(client, script)
        sync_registrations.append(script_obj)
        return script_obj

    def async_register(client, script):
        script_obj = real_async_register(client, script)
        async_registrations.append(script_obj)
        with hook_lock:
            first = not first_registration["seen"]
            if first:
                first_registration["seen"] = True
        if first:
            # Both real scripts are now registered, but initialization must stay
            # private until all contenders have reached _ensure_clients.
            assert enough_entered.wait(timeout=10), "callers did not contend on initialization"
            assert getattr(limiter, "_clients_state", None) is None
            assert limiter._sync_client is None and limiter._async_client is None
            assert limiter._sync_script is None and limiter._async_script is None
            assert limiter._redis_error_types == ()
            assert len(sync_registrations) == 1 and len(async_registrations) == 1
            assert callable(sync_registrations[0]) and callable(async_registrations[0])
            with results_lock:
                assert results == []                      # no caller proceeded yet
        return script_obj

    monkeypatch.setattr(redis.Redis, "from_url", classmethod(sync_from_url))
    monkeypatch.setattr(redis_asyncio.Redis, "from_url", classmethod(async_from_url))
    monkeypatch.setattr(redis.Redis, "register_script", sync_register)
    monkeypatch.setattr(redis_asyncio.Redis, "register_script", async_register)

    def verify_complete_state():
        state = limiter._clients_state
        assert isinstance(state, rate_limit._RedisClientState)
        assert state.sync_client is not None and state.async_client is not None
        assert callable(state.sync_script) and callable(state.async_script)
        assert state.error_types
        assert limiter._sync_client is state.sync_client
        assert limiter._async_client is state.async_client
        assert limiter._sync_script is state.sync_script
        assert limiter._async_script is state.async_script

    def sync_caller(index):
        try:
            barrier.wait(timeout=10)
            wait = limiter.check(f"sync-{index}")
            verify_complete_state()
            with results_lock:
                results.append(("sync", wait))
        except BaseException as exc:  # noqa: BLE001 - keep thread errors for the assertion
            with errors_lock:
                errors.append(exc)

    async def async_scenario():
        async def async_caller(index):
            try:
                await asyncio.to_thread(barrier.wait, 10)
                wait = await limiter.acheck(f"async-{index}")
                verify_complete_state()
                with results_lock:
                    results.append(("async", wait))
            except BaseException as exc:  # noqa: BLE001 - keep task errors for the assertion
                with errors_lock:
                    errors.append(exc)

        await asyncio.gather(*(async_caller(i) for i in range(num_async)))

    loop_holder = {}
    loop_ready = threading.Event()
    async_errors = []

    def async_thread():
        loop = asyncio.new_event_loop()
        loop_holder["loop"] = loop
        loop_holder["start"] = asyncio.Event()
        asyncio.set_event_loop(loop)
        loop_ready.set()
        try:
            loop.run_until_complete(loop_holder["start"].wait())
            loop.run_until_complete(async_scenario())
        except BaseException as exc:  # noqa: BLE001 - keep loop errors for the assertion
            async_errors.append(exc)
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    threads = [threading.Thread(target=sync_caller, args=(i,)) for i in range(num_sync)]
    async_worker = threading.Thread(target=async_thread)
    async_worker.start()
    assert loop_ready.wait(timeout=10)
    for thread in threads:
        thread.start()
    loop_holder["loop"].call_soon_threadsafe(loop_holder["start"].set)
    for thread in threads:
        thread.join(timeout=20)
    async_worker.join(timeout=20)

    assert all(not thread.is_alive() for thread in threads)
    assert not async_worker.is_alive()
    assert async_errors == []
    assert errors == []
    assert len(results) == num_sync + num_async
    assert all(wait == 0.0 for _, wait in results)
    assert {kind for kind, _ in results} == {"sync", "async"}
    assert len(sync_from_url_calls) == 1
    assert len(async_from_url_calls) == 1
    assert len(sync_registrations) == 1
    assert len(async_registrations) == 1


def test_failed_initialization_can_retry_without_partial_state(
    redis_limiters, monkeypatch, prefix
):
    limiter = redis_limiters(10, 100, 60.0, namespace=f"{prefix}:init-retry")
    assert limiter._clients_state is None

    real_sync_from_url = redis.Redis.from_url
    real_async_from_url = redis_asyncio.Redis.from_url
    real_async_register = redis_asyncio.Redis.register_script
    sync_clients = []
    async_clients = []
    sync_closed = []
    async_closed = []

    def tracked_sync_from_url(cls, url, **kwargs):
        client = real_sync_from_url.__func__(cls, url, **kwargs)
        flag = {"closed": False}
        original_close = client.close

        def tracked_close():
            flag["closed"] = True
            return original_close()

        client.close = tracked_close
        sync_clients.append(client)
        sync_closed.append(flag)
        return client

    def tracked_async_from_url(cls, url, **kwargs):
        client = real_async_from_url.__func__(cls, url, **kwargs)
        flag = {"closed": False}
        original_aclose = client.aclose

        async def tracked_aclose():
            flag["closed"] = True
            await original_aclose()

        client.aclose = tracked_aclose
        async_clients.append(client)
        async_closed.append(flag)
        return client

    attempts = {"count": 0}

    def flaky_async_register(client, script):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("simulated script registration failure")
        return real_async_register(client, script)

    monkeypatch.setattr(redis.Redis, "from_url", classmethod(tracked_sync_from_url))
    monkeypatch.setattr(redis_asyncio.Redis, "from_url", classmethod(tracked_async_from_url))
    monkeypatch.setattr(redis_asyncio.Redis, "register_script", flaky_async_register)

    with pytest.raises(RuntimeError, match="simulated script registration failure"):
        limiter.check("client-a")

    assert attempts["count"] == 1
    assert limiter._clients_state is None
    assert limiter._sync_client is None and limiter._async_client is None
    assert limiter._sync_script is None and limiter._async_script is None
    assert limiter._redis_error_types == ()
    assert len(sync_clients) == 1 and len(async_clients) == 1
    assert sync_closed[0]["closed"] is True
    assert async_closed[0]["closed"] is True

    # The next call must initialize fresh clients and scripts without stale state.
    assert limiter.check("client-a") == 0.0
    assert attempts["count"] == 2
    assert len(sync_clients) == 2 and len(async_clients) == 2
    state = limiter._clients_state
    assert isinstance(state, rate_limit._RedisClientState)
    assert state.sync_client is sync_clients[1]
    assert state.async_client is async_clients[1]
    assert callable(state.sync_script) and callable(state.async_script)
    assert state.error_types
    assert limiter.check("client-a") == 0.0


# ---------------------------------------------------------------------------
# shared counters and atomic sliding windows on real Redis
# ---------------------------------------------------------------------------
def test_two_limiter_instances_share_per_client_and_global_budgets(redis_limiters, admin, prefix):
    first = redis_limiters(2, 3, 60.0, namespace=f"{prefix}:compute")
    second = redis_limiters(2, 3, 60.0, namespace=f"{prefix}:compute")

    assert first.check("client-a") == 0.0
    assert second.check("client-a") == 0.0
    assert first.check("client-a") > 0.0              # per-client budget spent across instances
    assert second.check("client-b") == 0.0
    assert first.check("client-c") > 0.0              # global budget spent across instances
    assert second.check("client-a") > 0.0

    namespace = f"{prefix}:compute"
    global_key = f"{{{namespace}}}:global"
    index_key = f"{{{namespace}}}:clients"
    assert admin.zcard(global_key) == 3               # refused requests recorded nothing
    assert admin.zcard(index_key) == 2                # only client-a and client-b were admitted


def test_global_budget_is_exact_across_many_clients(redis_limiters, admin, prefix):
    first = redis_limiters(100, 5, 60.0)
    second = redis_limiters(100, 5, 60.0)
    waits = []
    for i in range(10):
        limiter = first if i % 2 == 0 else second
        waits.append(limiter.check(f"client-{i}"))

    assert sum(1 for wait in waits if wait == 0.0) == 5
    assert sum(1 for wait in waits if wait > 0.0) == 5
    assert admin.zcard(f"{{{prefix}:compute}}:global") == 5


def test_window_resets_and_keys_expire(redis_limiters, admin, prefix):
    limiter = redis_limiters(1, 1, 0.1)
    assert limiter.check("client") == 0.0
    wait = limiter.check("client")
    assert 0.0 < wait <= 0.11

    keys = _keys(admin, prefix)
    assert len(keys) == 3
    for key in keys:
        ttl = admin.pttl(key)
        assert 0 < ttl <= 1200                         # window (100 ms) + 1000 ms safety TTL

    time.sleep(0.15)
    assert limiter.check("client") == 0.0              # old window pruned, new request admitted

    time.sleep(1.2)
    assert _keys(admin, prefix) == []                  # TTL removes every key, including idle clients


def test_client_index_is_bounded_and_refuses_new_key_growth(redis_limiters, admin, prefix):
    limiter = redis_limiters(1, 100, 5.0, max_keys=3)
    assert limiter.check("client-1") == 0.0
    assert limiter.check("client-2") == 0.0
    assert limiter.check("client-3") == 0.0
    assert limiter.check("client-4") > 0.0             # table full: new client is refused
    assert limiter.check("client-1") > 0.0             # existing client still has its own limit

    namespace = f"{prefix}:compute"
    assert admin.zcard(f"{{{namespace}}}:clients") == 3
    assert admin.zcard(f"{{{namespace}}}:global") == 3
    client_keys = [key for key in _keys(admin, prefix) if b":client:" in key]
    assert len(client_keys) == 3


def test_concurrent_checks_across_instances_are_atomic(redis_limiters, admin, prefix):
    limiter_count = 20
    limiters = [
        redis_limiters(5, 5, 60.0, namespace=f"{prefix}:compute")
        for _ in range(limiter_count)
    ]
    barrier = threading.Barrier(limiter_count)
    results = []
    results_lock = threading.Lock()

    def worker(limiter):
        barrier.wait()
        wait = limiter.check("same-client")
        with results_lock:
            results.append(wait)

    threads = [threading.Thread(target=worker, args=(limiter,)) for limiter in limiters]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(1 for wait in results if wait == 0.0) == 5
    assert sum(1 for wait in results if wait > 0.0) == 15
    namespace = f"{prefix}:compute"
    assert admin.zcard(f"{{{namespace}}}:global") == 5
    digest = __import__("hashlib").sha256(b"same-client").hexdigest()
    assert admin.zcard(f"{{{namespace}}}:client:{digest}") == 5


def test_concurrent_global_budget_across_clients_is_atomic(redis_limiters, admin, prefix):
    limiter = redis_limiters(100, 25, 60.0)
    barrier = threading.Barrier(10)

    def worker(index):
        barrier.wait()
        return [limiter.check(f"client-{index}") for _ in range(5)]

    with ThreadPoolExecutor(max_workers=10) as pool:
        batches = list(pool.map(worker, range(10)))
    waits = [wait for batch in batches for wait in batch]
    assert sum(1 for wait in waits if wait == 0.0) == 25
    assert sum(1 for wait in waits if wait > 0.0) == 25
    assert admin.zcard(f"{{{prefix}:compute}}:global") == 25


def test_share_limiter_is_shared_and_middleware_refuses_before_body(redis_limiters, prefix):
    limiter = redis_limiters.simple(1, 60.0, namespace=f"{prefix}:share")
    limiter_again = redis_limiters.simple(1, 60.0, namespace=f"{prefix}:share")
    assert limiter.check("client") == 0.0
    assert limiter_again.check("client") > 0.0

    middleware_limiter = redis_limiters.simple(1, 60.0, namespace=f"{prefix}:share-middleware")
    called = []
    received = []

    async def app(scope, receive, send):
        called.append(True)
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = ShareCreateRateLimitMiddleware(app, lambda: middleware_limiter)
    scope = _scope(path="/api/share", headers=[(b"content-type", b"application/json")])

    async def scenario():
        first = await _call_middleware(middleware, scope, received)
        second = await _call_middleware(middleware, scope, received)
        return first, second

    first, second = asyncio.run(scenario())
    assert first[0]["status"] == 200
    assert second[0]["status"] == 429
    assert dict(second[0]["headers"])[b"retry-after"] == b"60"
    assert called == [True]
    assert len(received) == 1                          # refused request never read the body


def test_share_limiter_window_resets_and_bounds_clients(redis_limiters, admin, prefix):
    namespace = f"{prefix}:share-simple"
    limiter = redis_limiters.simple(1, 0.1, namespace=namespace, max_keys=2)
    assert limiter.check("client-1") == 0.0
    assert limiter.check("client-2") == 0.0
    assert limiter.check("client-3") > 0.0              # cap reached: no new client key
    assert limiter.check("client-1") > 0.0              # existing client still limited

    index_key = f"{{{namespace}}}:clients"
    assert admin.zcard(index_key) == 2
    keys = _keys(admin, prefix)
    share_keys = [key for key in keys if f"{{{namespace}}}".encode() in key]
    assert len(share_keys) == 3                        # 2 client keys + index, no client-3 key
    for key in share_keys:
        assert 0 < admin.pttl(key) <= 1200

    time.sleep(0.15)
    assert limiter.check("client-1") == 0.0            # window reset allows the older client


def test_share_read_enforcement_uses_redis_and_preserves_429(redis_limiters, prefix, monkeypatch):
    limiter = redis_limiters.simple(1, 60.0, namespace=f"{prefix}:share-read")
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 0)
    request = Request(_scope(path="/api/share/token", method="GET"))

    main_module._enforce_rate_limit(limiter, request)
    with pytest.raises(HTTPException) as exc:
        main_module._enforce_rate_limit(limiter, request)
    assert exc.value.status_code == 429
    assert int(exc.value.headers["Retry-After"]) >= 1
    assert exc.value.headers["Cache-Control"] == "no-store"
    assert exc.value.detail.startswith("Too many requests. Try again in ")


def test_trusted_proxy_key_is_used_by_the_redis_middleware(redis_limiters, prefix, monkeypatch):
    app_calls = []

    async def app(scope, receive, send):
        app_calls.append(True)
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    # With no trusted proxy, changing X-Forwarded-For must not buy a new budget.
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 0)
    untrusted = redis_limiters(1, 100, namespace=f"{prefix}:untrusted")
    untrusted_middleware = ComputeRateLimitMiddleware(app, lambda: untrusted)
    first_scope = _scope(headers=[(b"x-forwarded-for", b"1.1.1.1")], client=("10.0.0.1", 5000))
    second_scope = _scope(headers=[(b"x-forwarded-for", b"2.2.2.2")], client=("10.0.0.1", 5000))

    # With one trusted proxy, the right-side appended address is the shared key.
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 1)
    trusted = redis_limiters(1, 100, namespace=f"{prefix}:trusted")
    trusted_middleware = ComputeRateLimitMiddleware(app, lambda: trusted)
    same_client_a = _scope(
        headers=[(b"x-forwarded-for", b"1.1.1.1, 203.0.113.9")],
        client=("10.0.0.1", 5000),
    )
    same_client_b = _scope(
        headers=[(b"x-forwarded-for", b"2.2.2.2, 203.0.113.9")],
        client=("10.0.0.1", 5000),
    )
    other_client = _scope(
        headers=[(b"x-forwarded-for", b"2.2.2.2, 198.51.100.7")],
        client=("10.0.0.1", 5000),
    )

    async def scenario():
        monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 0)
        untrusted_statuses = [
            (await _call_middleware(untrusted_middleware, first_scope))[0]["status"],
            (await _call_middleware(untrusted_middleware, second_scope))[0]["status"],
        ]
        monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", 1)
        trusted_statuses = [
            (await _call_middleware(trusted_middleware, same_client_a))[0]["status"],
            (await _call_middleware(trusted_middleware, same_client_b))[0]["status"],
            (await _call_middleware(trusted_middleware, other_client))[0]["status"],
        ]
        return untrusted_statuses, trusted_statuses

    untrusted_statuses, trusted_statuses = asyncio.run(scenario())
    assert untrusted_statuses == [200, 429]
    assert trusted_statuses == [200, 429, 200]


# ---------------------------------------------------------------------------
# fail-closed outage behaviour and recovery
# ---------------------------------------------------------------------------
def _closed_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_unavailable_redis_fails_closed_without_body_read_or_internal_details(redis_limiters, prefix):
    port = _closed_port()
    # A real Redis URL on a closed port: no mocked client, just an unreachable server.
    limiter = redis_limiters(
        5,
        10,
        60.0,
        namespace=f"{prefix}:down",
        url=f"redis://:super-secret-password@127.0.0.1:{port}/0",
        timeout_seconds=0.1,
        retry_seconds=0.2,
        unavailable_retry_after_seconds=7,
    )
    calls = []
    received = []

    async def app(scope, receive, send):
        calls.append(True)
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = ComputeRateLimitMiddleware(app, lambda: limiter)
    sent = asyncio.run(_call_middleware(middleware, _scope(), received))
    assert sent[0]["status"] == 503
    headers = dict(sent[0]["headers"])
    assert headers[b"retry-after"] == b"7"
    assert headers[b"cache-control"] == b"no-store"
    body = sent[-1]["body"].decode()
    assert json.loads(body)["detail"] == rate_limit.UNAVAILABLE_DETAIL
    for hidden in ("redis", "127.0.0.1", str(port), "super-secret-password", "ConnectionError"):
        assert hidden not in body
    assert calls == []
    assert received == []                              # no body read while failing closed

    # The sync path used by GET /api/share/{token} also maps the failure to 503.
    request = Request(_scope(path="/api/share/token", method="GET"))
    with pytest.raises(HTTPException) as exc:
        main_module._enforce_rate_limit(limiter, request)
    assert exc.value.status_code == 503
    assert exc.value.detail == rate_limit.UNAVAILABLE_DETAIL
    assert exc.value.headers["Retry-After"] == "7"
    assert exc.value.headers["Cache-Control"] == "no-store"
    assert "super-secret-password" not in str(exc.value.detail)


def test_redis_timeout_fails_closed_then_recovers(redis_limiters, redis_url, prefix, admin):
    limiter = redis_limiters(
        2,
        10,
        60.0,
        namespace=f"{prefix}:recovery",
        timeout_seconds=0.1,
        retry_seconds=0.2,
        unavailable_retry_after_seconds=6,
    )
    assert limiter.check("client") == 0.0

    # CLIENT PAUSE makes the real Redis server stop answering long enough to
    # hit the client socket timeout, then answer again after the outage.
    admin.execute_command("CLIENT", "PAUSE", "350", "ALL")
    with pytest.raises(RateLimitUnavailable) as exc:
        limiter.check("client")
    assert exc.value.retry_after == 6
    assert "redis" not in str(exc.value).lower()
    assert "127.0.0.1" not in str(exc.value)

    time.sleep(0.55)
    try:
        admin.execute_command("CLIENT", "UNPAUSE")
    except redis.RedisError:
        pass
    assert limiter.check("client") == 0.0              # recovers automatically, same window


# ---------------------------------------------------------------------------
# multiple real API processes sharing one Redis
# ---------------------------------------------------------------------------
def test_two_api_processes_share_per_client_and_global_counters(redis_url, prefix, tmp_path):
    ports = [_closed_port(), _closed_port()]
    env = os.environ.copy()
    env.update(
        {
            "DATALENS_RATE_LIMIT_BACKEND": "redis",
            "DATALENS_RATE_LIMIT_REDIS_URL": redis_url,
            "DATALENS_RATE_LIMIT_KEY_PREFIX": prefix,
            "DATALENS_RATE_LIMIT_MAX_CLIENTS": "10000",
            "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.5",
            "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.2",
            "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
            "DATALENS_COMPUTE_CLIENT_LIMIT": "2",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "3",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
            "DATALENS_TRUSTED_PROXIES": "1",
            "DATALENS_ANALYZE_MODE": "inline",
            "DATALENS_DATA_DIR": str(tmp_path / "api-data"),
            "DATALENS_SECRET_KEY": "",
            "DATALENS_SHARE_STORE": "memory",
            "PYTHONUNBUFFERED": "1",
        }
    )
    processes = []
    try:
        for port in ports:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--log-level",
                    "warning",
                ],
                cwd=PROJECT_ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            processes.append(process)
        for port, process in zip(ports, processes):
            _wait_for_health(port, process)

        first, second = ports
        plan = [
            (first, "198.51.100.10"),   # client A: 1 of 2, global 1 of 3
            (second, "198.51.100.10"),  # client A through the other process: 2 of 2, global 2
            (first, "198.51.100.10"),   # client A: 429, no slot consumed
            (second, "198.51.100.20"),  # client B: global 3 of 3
            (first, "198.51.100.30"),   # client C: 429 because global is full
            (second, "198.51.100.20"),  # client B: 429 while global is full
        ]
        statuses = []
        for port, client_ip in plan:
            status, headers, body = _post_json(
                port, "/api/hypothesis-test", HYPOTHESIS, {"X-Forwarded-For": client_ip}
            )
            statuses.append(status)
            if status == 429:
                assert int(headers["Retry-After"]) >= 1
                assert json.loads(body)["detail"].startswith("Too many requests. Try again in ")
            else:
                assert status == 200
        assert statuses == [200, 200, 429, 200, 429, 429]
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            if process.stdout:
                process.stdout.close()
