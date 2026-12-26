"""
In-process rate limiting for the share and compute endpoints.

Sharing is the one feature here that does real work on a caller-supplied
payload without an account: POST /api/share serialises the whole result,
scans every string in it for personal data, and keeps 15MB in memory, and
GET /api/share/{token} is a public lookup anyone can call. Neither had a
limit, so one client could keep a worker busy by posting the same large
payload in a loop, and probing tokens was free.

The analysis, comparison, join, export, filtered-report and hypothesis
endpoints do the expensive dataframe work this service exists for. They have
a per-client budget and a global budget, both spent in middleware before a
request body is read. The global budget stops a crowd of clients (or one
client rotating addresses) from exhausting the worker.

The default backend is in-memory per process for the same reason
share_cache.py is: an app that deploys as a single process needs no extra
service, and a dict of deques behind a lock is the simplest thing that is
actually correct there. In-memory counters are per worker, i.e. N times the
intended budget across N API processes or instances. This is NOT a
distributed limiter.

Set DATALENS_RATE_LIMIT_BACKEND=redis to use the shared backend. Redis then
holds one sliding-window sorted set per client and, for compute endpoints, one
global sorted set; a Lua script checks both budgets and records the request
atomically. The script uses Redis TIME so all API processes share one clock,
and every key has a TTL so old windows expire. A per-namespace index caps the
number of tracked clients. When Redis is unreachable, times out or returns an
error, protected requests fail closed with 503 and Retry-After; they are never
silently allowed and there is no fallback to per-process memory counters. See
DATALENS_RATE_LIMIT_* in .env.example and README for configuration.

The window is sliding, not a fixed bucket: a fixed window lets a caller spend
the whole budget at the end of one window and again at the start of the next,
which is twice the intended rate in a burst.

Which address the budget belongs to is a security decision, not a detail:
`client_key` ignores X-Forwarded-For unless the deployment says a proxy it
controls appends to it, because the left-most value is whatever the caller
typed, and honouring that would let one client mint a fresh budget per request
just by changing the header.

The create endpoint is limited by ShareCreateRateLimitMiddleware, not inside the
handler: FastAPI reads, decodes and validates a model endpoint's body inside the
route handler, after every middleware has run, so a limiter called from the
handler is paid for with the parse it is supposed to prevent.
"""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)


class RateLimitConfigurationError(ValueError):
    """Invalid rate-limit configuration. Messages name the setting, never its value."""


DEFAULT_SHARE_WINDOW_SECONDS = 60
DEFAULT_SHARE_CREATE_LIMIT = 30
DEFAULT_SHARE_READ_LIMIT = 120
DEFAULT_COMPUTE_WINDOW_SECONDS = 60
DEFAULT_COMPUTE_CLIENT_LIMIT = 30
DEFAULT_COMPUTE_GLOBAL_LIMIT = 120
DEFAULT_TRUSTED_PROXIES = 0
MAX_TRACKED_CLIENTS = 10_000   # the counter table needs a bound of its own


