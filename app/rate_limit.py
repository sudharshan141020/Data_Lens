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
import inspect
import json
import math
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from urllib.parse import urlsplit


def _env_int(name: str, default: int) -> int:
    """A positive integer from the environment, or `default` -- a bad value must
    not stop the app from starting."""
    try:
        value = int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


WINDOW_SECONDS = _env_int("DATALENS_RATE_WINDOW_SECONDS", 60)
# Creating a link is the expensive one (serialise + scan + 15MB retained).
SHARE_CREATE_LIMIT = _env_int("DATALENS_SHARE_CREATE_LIMIT", 30)
# Reading is cheap but public, and 120 a minute is far more than a person opening
# a link will ever use while still bounding a loop.
SHARE_READ_LIMIT = _env_int("DATALENS_SHARE_READ_LIMIT", 120)
# How many proxies in front append to X-Forwarded-For. 0 = no proxy trusted.
TRUSTED_PROXIES = _env_int("DATALENS_TRUSTED_PROXIES", 0)
MAX_TRACKED_CLIENTS = 10_000   # the counter table needs a bound of its own

# Expensive compute endpoints: one per-client and one global budget per window.
COMPUTE_WINDOW_SECONDS = _env_int("DATALENS_COMPUTE_RATE_WINDOW_SECONDS", 60)
COMPUTE_CLIENT_LIMIT = _env_int("DATALENS_COMPUTE_CLIENT_LIMIT", 30)
COMPUTE_GLOBAL_LIMIT = _env_int("DATALENS_COMPUTE_GLOBAL_LIMIT", 120)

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
_KEY_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class RateLimitConfigurationError(ValueError):
    """Invalid rate-limit configuration. Messages name the setting, never its value."""


