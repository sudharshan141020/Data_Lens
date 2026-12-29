"""Shared helpers for the local rate-limit load tests and failure drills.

Everything here runs on the loopback interface only and uses synthetic
payloads. Nothing in this module talks to a remote host, a production service
or a shared database. It is used by:

- ``scripts/rate_limit_load_test.py`` (load scenarios and measurements),
- ``scripts/rate_limit_failure_drills.py`` (Redis failure drills and recovery),
- ``tests/test_rate_limit_load_resilience.py`` (small deterministic CI subset).

The helpers start real ``uvicorn`` API processes and (where asked) a dedicated
``redis-server`` process on a free loopback port with no persistence. Each run
uses its own key prefix and deletes only keys under that prefix.
"""

from __future__ import annotations

import glob
import http.client
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import redis

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Test-only operator token for the metrics endpoint. It is not a secret and is
# never valid outside these local test processes.
METRICS_TOKEN = "datalens-load-test-metrics-token-0123456789abcdef"

# Small synthetic compute request. No personal data, no dataset files.
SAFE_COMPUTE_PAYLOAD = {
    "group_column": "g",
    "outcome_column": "o",
    "group_a": "A",
    "group_b": "B",
    "groups": ["A"] * 5 + ["B"] * 5,
    "outcomes": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
}

# Small synthetic share request that passes the personal-data guard.
SAFE_SHARE_PAYLOAD = {
    "file_name": "synthetic-load.csv",
    "kpis": {},
    "v2": {
        "profile": {"columns": ["Region", "Sales"]},
        "filterable_data": {
            "available": True,
            "rows": [
                {"Region": "West", "Sales": 10},
                {"Region": "East", "Sales": 20},
            ],
        },
    },
}

UNAVAILABLE_DETAIL = "Rate limiting is temporarily unavailable. Try again shortly."


def new_prefix(label: str = "datalens:load") -> str:
    return f"{label}:{uuid.uuid4().hex[:12]}"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def find_redis_server(explicit: str | None = None) -> str:
    """Locate a local redis-server binary.

    Order: explicit argument, ``REDIS_SERVER_BIN``, ``redis-server`` on PATH,
    then ``/tmp/redis-*/src/redis-server`` (a source build in this workspace).
    """
    candidates = [explicit, os.environ.get("REDIS_SERVER_BIN"), shutil.which("redis-server")]
    candidates.extend(sorted(glob.glob("/tmp/redis-*/src/redis-server"), reverse=True))
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(Path(candidate))
    raise RuntimeError(
        "redis-server was not found. Install Redis 7 locally or set REDIS_SERVER_BIN."
    )


def redis_version(binary: str | None = None) -> str | None:
    try:
        server = find_redis_server(binary)
        result = subprocess.run(
            [server, "--version"], capture_output=True, text=True, timeout=10, check=True
        )
        return result.stdout.strip()
    except Exception:
        return None