def _env_positive_int_strict(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RateLimitConfigurationError(f"{name} must be a positive integer") from None
    if value <= 0:
        raise RateLimitConfigurationError(f"{name} must be a positive integer")
    return value


def _env_positive_float_strict(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise RateLimitConfigurationError(f"{name} must be a positive number") from None
    if not math.isfinite(value) or value <= 0:
        raise RateLimitConfigurationError(f"{name} must be a positive number")
    return value


def _env_nonnegative_int_strict(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RateLimitConfigurationError(f"{name} must be a non-negative integer") from None
    if value < 0:
        raise RateLimitConfigurationError(f"{name} must be a non-negative integer")
    return value


def _env_window_seconds_strict(name: str, default: float) -> float:
    value = _env_positive_float_strict(name, default)
    if value < 1.0:
        raise RateLimitConfigurationError(f"{name} must be at least 1 second")
    return value


# Module-level values keep existing imports working. Startup validation re-reads
# every setting through load_rate_limit_config() and rejects bad values.
WINDOW_SECONDS = _env_window_seconds_strict("DATALENS_RATE_WINDOW_SECONDS", DEFAULT_SHARE_WINDOW_SECONDS)
# Creating a link is the expensive one (serialise + scan + 15MB retained).
SHARE_CREATE_LIMIT = _env_positive_int_strict("DATALENS_SHARE_CREATE_LIMIT", DEFAULT_SHARE_CREATE_LIMIT)
# Reading is cheap but public, and 120 a minute is far more than a person opening
# a link will ever use while still bounding a loop.
SHARE_READ_LIMIT = _env_positive_int_strict("DATALENS_SHARE_READ_LIMIT", DEFAULT_SHARE_READ_LIMIT)
# How many proxies in front append to X-Forwarded-For. 0 = no proxy trusted.
TRUSTED_PROXIES = _env_nonnegative_int_strict("DATALENS_TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES)

# Expensive compute endpoints: one per-client and one global budget per window.
COMPUTE_WINDOW_SECONDS = _env_window_seconds_strict(
    "DATALENS_COMPUTE_RATE_WINDOW_SECONDS", DEFAULT_COMPUTE_WINDOW_SECONDS
)
COMPUTE_CLIENT_LIMIT = _env_positive_int_strict("DATALENS_COMPUTE_CLIENT_LIMIT", DEFAULT_COMPUTE_CLIENT_LIMIT)
COMPUTE_GLOBAL_LIMIT = _env_positive_int_strict("DATALENS_COMPUTE_GLOBAL_LIMIT", DEFAULT_COMPUTE_GLOBAL_LIMIT)

# Shared backend configuration. "memory" is the default so an app without
# Redis (including the Render deployment) keeps its existing behaviour. Redis
# is used only when explicitly selected and configured.
RATE_LIMIT_BACKEND_MEMORY = "memory"
RATE_LIMIT_BACKEND_REDIS = "redis"
DEFAULT_REDIS_TIMEOUT_SECONDS = 0.5
DEFAULT_REDIS_RETRY_SECONDS = 1.0
DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS = 5
DEFAULT_KEY_PREFIX = "datalens:ratelimit"
UNAVAILABLE_DETAIL = "Rate limiting is temporarily unavailable. Try again shortly."
METRICS_TOKEN_ENV = "DATALENS_METRICS_TOKEN"
METRICS_DISABLED_DETAIL = "Metrics endpoint is not configured."
METRICS_UNAUTHORIZED_DETAIL = "Authorization required."
_KEY_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_METRICS_TOKEN_RE = re.compile(r"^[\x21-\x7e]{32,512}$")

# Operational metrics are low-cardinality and in-process. Labels only ever use
# these fixed vocabularies; client keys, paths, exception messages and Redis
# URLs are never accepted as label values.
LIMITER_ROLE_SHARE_CREATE = "share_create"
LIMITER_ROLE_SHARE_READ = "share_read"
LIMITER_ROLE_COMPUTE = "compute"
LIMITER_ROLE_OTHER = "other"
_LIMITER_ROLES = frozenset({
    LIMITER_ROLE_SHARE_CREATE,
    LIMITER_ROLE_SHARE_READ,
    LIMITER_ROLE_COMPUTE,
    LIMITER_ROLE_OTHER,
})
_BACKENDS = frozenset({"memory", "redis", "other"})
_REDIS_FAILURE_CATEGORIES = frozenset({"connection", "timeout", "script", "protocol", "redis_error"})
_INIT_FAILURE_CATEGORIES = frozenset({
    "dependency_missing",
    "configuration",
    "client_initialization",
    "script_registration",
    "initialization",
})
_CIRCUIT_TRANSITIONS = frozenset({"open", "retry", "recovery"})
_ERROR_CATEGORIES = _REDIS_FAILURE_CATEGORIES | _INIT_FAILURE_CATEGORIES | frozenset({
    "circuit_open",
    "circuit_half_open",
    "unavailable",
    "other",
})
_LATENCY_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)


def _normalize_choice(value, allowed, default: str = "other") -> str:
    text = str(value).strip().lower() if value is not None else ""
    return text if text in allowed else default


def _safe_token(value) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", str(value))[:64]


def _log_event(level: int, event: str, **fields) -> None:
    """Emit one structured, secret-free operational log line.

    Only fixed-vocabulary fields are passed here. Exception text, client keys,
    request paths, headers and Redis URLs never reach this helper.
    """
    parts = [f"rate_limit event={_safe_token(event)}"]
    for key in sorted(fields):
        value = fields[key]
        if value is None:
            continue
        parts.append(f"{_safe_token(key)}={_safe_token(value)}")
    logger.log(level, " ".join(parts))


_METRIC_LABEL_VALUES = {
    "backend": _BACKENDS,
    "limiter": _LIMITER_ROLES,
    "outcome": frozenset({"allowed", "rejected_429", "rejected_503", "other"}),
    "category": _ERROR_CATEGORIES,
    "operation": frozenset({"script", "reset", "other"}),
    "transition": _CIRCUIT_TRANSITIONS | frozenset({"other"}),
}


def _metric_labels(labels: dict) -> tuple:
    """Normalize every label to a fixed vocabulary; unknown keys are dropped."""
    normalized = []
    for key in sorted(labels):
        allowed = _METRIC_LABEL_VALUES.get(key)
        if allowed is None:
            continue
        normalized.append((key, _normalize_choice(labels[key], allowed, "other")))
    return tuple(normalized)


class RateLimitMetrics:
    """Thread-safe in-process counters and latency histogram for the limiters."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counters: dict[tuple, int] = {}
        self._histograms: dict[tuple, dict] = {}

    def inc(self, name: str, **labels) -> None:
        key = (name, _metric_labels(labels))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + 1

    def observe(self, name: str, value: float, **labels) -> None:
        key = (name, _metric_labels(labels))
        seconds = max(0.0, float(value))
        with self._lock:
            record = self._histograms.get(key)
            if record is None:
                record = {"buckets": [0] * len(_LATENCY_BUCKETS), "sum": 0.0, "count": 0}
                self._histograms[key] = record
            record["sum"] += seconds
            record["count"] += 1
            for index, bound in enumerate(_LATENCY_BUCKETS):
                if seconds <= bound:
                    record["buckets"][index] += 1

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._histograms.clear()

    def snapshot(self) -> dict:
        with self._lock:
            counters = [
                {"name": name, "labels": dict(labels), "value": value}
                for (name, labels), value in sorted(self._counters.items())
            ]
            histograms = []
            for (name, labels), record in sorted(self._histograms.items()):
                histograms.append({
                    "name": name,
                    "labels": dict(labels),
                    "count": record["count"],
                    "sum": record["sum"],
                    "buckets": [
                        {"le": bound, "count": record["buckets"][index]}
                        for index, bound in enumerate(_LATENCY_BUCKETS)
                    ],
                })
        return {"counters": counters, "histograms": histograms}


METRICS = RateLimitMetrics()


def reset_metrics() -> None:
    """Clear in-process rate-limit metrics (tests and operational resets)."""
    METRICS.reset()


def metrics_snapshot() -> dict:
    return METRICS.snapshot()


def limiter_backend(limiter) -> str:
    return _normalize_choice(getattr(limiter, "backend", "other"), _BACKENDS, "other")


def _record_limiter_decision(backend: str, limiter_role: str, allowed: bool, reason: str | None = None) -> None:
    backend_name = _normalize_choice(backend, _BACKENDS, "other")
    role = _normalize_choice(limiter_role, _LIMITER_ROLES, LIMITER_ROLE_OTHER)
    if allowed:
        METRICS.inc(
            "rate_limit_requests_total",
            backend=backend_name,
            limiter=role,
            outcome="allowed",
        )
        return
    METRICS.inc(
        "rate_limit_requests_total",
        backend=backend_name,
        limiter=role,
        outcome="rejected_429",
    )
    reason_name = "client_index_exhausted" if reason == "client_index_exhausted" else "budget_exceeded"
    if reason_name == "client_index_exhausted":
        METRICS.inc(
            "rate_limit_client_index_exhausted_total",
            backend=backend_name,
            limiter=role,
        )
        _log_event(
            logging.WARNING,
            "client_index_exhausted",
            backend=backend_name,
            limiter=role,
        )
    _log_event(
        logging.WARNING,
        "request_rejected",
        backend=backend_name,
        limiter=role,
        outcome="rejected_429",
        reason=reason_name,
    )


def record_http_unavailable(limiter, limiter_role: str, error_category: str) -> None:
    """Count and log one HTTP 503 caused by the limiter failing closed."""
    backend_name = limiter_backend(limiter)
    role = _normalize_choice(limiter_role, _LIMITER_ROLES, LIMITER_ROLE_OTHER)
    category = _normalize_choice(error_category, _ERROR_CATEGORIES, "other")
    METRICS.inc(
        "rate_limit_requests_total",
        backend=backend_name,
        limiter=role,
        outcome="rejected_503",
    )
    _log_event(
        logging.WARNING,
        "request_unavailable",
        backend=backend_name,
        limiter=role,
        outcome="rejected_503",
        error_category=category,
    )


class RateLimitUnavailable(RuntimeError):
    """The shared limiter could not decide, so the caller must be refused.

    The message is deliberately generic: no host, port, URL, credential or
    backend exception text is included in the response.
    """

    def __init__(
        self,
        retry_after: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS,
        error_category: str = "unavailable",
    ):
        self.retry_after = max(1, int(retry_after))
        self.error_category = _normalize_choice(error_category, _ERROR_CATEGORIES, "other")
        super().__init__(UNAVAILABLE_DETAIL)


@dataclass(frozen=True)
class RateLimitConfig:
    backend: str
    share_create_limit: int
    share_read_limit: int
    share_window_seconds: float
    compute_client_limit: int
    compute_global_limit: int
    compute_window_seconds: float
    max_clients: int
    trusted_proxies: int = DEFAULT_TRUSTED_PROXIES
    redis_url: str | None = None
    redis_timeout_seconds: float = DEFAULT_REDIS_TIMEOUT_SECONDS
    redis_retry_seconds: float = DEFAULT_REDIS_RETRY_SECONDS
    unavailable_retry_after_seconds: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS
    key_prefix: str = DEFAULT_KEY_PREFIX


def _load_key_prefix_strict() -> str:
    value = os.environ.get("DATALENS_RATE_LIMIT_KEY_PREFIX", "").strip() or DEFAULT_KEY_PREFIX
    if not _KEY_NAMESPACE_RE.fullmatch(value):
        raise RateLimitConfigurationError(
            "DATALENS_RATE_LIMIT_KEY_PREFIX may contain only letters, digits, '_', '.', ':' and '-'"
        )
    return value


def load_metrics_access_token() -> str | None:
    """Return the operator metrics token, or None when protection is not set."""
    raw = os.environ.get(METRICS_TOKEN_ENV, "")
    if raw == "":
        return None
    if not _METRICS_TOKEN_RE.fullmatch(raw):
        raise RateLimitConfigurationError(
            f"{METRICS_TOKEN_ENV} must be 32 to 512 visible ASCII characters with no spaces"
        )
    return raw


def metrics_authorization_state(authorization: str | None) -> str:
    """Classify metrics authorization as disabled, unauthorized or authorized.

    Tokens are compared in constant time. The supplied header and expected
    token are never logged or returned in an error.
    """
    try:
        expected = load_metrics_access_token()
    except RateLimitConfigurationError:
        return "disabled"
    if expected is None:
        return "disabled"
    if not isinstance(authorization, str):
        return "unauthorized"
    scheme, separator, supplied = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not supplied:
        return "unauthorized"
    if supplied != supplied.strip() or any(ord(char) < 33 or ord(char) > 126 for char in supplied):
        return "unauthorized"
    if hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        return "authorized"
    return "unauthorized"


def _validate_redis_url(url: str) -> None:
    """Check the shape of the URL without ever putting the URL in an error."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("redis", "rediss", "unix"):
            raise RateLimitConfigurationError(
                "DATALENS_RATE_LIMIT_REDIS_URL must use redis://, rediss:// or unix://"
            )
        if parts.scheme == "unix":
            if not parts.path:
                raise RateLimitConfigurationError("DATALENS_RATE_LIMIT_REDIS_URL is not a valid Redis URL")
        else:
            if not parts.hostname:
                raise RateLimitConfigurationError("DATALENS_RATE_LIMIT_REDIS_URL is not a valid Redis URL")
            parts.port  # raises ValueError for a malformed port
    except RateLimitConfigurationError:
        raise
    except ValueError:
        raise RateLimitConfigurationError("DATALENS_RATE_LIMIT_REDIS_URL is not a valid Redis URL") from None


def load_rate_limit_config() -> RateLimitConfig:
    """Read and validate all rate-limit configuration from the environment.

    Bad values fail startup instead of falling back. Selecting Redis requires
    a valid Redis URL, but a valid URL may stay present with the memory backend
    because local Compose keeps it available for an opt-out. Every error names
    the setting and never prints its value or credentials.
    """
    raw_backend = os.environ.get("DATALENS_RATE_LIMIT_BACKEND", "").strip().lower()
    backend = raw_backend or RATE_LIMIT_BACKEND_MEMORY
    if backend not in (RATE_LIMIT_BACKEND_MEMORY, RATE_LIMIT_BACKEND_REDIS):
        raise RateLimitConfigurationError(
            "DATALENS_RATE_LIMIT_BACKEND must be 'memory' or 'redis'"
        )

    redis_url = os.environ.get("DATALENS_RATE_LIMIT_REDIS_URL", "").strip() or None
    if redis_url is not None:
        _validate_redis_url(redis_url)
    elif backend == RATE_LIMIT_BACKEND_REDIS:
        raise RateLimitConfigurationError(
            "DATALENS_RATE_LIMIT_REDIS_URL is required when "
            "DATALENS_RATE_LIMIT_BACKEND=redis"
        )

    key_prefix = _load_key_prefix_strict()
    max_clients = _env_positive_int_strict("DATALENS_RATE_LIMIT_MAX_CLIENTS", MAX_TRACKED_CLIENTS)
    timeout = _env_positive_float_strict(
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS", DEFAULT_REDIS_TIMEOUT_SECONDS
    )
    retry_after_failure = _env_positive_float_strict(
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS", DEFAULT_REDIS_RETRY_SECONDS
    )
    unavailable_retry_after = _env_positive_int_strict(
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS",
        DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS,
    )
    share_create_limit = _env_positive_int_strict(
        "DATALENS_SHARE_CREATE_LIMIT", DEFAULT_SHARE_CREATE_LIMIT
    )
    share_read_limit = _env_positive_int_strict(
        "DATALENS_SHARE_READ_LIMIT", DEFAULT_SHARE_READ_LIMIT
    )
    share_window_seconds = _env_window_seconds_strict(
        "DATALENS_RATE_WINDOW_SECONDS", DEFAULT_SHARE_WINDOW_SECONDS
    )
    compute_client_limit = _env_positive_int_strict(
        "DATALENS_COMPUTE_CLIENT_LIMIT", DEFAULT_COMPUTE_CLIENT_LIMIT
    )
    compute_global_limit = _env_positive_int_strict(
        "DATALENS_COMPUTE_GLOBAL_LIMIT", DEFAULT_COMPUTE_GLOBAL_LIMIT
    )
    compute_window_seconds = _env_window_seconds_strict(
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS", DEFAULT_COMPUTE_WINDOW_SECONDS
    )
    trusted_proxies = _env_nonnegative_int_strict(
        "DATALENS_TRUSTED_PROXIES", DEFAULT_TRUSTED_PROXIES
    )
    # Validate the metrics token early without storing it in the config object.
    load_metrics_access_token()

    return RateLimitConfig(
        backend=backend,
        share_create_limit=share_create_limit,
        share_read_limit=share_read_limit,
        share_window_seconds=share_window_seconds,
        compute_client_limit=compute_client_limit,
        compute_global_limit=compute_global_limit,
        compute_window_seconds=compute_window_seconds,
        max_clients=max_clients,
        trusted_proxies=trusted_proxies,
        redis_url=redis_url,
        redis_timeout_seconds=timeout,
        redis_retry_seconds=retry_after_failure,
        unavailable_retry_after_seconds=unavailable_retry_after,
        key_prefix=key_prefix,
    )


class SlidingWindowLimiter:
    """At most `limit` events per `window_seconds`, per key.

    `check()` is the whole interface: it records an event and returns 0.0 when
    the caller is under its budget, or returns the seconds to wait and records
    nothing when it is not (a refused request must not extend the wait).
    """

    backend = "memory"

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        max_keys: int = MAX_TRACKED_CLIENTS,
        clock=time.monotonic,
        *,
        role: str | None = None,
    ):
        self.limit = max(1, int(limit))
        self.window = max(1.0, float(window_seconds))
        self.max_keys = max(1, int(max_keys))
        self._clock = clock
        self.role = _normalize_choice(role, _LIMITER_ROLES, LIMITER_ROLE_OTHER)
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _prune(self, hits: deque, now: float) -> None:
        stale_before = now - self.window
        while hits and hits[0] <= stale_before:
            hits.popleft()

    def _make_room(self, now: float) -> None:
        """Keep the table bounded. Only called when a NEW key needs a slot, so the
        cost of the scan is paid on new clients rather than on every request."""
        if len(self._hits) < self.max_keys:
            return
        stale_before = now - self.window
        for key in [k for k, hits in self._hits.items() if not hits or hits[-1] <= stale_before]:
            del self._hits[key]
        while len(self._hits) >= self.max_keys:
            oldest = min(self._hits, key=lambda k: self._hits[k][-1])
            del self._hits[oldest]

    def check(self, key: str) -> float:
        now = self._clock()
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                self._make_room(now)
                hits = self._hits[key] = deque()
            self._prune(hits, now)
            if len(hits) >= self.limit:
                wait = max(0.0, self.window - (now - hits[0]))
                allowed = False
            else:
                hits.append(now)
                wait = 0.0
                allowed = True
        _record_limiter_decision("memory", self.role, allowed, None if allowed else "budget_exceeded")
        return wait

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class TieredSlidingWindowLimiter:
    """One per-client budget and one global budget, checked atomically.

    Both counters share one lock, so a request either spends one slot in each
    or spends neither. That keeps the global budget exact under concurrent
    requests and means a refused request does not extend either wait. The
    client table is bounded by ``max_keys`` the same way the share limiter is.
    """

    backend = "memory"

    def __init__(
        self,
        client_limit: int,
        global_limit: int,
        window_seconds: float,
        max_keys: int = MAX_TRACKED_CLIENTS,
        clock=time.monotonic,
        *,
        role: str | None = None,
    ):
        self.client_limit = max(1, int(client_limit))
        self.global_limit = max(1, int(global_limit))
        self.window = max(1.0, float(window_seconds))
        self.max_keys = max(1, int(max_keys))
        self._clock = clock
        self.role = _normalize_choice(role, _LIMITER_ROLES, LIMITER_ROLE_OTHER)
        self._clients: dict[str, deque] = {}
        self._global: deque = deque()
        self._lock = threading.Lock()

    @staticmethod
    def _prune(hits: deque, stale_before: float) -> None:
        while hits and hits[0] <= stale_before:
            hits.popleft()

    def _make_room(self, now: float) -> None:
        if len(self._clients) < self.max_keys:
            return
        stale_before = now - self.window
        for key in [k for k, hits in self._clients.items() if not hits or hits[-1] <= stale_before]:
            del self._clients[key]
        while len(self._clients) >= self.max_keys:
            oldest = min(self._clients, key=lambda k: self._clients[k][-1])
            del self._clients[oldest]

    def check(self, key: str) -> float:
        now = self._clock()
        with self._lock:
            stale_before = now - self.window
            self._prune(self._global, stale_before)
            if len(self._global) >= self.global_limit:
                wait = max(0.0, self.window - (now - self._global[0]))
                allowed = False
            else:
                hits = self._clients.get(key)
                if hits is not None:
                    self._prune(hits, stale_before)
                    if len(hits) >= self.client_limit:
                        wait = max(0.0, self.window - (now - hits[0]))
                        allowed = False
                    else:
                        hits.append(now)
                        self._global.append(now)
                        wait = 0.0
                        allowed = True
                else:
                    self._make_room(now)
                    hits = self._clients[key] = deque()
                    hits.append(now)
                    self._global.append(now)
                    wait = 0.0
                    allowed = True
        _record_limiter_decision("memory", self.role, allowed, None if allowed else "budget_exceeded")
        return wait

    def reset(self) -> None:
        with self._lock:
            self._clients.clear()
            self._global.clear()


# Atomic sliding-window scripts for the shared Redis backend. Every key for a
# limiter shares a hash tag ({namespace}) so a future cluster client could run
# the script in one slot. The script uses Redis TIME, not a process clock, so
# API processes with skewed clocks still agree on the window and Retry-After.
_REDIS_SIMPLE_SCRIPT = """
local now_parts = redis.call('TIME')
local now_ms = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local window_ms = tonumber(ARGV[4])
local cutoff = now_ms - window_ms
local limit = tonumber(ARGV[3])
local max_keys = tonumber(ARGV[5])

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
local count = redis.call('ZCARD', KEYS[1])
if count >= limit then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
  if wait_ms < 1 then wait_ms = 1 end
  return {0, wait_ms, 1}
end

if count == 0 then
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', cutoff)
  if not redis.call('ZSCORE', KEYS[2], ARGV[1]) then
    if redis.call('ZCARD', KEYS[2]) >= max_keys then
      local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
      local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
      if wait_ms < 1 then wait_ms = 1 end
      return {0, wait_ms, 2}
    end
  end
end

redis.call('ZADD', KEYS[1], now_ms, ARGV[2])
redis.call('ZADD', KEYS[2], now_ms, ARGV[1])
local ttl_ms = window_ms + 1000
redis.call('PEXPIRE', KEYS[1], ttl_ms)
redis.call('PEXPIRE', KEYS[2], ttl_ms)
return {1, 0, 0}
"""

_REDIS_TIERED_SCRIPT = """
local now_parts = redis.call('TIME')
local now_ms = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local client_limit = tonumber(ARGV[4])
local global_limit = tonumber(ARGV[5])
local window_ms = tonumber(ARGV[6])
local max_keys = tonumber(ARGV[7])
local cutoff = now_ms - window_ms

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
if redis.call('ZCARD', KEYS[1]) >= global_limit then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
  if wait_ms < 1 then wait_ms = 1 end
  return {0, wait_ms, 1}
end

redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', cutoff)
local client_count = redis.call('ZCARD', KEYS[2])
if client_count > 0 then
  if client_count >= client_limit then
    local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
    local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
    if wait_ms < 1 then wait_ms = 1 end
    return {0, wait_ms, 1}
  end
else
  redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', cutoff)
  if not redis.call('ZSCORE', KEYS[3], ARGV[1]) then
    if redis.call('ZCARD', KEYS[3]) >= max_keys then
      local oldest = redis.call('ZRANGE', KEYS[3], 0, 0, 'WITHSCORES')
      local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
      if wait_ms < 1 then wait_ms = 1 end
      return {0, wait_ms, 2}
    end
  end
end

redis.call('ZADD', KEYS[1], now_ms, ARGV[3])
redis.call('ZADD', KEYS[2], now_ms, ARGV[2])
redis.call('ZADD', KEYS[3], now_ms, ARGV[1])
local ttl_ms = window_ms + 1000
redis.call('PEXPIRE', KEYS[1], ttl_ms)
redis.call('PEXPIRE', KEYS[2], ttl_ms)
redis.call('PEXPIRE', KEYS[3], ttl_ms)
return {1, 0, 0}
"""


@dataclass(frozen=True)
class _RedisClientState:
    """Complete, immutable Redis initialization state published in one step."""

    sync_client: object
    async_client: object
    sync_script: object
    async_script: object
    error_types: tuple
    timeout_types: tuple
    connection_types: tuple
    script_types: tuple


def _classify_redis_error(exc: BaseException, state: _RedisClientState | None = None) -> str:
    """Map an exception to a fixed safe category without reading its message."""
    if state is not None:
        if state.timeout_types and isinstance(exc, state.timeout_types):
            return "timeout"
        if state.connection_types and isinstance(exc, state.connection_types):
            return "connection"
        if state.script_types and isinstance(exc, state.script_types):
            return "script"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, (ConnectionError, OSError)):
        return "connection"
    if isinstance(exc, (ValueError, TypeError)):
        return "protocol"
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return "timeout"
    if "connection" in name:
        return "connection"
    if "script" in name or "response" in name:
        return "script"
    return "redis_error"


class _RedisLimiterBase:
    """Shared Redis storage and fail-closed behaviour for both limiters.

    A request is allowed only when the Lua script returns success. Any Redis
    error, timeout, malformed reply or connection failure raises
    RateLimitUnavailable; the limiters never fall back to local memory and
    never allow an undecided request. A short per-process circuit breaker
    avoids paying the timeout on every request while Redis is down, then
    retries after a cooldown so recovery is automatic.
    """

    _script = ""
    backend = "redis"

    def __init__(
        self,
        redis_url: str,
        namespace: str,
        max_keys: int,
        timeout_seconds: float = DEFAULT_REDIS_TIMEOUT_SECONDS,
        retry_seconds: float = DEFAULT_REDIS_RETRY_SECONDS,
        unavailable_retry_after_seconds: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS,
        role: str | None = None,
    ):
        _validate_redis_url(redis_url)
        if not _KEY_NAMESPACE_RE.fullmatch(namespace):
            raise RateLimitConfigurationError(
                "Rate-limit key namespace may contain only letters, digits, '_', '.', ':' and '-'"
            )
        self._redis_url = redis_url
        self._namespace = namespace
        self.max_keys = max(1, int(max_keys))
        self._timeout = max(0.01, float(timeout_seconds))
        self._retry_seconds = max(0.01, float(retry_seconds))
        self._unavailable_retry_after = max(1, int(unavailable_retry_after_seconds))
        self._role = _normalize_choice(role, _LIMITER_ROLES, LIMITER_ROLE_OTHER)
        self._open_until = 0.0
        self._circuit_state = "closed"
        self._state_lock = threading.Lock()
        self._clients_state: _RedisClientState | None = None

    @property
    def role(self) -> str:
        return self._role

    @property
    def circuit_state(self) -> str:
        """Current circuit state: closed, half_open or open."""
        with self._state_lock:
            return self._circuit_state

    def circuit_status(self) -> str:
        """Circuit state for diagnostics, treating an elapsed cooldown as retry-ready."""
        with self._state_lock:
            if self._circuit_state == "open" and time.monotonic() >= self._open_until:
                return "half_open"
            return self._circuit_state

    @property
    def _sync_client(self):
        state = self._clients_state
        return state.sync_client if state is not None else None

    @property
    def _async_client(self):
        state = self._clients_state
        return state.async_client if state is not None else None

    @property
    def _sync_script(self):
        state = self._clients_state
        return state.sync_script if state is not None else None

    @property
    def _async_script(self):
        state = self._clients_state
        return state.async_script if state is not None else None

    @property
    def _redis_error_types(self):
        state = self._clients_state
        return state.error_types if state is not None else ()

    @staticmethod
    def _discard_clients(sync_client, async_client) -> None:
        if sync_client is not None:
            close = getattr(sync_client, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass
        if async_client is not None:
            close = getattr(async_client, "aclose", None) or getattr(async_client, "close", None)
            if close is not None:
                try:
                    import asyncio

                    result = close()
                    if inspect.iscoroutine(result):
                        try:
                            asyncio.get_running_loop()
                        except RuntimeError:
                            asyncio.run(result)
                        else:
                            # A failed init has not opened connections; discard the
                            # coroutine instead of leaking an un-awaited warning.
                            result.close()
                except Exception:
                    pass

    def _build_clients_state(self) -> _RedisClientState:
        """Build every Redis object privately. Nothing is published on failure."""
        sync_client = None
        async_client = None
        failure_category = "initialization"
        try:
            failure_category = "dependency_missing"
            try:
                import redis as redis_lib
                import redis.asyncio as redis_async
            except ImportError:
                raise RateLimitConfigurationError(
                    "The redis package is required when DATALENS_RATE_LIMIT_BACKEND=redis"
                ) from None
            failure_category = "client_initialization"
            try:
                sync_client = redis_lib.Redis.from_url(
                    self._redis_url,
                    socket_connect_timeout=self._timeout,
                    socket_timeout=self._timeout,
                    retry_on_timeout=False,
                )
                async_client = redis_async.Redis.from_url(
                    self._redis_url,
                    socket_connect_timeout=self._timeout,
                    socket_timeout=self._timeout,
                    retry_on_timeout=False,
                )
            except ValueError:
                failure_category = "configuration"
                raise RateLimitConfigurationError(
                    "DATALENS_RATE_LIMIT_REDIS_URL is not a valid Redis URL"
                ) from None
            if sync_client is None or async_client is None:
                raise RateLimitConfigurationError("Redis client initialization failed")
            failure_category = "script_registration"
            sync_script = sync_client.register_script(self._script)
            async_script = async_client.register_script(self._script)
            if not callable(sync_script) or not callable(async_script):
                raise RateLimitConfigurationError("Redis Lua script registration failed")
            exceptions_module = getattr(redis_lib, "exceptions", None)
            timeout_classes = tuple(
                cls for cls in (getattr(exceptions_module, "TimeoutError", None), TimeoutError)
                if isinstance(cls, type)
            )
            connection_classes = tuple(
                cls for cls in (
                    getattr(exceptions_module, "ConnectionError", None),
                    ConnectionError,
                    OSError,
                )
                if isinstance(cls, type)
            )
            script_classes = tuple(
                cls for cls in (
                    getattr(exceptions_module, "NoScriptError", None),
                    getattr(exceptions_module, "ResponseError", None),
                )
                if isinstance(cls, type)
            )
            return _RedisClientState(
                sync_client=sync_client,
                async_client=async_client,
                sync_script=sync_script,
                async_script=async_script,
                error_types=(
                    redis_lib.exceptions.RedisError,
                    OSError,
                    ValueError,
                    TypeError,
                ),
                timeout_types=timeout_classes,
                connection_types=connection_classes,
                script_types=script_classes,
            )
        except BaseException as exc:
            self._discard_clients(sync_client, async_client)
            if isinstance(exc, Exception):
                category = _normalize_choice(failure_category, _INIT_FAILURE_CATEGORIES, "initialization")
                METRICS.inc(
                    "rate_limit_redis_initialization_failures_total",
                    backend="redis",
                    limiter=self._role,
                    category=category,
                )
                _log_event(
                    logging.ERROR,
                    "redis_initialization_failed",
                    backend="redis",
                    limiter=self._role,
                    error_category=category,
                )
            raise

    def _ensure_clients(self) -> _RedisClientState:
        """Return complete Redis state, initializing it atomically once."""
        state = self._clients_state
        if state is not None:
            return state
        with self._state_lock:
            state = self._clients_state
            if state is None:
                state = self._build_clients_state()
                # Publish clients, scripts and error types together as one object.
                self._clients_state = state
            return state

    def _record_circuit_transition(self, transition: str) -> None:
        name = _normalize_choice(transition, _CIRCUIT_TRANSITIONS, "open")
        METRICS.inc(
            "rate_limit_circuit_breaker_transitions_total",
            backend="redis",
            limiter=self._role,
            transition=name,
        )
        level = logging.WARNING if name == "open" else logging.INFO
        _log_event(
            level,
            "circuit_breaker_transition",
            backend="redis",
            limiter=self._role,
            transition=name,
        )

    def _check_circuit(self) -> None:
        transition = None
        with self._state_lock:
            if self._circuit_state == "open":
                if time.monotonic() < self._open_until:
                    raise RateLimitUnavailable(
                        self._unavailable_retry_after,
                        error_category="circuit_open",
                    )
                self._circuit_state = "half_open"
                transition = "retry"
        if transition is not None:
            self._record_circuit_transition(transition)

    def _record_failure(self) -> None:
        transition = False
        with self._state_lock:
            previous = self._circuit_state
            self._circuit_state = "open"
            self._open_until = time.monotonic() + self._retry_seconds
            transition = previous != "open"
        if transition:
            self._record_circuit_transition("open")

    def _record_success(self) -> None:
        transition = False
        with self._state_lock:
            previous = self._circuit_state
            self._circuit_state = "closed"
            self._open_until = 0.0
            transition = previous != "closed"
        if transition:
            self._record_circuit_transition("recovery")

    def _record_command_latency(self, started: float) -> None:
        METRICS.observe(
            "rate_limit_redis_command_latency_seconds",
            time.perf_counter() - started,
            backend="redis",
            limiter=self._role,
        )

    def _record_redis_failure(self, category: str, operation: str = "script") -> None:
        name = _normalize_choice(category, _REDIS_FAILURE_CATEGORIES, "redis_error")
        op = _normalize_choice(operation, frozenset({"script", "reset"}), "script")
        METRICS.inc(
            "rate_limit_redis_failures_total",
            backend="redis",
            limiter=self._role,
            category=name,
            operation=op,
        )
        _log_event(
            logging.WARNING,
            "redis_failure",
            backend="redis",
            limiter=self._role,
            error_category=name,
            operation=op,
        )

    def _record_decision(self, wait: float, reason: int) -> None:
        allowed = wait == 0.0
        reason_name = None
        if not allowed:
            reason_name = "client_index_exhausted" if reason == 2 else "budget_exceeded"
        _record_limiter_decision("redis", self._role, allowed, reason_name)

    @staticmethod
    def _decode_result(result) -> tuple[float, int]:
        if not isinstance(result, (list, tuple)) or len(result) not in (2, 3):
            raise ValueError("unexpected limiter result")
        allowed = int(result[0])
        wait_ms = int(result[1])
        reason = int(result[2]) if len(result) == 3 else (0 if allowed == 1 else 1)
        if allowed not in (0, 1) or wait_ms < 0 or reason not in (0, 1, 2):
            raise ValueError("unexpected limiter result")
        if allowed:
            if reason != 0:
                raise ValueError("unexpected limiter result")
            return 0.0, 0
        return max(1, wait_ms) / 1000.0, (reason or 1)

    def _execute_sync(self, keys, args) -> float:
        self._check_circuit()
        state = self._ensure_clients()
        started = time.perf_counter()
        try:
            raw = state.sync_script(keys=keys, args=args, client=state.sync_client)
            wait, reason = self._decode_result(raw)
        except state.error_types as exc:
            self._record_command_latency(started)
            category = _classify_redis_error(exc, state)
            self._record_redis_failure(category, "script")
            self._record_failure()
            raise RateLimitUnavailable(
                self._unavailable_retry_after,
                error_category=category,
            ) from None
        self._record_command_latency(started)
        self._record_success()
        self._record_decision(wait, reason)
        return wait

    async def _execute_async(self, keys, args) -> float:
        self._check_circuit()
        state = self._ensure_clients()
        started = time.perf_counter()
        try:
            raw = await state.async_script(keys=keys, args=args, client=state.async_client)
            wait, reason = self._decode_result(raw)
        except state.error_types as exc:
            self._record_command_latency(started)
            category = _classify_redis_error(exc, state)
            self._record_redis_failure(category, "script")
            self._record_failure()
            raise RateLimitUnavailable(
                self._unavailable_retry_after,
                error_category=category,
            ) from None
        self._record_command_latency(started)
        self._record_success()
        self._record_decision(wait, reason)
        return wait

    def _key(self, digest: str) -> str:
        return f"{{{self._namespace}}}:client:{digest}"

    def _index_key(self) -> str:
        return f"{{{self._namespace}}}:clients"

    def _global_key(self) -> str:
        return f"{{{self._namespace}}}:global"

    def reset(self) -> None:
        """Delete only this limiter namespace (never FLUSHDB; Redis may be shared)."""
        with self._state_lock:
            self._open_until = 0.0
            self._circuit_state = "closed"
        state = self._ensure_clients()
        sync_client = state.sync_client
        pattern = f"{{{self._namespace}:*"
        batch = []
        try:
            for key in sync_client.scan_iter(match=pattern, count=500):
                batch.append(key)
                if len(batch) >= 500:
                    sync_client.delete(*batch)
                    batch = []
            if batch:
                sync_client.delete(*batch)
        except state.error_types as exc:
            category = _classify_redis_error(exc, state)
            self._record_redis_failure(category, "reset")
            self._record_failure()
            raise RateLimitUnavailable(
                self._unavailable_retry_after,
                error_category=category,
            ) from None

    def redis_reachability(self) -> tuple[bool, str | None]:
        """Read-only Redis reachability probe for readiness diagnostics.

        A PING does not run a limiter script and does not spend a budget. It
        also does not change the circuit state or record request metrics.
        """
        try:
            state = self._ensure_clients()
        except Exception:
            return False, "initialization"
        try:
            state.sync_client.ping()
        except state.error_types as exc:
            return False, _classify_redis_error(exc, state)
        except Exception:
            return False, "redis_error"
        return True, None

    def close(self) -> None:
        with self._state_lock:
            state = self._clients_state
            self._clients_state = None
        if state is not None:
            self._discard_clients(state.sync_client, state.async_client)

    async def aclose(self) -> None:
        with self._state_lock:
            state = self._clients_state
            self._clients_state = None
        if state is None:
            return
        if state.async_client is not None:
            try:
                await state.async_client.aclose()
            except Exception:
                pass
        if state.sync_client is not None:
            try:
                state.sync_client.close()
            except Exception:
                pass


class RedisSlidingWindowLimiter(_RedisLimiterBase):
    """Shared per-client sliding window for the two share endpoints."""

    _script = _REDIS_SIMPLE_SCRIPT

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        redis_url: str,
        *,
        namespace: str = DEFAULT_KEY_PREFIX,
        max_keys: int = MAX_TRACKED_CLIENTS,
        timeout_seconds: float = DEFAULT_REDIS_TIMEOUT_SECONDS,
        retry_seconds: float = DEFAULT_REDIS_RETRY_SECONDS,
        unavailable_retry_after_seconds: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS,
        role: str | None = None,
    ):
        super().__init__(
            redis_url,
            namespace,
            max_keys,
            timeout_seconds=timeout_seconds,
            retry_seconds=retry_seconds,
            unavailable_retry_after_seconds=unavailable_retry_after_seconds,
            role=role,
        )
        self.limit = max(1, int(limit))
        self.window = max(0.1, float(window_seconds))
        self._window_ms = max(100, int(round(self.window * 1000)))

    def _args(self, digest: str, member: str):
        return [digest, member, self.limit, self._window_ms, self.max_keys]

    def check(self, key: str) -> float:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._execute_sync(
            [self._key(digest), self._index_key()],
            self._args(digest, uuid.uuid4().hex),
        )

    async def acheck(self, key: str) -> float:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return await self._execute_async(
            [self._key(digest), self._index_key()],
            self._args(digest, uuid.uuid4().hex),
        )


class RedisTieredSlidingWindowLimiter(_RedisLimiterBase):
    """Shared per-client plus global sliding window for compute endpoints."""

    _script = _REDIS_TIERED_SCRIPT

    def __init__(
        self,
        client_limit: int,
        global_limit: int,
        window_seconds: float,
        redis_url: str,
        *,
        namespace: str = DEFAULT_KEY_PREFIX,
        max_keys: int = MAX_TRACKED_CLIENTS,
        timeout_seconds: float = DEFAULT_REDIS_TIMEOUT_SECONDS,
        retry_seconds: float = DEFAULT_REDIS_RETRY_SECONDS,
        unavailable_retry_after_seconds: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS,
        role: str | None = None,
    ):
        super().__init__(
            redis_url,
            namespace,
            max_keys,
            timeout_seconds=timeout_seconds,
            retry_seconds=retry_seconds,
            unavailable_retry_after_seconds=unavailable_retry_after_seconds,
            role=role,
        )
        self.client_limit = max(1, int(client_limit))
        self.global_limit = max(1, int(global_limit))
        self.window = max(0.1, float(window_seconds))
        self._window_ms = max(100, int(round(self.window * 1000)))

    def _args(self, digest: str, nonce: str):
        return [
            digest,
            nonce,
            f"{digest}:{nonce}",
            self.client_limit,
            self.global_limit,
            self._window_ms,
            self.max_keys,
        ]

    def check(self, key: str) -> float:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._execute_sync(
            [self._global_key(), self._key(digest), self._index_key()],
            self._args(digest, uuid.uuid4().hex),
        )

    async def acheck(self, key: str) -> float:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return await self._execute_async(
            [self._global_key(), self._key(digest), self._index_key()],
            self._args(digest, uuid.uuid4().hex),
        )


def build_limiters(config: RateLimitConfig | None = None):
    """Build the three process-wide limiters from validated configuration.

    Returns (share_create, share_read, compute). In-memory is the default;
    Redis is selected only by an explicit, validated configuration.
    """
    config = config or load_rate_limit_config()
    if config.backend == RATE_LIMIT_BACKEND_MEMORY:
        return (
            SlidingWindowLimiter(
                config.share_create_limit,
                config.share_window_seconds,
                max_keys=config.max_clients,
                role=LIMITER_ROLE_SHARE_CREATE,
            ),
            SlidingWindowLimiter(
                config.share_read_limit,
                config.share_window_seconds,
                max_keys=config.max_clients,
                role=LIMITER_ROLE_SHARE_READ,
            ),
            TieredSlidingWindowLimiter(
                config.compute_client_limit,
                config.compute_global_limit,
                config.compute_window_seconds,
                max_keys=config.max_clients,
                role=LIMITER_ROLE_COMPUTE,
            ),
        )
    if config.backend != RATE_LIMIT_BACKEND_REDIS or not config.redis_url:
        raise RateLimitConfigurationError(
            "DATALENS_RATE_LIMIT_BACKEND must be 'memory' or 'redis' with a Redis URL"
        )
    common = dict(
        redis_url=config.redis_url,
        max_keys=config.max_clients,
        timeout_seconds=config.redis_timeout_seconds,
        retry_seconds=config.redis_retry_seconds,
        unavailable_retry_after_seconds=config.unavailable_retry_after_seconds,
    )
    prefix = config.key_prefix
    return (
        RedisSlidingWindowLimiter(
            config.share_create_limit,
            config.share_window_seconds,
            namespace=f"{prefix}:share-create",
            role=LIMITER_ROLE_SHARE_CREATE,
            **common,
        ),
        RedisSlidingWindowLimiter(
            config.share_read_limit,
            config.share_window_seconds,
            namespace=f"{prefix}:share-read",
            role=LIMITER_ROLE_SHARE_READ,
            **common,
        ),
        RedisTieredSlidingWindowLimiter(
            config.compute_client_limit,
            config.compute_global_limit,
            config.compute_window_seconds,
            namespace=f"{prefix}:compute",
            role=LIMITER_ROLE_COMPUTE,
            **common,
        ),
    )


def client_key(request) -> str:
    """Who the budget is counted against.

    The socket peer by default. Behind a proxy every request arrives from the
    proxy's address, and the real client is in X-Forwarded-For; that header is
    used only when DATALENS_TRUSTED_PROXIES says how many of its entries the
    deployment's own proxies appended, and then from the RIGHT, because that is
    the end the closest trusted proxy wrote. Taking the left-most entry (the
    obvious choice) would hand the caller the key: it is simply the text they
    sent, so changing it every request would give them an unlimited budget.
    """
    return client_key_from_scope(request.scope)


def client_key_from_scope(scope) -> str:
    """`client_key` for a bare ASGI scope.

    The middleware has to answer this before a Request object exists, and the
    two must not drift apart: this is the only implementation, and
    `client_key` is a thin wrapper over it.
    """
    if TRUSTED_PROXIES > 0:
        forwarded = ""
        for name, value in scope.get("headers") or []:
            if name.lower() == b"x-forwarded-for":
                forwarded = value.decode("latin-1")
                break
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if len(parts) >= TRUSTED_PROXIES:
            return parts[-TRUSTED_PROXIES]
    client = scope.get("client")
    return (client[0] if client else None) or "unknown"


def retry_after_header(seconds: float) -> int:
    """Retry-After is in whole seconds, and 0 would invite an immediate retry."""
    return max(1, int(math.ceil(seconds)))


def rejection_detail(seconds: int) -> str:
    """The 429 message. Built here so the handler and the middleware cannot
    answer the same refusal with two different sentences."""
    return f"Too many requests. Try again in {seconds} second{'s' if seconds != 1 else ''}."


async def send_rate_limit_response(send, wait: float) -> None:
    """Write the one 429 response shape every limiter uses."""
    seconds = retry_after_header(wait)
    body = json.dumps({"detail": rejection_detail(seconds)}).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": 429,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"retry-after", str(seconds).encode()),
            (b"cache-control", b"no-store"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def send_rate_limit_unavailable_response(send, retry_after: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS) -> None:
    """Fail closed with a generic 503 when the shared backend cannot decide."""
    seconds = max(1, int(retry_after))
    body = json.dumps({"detail": UNAVAILABLE_DETAIL}).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": 503,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"retry-after", str(seconds).encode()),
            (b"cache-control", b"no-store"),
        ],
    })
    await send({"type": "http.response.body", "body": body})


