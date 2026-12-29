#!/usr/bin/env python3
"""Repeatable local load tests for DataLens protected endpoints.

Runs a dedicated Redis 7 process and one or more real uvicorn API processes on
loopback with synthetic payloads only. It never contacts Render, production
Redis, a shared database or any remote service.

Examples (from the repository root)::

    python scripts/rate_limit_load_test.py --scenario normal --duration 3
    python scripts/rate_limit_load_test.py --scenario multi_worker
    python scripts/rate_limit_load_test.py --scenario all --output load-results.json

Scenarios: normal, spike, sustained, distinct_clients, multi_worker,
multi_worker_global, boundary, same_client, mixed_share_compute.

Outputs JSON with throughput, status rates, latency percentiles, Redis command
latency, CPU/memory and metrics-consistency checks. Results are local to this
machine and are not a production capacity claim.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import http.client
import redis

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.load_harness import (  # noqa: E402
    METRICS_TOKEN,
    SAFE_COMPUTE_PAYLOAD,
    SAFE_SHARE_PAYLOAD,
    UNAVAILABLE_DETAIL,
    Lab,
    clean_env_summary,
    find_redis_server,
    get_metrics,
    key_count,
    latency_summary,
    new_prefix,
    proc_stats,
    redis_commandstats,
    redis_info,
    redis_latency_history,
    redis_version,
)

EXPECTED_STATUS = {"compute": {200}, "share_create": {200}, "share_read": {404}}
LIMITER_FOR_PATH = {"compute": "compute", "share_create": "share_create", "share_read": "share_read"}

COMPUTE_BODY = json.dumps(SAFE_COMPUTE_PAYLOAD).encode("utf-8")
SHARE_BODY = json.dumps(SAFE_SHARE_PAYLOAD).encode("utf-8")
JSON_HEADERS = {"Content-Type": "application/json"}
UNAVAILABLE_FORBIDDEN = ("redis", "127.0.0.1", "traceback", "connectionerror", "timeouterror")


@dataclass
class RequestSpec:
    port: int
    method: str
    path: str
    body: bytes | None
    headers: dict
    path_key: str


@dataclass
class PhaseSpec:
    name: str
    concurrency: int
    duration: float | None = None
    total: int | None = None
    barrier: bool = False
    initial_delay: float = 0.0
    expected_allowed: int | None = None
    request_factory: object = None


@dataclass
class ScenarioSpec:
    name: str
    description: str
    api_processes: int
    env: dict
    phases: list[PhaseSpec] = field(default_factory=list)


class KeepAliveClient:
    """One persistent loopback HTTP connection per load worker."""

    def __init__(self, port: int, timeout: float = 5.0):
        self.port = port
        self.timeout = timeout
        self.conn: http.client.HTTPConnection | None = None

    def request(self, method: str, path: str, body: bytes | None, headers: dict) -> tuple[int, dict, bytes]:
        if self.conn is None:
            self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            self.conn.request(method, path, body=body, headers=headers)
            response = self.conn.getresponse()
            data = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, data
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None


def _retry_after(headers: dict) -> int | None:
    try:
        return int(headers.get("retry-after", ""))
    except (TypeError, ValueError):
        return None


def _rejection_body_ok(path_key: str, path: str, status: int, body: bytes, headers: dict) -> tuple[bool, bool]:
    """Return (body_ok, leak_free) for a 429 or 503 response."""
    text = body.decode("utf-8", errors="replace")
    lowered = text.lower()
    leak_free = all(token not in lowered for token in UNAVAILABLE_FORBIDDEN)
    try:
        detail = json.loads(text).get("detail", "")
    except Exception:
        return False, leak_free
    if status == 429:
        body_ok = isinstance(detail, str) and detail.startswith("Too many requests. Try again in ")
    else:
        body_ok = detail == UNAVAILABLE_DETAIL
    return body_ok, leak_free


def run_phase(phase: PhaseSpec, ports: list[int]) -> tuple[list[dict], float]:
    records: list[dict] = []
    lock = threading.Lock()
    counter = {"next": 0}
    barrier = threading.Barrier(phase.concurrency) if phase.barrier else None
    started = time.monotonic()
    deadline = started + phase.duration if phase.duration is not None else None
    total = phase.total

    def worker(worker_id: int) -> None:
        port = ports[worker_id % len(ports)]
        client = KeepAliveClient(port)
        local: list[dict] = []
        if barrier is not None:
            barrier.wait()
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break
            with lock:
                index = counter["next"]
                if total is not None and index >= total:
                    break
                counter["next"] = index + 1
            spec = phase.request_factory(index, worker_id, ports)
            request_port = spec.port
            if request_port != client.port:
                client.close()
                client = KeepAliveClient(request_port)
            request_started = time.perf_counter()
            status = None
            error = None
            response_headers: dict = {}
            response_body = b""
            try:
                status, response_headers, response_body = client.request(
                    spec.method, spec.path, spec.body, spec.headers
                )
            except Exception as exc:  # noqa: BLE001 - counted as a failed request
                error = "timeout" if isinstance(exc, (TimeoutError, socket.timeout)) else "connection"
                client.close()
            latency_ms = (time.perf_counter() - request_started) * 1000.0
            record = {
                "phase": phase.name,
                "path_key": spec.path_key,
                "port": request_port,
                "worker": worker_id,
                "status": status,
                "error": error,
                "latency_ms": latency_ms,
                "retry_after": None,
                "cache_control": None,
                "rejection_ok": True,
                "leak_free": True,
            }
            if status in (429, 503):
                body_ok, leak_free = _rejection_body_ok(spec.path_key, spec.path, status, response_body, response_headers)
                record.update(
                    retry_after=_retry_after(response_headers),
                    cache_control=response_headers.get("cache-control"),
                    rejection_ok=bool(body_ok),
                    leak_free=leak_free,
                )
            local.append(record)
        client.close()
        with lock:
            records.extend(local)

    threads = [threading.Thread(target=worker, args=(i,), name=f"load-{phase.name}-{i}") for i in range(phase.concurrency)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = time.monotonic() - started
    return records, wall


def summarize_records(records: list[dict], wall_seconds: float) -> dict:
    total = len(records)
    statuses = Counter(record["status"] for record in records if record["status"] is not None)
    errors = Counter(record["error"] for record in records if record["error"] is not None)
    success = 0
    other_statuses: dict[str, int] = {}
    for record in records:
        status = record["status"]
        if status is None:
            continue
        if status in EXPECTED_STATUS.get(record["path_key"], {200}):
            success += 1
        elif status not in (429, 503):
            other_statuses[str(status)] = other_statuses.get(str(status), 0) + 1
    server_errors = sum(count for status, count in statuses.items() if status >= 500 and status != 503)
    latency_values = [record["latency_ms"] for record in records if record["status"] is not None]
    return {
        "total_requests": total,
        "completed": total - sum(errors.values()),
        "successful": success,
        "rate_limited_429": statuses.get(429, 0),
        "unavailable_503": statuses.get(503, 0),
        "other_statuses": other_statuses,
        "server_errors": server_errors,
        "transport_errors": sum(errors.values()),
        "timeouts": errors.get("timeout", 0),
        "connection_errors": errors.get("connection", 0),
        "error_rate_percent": round(100.0 * sum(errors.values()) / total, 3) if total else 0.0,
        "rate_429_percent": round(100.0 * statuses.get(429, 0) / total, 3) if total else 0.0,
        "rate_503_percent": round(100.0 * statuses.get(503, 0) / total, 3) if total else 0.0,
        "rps": round(total / wall_seconds, 2) if wall_seconds > 0 else None,
        "wall_seconds": round(wall_seconds, 3),
        "latency_ms": latency_summary(latency_values),
        "statuses": {str(key): value for key, value in sorted(statuses.items())},
        "rejection_violations": sum(1 for record in records if not record["rejection_ok"]),
        "leak_violations": sum(1 for record in records if not record["leak_free"]),
        "missing_retry_after": sum(
            1 for record in records if record["status"] in (429, 503) and (record["retry_after"] or 0) < 1
        ),
        "missing_no_store": sum(
            1
            for record in records
            if record["status"] in (429, 503) and (record["cache_control"] or "").lower() != "no-store"
        ),
    }


def _counter_map(snapshot: dict) -> dict:
    result: dict = {}
    for sample in snapshot.get("rate_limit", {}).get("counters", []):
        key = (sample.get("name"), tuple(sorted(sample.get("labels", {}).items())))
        result[key] = result.get(key, 0) + int(sample.get("value", 0))
    return result


def _histogram_map(snapshot: dict) -> dict:
    result: dict = {}
    for sample in snapshot.get("rate_limit", {}).get("histograms", []):
        key = (sample.get("name"), tuple(sorted(sample.get("labels", {}).items())))
        entry = result.setdefault(
            key,
            {
                "count": 0,
                "sum": 0.0,
                "bounds": [bucket["le"] for bucket in sample.get("buckets", [])],
                "cumulative": [0] * len(sample.get("buckets", [])),
            },
        )
        entry["count"] += int(sample.get("count", 0))
        entry["sum"] += float(sample.get("sum", 0.0))
        for index, bucket in enumerate(sample.get("buckets", [])):
            entry["cumulative"][index] += int(bucket.get("count", 0))
    return result


def _snapshot_maps(port: int) -> tuple[dict, dict]:
    result = get_metrics(port)
    if result.status != 200:
        raise RuntimeError(f"metrics endpoint on port {port} returned {result.status}")
    snapshot = result.json()
    return _counter_map(snapshot), _histogram_map(snapshot)


def _metrics_delta(before: list[tuple[dict, dict]], after: list[tuple[dict, dict]]) -> dict:
    counters: dict = {}
    histograms: dict = {}
    for (before_c, before_h), (after_c, after_h) in zip(before, after):
        for key, value in after_c.items():
            counters[key] = counters.get(key, 0) + value - before_c.get(key, 0)
        for key, entry in after_h.items():
            base = before_h.get(key, {"count": 0, "sum": 0.0, "cumulative": [0] * len(entry["cumulative"])})
            target = histograms.setdefault(
                key,
                {"count": 0, "sum": 0.0, "bounds": entry["bounds"], "cumulative": [0] * len(entry["cumulative"])},
            )
            target["count"] += entry["count"] - base["count"]
            target["sum"] += entry["sum"] - base["sum"]
            for index, value in enumerate(entry["cumulative"]):
                target["cumulative"][index] += value - base["cumulative"][index]
    requests: dict[str, dict[str, int]] = {}
    for (name, labels), value in counters.items():
        if name == "rate_limit_requests_total":
            label_dict = dict(labels)
            limiter = label_dict.get("limiter", "other")
            outcome = label_dict.get("outcome", "other")
            requests.setdefault(limiter, {})[outcome] = requests.setdefault(limiter, {}).get(outcome, 0) + value
    latency: dict[str, dict] = {}
    for (name, labels), entry in histograms.items():
        if name != "rate_limit_redis_command_latency_seconds":
            continue
        limiter = dict(labels).get("limiter", "other")
        buckets_delta = [entry["cumulative"][i] for i in range(len(entry["cumulative"]))]
        latency[limiter] = {
            "count": entry["count"],
            "sum_seconds": round(entry["sum"], 6),
            "mean_ms": round(1000.0 * entry["sum"] / entry["count"], 4) if entry["count"] else None,
            "p50_ms": _histogram_percentile_ms(buckets_delta, entry["bounds"], 50),
            "p95_ms": _histogram_percentile_ms(buckets_delta, entry["bounds"], 95),
            "p99_ms": _histogram_percentile_ms(buckets_delta, entry["bounds"], 99),
        }
    return {"requests": requests, "redis_command_latency": latency}


def _histogram_percentile_ms(bucket_counts: list[int], bounds: list[float], p: float) -> float | None:
    """Approximate percentile from cumulative histogram buckets (seconds -> ms)."""
    total = bucket_counts[-1] if bucket_counts else 0
    if not total:
        return None
    target = (p / 100.0) * total
    previous_bound = 0.0
    previous_count = 0
    for index, count in enumerate(bucket_counts):
        if count >= target:
            upper_bound = bounds[index]
            in_bucket = count - previous_count
            fraction = (target - previous_count) / in_bucket if in_bucket else 0.0
            value = previous_bound + (upper_bound - previous_bound) * fraction
            return round(value * 1000.0, 4)
        previous_bound = bounds[index]
        previous_count = count
    return round(bounds[-1] * 1000.0, 4)


def _commandstats_delta(before: dict, after: dict) -> dict:
    result = {}
    for command in ("evalsha", "eval", "ping"):
        before_entry = before.get(command, {"calls": 0, "usec": 0, "failed_calls": 0})
        after_entry = after.get(command, {"calls": 0, "usec": 0, "failed_calls": 0})
        calls = after_entry["calls"] - before_entry["calls"]
        usec = after_entry["usec"] - before_entry["usec"]
        failed = after_entry.get("failed_calls", 0) - before_entry.get("failed_calls", 0)
        result[command] = {
            "calls": calls,
            "failed_calls": failed,
            "usec_per_call": round(usec / calls, 2) if calls else None,
        }
    script_calls = result["evalsha"]["calls"] + result["eval"]["calls"]
    script_usec = 0.0
    for command in ("evalsha", "eval"):
        before_entry = before.get(command, {"calls": 0, "usec": 0})
        after_entry = after.get(command, {"calls": 0, "usec": 0})
        script_usec += after_entry["usec"] - before_entry["usec"]
    return {
        "commands": result,
        "script_calls": script_calls,
        "script_usec_per_call": round(script_usec / script_calls, 2) if script_calls else None,
    }


def _port_status_counts(records: list[dict]) -> dict:
    result: dict[str, dict] = {}
    for record in records:
        entry = result.setdefault(str(record["port"]), {})
        key = record["error"] if record["error"] else str(record["status"])
        entry[key] = entry.get(key, 0) + 1
    return result


def run_scenario(spec: ScenarioSpec, redis_binary: str | None) -> dict:
    prefix = new_prefix(f"datalens:load:{spec.name}")
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=spec.env) as lab:
        apis = []
        try:
            for _ in range(spec.api_processes):
                apis.append(lab.start_api())
            ports = [api.port for api in apis]
            admin = lab.admin()
            process_before = [proc_stats(api.pid) for api in apis]
            rss_samples = [[stats["rss_kb"]] if stats and stats["rss_kb"] else [] for stats in process_before]
            redis_memory_before = int(redis_info(admin, "memory").get("used_memory", "0") or 0)
            redis_cpu_before = _redis_cpu_seconds(admin)
            commandstats_before = redis_commandstats(admin)
            scenario_started = time.monotonic()
            all_records: list[dict] = []
            phase_reports: list[dict] = []

            for phase in spec.phases:
                if phase.initial_delay:
                    time.sleep(phase.initial_delay)
                before_metrics = [_snapshot_maps(port) for port in ports]
                before_commands = redis_commandstats(admin)
                before_redis_cpu = _redis_cpu_seconds(admin)
                phase_started = time.monotonic()
                records, wall = run_phase(phase, ports)
                phase_wall = time.monotonic() - phase_started
                after_metrics = [_snapshot_maps(port) for port in ports]
                after_commands = redis_commandstats(admin)
                after_redis_cpu = _redis_cpu_seconds(admin)
                for stats, api in zip(process_before, apis):
                    current = proc_stats(api.pid)
                    if current and current["rss_kb"]:
                        rss_samples[apis.index(api)].append(current["rss_kb"])
                summary = summarize_records(records, phase_wall)
                metrics_delta = _metrics_delta(before_metrics, after_metrics)
                metrics_delta["observed"] = _observed_for_metrics(records)
                summary["name"] = phase.name
                summary["metrics"] = metrics_delta
                summary["redis"] = {
                    "commandstats": _commandstats_delta(before_commands, after_commands),
                    "script_cpu_seconds": _cpu_delta(before_redis_cpu, after_redis_cpu),
                }
                summary["per_port_statuses"] = _port_status_counts(records)
                summary["checks"] = _phase_checks(phase, summary, metrics_delta)
                phase_reports.append(summary)
                all_records.extend(records)

            total_wall = time.monotonic() - scenario_started
            process_after = [proc_stats(api.pid) for api in apis]
            redis_memory_after = int(redis_info(admin, "memory").get("used_memory", "0") or 0)
            redis_memory_peak = int(redis_info(admin, "memory").get("used_memory_peak", "0") or 0)
            redis_cpu_after = _redis_cpu_seconds(admin)
            commandstats_after = redis_commandstats(admin)

            total_summary = summarize_records(all_records, total_wall)
            process_report = []
            for index, api in enumerate(apis):
                before = process_before[index]
                after = process_after[index]
                cpu_delta = None
                if before and after:
                    cpu_delta = round(after["cpu_seconds"] - before["cpu_seconds"], 4)
                samples = rss_samples[index]
                process_report.append(
                    {
                        "port": api.port,
                        "cpu_seconds": cpu_delta,
                        "cpu_percent_of_one_core": round(100.0 * cpu_delta / total_wall, 1) if cpu_delta is not None and total_wall else None,
                        "rss_kb_start": before["rss_kb"] if before else None,
                        "rss_kb_end": after["rss_kb"] if after else None,
                        "rss_kb_peak": max(samples) if samples else None,
                        "requests": sum(1 for record in all_records if record["port"] == api.port),
                    }
                )

            flat_checks: list[dict] = []
            for phase_report in phase_reports:
                for check in phase_report["checks"]:
                    entry = dict(check)
                    entry["name"] = f"{phase_report['name']}:{check['name']}"
                    flat_checks.append(entry)
            server_errors = total_summary["server_errors"]
            flat_checks.append(
                {
                    "name": "scenario:no_unexpected_5xx",
                    "passed": server_errors == 0,
                    "hard": True,
                    "detail": f"server_errors={server_errors}",
                }
            )
            leak_violations = total_summary["leak_violations"]
            flat_checks.append(
                {
                    "name": "scenario:no_secret_or_infrastructure_leak",
                    "passed": leak_violations == 0,
                    "hard": True,
                    "detail": f"leak_violations={leak_violations}",
                }
            )
            keys_after = key_count(admin, prefix)
            redis_report = {
                "memory_used_bytes_before": redis_memory_before,
                "memory_used_bytes_after": redis_memory_after,
                "memory_used_bytes_peak": redis_memory_peak,
                "cpu_seconds": _cpu_delta(redis_cpu_before, redis_cpu_after),
                "keys_after": keys_after,
                "commandstats_total": _commandstats_delta(commandstats_before, commandstats_after),
                "latency_events": redis_latency_history(admin),
                "metrics_token_used": True,
            }
            return {
                "name": spec.name,
                "description": spec.description,
                "configuration": {
                    "api_processes": spec.api_processes,
                    "settings": clean_env_summary(spec.env),
                    "phases": [
                        {
                            "name": phase.name,
                            "mode": "duration" if phase.duration is not None else "fixed_total",
                            "duration_seconds": phase.duration,
                            "total": phase.total,
                            "concurrency": phase.concurrency,
                            "barrier": phase.barrier,
                            "initial_delay_seconds": phase.initial_delay,
                            "expected_allowed": phase.expected_allowed,
                        }
                        for phase in spec.phases
                    ],
                },
                "totals": total_summary,
                "phases": phase_reports,
                "processes": process_report,
                "redis": redis_report,
                "checks": flat_checks,
                "passed": all(check["passed"] for check in flat_checks if check.get("hard")),
            }
        finally:
            for api in apis:
                api.stop()


def _redis_cpu_seconds(admin: redis.Redis) -> float | None:
    info = redis_info(admin, "cpu")
    if not info:
        return None
    try:
        return float(info.get("used_cpu_user", "0")) + float(info.get("used_cpu_sys", "0"))
    except ValueError:
        return None


def _cpu_delta(before: float | None, after: float | None) -> float | None:
    if before is None or after is None:
        return None
    return round(max(0.0, after - before), 4)


def _phase_checks(phase: PhaseSpec, summary: dict, metrics_delta: dict) -> list[dict]:
    checks: list[dict] = []
    checks.append(
        {
            "name": "no_unexpected_5xx",
            "passed": summary["server_errors"] == 0,
            "hard": True,
            "detail": f"server_errors={summary['server_errors']}",
        }
    )
    checks.append(
        {
            "name": "rejection_headers_and_body",
            "passed": summary["rejection_violations"] == 0
            and summary["missing_retry_after"] == 0
            and summary["missing_no_store"] == 0,
            "hard": True,
            "detail": (
                f"body={summary['rejection_violations']} retry_after={summary['missing_retry_after']} "
                f"cache_control={summary['missing_no_store']}"
            ),
        }
    )
    if phase.expected_allowed is not None:
        checks.append(
            {
                "name": "budget_allowed_count",
                "passed": summary["successful"] == phase.expected_allowed,
                "hard": True,
                "detail": f"expected={phase.expected_allowed} observed={summary['successful']}",
            }
        )
    # Metrics consistency: compare the application's per-process counters with
    # what the load generator observed, per limiter role. Transport errors are
    # excluded because the server may or may not have reached the limiter.
    observed = metrics_delta.get("observed", {})
    if observed:
        mismatches = []
        for limiter, counts in observed.items():
            expected = counts["allowed"]
            rejected_429 = counts["rejected_429"]
            rejected_503 = counts["rejected_503"]
            reported = metrics_delta["requests"].get(limiter, {})
            actual_allowed = reported.get("allowed", 0)
            actual_429 = reported.get("rejected_429", 0)
            actual_503 = reported.get("rejected_503", 0)
            if (expected, rejected_429, rejected_503) != (actual_allowed, actual_429, actual_503):
                mismatches.append(
                    {
                        "limiter": limiter,
                        "observed": {"allowed": expected, "rejected_429": rejected_429, "rejected_503": rejected_503},
                        "metrics": {"allowed": actual_allowed, "rejected_429": actual_429, "rejected_503": actual_503},
                    }
                )
        checks.append(
            {
                "name": "metrics_match_observed",
                "passed": not mismatches,
                "hard": True,
                "detail": "match" if not mismatches else json.dumps(mismatches),
            }
        )
    return checks


def _observed_for_metrics(records: list[dict]) -> dict[str, dict[str, int]]:
    observed: dict[str, dict[str, int]] = {}
    for record in records:
        status = record["status"]
        limiter = LIMITER_FOR_PATH.get(record["path_key"], "other")
        entry = observed.setdefault(limiter, {"allowed": 0, "rejected_429": 0, "rejected_503": 0})
        if status is None:
            continue
        if status == 429:
            entry["rejected_429"] += 1
        elif status == 503:
            entry["rejected_503"] += 1
        else:
            entry["allowed"] += 1
    return observed


# ---------------------------------------------------------------------------
# scenario definitions
# ---------------------------------------------------------------------------


def _compute_factory(client_ip: str = "198.51.100.10"):
    def make(index: int, worker_id: int, ports: list[int]) -> RequestSpec:
        port = ports[worker_id % len(ports)]
        return RequestSpec(
            port,
            "POST",
            "/api/hypothesis-test",
            COMPUTE_BODY,
            {"Content-Type": "application/json", "X-Forwarded-For": client_ip},
            "compute",
        )

    return make


def _distinct_clients_factory():
    def make(index: int, worker_id: int, ports: list[int]) -> RequestSpec:
        client_ip = f"198.51.{100 + index // 250}.{index % 250 + 1}"
        port = ports[worker_id % len(ports)]
        return RequestSpec(
            port,
            "POST",
            "/api/hypothesis-test",
            COMPUTE_BODY,
            {"Content-Type": "application/json", "X-Forwarded-For": client_ip},
            "compute",
        )

    return make


def _mixed_factory():
    def make(index: int, worker_id: int, ports: list[int]) -> RequestSpec:
        port = ports[worker_id % len(ports)]
        client_ip = "198.51.100.77"
        bucket = index % 4
        if bucket in (0, 1):
            return RequestSpec(
                port,
                "POST",
                "/api/hypothesis-test",
                COMPUTE_BODY,
                {"Content-Type": "application/json", "X-Forwarded-For": client_ip},
                "compute",
            )
        if bucket == 2:
            return RequestSpec(
                port,
                "POST",
                "/api/share",
                SHARE_BODY,
                {"Content-Type": "application/json", "X-Forwarded-For": client_ip},
                "share_create",
            )
        return RequestSpec(
            port,
            "GET",
            "/api/share/loadtest-nonexistent-token",
            None,
            {"X-Forwarded-For": client_ip},
            "share_read",
        )

    return make


def build_scenarios() -> dict[str, ScenarioSpec]:
    scenarios: dict[str, ScenarioSpec] = {}

    scenarios["normal"] = ScenarioSpec(
        name="normal",
        description="Steady compute traffic with ample budget; establishes a local baseline.",
        api_processes=1,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "100000",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "100000",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        },
        phases=[
            PhaseSpec(
                name="normal_traffic",
                concurrency=8,
                duration=3.0,
                request_factory=_compute_factory("198.51.100.10"),
            )
        ],
    )

    scenarios["spike"] = ScenarioSpec(
        name="spike",
        description="Brief warm traffic, then a sudden 40-way concurrent spike against a 100-request budget.",
        api_processes=1,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "100",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "4000",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        },
        phases=[
            PhaseSpec(
                name="warm",
                concurrency=1,
                duration=0.4,
                request_factory=_compute_factory("198.51.100.11"),
            ),
            PhaseSpec(
                name="spike",
                concurrency=40,
                duration=2.0,
                expected_allowed=100,
                request_factory=_compute_factory("198.51.100.12"),
            ),
        ],
    )

    scenarios["sustained"] = ScenarioSpec(
        name="sustained",
        description="Sustained concurrent compute traffic for five seconds with ample budget.",
        api_processes=1,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "100000",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "100000",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        },
        phases=[
            PhaseSpec(
                name="sustained_concurrency",
                concurrency=16,
                duration=5.0,
                request_factory=_compute_factory("198.51.100.20"),
            )
        ],
    )

    scenarios["distinct_clients"] = ScenarioSpec(
        name="distinct_clients",
        description="200 distinct client identities against a global budget of 100 per window.",
        api_processes=1,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "30",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "100",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        },
        phases=[
            PhaseSpec(
                name="many_clients",
                concurrency=32,
                total=200,
                expected_allowed=100,
                request_factory=_distinct_clients_factory(),
            )
        ],
    )

    scenarios["multi_worker"] = ScenarioSpec(
        name="multi_worker",
        description="Two separate API processes; one client's shared budget of 60 is spent across both.",
        api_processes=2,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "60",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "120",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
            "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        },
        phases=[
            PhaseSpec(
                name="same_client_across_processes",
                concurrency=24,
                total=120,
                expected_allowed=60,
                request_factory=_compute_factory("198.51.100.50"),
            )
        ],
    )

    scenarios["multi_worker_global"] = ScenarioSpec(
        name="multi_worker_global",
        description="Two API processes with many clients sharing one global budget of 40.",
        api_processes=2,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "30",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "40",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        },
        phases=[
            PhaseSpec(
                name="global_across_processes",
                concurrency=16,
                total=80,
                expected_allowed=40,
                request_factory=_distinct_clients_factory(),
            )
        ],
    )

    scenarios["boundary"] = ScenarioSpec(
        name="boundary",
        description="Requests at the exact client/global limit, then again after the sliding window resets.",
        api_processes=1,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "10",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "10",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "2",
        },
        phases=[
            PhaseSpec(
                name="at_and_over_limit",
                concurrency=1,
                total=15,
                expected_allowed=10,
                request_factory=_compute_factory("198.51.100.60"),
            ),
            PhaseSpec(
                name="after_window_reset",
                concurrency=1,
                total=3,
                initial_delay=2.3,
                expected_allowed=3,
                request_factory=_compute_factory("198.51.100.60"),
            ),
        ],
    )

    scenarios["same_client"] = ScenarioSpec(
        name="same_client",
        description="60 simultaneous requests from one client against a budget of 20.",
        api_processes=1,
        env={
            "DATALENS_COMPUTE_CLIENT_LIMIT": "20",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "100",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        },
        phases=[
            PhaseSpec(
                name="simultaneous_same_client",
                concurrency=60,
                total=60,
                barrier=True,
                expected_allowed=20,
                request_factory=_compute_factory("198.51.100.70"),
            )
        ],
    )

    scenarios["mixed_share_compute"] = ScenarioSpec(
        name="mixed_share_compute",
        description="Mixed share-create, share-read and compute traffic with realistic per-endpoint budgets.",
        api_processes=1,
        env={
            "DATALENS_SHARE_CREATE_LIMIT": "120",
            "DATALENS_SHARE_READ_LIMIT": "300",
            "DATALENS_RATE_WINDOW_SECONDS": "60",
            "DATALENS_COMPUTE_CLIENT_LIMIT": "500",
            "DATALENS_COMPUTE_GLOBAL_LIMIT": "1000",
            "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
        },
        phases=[
            PhaseSpec(
                name="mixed",
                concurrency=24,
                duration=4.0,
                request_factory=_mixed_factory(),
            )
        ],
    )
    return scenarios


def render_table(scenarios: list[dict]) -> str:
    lines = []
    header = f"{'scenario/phase':<42} {'reqs':>6} {'rps':>8} {'ok':>6} {'429':>6} {'503':>5} {'err':>4} {'p50':>7} {'p95':>7} {'p99':>7}"
    lines.append(header)
    lines.append("-" * len(header))
    for scenario in scenarios:
        for phase in scenario["phases"]:
            latency = phase["latency_ms"]
            label = f"{scenario['name']}/{phase['name']}"
            lines.append(
                f"{label[:42]:<42} {phase['total_requests']:>6} {str(phase['rps']):>8} "
                f"{phase['successful']:>6} {phase['rate_limited_429']:>6} {phase['unavailable_503']:>5} "
                f"{phase['transport_errors']:>4} {str(latency['p50']):>7} {str(latency['p95']):>7} {str(latency['p99']):>7}"
            )
    return "\n".join(lines)


def environment_summary(redis_binary: str | None, args) -> dict:
    import fastapi
    import uvicorn

    return {
        "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "redis_server": redis_version(redis_binary),
        "redis_py": redis.__version__,
        "fastapi": fastapi.__version__,
        "uvicorn": uvicorn.__version__,
        "load_process_pid": os.getpid(),
        "load_generator_runs_in_same_vm": True,
        "duration_override": args.duration,
    }


def main(argv: list[str] | None = None) -> int:
    scenarios = build_scenarios()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--scenario",
        default="normal",
        choices=["all", *scenarios.keys()],
        help="Scenario to run, or 'all'.",
    )
    parser.add_argument("--duration", type=float, default=None, help="Override duration of duration-based phases (seconds).")
    parser.add_argument("--concurrency", type=int, default=None, help="Override phase concurrency.")
    parser.add_argument("--redis-server", default=None, help="Path to redis-server (default: auto-detect).")
    parser.add_argument("--output", default=None, help="Write the JSON report to this path.")
    args = parser.parse_args(argv)

    redis_binary = find_redis_server(args.redis_server)
    names = list(scenarios) if args.scenario == "all" else [args.scenario]
    results = []
    for name in names:
        spec = scenarios[name]
        phases = []
        for phase in spec.phases:
            clone = PhaseSpec(
                name=phase.name,
                concurrency=args.concurrency or phase.concurrency,
                duration=phase.duration,
                total=phase.total,
                barrier=phase.barrier,
                initial_delay=phase.initial_delay,
                expected_allowed=phase.expected_allowed,
                request_factory=phase.request_factory,
            )
            if args.duration is not None and clone.duration is not None:
                clone.duration = args.duration
            phases.append(clone)
        run_spec = ScenarioSpec(name=spec.name, description=spec.description, api_processes=spec.api_processes, env=spec.env, phases=phases)
        print(f"[load] running scenario: {name}", flush=True)
        report = run_scenario(run_spec, redis_binary)
        results.append(report)
        passed = report["passed"]
        print(f"[load] scenario {name}: {'PASS' if passed else 'FAIL'}", flush=True)
        for check in report["checks"]:
            if not check["passed"]:
                print(f"        failed check {check['name']}: {check['detail']}", flush=True)

    payload = {
        "environment": environment_summary(redis_binary, args),
        "scenarios": results,
    }
    print()
    print(render_table(results))
    if args.output:
        output_path = Path(args.output)
        output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\n[load] wrote {output_path}")
    return 0 if all(report["passed"] for report in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
