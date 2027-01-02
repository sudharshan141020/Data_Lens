"""Deterministic multi-process resilience tests for the shared Redis limiter.

This is the small subset of the load and failure-drill work that runs in the
ordinary pytest suite and CI. It starts real ``uvicorn`` API processes against a
real Redis server (``DATALENS_TEST_REDIS_URL``) and uses the same skip/required
policy as the other real-Redis modules: missing Redis skips locally, and fails
when ``DATALENS_TEST_REDIS_REQUIRED=1`` (CI).

The larger duration-based load tests and the destructive Redis failure drills
live in ``scripts/rate_limit_load_test.py`` and
``scripts/rate_limit_failure_drills.py`` and are not collected by pytest.
Each test uses its own key prefix and deletes only keys under that prefix.
"""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import redis

from scripts.load_harness import (
    METRICS_TOKEN,
    SAFE_COMPUTE_PAYLOAD,
    UNAVAILABLE_DETAIL,
    ApiProcess,
    find_free_port,
    get_health,
    get_metrics,
    get_ready,
    key_count,
    metrics_counter,
    new_prefix,
    post_json,
)

CLIENT = "198.51.100.101"


@pytest.fixture(scope="session")
def redis_url():
    import os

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
        pytest.fail(f"Cannot connect to Redis for load/resilience tests: {exc}")
    return url


@pytest.fixture
def admin(redis_url):
    client = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2, decode_responses=True)
    yield client
    client.close()


@pytest.fixture
def prefix(redis_url):
    value = new_prefix("datalens:test:resilience")
    yield value
    cleanup = redis.Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
    try:
        keys = list(cleanup.scan_iter(match=f"{{{value}:*", count=500))
        if keys:
            cleanup.delete(*keys)
    finally:
        cleanup.close()


@pytest.fixture
def api_factory(redis_url, prefix, tmp_path):
    created: list[ApiProcess] = []

    def start(*, env: dict | None = None, count: int = 1, url: str | None = None):
        apis = []
        for _ in range(count):
            api = ApiProcess(
                redis_url=url or redis_url,
                prefix=prefix,
                env=env or {},
                log_path=tmp_path / f"api-{uuid.uuid4().hex[:10]}.log",
            )
            api.start()
            try:
                api.wait_healthy()
            except Exception:
                api.stop()
                raise
            created.append(api)
            apis.append(api)
        return apis if count > 1 else apis[0]

    yield start
    for api in created:
        api.stop()


def _concurrent(apis: list[ApiProcess], requests: list[tuple[int, str]]):
    """Fire one simultaneous request per entry; entries are (port, client_ip)."""
    barrier = threading.Barrier(len(requests))

    def fire(entry):
        port, client_ip = entry
        barrier.wait(timeout=10)
        return post_json(port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=client_ip, timeout=10)

    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        return list(pool.map(fire, requests))


def _metrics_sum(snapshot: dict, limiter: str, outcome: str) -> int:
    return metrics_counter(snapshot, "rate_limit_requests_total", limiter=limiter, outcome=outcome)


def test_separate_api_processes_share_per_client_budget_concurrently(api_factory, admin, prefix):
    env = {
        "DATALENS_COMPUTE_CLIENT_LIMIT": "8",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "100",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.2",
    }
    apis = api_factory(env=env, count=2)
    ports = [api.port for api in apis]
    assert ports[0] != ports[1]

    requests = [(ports[i % 2], CLIENT) for i in range(24)]
    results = _concurrent(apis, requests)
    statuses = [result.status for result in results]
    assert statuses.count(200) == 8
    assert statuses.count(429) == 16
    assert all(status in (200, 429) for status in statuses)
    for result in results:
        if result.status == 429:
            assert int(result.headers["retry-after"]) >= 1
            assert result.headers["cache-control"] == "no-store"
            assert result.json()["detail"].startswith("Too many requests. Try again in ")

    # One shared budget, not 8 per process.
    assert admin.zcard(f"{{{prefix}:compute}}:global") == 8
    assert admin.zcard(f"{{{prefix}:compute}}:clients") == 1

    # Metrics stay per process while the budget is shared.
    per_process = []
    for port in ports:
        snapshot = get_metrics(port).json()
        allowed = _metrics_sum(snapshot, "compute", "allowed")
        rejected = _metrics_sum(snapshot, "compute", "rejected_429")
        per_process.append((allowed, rejected))
        assert allowed + rejected == 12          # each process received 12 requests
    assert sum(allowed for allowed, _ in per_process) == 8
    assert sum(rejected for _, rejected in per_process) == 16
    assert per_process[0] != per_process[1]      # local snapshots differ; neither reports the other's traffic