async def check_limiter(limiter, key: str) -> float:
    """Await a backend's async check when it has one, else use the sync check."""
    acheck = getattr(limiter, "acheck", None)
    if acheck is not None:
        return await acheck(key)
    return limiter.check(key)


# The one route whose body is expensive enough to limit before it is read.
SHARE_CREATE_PATH = "/api/share"

# Expensive compute routes: analysis, comparison, join, exports and the two
# report/hypothesis endpoints. All are POST and all read a body inside FastAPI,
# so the middleware refuses an over-budget caller before that parse happens.
COMPUTE_PATHS = frozenset({
    "/api/analyze",
    "/api/compare",
    "/api/analyze-combined",
    "/api/analyze-joined",
    "/api/export/cleaned-csv",
    "/api/export/pdf",
    "/api/export/html",
    "/api/export/code",
    "/api/filtered-reports",
    "/api/hypothesis-test",
})


def _route_path(scope) -> str:
    """The path as the router sees it, i.e. with any mount prefix removed.
    Starlette's router strips `root_path` the same way; matching on the raw
    `path` would silently stop limiting anything under a mount."""
    path = scope.get("path") or ""
    root = scope.get("root_path") or ""
    if root and path.startswith(root):
        return path[len(root):] or "/"
    return path


class ShareCreateRateLimitMiddleware:
    """Spend POST /api/share's budget before FastAPI reads the request body.

    The limiter used to be called from the endpoint, which runs after FastAPI has
    already read, decoded and validated the body (fastapi/routing.py reads it in
    `get_request_handler`). So a malformed body answered 422 and an oversized one
    413 even for a caller whose budget was long gone -- and both paid the parse
    this limit exists to avoid.

    Pure ASGI rather than BaseHTTPMiddleware, because the point is what does NOT
    happen: on refusal the wrapped app is never called, so nothing downstream --
    not the router, not the body-size middleware inside this one -- can touch
    `receive`. A middleware that only inspects the scope could not answer without
    calling the app; this one writes the 429 itself.

    It is registered after BodySizeLimitMiddleware, which makes it the outermost
    of the two (Starlette builds the stack from the last-added inwards), so an
    over-budget caller is refused before the body's declared length is even
    looked at. Being outside the size cap means oversized posts are charged to
    the budget as well, which is intended: otherwise a caller could send
    bodies that are refused only by the size cap and never spend anything.

    A single trailing slash is folded into the create path: POST /api/share/
    is the same request to a caller, and charging it separately would leave the
    budget reachable-but-free through the slashed URL. Exactly one slash is
    folded -- /api/share// is a different path -- and no other path is
    rewritten.

    Only this route and method are affected; every other request passes through
    untouched, and the read endpoint keeps its own limiter in the handler.
    """

    role = LIMITER_ROLE_SHARE_CREATE

    def __init__(self, app, limiter_provider, path: str = SHARE_CREATE_PATH):
        self.app = app
        # A callable, not the limiter itself: the app is installed at import time
        # and its middleware stack is built once, so reading main's module
        # attribute per request keeps the limiter replaceable (tests do this).
        self._limiter_provider = limiter_provider
        self._path = path

    def _applies(self, scope) -> bool:
        if scope.get("type") != "http" or (scope.get("method") or "").upper() != "POST":
            return False
        path = _route_path(scope)
        # One trailing slash is the same create request: Starlette answers
        # /api/share/ with a 405 rather than redirecting to the canonical URL, so
        # without this the slashed form is a free way to reach this route -- the
        # budget would only apply to the spelling a caller may simply not use.
        # Exactly one: /api/share// is not this route, and stays uncharged. The
        # comparison is against this one path, so nothing else is normalised.
        if path == self._path + "/":
            path = self._path
        return path == self._path

    async def __call__(self, scope, receive, send):
        if not self._applies(scope):
            await self.app(scope, receive, send)
            return

        limiter = self._limiter_provider()
        try:
            wait = await check_limiter(limiter, client_key_from_scope(scope))
        except RateLimitUnavailable as exc:
            record_http_unavailable(limiter, self.role, exc.error_category)
            await send_rate_limit_unavailable_response(send, exc.retry_after)
            return
        if wait:
            # Deliberately no receive(): the body is not read, not drained and
            # not validated for a request that is already refused.
            await send_rate_limit_response(send, wait)
            return

        await self.app(scope, receive, send)


