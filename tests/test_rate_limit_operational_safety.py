"""Operational-safety tests for rate limiting.

Covers metrics endpoint access control and strict startup configuration
validation. Real-Redis tests use ``DATALENS_TEST_REDIS_URL`` with the same
skip/required policy as the other rate-limit modules and delete only keys under
their own test prefix.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import redis

from app import main as main_module
from app import rate_limit
from app.rate_limit import (
    LIMITER_ROLE_SHARE_READ,
    RateLimitConfigurationError,
    RateLimitUnavailable,
    RedisSlidingWindowLimiter,
    SlidingWindowLimiter,
    build_limiters,
    load_metrics_access_token,
    load_rate_limit_config,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
METRICS_TOKEN = "datalens-operator-token-0123456789abcdef"
RATE_LIMIT_ENV_NAMES = (
    "DATALENS_RATE_LIMIT_BACKEND",
    "DATALENS_RATE_LIMIT_REDIS_URL",
    "DATALENS_RATE_LIMIT_KEY_PREFIX",
    "DATALENS_RATE_LIMIT_MAX_CLIENTS",
    "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS",
    "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS",
    "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS",
    "DATALENS_RATE_WINDOW_SECONDS",
    "DATALENS_SHARE_CREATE_LIMIT",
    "DATALENS_SHARE_READ_LIMIT",
    "DATALENS_COMPUTE_RATE_WINDOW_SECONDS",
    "DATALENS_COMPUTE_CLIENT_LIMIT",
    "DATALENS_COMPUTE_GLOBAL_LIMIT",
    "DATALENS_TRUSTED_PROXIES",
    "DATALENS_METRICS_TOKEN",
)


def _clear_rate_limit_env(monkeypatch):
    for name in RATE_LIMIT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def metrics_token(monkeypatch):
    monkeypatch.setenv("DATALENS_METRICS_TOKEN", METRICS_TOKEN)
    return METRICS_TOKEN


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
        pytest.fail(f"Cannot connect to Redis for operational-safety tests: {exc}")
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


def _scan_keys(admin, prefix):
    return set(admin.scan_iter(match=f"{{{prefix}:*", count=500))


# ---------------------------------------------------------------------------
# metrics endpoint access control
# ---------------------------------------------------------------------------
def test_authorized_metrics_access_returns_snapshot_without_side_effects(client, metrics_token):
    headers = {"Authorization": f"Bearer {metrics_token}"}
    rate_limit.reset_metrics()
    limiter = SlidingWindowLimiter(1, 60, role=LIMITER_ROLE_SHARE_READ)
    assert limiter.check("operator-test-client") == 0.0
    before = rate_limit.metrics_snapshot()
    assert before["counters"]

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health/ready").status_code == 200

    for _ in range(3):
        response = client.get("/api/health/metrics", headers=headers)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"rate_limit": before}
        assert metrics_token not in response.text
        assert "authorization" not in response.text.lower()

    assert rate_limit.metrics_snapshot() == before


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer wrong-operator-token-0123456789abcdef",
        "Basic dXNlcjpwYXNz",
        "Bearer",
        "Bearer ",
        f"Token {METRICS_TOKEN}",
        METRICS_TOKEN,
        f"Bearer {METRICS_TOKEN} extra",
        f"Bearer  {METRICS_TOKEN}",
    ],
)
def test_missing_or_malformed_authorization_is_refused(client, metrics_token, header):
    kwargs = {"headers": {"Authorization": header}} if header is not None else {}
    response = client.get("/api/health/metrics", **kwargs)
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["detail"] == rate_limit.METRICS_UNAUTHORIZED_DETAIL
    assert metrics_token not in response.text
    assert "rate_limit" not in response.text


def test_missing_metrics_token_fails_closed_but_liveness_and_readiness_work(client, monkeypatch):
    monkeypatch.delenv("DATALENS_METRICS_TOKEN", raising=False)
    response = client.get("/api/health/metrics")
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["detail"] == rate_limit.METRICS_DISABLED_DETAIL
    assert "rate_limit" not in response.text

    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health/ready").status_code == 200
    assert client.get("/api/health/ready").json()["status"] == "ready"


def test_invalid_metrics_token_fails_closed_without_printing_the_token(client, monkeypatch):
    weak = "short-secret-token"
    monkeypatch.setenv("DATALENS_METRICS_TOKEN", weak)
    response = client.get(
        "/api/health/metrics",
        headers={"Authorization": f"Bearer {weak}"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == rate_limit.METRICS_DISABLED_DETAIL
    assert weak not in response.text
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health/ready").status_code == 200


def test_metrics_token_comparison_uses_compare_digest(client, metrics_token, monkeypatch):
    calls = []
    real_compare = rate_limit.hmac.compare_digest

    def tracked_compare(left, right):
        calls.append((left, right))
        return real_compare(left, right)

    monkeypatch.setattr(rate_limit.hmac, "compare_digest", tracked_compare)
    response = client.get(
        "/api/health/metrics",
        headers={"Authorization": f"Bearer {metrics_token}"},
    )
    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0][1] == metrics_token.encode("utf-8")


def test_metrics_authorization_never_logs_tokens_or_headers(client, metrics_token, caplog):
    wrong = "wrong-operator-token-0123456789abcdef"
    with caplog.at_level(logging.DEBUG):
        assert client.get(
            "/api/health/metrics",
            headers={"Authorization": f"Bearer {metrics_token}"},
        ).status_code == 200
        assert client.get(
            "/api/health/metrics",
            headers={"Authorization": f"Bearer {wrong}"},
        ).status_code == 401
        assert client.get(
            "/api/health/metrics",
            headers={"Authorization": f"Basic {metrics_token}"},
        ).status_code == 401

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert metrics_token not in text
    assert wrong not in text
    assert "authorization" not in text.lower()


def test_metrics_access_does_not_create_redis_keys_or_mutate_open_circuit(
    client, metrics_token, redis_url, admin, prefix, monkeypatch
):
    limiter = RedisSlidingWindowLimiter(
        5,
        60.0,
        redis_url,
        namespace=f"{prefix}:metrics-access",
        role=LIMITER_ROLE_SHARE_READ,
        timeout_seconds=0.1,
        retry_seconds=5.0,
    )
    headers = {"Authorization": f"Bearer {metrics_token}"}
    try:
        monkeypatch.setattr(main_module, "_SHARE_CREATE_LIMITER", limiter)
        monkeypatch.setattr(main_module, "_SHARE_READ_LIMITER", limiter)
        monkeypatch.setattr(main_module, "_COMPUTE_LIMITER", limiter)

        assert client.get("/api/health/metrics", headers=headers).status_code == 200
        assert client.get("/api/health/metrics").status_code == 401
        assert _scan_keys(admin, prefix) == set()
        assert limiter.circuit_state == "closed"

        # Force a real script failure, then confirm metrics reads do not change
        # Redis keys, metrics, or the open circuit state.
        admin.set(limiter._index_key(), "not-a-sorted-set")
        with pytest.raises(RateLimitUnavailable):
            limiter.check("client-a")
        assert limiter.circuit_state == "open"
        keys_before = _scan_keys(admin, prefix)
        snapshot_before = rate_limit.metrics_snapshot()

        assert client.get("/api/health/metrics", headers=headers).status_code == 200
        assert client.get("/api/health/metrics").status_code == 401
        assert client.get("/api/health").status_code == 200
        assert _scan_keys(admin, prefix) == keys_before
        assert limiter.circuit_state == "open"
        assert rate_limit.metrics_snapshot() == snapshot_before
    finally:
        limiter.close()


# ---------------------------------------------------------------------------
# strict startup configuration validation
# ---------------------------------------------------------------------------
def test_default_config_is_memory_and_valid(monkeypatch):
    _clear_rate_limit_env(monkeypatch)
    config = load_rate_limit_config()
    assert config.backend == "memory"
    assert config.redis_url is None
    assert config.share_create_limit == 30
    assert config.share_read_limit == 120
    assert config.share_window_seconds == 60.0
    assert config.compute_client_limit == 30
    assert config.compute_global_limit == 120
    assert config.compute_window_seconds == 60.0
    assert config.max_clients == 10_000
    assert config.trusted_proxies == 0
    assert config.key_prefix == "datalens:ratelimit"
    assert config.redis_timeout_seconds == 0.5
    assert config.redis_retry_seconds == 1.0
    assert config.unavailable_retry_after_seconds == 5
    assert load_metrics_access_token() is None

    share_create, share_read, compute = build_limiters(config)
    assert isinstance(share_create, SlidingWindowLimiter)
    assert isinstance(share_read, SlidingWindowLimiter)
    assert compute.backend == "memory"


def test_valid_redis_config_loads_all_settings_and_validates_metrics_token(monkeypatch):
    _clear_rate_limit_env(monkeypatch)
    monkeypatch.setenv("DATALENS_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_URL", "redis://:secret@example.test:6380/4")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_KEY_PREFIX", "datalens:ops-test")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_MAX_CLIENTS", "321")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS", "0.25")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS", "0.75")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS", "9")
    monkeypatch.setenv("DATALENS_RATE_WINDOW_SECONDS", "90")
    monkeypatch.setenv("DATALENS_SHARE_CREATE_LIMIT", "11")
    monkeypatch.setenv("DATALENS_SHARE_READ_LIMIT", "22")
    monkeypatch.setenv("DATALENS_COMPUTE_RATE_WINDOW_SECONDS", "120")
    monkeypatch.setenv("DATALENS_COMPUTE_CLIENT_LIMIT", "7")
    monkeypatch.setenv("DATALENS_COMPUTE_GLOBAL_LIMIT", "33")
    monkeypatch.setenv("DATALENS_TRUSTED_PROXIES", "2")
    monkeypatch.setenv("DATALENS_METRICS_TOKEN", METRICS_TOKEN)

    config = load_rate_limit_config()
    assert config.backend == "redis"
    assert config.redis_url == "redis://:secret@example.test:6380/4"
    assert config.key_prefix == "datalens:ops-test"
    assert config.max_clients == 321
    assert config.redis_timeout_seconds == 0.25
    assert config.redis_retry_seconds == 0.75
    assert config.unavailable_retry_after_seconds == 9
    assert config.share_window_seconds == 90.0
    assert config.share_create_limit == 11
    assert config.share_read_limit == 22
    assert config.compute_window_seconds == 120.0
    assert config.compute_client_limit == 7
    assert config.compute_global_limit == 33
    assert config.trusted_proxies == 2
    assert load_metrics_access_token() == METRICS_TOKEN
    assert METRICS_TOKEN not in repr(config)


@pytest.mark.parametrize(
    ("settings", "setting"),
    [
        ({"DATALENS_RATE_LIMIT_BACKEND": "memcached"}, "DATALENS_RATE_LIMIT_BACKEND"),
        ({"DATALENS_RATE_LIMIT_BACKEND": "redis"}, "DATALENS_RATE_LIMIT_REDIS_URL"),
        ({"DATALENS_RATE_LIMIT_BACKEND": "redis", "DATALENS_RATE_LIMIT_REDIS_URL": "http://localhost:6379/0"}, "DATALENS_RATE_LIMIT_REDIS_URL"),
        ({"DATALENS_RATE_LIMIT_BACKEND": "redis", "DATALENS_RATE_LIMIT_REDIS_URL": "redis://:topsecret@/0"}, "DATALENS_RATE_LIMIT_REDIS_URL"),
        ({"DATALENS_RATE_LIMIT_BACKEND": "redis", "DATALENS_RATE_LIMIT_REDIS_URL": "redis://:topsecret@localhost:notaport/0"}, "DATALENS_RATE_LIMIT_REDIS_URL"),
        ({"DATALENS_RATE_LIMIT_KEY_PREFIX": "bad prefix*"}, "DATALENS_RATE_LIMIT_KEY_PREFIX"),
        ({"DATALENS_RATE_LIMIT_KEY_PREFIX": "x" * 129}, "DATALENS_RATE_LIMIT_KEY_PREFIX"),
        ({"DATALENS_RATE_LIMIT_MAX_CLIENTS": "0"}, "DATALENS_RATE_LIMIT_MAX_CLIENTS"),
        ({"DATALENS_RATE_LIMIT_MAX_CLIENTS": "-1"}, "DATALENS_RATE_LIMIT_MAX_CLIENTS"),
        ({"DATALENS_RATE_LIMIT_MAX_CLIENTS": "1.5"}, "DATALENS_RATE_LIMIT_MAX_CLIENTS"),
        ({"DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0"}, "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS"),
        ({"DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "-0.1"}, "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS"),
        ({"DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "nan"}, "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS"),
        ({"DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "inf"}, "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS"),
        ({"DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "fast"}, "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS"),
        ({"DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0"}, "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS"),
        ({"DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "nan"}, "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS"),
        ({"DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "0"}, "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS"),
        ({"DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "1.5"}, "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS"),
        ({"DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "later"}, "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS"),
        ({"DATALENS_RATE_WINDOW_SECONDS": "0"}, "DATALENS_RATE_WINDOW_SECONDS"),
        ({"DATALENS_RATE_WINDOW_SECONDS": "0.5"}, "DATALENS_RATE_WINDOW_SECONDS"),
        ({"DATALENS_RATE_WINDOW_SECONDS": "nan"}, "DATALENS_RATE_WINDOW_SECONDS"),
        ({"DATALENS_RATE_WINDOW_SECONDS": "inf"}, "DATALENS_RATE_WINDOW_SECONDS"),
        ({"DATALENS_RATE_WINDOW_SECONDS": "soon"}, "DATALENS_RATE_WINDOW_SECONDS"),
        ({"DATALENS_SHARE_CREATE_LIMIT": "0"}, "DATALENS_SHARE_CREATE_LIMIT"),
        ({"DATALENS_SHARE_CREATE_LIMIT": "1.5"}, "DATALENS_SHARE_CREATE_LIMIT"),
        ({"DATALENS_SHARE_CREATE_LIMIT": "many"}, "DATALENS_SHARE_CREATE_LIMIT"),
        ({"DATALENS_SHARE_READ_LIMIT": "-1"}, "DATALENS_SHARE_READ_LIMIT"),
        ({"DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "0.5"}, "DATALENS_COMPUTE_RATE_WINDOW_SECONDS"),
        ({"DATALENS_COMPUTE_CLIENT_LIMIT": "0"}, "DATALENS_COMPUTE_CLIENT_LIMIT"),
        ({"DATALENS_COMPUTE_GLOBAL_LIMIT": "0"}, "DATALENS_COMPUTE_GLOBAL_LIMIT"),
        ({"DATALENS_TRUSTED_PROXIES": "-1"}, "DATALENS_TRUSTED_PROXIES"),
        ({"DATALENS_TRUSTED_PROXIES": "1.5"}, "DATALENS_TRUSTED_PROXIES"),
        ({"DATALENS_TRUSTED_PROXIES": "proxy"}, "DATALENS_TRUSTED_PROXIES"),
        ({"DATALENS_METRICS_TOKEN": "x" * 31}, "DATALENS_METRICS_TOKEN"),
        ({"DATALENS_METRICS_TOKEN": "x" * 513}, "DATALENS_METRICS_TOKEN"),
        ({"DATALENS_METRICS_TOKEN": "x" * 31 + " y"}, "DATALENS_METRICS_TOKEN"),
        ({"DATALENS_METRICS_TOKEN": "x" * 31 + "\n"}, "DATALENS_METRICS_TOKEN"),
    ],
)
def test_invalid_configuration_is_rejected(monkeypatch, settings, setting):
    _clear_rate_limit_env(monkeypatch)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(RateLimitConfigurationError) as exc:
        load_rate_limit_config()
    assert setting in str(exc.value)


def test_boundary_values_are_accepted(monkeypatch):
    _clear_rate_limit_env(monkeypatch)
    boundary_token = "x" * 32
    monkeypatch.setenv("DATALENS_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_URL", "unix:///tmp/datalens-rate-limit.sock")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_KEY_PREFIX", "a")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_MAX_CLIENTS", "1")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS", "0.01")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS", "0.01")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS", "1")
    monkeypatch.setenv("DATALENS_RATE_WINDOW_SECONDS", "1")
    monkeypatch.setenv("DATALENS_SHARE_CREATE_LIMIT", "1")
    monkeypatch.setenv("DATALENS_SHARE_READ_LIMIT", "1")
    monkeypatch.setenv("DATALENS_COMPUTE_RATE_WINDOW_SECONDS", "1")
    monkeypatch.setenv("DATALENS_COMPUTE_CLIENT_LIMIT", "1")
    monkeypatch.setenv("DATALENS_COMPUTE_GLOBAL_LIMIT", "1")
    monkeypatch.setenv("DATALENS_TRUSTED_PROXIES", "0")
    monkeypatch.setenv("DATALENS_METRICS_TOKEN", boundary_token)

    config = load_rate_limit_config()
    assert config.backend == "redis"
    assert config.key_prefix == "a"
    assert config.max_clients == 1
    assert config.share_window_seconds == 1.0
    assert config.compute_window_seconds == 1.0
    assert config.trusted_proxies == 0
    assert load_metrics_access_token() == boundary_token


def test_memory_backend_allows_valid_redis_url_but_rejects_malformed_url(monkeypatch):
    _clear_rate_limit_env(monkeypatch)
    monkeypatch.setenv("DATALENS_RATE_LIMIT_BACKEND", "memory")
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_URL", "redis://localhost:6379/2")
    config = load_rate_limit_config()
    assert config.backend == "memory"
    assert config.redis_url == "redis://localhost:6379/2"

    secret_url = "redis://:do-not-print-this@/0"
    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_URL", secret_url)
    with pytest.raises(RateLimitConfigurationError) as exc:
        load_rate_limit_config()
    message = str(exc.value)
    assert "DATALENS_RATE_LIMIT_REDIS_URL" in message
    assert "do-not-print-this" not in message
    assert secret_url not in message


def test_invalid_secret_values_do_not_appear_in_errors(monkeypatch):
    _clear_rate_limit_env(monkeypatch)
    monkeypatch.setenv("DATALENS_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv(
        "DATALENS_RATE_LIMIT_REDIS_URL",
        "redis://:redis-secret-value@localhost:notaport/0",
    )
    with pytest.raises(RateLimitConfigurationError) as exc:
        load_rate_limit_config()
    assert "redis-secret-value" not in str(exc.value)

    monkeypatch.setenv("DATALENS_RATE_LIMIT_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("DATALENS_METRICS_TOKEN", "short-metrics-secret-value")
    with pytest.raises(RateLimitConfigurationError) as exc:
        load_rate_limit_config()
    assert "short-metrics-secret-value" not in str(exc.value)


def test_invalid_startup_configuration_stops_app_import_without_secret():
    env = os.environ.copy()
    for name in RATE_LIMIT_ENV_NAMES:
        env.pop(name, None)
    secret = "startup-secret-value-short"
    env["DATALENS_METRICS_TOKEN"] = secret
    result = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "DATALENS_METRICS_TOKEN" in result.stderr
    assert secret not in result.stderr