def test_separate_api_processes_share_global_budget_concurrently(api_factory, admin, prefix):
    env = {
        "DATALENS_COMPUTE_CLIENT_LIMIT": "30",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "10",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    apis = api_factory(env=env, count=2)
    ports = [api.port for api in apis]

    requests = [
        (ports[index % 2], f"198.51.{120 + index // 250}.{index % 250 + 1}")
        for index in range(30)
    ]
    results = _concurrent(apis, requests)
    statuses = [result.status for result in results]
    assert statuses.count(200) == 10
    assert statuses.count(429) == 20
    assert all(status in (200, 429) for status in statuses)

    compute_keys = key_count(admin, prefix, "compute")
    assert admin.zcard(f"{{{prefix}:compute}}:global") == 10
    assert compute_keys == 12                    # global + index + 10 accepted client keys
    assert admin.zcard(f"{{{prefix}:compute}}:clients") == 10


def test_api_process_restart_keeps_shared_budget_while_redis_stays_available(
    api_factory, admin, redis_url, prefix, tmp_path
):
    env = {
        "DATALENS_COMPUTE_CLIENT_LIMIT": "3",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "3",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
    }
    first_api, second_api = api_factory(env=env, count=2)
    assert post_json(first_api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT).status == 200
    assert post_json(first_api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT).status == 200

    # Restart one API process; Redis stays up.
    first_api.stop()
    replacement = ApiProcess(
        redis_url=redis_url,
        prefix=prefix,
        env=env,
        port=find_free_port(),
        log_path=tmp_path / "api-replacement.log",
    )
    replacement.start()
    try:
        replacement.wait_healthy()
        third = post_json(replacement.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT)
        assert third.status == 200
        fourth = post_json(second_api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT)
        assert fourth.status == 429
        assert int(fourth.headers["retry-after"]) >= 1
        assert fourth.headers["cache-control"] == "no-store"
        assert admin.zcard(f"{{{prefix}:compute}}:global") == 3
        assert get_ready(replacement.port).status == 200
        assert get_health(replacement.port).status == 200
    finally:
        replacement.stop()


def test_counter_expiry_and_recovery_across_processes(api_factory, admin, prefix):
    env = {
        "DATALENS_COMPUTE_CLIENT_LIMIT": "2",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "2",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "1",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.2",
    }
    first_api, second_api = api_factory(env=env, count=2)
    assert post_json(first_api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT).status == 200
    assert post_json(second_api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT).status == 200
    rejected = post_json(first_api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT)
    assert rejected.status == 429
    assert int(rejected.headers["retry-after"]) >= 1
    assert rejected.headers["cache-control"] == "no-store"

    global_key = f"{{{prefix}:compute}}:global"
    assert 0 < admin.pttl(global_key) <= 2_000   # window (1s) + 1s TTL margin
    client_keys = [
        key
        for key in admin.scan_iter(match="{" + prefix + ":compute}:client:*", count=100)
    ]
    assert len(client_keys) == 1
    assert all(0 < admin.pttl(key) <= 2_000 for key in client_keys)

    time.sleep(1.3)                               # window has elapsed on Redis TIME
    recovered = post_json(second_api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT)
    assert recovered.status == 200
    assert admin.zcard(global_key) == 1


def test_app_started_with_unreachable_redis_fails_closed(api_factory):
    closed_port = find_free_port()
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.2",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "5",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "5",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    api = api_factory(env=env, count=1, url=f"redis://127.0.0.1:{closed_port}/0")

    assert get_health(api.port).status == 200
    ready = get_ready(api.port)
    assert ready.status == 503
    ready_limiter = ready.json()["limiter"]
    assert ready_limiter["backend"] == "redis"
    assert ready_limiter["redis_reachable"] is False
    assert ready_limiter["operational"] is False

    for attempt in range(2):
        result = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT)
        assert result.status == 503
        assert result.headers["retry-after"] == "5"
        assert result.headers["cache-control"] == "no-store"
        assert result.json()["detail"] == UNAVAILABLE_DETAIL
        lowered = result.text().lower()
        for hidden in ("redis", "127.0.0.1", str(closed_port), "traceback", "connectionerror"):
            assert hidden not in lowered
        if attempt == 1:
            assert result.elapsed_ms < 150.0      # circuit open: no wait for the 200ms timeout

    assert get_metrics(api.port).status == 200
    snapshot = get_metrics(api.port).json()
    assert _metrics_sum(snapshot, "compute", "rejected_503") == 2
    assert _metrics_sum(snapshot, "compute", "allowed") == 0
    assert metrics_counter(
        snapshot, "rate_limit_circuit_breaker_transitions_total", transition="open"
    ) == 1
    logs = api.logs()
    assert METRICS_TOKEN not in logs
    assert str(closed_port) not in logs
    assert "Traceback" not in logs