class LocalRedis:
    """Dedicated, loopback-only Redis server with no persistence."""

    def __init__(
        self,
        *,
        binary: str | None = None,
        port: int | None = None,
        data_dir: str | Path | None = None,
        extra_args: tuple[str, ...] = (),
    ):
        self.binary = find_redis_server(binary)
        self.port = port or find_free_port()
        self.data_dir = Path(data_dir or tempfile.mkdtemp(prefix="datalens-redis-"))
        self.extra_args = list(extra_args)
        self.process: subprocess.Popen | None = None
        self.log_path = self.data_dir / "redis.log"

    @property
    def url(self) -> str:
        return f"redis://127.0.0.1:{self.port}/0"

    def start(self, timeout: float = 10.0) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        args = [
            self.binary,
            "--port", str(self.port),
            "--bind", "127.0.0.1",
            "--save", "",
            "--appendonly", "no",
            "--dir", str(self.data_dir),
            "--logfile", str(self.log_path),
            "--latency-monitor-threshold", "1",
            *self.extra_args,
        ]
        self.process = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                log_tail = ""
                if self.log_path.is_file():
                    log_tail = self.log_path.read_text(errors="replace")[-800:]
                raise RuntimeError(f"redis-server exited early: {log_tail}")
            try:
                client = redis.Redis.from_url(self.url, socket_timeout=0.5, socket_connect_timeout=0.5)
                try:
                    if client.ping():
                        return
                finally:
                    client.close()
            except Exception as exc:  # noqa: BLE001 - keep waiting for startup
                last_error = exc
            time.sleep(0.05)
        raise RuntimeError(f"redis-server on port {self.port} did not start: {last_error}")

    def stop(self, timeout: float = 5.0) -> None:
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=timeout)
        self.process = None

    def restart(self, fresh: bool = True) -> None:
        """Stop and start the server. With no persistence, data is lost."""
        self.stop()
        if fresh:
            for name in ("dump.rdb", "appendonly.aof"):
                target = self.data_dir / name
                if target.exists():
                    target.unlink()
        self.start()

    def client(self, **kwargs) -> redis.Redis:
        options = {"socket_timeout": 2, "socket_connect_timeout": 2, "decode_responses": True}
        options.update(kwargs)
        return redis.Redis.from_url(self.url, **options)

    def delete_prefix(self, prefix: str) -> int:
        client = self.client()
        deleted = 0
        try:
            batch: list[str] = []
            for key in client.scan_iter(match=f"{{{prefix}:*", count=500):
                batch.append(key)
                if len(batch) >= 500:
                    deleted += int(client.delete(*batch))
                    batch = []
            if batch:
                deleted += int(client.delete(*batch))
        except redis.RedisError:
            pass
        finally:
            client.close()
        return deleted

    def close(self) -> None:
        self.stop()

    def __enter__(self) -> "LocalRedis":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _base_api_env(redis_url: str, prefix: str, data_dir: Path) -> dict[str, str]:
    """Explicit local test environment. No inherited DATALENS_* settings leak in."""
    return {
        "DATALENS_RATE_LIMIT_BACKEND": "redis",
        "DATALENS_RATE_LIMIT_REDIS_URL": redis_url,
        "DATALENS_RATE_LIMIT_KEY_PREFIX": prefix,
        "DATALENS_RATE_LIMIT_MAX_CLIENTS": "10000",
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.5",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_RATE_WINDOW_SECONDS": "60",
        "DATALENS_SHARE_CREATE_LIMIT": "100000",
        "DATALENS_SHARE_READ_LIMIT": "100000",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "100000",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "100000",
        "DATALENS_TRUSTED_PROXIES": "1",
        "DATALENS_ANALYZE_MODE": "inline",
        "DATALENS_SHARE_STORE": "memory",
        "DATALENS_SECRET_KEY": "",
        "DATALENS_METRICS_TOKEN": METRICS_TOKEN,
        "DATALENS_DATA_DIR": str(data_dir),
        "DATALENS_MAX_BODY_MB": "25",
        "PYTHONUNBUFFERED": "1",
    }


def _api_environment(redis_url: str, prefix: str, data_dir: Path, overrides: dict | None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("DATALENS_")}
    env.update(_base_api_env(redis_url, prefix, data_dir))
    for key, value in (overrides or {}).items():
        env[str(key)] = str(value)
    return env


class ApiProcess:
    """One real uvicorn API process on loopback against the configured Redis."""

    def __init__(
        self,
        *,
        redis_url: str,
        prefix: str,
        env: dict | None = None,
        port: int | None = None,
        log_path: str | Path | None = None,
        python: str | None = None,
    ):
        self.port = port or find_free_port()
        self.redis_url = redis_url
        self.prefix = prefix
        self.env_overrides = dict(env or {})
        self.python = python or sys.executable
        if log_path is None:
            handle, name = tempfile.mkstemp(prefix="datalens-api-", suffix=".log")
            os.close(handle)
            log_path = name
        self.log_path = Path(log_path)
        self.process: subprocess.Popen | None = None
        self._log_handle = None
        self._data_dir: Path | None = None

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    def start(self) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        self._data_dir = Path(tempfile.mkdtemp(prefix="datalens-api-data-"))
        env = _api_environment(self.redis_url, self.prefix, self._data_dir, self.env_overrides)
        self._log_handle = open(self.log_path, "ab", buffering=0)
        self.process = subprocess.Popen(
            [
                self.python,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
        )

    def wait_healthy(self, timeout: float = 25.0) -> None:
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            if self.process is not None and self.process.poll() is not None:
                raise AssertionError(
                    f"API process on port {self.port} exited early: {self.logs()[-2000:]}"
                )
            try:
                result = http_request(self.port, "GET", "/api/health", timeout=1.0)
                if result.status == 200:
                    return
            except Exception as exc:  # noqa: BLE001 - process may still be starting
                last_error = exc
            time.sleep(0.05)
        raise AssertionError(
            f"API on port {self.port} did not become healthy: {last_error}; logs: {self.logs()[-2000:]}"
        )

    def stop(self, timeout: float = 10.0) -> None:
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5.0)
        self.process = None
        if self._log_handle is not None:
            self._log_handle.close()
            self._log_handle = None

    def logs(self) -> str:
        if not self.log_path.is_file():
            return ""
        return self.log_path.read_text(errors="replace")

    def close(self) -> None:
        self.stop()

    def __enter__(self) -> "ApiProcess":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