class ComputeRateLimitMiddleware:
    """Spend a compute endpoint's budget before FastAPI reads the request body.

    One per-client and one global sliding window cover every route in
    COMPUTE_PATHS. A single trailing slash is folded into the same path, as the
    share middleware does, because Starlette answers that spelling with a 405
    rather than redirecting; charging only the canonical spelling would leave a
    free URL for the same work.

    Refusal writes the 429 itself and never calls the wrapped app, so nothing
    downstream -- not the router, not BodySizeLimitMiddleware -- reads the body.
    """

    role = LIMITER_ROLE_COMPUTE

    def __init__(self, app, limiter_provider, paths=COMPUTE_PATHS):
        self.app = app
        self._limiter_provider = limiter_provider
        self._paths = frozenset(paths)

    def _applies(self, scope) -> bool:
        if scope.get("type") != "http" or (scope.get("method") or "").upper() != "POST":
            return False
        path = _route_path(scope)
        if path.endswith("/") and path != "/":
            path = path[:-1]
        return path in self._paths

    async def __call__(self, scope, receive, send):
        if not self._applies(scope):
            await self.app(scope, receive, send)
            return

        limiter = self._limiter_provider()
        try:
            wait = await check_limiter(limiter, client_key_from_scope(scope))
        except RateLimitUnavailable as exc:
            record_http_unavailable(limiter, self.role, exc.error_category)
            await send_rate_limit_unavailable_response(send, exc.retry_after)
            return
        if wait:
            await send_rate_limit_response(send, wait)
            return

        await self.app(scope, receive, send)