class RateLimitUnavailable(RuntimeError):
    """The shared limiter could not decide, so the caller must be refused.

    The message is deliberately generic: no host, port, URL, credential or
    backend exception text is included in the response.
    """

    def __init__(self, retry_after: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS):
        self.retry_after = max(1, int(retry_after))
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
    redis_url: str | None = None
    redis_timeout_seconds: float = DEFAULT_REDIS_TIMEOUT_SECONDS
    redis_retry_seconds: float = DEFAULT_REDIS_RETRY_SECONDS
    unavailable_retry_after_seconds: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS
    key_prefix: str = DEFAULT_KEY_PREFIX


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
    """Read and validate rate-limit configuration from the environment.

    Existing share/compute limit variables keep their forgiving fallback
    behaviour. Selecting Redis is strict: an unknown backend, a missing or
    malformed URL, an invalid key prefix or a bad Redis timing value raises
    RateLimitConfigurationError, so the app does not start with a limiter that
    would silently allow unlimited requests.
    """
    raw_backend = os.environ.get("DATALENS_RATE_LIMIT_BACKEND", "").strip().lower()
    backend = raw_backend or RATE_LIMIT_BACKEND_MEMORY
    if backend not in (RATE_LIMIT_BACKEND_MEMORY, RATE_LIMIT_BACKEND_REDIS):
        raise RateLimitConfigurationError(
            "DATALENS_RATE_LIMIT_BACKEND must be 'memory' or 'redis'"
        )

    redis_url = None
    timeout = DEFAULT_REDIS_TIMEOUT_SECONDS
    retry_after_failure = DEFAULT_REDIS_RETRY_SECONDS
    unavailable_retry_after = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS
    key_prefix = DEFAULT_KEY_PREFIX
    max_clients = _env_positive_int_strict("DATALENS_RATE_LIMIT_MAX_CLIENTS", MAX_TRACKED_CLIENTS)

    if backend == RATE_LIMIT_BACKEND_REDIS:
        redis_url = os.environ.get("DATALENS_RATE_LIMIT_REDIS_URL", "").strip()
        if not redis_url:
            raise RateLimitConfigurationError(
                "DATALENS_RATE_LIMIT_REDIS_URL is required when "
                "DATALENS_RATE_LIMIT_BACKEND=redis"
            )
        _validate_redis_url(redis_url)
        key_prefix = os.environ.get("DATALENS_RATE_LIMIT_KEY_PREFIX", "").strip() or DEFAULT_KEY_PREFIX
        if not _KEY_NAMESPACE_RE.fullmatch(key_prefix):
            raise RateLimitConfigurationError(
                "DATALENS_RATE_LIMIT_KEY_PREFIX may contain only letters, digits, '_', '.', ':' and '-'"
            )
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

    return RateLimitConfig(
        backend=backend,
        share_create_limit=SHARE_CREATE_LIMIT,
        share_read_limit=SHARE_READ_LIMIT,
        share_window_seconds=WINDOW_SECONDS,
        compute_client_limit=COMPUTE_CLIENT_LIMIT,
        compute_global_limit=COMPUTE_GLOBAL_LIMIT,
        compute_window_seconds=COMPUTE_WINDOW_SECONDS,
        max_clients=max_clients,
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

    def __init__(self, limit: int, window_seconds: float, max_keys: int = MAX_TRACKED_CLIENTS, clock=time.monotonic):
        self.limit = max(1, int(limit))
        self.window = max(1.0, float(window_seconds))
        self.max_keys = max(1, int(max_keys))
        self._clock = clock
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
                return max(0.0, self.window - (now - hits[0]))
            hits.append(now)
            return 0.0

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

    def __init__(
        self,
        client_limit: int,
        global_limit: int,
        window_seconds: float,
        max_keys: int = MAX_TRACKED_CLIENTS,
        clock=time.monotonic,
    ):
        self.client_limit = max(1, int(client_limit))
        self.global_limit = max(1, int(global_limit))
        self.window = max(1.0, float(window_seconds))
        self.max_keys = max(1, int(max_keys))
        self._clock = clock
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
                return max(0.0, self.window - (now - self._global[0]))

            hits = self._clients.get(key)
            if hits is not None:
                self._prune(hits, stale_before)
                if len(hits) >= self.client_limit:
                    return max(0.0, self.window - (now - hits[0]))

            if hits is None:
                self._make_room(now)
                hits = self._clients[key] = deque()
            hits.append(now)
            self._global.append(now)
            return 0.0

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
  return {0, wait_ms}
end

if count == 0 then
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', cutoff)
  if not redis.call('ZSCORE', KEYS[2], ARGV[1]) then
    if redis.call('ZCARD', KEYS[2]) >= max_keys then
      local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
      local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
      if wait_ms < 1 then wait_ms = 1 end
      return {0, wait_ms}
    end
  end
end

redis.call('ZADD', KEYS[1], now_ms, ARGV[2])
redis.call('ZADD', KEYS[2], now_ms, ARGV[1])
local ttl_ms = window_ms + 1000
redis.call('PEXPIRE', KEYS[1], ttl_ms)
redis.call('PEXPIRE', KEYS[2], ttl_ms)
return {1, 0}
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
  return {0, wait_ms}
end

redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', cutoff)
local client_count = redis.call('ZCARD', KEYS[2])
if client_count > 0 then
  if client_count >= client_limit then
    local oldest = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
    local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
    if wait_ms < 1 then wait_ms = 1 end
    return {0, wait_ms}
  end
else
  redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', cutoff)
  if not redis.call('ZSCORE', KEYS[3], ARGV[1]) then
    if redis.call('ZCARD', KEYS[3]) >= max_keys then
      local oldest = redis.call('ZRANGE', KEYS[3], 0, 0, 'WITHSCORES')
      local wait_ms = tonumber(oldest[2]) + window_ms - now_ms
      if wait_ms < 1 then wait_ms = 1 end
      return {0, wait_ms}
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
return {1, 0}
"""


@dataclass(frozen=True)
class _RedisClientState:
    """Complete, immutable Redis initialization state published in one step."""

    sync_client: object
    async_client: object
    sync_script: object
    async_script: object
    error_types: tuple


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

    def __init__(
        self,
        redis_url: str,
        namespace: str,
        max_keys: int,
        timeout_seconds: float = DEFAULT_REDIS_TIMEOUT_SECONDS,
        retry_seconds: float = DEFAULT_REDIS_RETRY_SECONDS,
        unavailable_retry_after_seconds: int = DEFAULT_UNAVAILABLE_RETRY_AFTER_SECONDS,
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
        self._open_until = 0.0
        self._state_lock = threading.Lock()
        self._clients_state: _RedisClientState | None = None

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
        try:
            try:
                import redis as redis_lib
                import redis.asyncio as redis_async
            except ImportError:
                raise RateLimitConfigurationError(
                    "The redis package is required when DATALENS_RATE_LIMIT_BACKEND=redis"
                ) from None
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
                raise RateLimitConfigurationError(
                    "DATALENS_RATE_LIMIT_REDIS_URL is not a valid Redis URL"
                ) from None
            if sync_client is None or async_client is None:
                raise RateLimitConfigurationError("Redis client initialization failed")
            sync_script = sync_client.register_script(self._script)
            async_script = async_client.register_script(self._script)
            if not callable(sync_script) or not callable(async_script):
                raise RateLimitConfigurationError("Redis Lua script registration failed")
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
            )
        except BaseException:
            self._discard_clients(sync_client, async_client)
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

    def _check_circuit(self) -> None:
        with self._state_lock:
            if time.monotonic() < self._open_until:
                raise RateLimitUnavailable(self._unavailable_retry_after)

    def _record_failure(self) -> None:
        with self._state_lock:
            self._open_until = time.monotonic() + self._retry_seconds

    def _record_success(self) -> None:
        with self._state_lock:
            self._open_until = 0.0

    @staticmethod
    def _decode_result(result) -> float:
        if not isinstance(result, (list, tuple)) or len(result) != 2:
            raise ValueError("unexpected limiter result")
        allowed = int(result[0])
        wait_ms = int(result[1])
        if allowed not in (0, 1) or wait_ms < 0:
            raise ValueError("unexpected limiter result")
        if allowed:
            return 0.0
        return max(1, wait_ms) / 1000.0

    def _execute_sync(self, keys, args) -> float:
        self._check_circuit()
        state = self._ensure_clients()
        try:
            raw = state.sync_script(keys=keys, args=args, client=state.sync_client)
            wait = self._decode_result(raw)
        except state.error_types:
            self._record_failure()
            raise RateLimitUnavailable(self._unavailable_retry_after) from None
        self._record_success()
        return wait

    async def _execute_async(self, keys, args) -> float:
        self._check_circuit()
        state = self._ensure_clients()
        try:
            raw = await state.async_script(keys=keys, args=args, client=state.async_client)
            wait = self._decode_result(raw)
        except state.error_types:
            self._record_failure()
            raise RateLimitUnavailable(self._unavailable_retry_after) from None
        self._record_success()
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
        except state.error_types:
            self._record_failure()
            raise RateLimitUnavailable(self._unavailable_retry_after) from None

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
    ):
        super().__init__(
            redis_url,
            namespace,
            max_keys,
            timeout_seconds=timeout_seconds,
            retry_seconds=retry_seconds,
            unavailable_retry_after_seconds=unavailable_retry_after_seconds,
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
    ):
        super().__init__(
            redis_url,
            namespace,
            max_keys,
            timeout_seconds=timeout_seconds,
            retry_seconds=retry_seconds,
            unavailable_retry_after_seconds=unavailable_retry_after_seconds,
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
                config.share_create_limit, config.share_window_seconds, max_keys=config.max_clients
            ),
            SlidingWindowLimiter(
                config.share_read_limit, config.share_window_seconds, max_keys=config.max_clients
            ),
            TieredSlidingWindowLimiter(
                config.compute_client_limit,
                config.compute_global_limit,
                config.compute_window_seconds,
                max_keys=config.max_clients,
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
            **common,
        ),
        RedisSlidingWindowLimiter(
            config.share_read_limit,
            config.share_window_seconds,
            namespace=f"{prefix}:share-read",
            **common,
        ),
        RedisTieredSlidingWindowLimiter(
            config.compute_client_limit,
            config.compute_global_limit,
            config.compute_window_seconds,
            namespace=f"{prefix}:compute",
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

        try:
            wait = await check_limiter(self._limiter_provider(), client_key_from_scope(scope))
        except RateLimitUnavailable as exc:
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

        try:
            wait = await check_limiter(self._limiter_provider(), client_key_from_scope(scope))
        except RateLimitUnavailable as exc:
            await send_rate_limit_unavailable_response(send, exc.retry_after)
            return
        if wait:
            await send_rate_limit_response(send, wait)
            return

        await self.app(scope, receive, send)