@dataclass
class HttpResult:
    status: int
    headers: dict[str, str]
    body: bytes
    elapsed_ms: float

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def http_request(
    port: int,
    method: str,
    path: str,
    payload=None,
    headers: dict | None = None,
    timeout: float = 5.0,
) -> HttpResult:
    started = time.perf_counter()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    request_headers = {str(k): str(v) for k, v in (headers or {}).items()}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        data = response.read()
        status = response.status
        response_headers = {k.lower(): v for k, v in response.getheaders()}
    finally:
        connection.close()
    return HttpResult(status, response_headers, data, (time.perf_counter() - started) * 1000.0)


def post_json(port: int, path: str, payload, client_ip: str | None = None, timeout: float = 5.0) -> HttpResult:
    headers = {"Content-Type": "application/json"}
    if client_ip is not None:
        headers["X-Forwarded-For"] = client_ip
    return http_request(port, "POST", path, payload=payload, headers=headers, timeout=timeout)


def get_health(port: int, timeout: float = 2.0) -> HttpResult:
    return http_request(port, "GET", "/api/health", timeout=timeout)


def get_ready(port: int, timeout: float = 2.0) -> HttpResult:
    return http_request(port, "GET", "/api/health/ready", timeout=timeout)


def get_metrics(port: int, token: str = METRICS_TOKEN, timeout: float = 2.0) -> HttpResult:
    return http_request(
        port,
        "GET",
        "/api/health/metrics",
        headers={"Authorization": f"Bearer {token}"},
        timeout=timeout,
    )


def metrics_counter(snapshot: dict, name: str, **labels) -> int:
    total = 0
    for sample in snapshot.get("rate_limit", {}).get("counters", []):
        if sample.get("name") != name:
            continue
        sample_labels = sample.get("labels", {})
        if all(sample_labels.get(key) == value for key, value in labels.items()):
            total += int(sample.get("value", 0))
    return total


def metrics_total(snapshot: dict, name: str) -> int:
    return sum(
        int(sample.get("value", 0))
        for sample in snapshot.get("rate_limit", {}).get("counters", [])
        if sample.get("name") == name
    )