def limiter_diagnostics(limiters: dict[str, object]) -> dict:
    """Safe operational readiness/diagnostic summary for the configured limiters.

    Accepts a mapping of fixed role names to limiter instances. The result only
    contains the backend type, Redis reachability, circuit-breaker state, a
    fixed safe error category and whether the limiter is operational. Redis
    URLs, hostnames, ports, credentials, client identifiers and exception text
    are never included. A memory backend is always operational and does not
    probe Redis.
    """
    entries = []
    backends = set()
    redis_entries = []
    for key, limiter in limiters.items():
        role = _normalize_choice(key, _LIMITER_ROLES, LIMITER_ROLE_OTHER)
        backend = limiter_backend(limiter)
        backends.add(backend)
        if backend == "redis":
            status = getattr(limiter, "circuit_status", None)
            circuit = status() if callable(status) else "closed"
            circuit = _normalize_choice(circuit, frozenset({"closed", "half_open", "open"}), "open")
            redis_entries.append((role, limiter))
            entries.append({"limiter": role, "backend": backend, "circuit_breaker": circuit})
        else:
            entries.append({"limiter": role, "backend": backend, "circuit_breaker": "not_applicable"})
    if "redis" in backends and "memory" in backends:
        backend_name = "mixed"
    elif "redis" in backends:
        backend_name = "redis"
    elif "memory" in backends:
        backend_name = "memory"
    else:
        backend_name = "other"
    if not redis_entries:
        return {
            "backend": backend_name,
            "operational": True,
            "redis_reachable": None,
            "circuit_breaker": "not_applicable",
            "error_category": None,
            "limiters": entries,
        }
    states = [entry["circuit_breaker"] for entry in entries if entry["backend"] == "redis"]
    if "open" in states:
        circuit = "open"
    elif "half_open" in states:
        circuit = "half_open"
    else:
        circuit = "closed"
    reachable = True
    probe_category = None
    for _, limiter in redis_entries:
        probe = getattr(limiter, "redis_reachability", None)
        if not callable(probe):
            continue
        try:
            ok, category = probe()
        except Exception:
            ok, category = False, "redis_error"
        if not ok:
            reachable = False
            if probe_category is None:
                probe_category = category
            break
    # A half-open circuit means the cooldown elapsed and the next request will
    # probe Redis. With a successful reachability ping that limiter can serve
    # traffic, so readiness must not stay 503 waiting for a request that the
    # readiness check itself would block.
    operational = bool(reachable and circuit != "open")
    if not reachable:
        error_category = _normalize_choice(probe_category, _ERROR_CATEGORIES, "other")
    elif not operational:
        error_category = "circuit_open"
    else:
        error_category = None
    return {
        "backend": backend_name,
        "operational": operational,
        "redis_reachable": reachable,
        "circuit_breaker": circuit,
        "error_category": error_category,
        "limiters": entries,
    }