def proc_stats(pid: int) -> dict | None:
    """CPU seconds and RSS for a Linux process, or None when unavailable."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        close = stat.rfind(")")
        fields = stat[close + 2:].split()
        ticks = float(os.sysconf("SC_CLK_TCK"))
        cpu_seconds = (int(fields[11]) + int(fields[12])) / ticks
        rss_kb = None
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                rss_kb = int(line.split()[1])
                break
        return {"cpu_seconds": round(cpu_seconds, 4), "rss_kb": rss_kb}
    except Exception:
        return None


def redis_info(admin: redis.Redis, section: str | None = None) -> dict[str, str]:
    """Read INFO as a flat dict. redis-py may already parse it into a dict."""
    try:
        raw = admin.execute_command("INFO", section) if section else admin.execute_command("INFO")
    except redis.RedisError:
        return {}
    if isinstance(raw, dict):
        return {str(key): str(value) for key, value in raw.items()}
    result: dict[str, str] = {}
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    for line in text.splitlines():
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, value = line.partition(":")
        result[key] = value
    return result


def redis_commandstats(admin: redis.Redis) -> dict[str, dict]:
    """Read per-command call counts and server-side time from INFO commandstats."""
    try:
        raw = admin.execute_command("INFO", "commandstats")
    except redis.RedisError:
        return {}
    stats: dict[str, dict] = {}
    if isinstance(raw, dict):
        for name, payload in raw.items():
            if not str(name).startswith("cmdstat_"):
                continue
            entry = {"calls": 0, "usec": 0, "usec_per_call": 0.0, "failed_calls": 0}
            if isinstance(payload, dict):
                for key, value in payload.items():
                    if key in ("calls", "usec", "failed_calls"):
                        try:
                            entry[key] = int(value)
                        except (TypeError, ValueError):
                            pass
                    elif key == "usec_per_call":
                        try:
                            entry[key] = float(value)
                        except (TypeError, ValueError):
                            pass
            stats[str(name)[len("cmdstat_"):]] = entry
        return stats
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    for line in text.splitlines():
        if not line.startswith("cmdstat_"):
            continue
        name, _, payload = line.partition(":")
        entry = {"calls": 0, "usec": 0, "usec_per_call": 0.0, "failed_calls": 0}
        for part in payload.split(","):
            key, _, value = part.partition("=")
            if key in ("calls", "usec", "failed_calls"):
                try:
                    entry[key] = int(value)
                except ValueError:
                    pass
            elif key == "usec_per_call":
                try:
                    entry[key] = float(value)
                except ValueError:
                    pass
        stats[name[len("cmdstat_"):]] = entry
    return stats


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def redis_latency_history(admin: redis.Redis) -> dict:
    """Redis latency-monitor events (only events above the 1ms threshold appear)."""
    try:
        latest = admin.execute_command("LATENCY", "LATEST") or []
    except redis.RedisError:
        return {}
    result = {}
    for entry in latest:
        if isinstance(entry, (list, tuple)) and len(entry) >= 4:
            name = entry[0].decode() if isinstance(entry[0], bytes) else str(entry[0])
            result[name] = {
                "timestamp": _as_int(entry[1]),
                "latest_ms": _as_int(entry[2]),
                "max_ms": _as_int(entry[3]),
            }
    return result


def key_count(admin: redis.Redis, prefix: str, namespace: str | None = None) -> int:
    pattern = f"{{{prefix}:{namespace}}}:*" if namespace else f"{{{prefix}:*"
    return sum(1 for _ in admin.scan_iter(match=pattern, count=500))


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile for a non-empty list, else None."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = max(1, min(len(ordered), int(round((p / 100.0) * len(ordered) + 0.499999))))
    return round(ordered[rank - 1], 3)


def latency_summary(values_ms: list[float]) -> dict:
    if not values_ms:
        return {"count": 0, "mean": None, "p50": None, "p95": None, "p99": None, "max": None}
    return {
        "count": len(values_ms),
        "mean": round(statistics.fmean(values_ms), 3),
        "p50": percentile(values_ms, 50),
        "p95": percentile(values_ms, 95),
        "p99": percentile(values_ms, 99),
        "max": round(max(values_ms), 3),
    }


def clean_env_summary(env: dict) -> dict:
    """Report configuration without URLs, tokens or credentials."""
    safe_keys = (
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
    )
    return {key: env.get(key) for key in safe_keys if key in env}


@dataclass
class Lab:
    """One isolated drill environment: dedicated Redis plus API processes."""

    redis_binary: str | None = None
    redis_started: bool = True
    prefix: str = field(default_factory=lambda: new_prefix("datalens:drill"))
    env: dict = field(default_factory=dict)
    redis_port: int | None = None
    redis_extra_args: tuple[str, ...] = ()
    redis: LocalRedis = field(init=False)
    apis: list[ApiProcess] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.redis = LocalRedis(
            binary=self.redis_binary,
            port=self.redis_port,
            extra_args=self.redis_extra_args,
        )
        if self.redis_started:
            self.redis.start()

    def start_redis(self) -> None:
        self.redis.start()

    def stop_redis(self) -> None:
        self.redis.stop()

    def start_api(self, *, env: dict | None = None, redis_url: str | None = None) -> ApiProcess:
        merged = dict(self.env)
        merged.update(env or {})
        api = ApiProcess(
            redis_url=redis_url or self.redis.url,
            prefix=self.prefix,
            env=merged,
        )
        api.start()
        api.wait_healthy()
        self.apis.append(api)
        return api

    def stop_apis(self) -> None:
        for api in self.apis:
            api.stop()

    def admin(self) -> redis.Redis:
        return self.redis.client()

    def cleanup_prefix(self) -> None:
        if self.redis.process is not None and self.redis.process.poll() is None:
            self.redis.delete_prefix(self.prefix)

    def close(self) -> None:
        self.stop_apis()
        self.cleanup_prefix()
        self.redis.close()

    def __enter__(self) -> "Lab":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
