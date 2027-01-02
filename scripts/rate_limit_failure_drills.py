#!/usr/bin/env python3
"""Controlled Redis failure drills for the DataLens rate limiter.

Every drill runs against isolated local processes only: a dedicated
``redis-server`` on a free loopback port (no persistence) and one or more real
``uvicorn`` API processes with synthetic requests. No production Render,
production Redis, shared database or secret is used.

Scenarios (invoke by key, or ``all``)::

    A  Redis unavailable before application startup
    B  Redis becomes unavailable after the application starts
    C  Redis responds slowly / times out
    D  Redis recovers after an outage
    E  Redis restarts and loses its in-memory counters
    F  Redis returns script / command errors (ACL denies EVAL/EVALSHA)
    G  Client-index capacity is exhausted
    recovery  Repeated normal -> outage -> recovery -> normal cycles

Example::

    python scripts/rate_limit_failure_drills.py --scenario all --output drills.json

Each drill checks the HTTP status, Retry-After, Cache-Control, generic body,
circuit-breaker state, fail-closed behavior, absence of leaked secrets across
responses and logs, and that the API process stays alive.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import redis

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.load_harness import (  # noqa: E402
    METRICS_TOKEN,
    SAFE_COMPUTE_PAYLOAD,
    UNAVAILABLE_DETAIL,
    Lab,
    find_redis_server,
    get_health,
    get_metrics,
    get_ready,
    key_count,
    metrics_counter,
    metrics_total,
    new_prefix,
    post_json,
    redis_info,
    redis_version,
)

CLIENT_A = "198.51.100.201"
CLIENT_B = "198.51.100.202"
CLIENT_C = "198.51.100.203"
CLIENT_D = "198.51.100.204"
CLIENT_E = "198.51.100.205"
GENERIC_FORBIDDEN = ("redis", "127.0.0.1", "traceback", "connectionerror", "timeouterror")


class Recorder:
    def __init__(self, name: str, description: str):
        self.name = name
        self.description = description
        self.checks: list[dict] = []
        self.evidence: dict = {}

    def check(self, name: str, passed: bool, detail: str = "") -> None:
        self.checks.append({"name": name, "passed": bool(passed), "detail": detail})

    def result(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "passed": all(check["passed"] for check in self.checks),
            "checks": self.checks,
            "evidence": self.evidence,
        }


def _forbidden(port: int, extra: tuple[str, ...] = ()) -> tuple[str, ...]:
    return GENERIC_FORBIDDEN + (str(port),) + extra


def check_503(rec: Recorder, label: str, result, expected_retry: int, forbidden: tuple[str, ...]) -> None:
    rec.check(f"{label}:status_503", result.status == 503, f"status={result.status}")
    rec.check(
        f"{label}:retry_after",
        result.headers.get("retry-after") == str(expected_retry),
        f"retry-after={result.headers.get('retry-after')!r}",
    )
    rec.check(
        f"{label}:cache_control_no_store",
        (result.headers.get("cache-control") or "").lower() == "no-store",
        f"cache-control={result.headers.get('cache-control')!r}",
    )
    try:
        detail = result.json().get("detail")
    except Exception:
        detail = None
    rec.check(f"{label}:generic_body", detail == UNAVAILABLE_DETAIL, f"detail={detail!r}")
    body = result.text().lower()
    leaked = [token for token in forbidden if token.lower() in body]
    rec.check(f"{label}:no_internal_details_in_body", not leaked, f"leaked_tokens={len(leaked)}")


def check_429(rec: Recorder, label: str, result, retry_range: tuple[int, int], forbidden: tuple[str, ...]) -> None:
    rec.check(f"{label}:status_429", result.status == 429, f"status={result.status}")
    try:
        retry_after = int(result.headers.get("retry-after", "0"))
    except ValueError:
        retry_after = 0
    rec.check(
        f"{label}:retry_after_in_range",
        retry_range[0] <= retry_after <= retry_range[1],
        f"retry-after={retry_after} range={retry_range}",
    )
    rec.check(
        f"{label}:cache_control_no_store",
        (result.headers.get("cache-control") or "").lower() == "no-store",
        f"cache-control={result.headers.get('cache-control')!r}",
    )
    try:
        detail = result.json().get("detail", "")
    except Exception:
        detail = ""
    rec.check(
        f"{label}:rejection_detail",
        isinstance(detail, str) and detail.startswith("Too many requests. Try again in "),
        f"detail={detail!r}",
    )
    body = result.text().lower()
    leaked = [token for token in forbidden if token.lower() in body]
    rec.check(f"{label}:no_internal_details_in_body", not leaked, f"leaked_tokens={len(leaked)}")


def log_secret_scan(rec: Recorder, lab: Lab, secrets: tuple[tuple[str, str], ...]) -> None:
    """Check API logs for secrets or internal infrastructure text. Never print secret values."""
    hits: list[str] = []
    for api in lab.apis:
        text = api.logs()
        for label, value in secrets:
            if value and value in text:
                hits.append(f"{label}@port-{api.port}")
    rec.check("logs_contain_no_secret_or_internal_detail", not hits, f"hits={hits}")
    rec.evidence["log_lines_total"] = sum(len(api.logs().splitlines()) for api in lab.apis)


def api_alive(rec: Recorder, label: str, api) -> None:
    health = get_health(api.port)
    rec.check(f"{label}:liveness_200", health.status == 200, f"status={health.status}")
    metrics = get_metrics(api.port)
    rec.check(
        f"{label}:metrics_endpoint_alive",
        metrics.status == 200 and (metrics.headers.get("cache-control") or "").lower() == "no-store",
        f"status={metrics.status}",
    )


def _metrics_snapshot(port: int) -> dict:
    result = get_metrics(port)
    if result.status != 200:
        raise RuntimeError(f"metrics endpoint returned {result.status}")
    return result.json()


def _rate_limit_requests(snapshot: dict, limiter: str = "compute", outcome: str = "allowed") -> int:
    return metrics_counter(snapshot, "rate_limit_requests_total", limiter=limiter, outcome=outcome)


def _transition_count(snapshot: dict, transition: str) -> int:
    return metrics_counter(
        snapshot, "rate_limit_circuit_breaker_transitions_total", transition=transition
    )


def _redis_failures(snapshot: dict, category: str | None = None) -> int:
    if category is None:
        return metrics_total(snapshot, "rate_limit_redis_failures_total")
    return metrics_counter(snapshot, "rate_limit_redis_failures_total", category=category)


# ---------------------------------------------------------------------------
# drills
# ---------------------------------------------------------------------------


def drill_a(redis_binary: str | None) -> dict:
    rec = Recorder(
        "A_redis_unavailable_before_startup",
        "Redis is not running when the API starts; protected requests must fail closed, then recover when Redis appears.",
    )
    prefix = new_prefix("datalens:drill:a")
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.2",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "5",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "5",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    with Lab(redis_binary=redis_binary, redis_started=False, prefix=prefix, env=env) as lab:
        api = lab.start_api()
        port = lab.redis.port
        forbidden = _forbidden(port)

        health = get_health(api.port)
        rec.check("liveness_200_with_redis_down", health.status == 200, f"status={health.status}")
        ready = get_ready(api.port)
        try:
            ready_body = ready.json()
        except Exception:
            ready_body = {}
        limiter = ready_body.get("limiter", {}) if isinstance(ready_body, dict) else {}
        rec.check("readiness_503_with_redis_down", ready.status == 503, f"status={ready.status}")
        rec.check(
            "readiness_reports_redis_not_reachable",
            limiter.get("backend") == "redis" and limiter.get("redis_reachable") is False and limiter.get("operational") is False,
            f"backend={limiter.get('backend')!r} reachable={limiter.get('redis_reachable')!r} operational={limiter.get('operational')!r}",
        )

        first = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_503(rec, "first_request", first, 5, forbidden)
        rec.evidence["first_503_elapsed_ms"] = round(first.elapsed_ms, 1)

        second = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_503(rec, "second_request", second, 5, forbidden)
        rec.evidence["second_503_elapsed_ms"] = round(second.elapsed_ms, 1)
        rec.check(
            "second_request_short_circuited",
            second.elapsed_ms < 150.0,
            f"elapsed_ms={second.elapsed_ms:.1f} (timeout is 200ms; circuit should answer without waiting)",
        )
        api_alive(rec, "during_outage", api)

        snapshot = _metrics_snapshot(api.port)
        rec.evidence["metrics_during_outage"] = {
            "rejected_503": _rate_limit_requests(snapshot, outcome="rejected_503"),
            "circuit_open": _transition_count(snapshot, "open"),
            "redis_failures": _redis_failures(snapshot),
        }
        rec.check("metrics_count_two_503s", _rate_limit_requests(snapshot, outcome="rejected_503") == 2, "expected=2")
        rec.check("circuit_opened_once", _transition_count(snapshot, "open") == 1, f"open={_transition_count(snapshot, 'open')}")
        rec.check("redis_failure_recorded_once", _redis_failures(snapshot) == 1, f"failures={_redis_failures(snapshot)}")
        logs_now = api.logs()
        rec.check("log_has_circuit_open_transition", "circuit_breaker_transition" in logs_now and "transition=open" in logs_now)
        rec.check("log_has_circuit_open_category", "error_category=circuit_open" in logs_now)

        # Redis appears on the configured port. No app restart, no config change.
        lab.start_redis()
        time.sleep(0.45)
        recovered = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        rec.check("request_recovers_to_200_without_restart", recovered.status == 200, f"status={recovered.status}")
        ready_after = get_ready(api.port)
        rec.check("readiness_recovers_to_200", ready_after.status == 200, f"status={ready_after.status}")
        after = _metrics_snapshot(api.port)
        rec.check("metrics_count_one_allowed_after_recovery", _rate_limit_requests(after) == 1)
        rec.check("metrics_record_recovery_transition", _transition_count(after, "recovery") == 1)
        rec.evidence["status_sequence"] = [503, 503, recovered.status]

        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_url", lab.redis.url),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


def drill_b(redis_binary: str | None) -> dict:
    rec = Recorder(
        "B_redis_unavailable_after_startup",
        "Redis disappears after healthy traffic; requests must fail closed with no memory fallback, then recover.",
    )
    prefix = new_prefix("datalens:drill:b")
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.2",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "3",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "3",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=env) as lab:
        api = lab.start_api()
        forbidden = _forbidden(lab.redis.port)
        first = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        second = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        rec.check("first_request_200", first.status == 200, f"status={first.status}")
        rec.check("second_request_200", second.status == 200, f"status={second.status}")

        lab.stop_redis()
        third = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_503(rec, "request_while_redis_down", third, 5, forbidden)
        rec.check(
            "no_memory_fallback_or_unlimited_allow",
            third.status == 503,
            "third request is inside the 3-request client budget, so 200 or 429 would mean fallback",
        )
        fourth = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_503(rec, "second_request_while_redis_down", fourth, 5, forbidden)
        rec.check("second_503_short_circuited", fourth.elapsed_ms < 150.0, f"elapsed_ms={fourth.elapsed_ms:.1f}")
        api_alive(rec, "during_outage", api)
        rec.check("readiness_503_during_outage", get_ready(api.port).status == 503)

        snapshot = _metrics_snapshot(api.port)
        rec.check("metrics_allowed_2", _rate_limit_requests(snapshot) == 2, f"allowed={_rate_limit_requests(snapshot)}")
        rec.check("metrics_rejected_503_2", _rate_limit_requests(snapshot, outcome="rejected_503") == 2)
        rec.check("redis_failure_category_connection", _redis_failures(snapshot, "connection") == 1, f"connection={_redis_failures(snapshot, 'connection')}")
        rec.evidence["metrics_during_outage"] = {
            "allowed": _rate_limit_requests(snapshot),
            "rejected_503": _rate_limit_requests(snapshot, outcome="rejected_503"),
            "redis_failure_connection": _redis_failures(snapshot, "connection"),
        }

        lab.start_redis()
        time.sleep(0.45)
        recovered = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        rec.check("recovery_without_restart_200", recovered.status == 200, f"status={recovered.status}")
        rec.check("readiness_200_after_recovery", get_ready(api.port).status == 200)
        after = _metrics_snapshot(api.port)
        rec.check("metrics_allowed_3_after_recovery", _rate_limit_requests(after) == 3)
        rec.check("recovery_transition_recorded", _transition_count(after, "recovery") == 1)
        rec.evidence["status_sequence"] = [200, 200, 503, 503, recovered.status]

        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_url", lab.redis.url),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


def drill_c(redis_binary: str | None) -> dict:
    rec = Recorder(
        "C_redis_slow_timeout",
        "Redis accepts connections but stops answering; the limiter must time out, fail closed and recover.",
    )
    prefix = new_prefix("datalens:drill:c")
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.15",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "10",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "10",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=env) as lab:
        api = lab.start_api()
        forbidden = _forbidden(lab.redis.port)
        baseline = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        rec.check("baseline_request_200", baseline.status == 200, f"status={baseline.status}")

        admin = lab.admin()
        try:
            admin.execute_command("CLIENT", "PAUSE", "700", "ALL")
        except redis.RedisError:
            # Some client setups return when the pause begins; the pause is active either way.
            pass
        slow = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A, timeout=5.0)
        check_503(rec, "request_times_out", slow, 5, forbidden)
        rec.evidence["timeout_request_elapsed_ms"] = round(slow.elapsed_ms, 1)
        rec.check(
            "request_bounded_by_timeout",
            100.0 <= slow.elapsed_ms < 2500.0,
            f"elapsed_ms={slow.elapsed_ms:.1f} (client timeout is 150ms)",
        )
        short = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_503(rec, "second_request_while_circuit_open", short, 5, forbidden)
        rec.evidence["open_circuit_elapsed_ms"] = round(short.elapsed_ms, 1)
        rec.check("open_circuit_short_circuits", short.elapsed_ms < 100.0, f"elapsed_ms={short.elapsed_ms:.1f}")

        snapshot = _metrics_snapshot(api.port)
        rec.evidence["metrics_during_pause"] = {
            "redis_failure_timeout": _redis_failures(snapshot, "timeout"),
            "redis_failures_total": _redis_failures(snapshot),
            "rejected_503": _rate_limit_requests(snapshot, outcome="rejected_503"),
        }
        rec.check("timeout_category_recorded", _redis_failures(snapshot, "timeout") == 1, f"timeout={_redis_failures(snapshot, 'timeout')}")
        rec.check("only_one_redis_failure_recorded", _redis_failures(snapshot) == 1, f"failures={_redis_failures(snapshot)}")
        logs = api.logs()
        rec.check("log_has_timeout_category", "error_category=timeout" in logs)

        time.sleep(0.85)
        try:
            admin.execute_command("CLIENT", "UNPAUSE")
        except redis.RedisError:
            pass
        recovered = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        rec.check("recovery_after_pause_200", recovered.status == 200, f"status={recovered.status}")
        rec.check("readiness_200_after_recovery", get_ready(api.port).status == 200)
        after = _metrics_snapshot(api.port)
        rec.check("recovery_transition_recorded", _transition_count(after, "recovery") == 1)
        rec.check("metrics_rejected_503_2", _rate_limit_requests(after, outcome="rejected_503") == 2)
        rec.evidence["status_sequence"] = [200, 503, 503, recovered.status]
        admin.close()

        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_url", lab.redis.url),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


def drill_d(redis_binary: str | None) -> dict:
    rec = Recorder(
        "D_recovery_after_outage",
        "A longer outage (several retry cooldowns) must still recover automatically when Redis returns.",
    )
    prefix = new_prefix("datalens:drill:d")
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.2",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.25",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "10",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "10",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=env) as lab:
        api = lab.start_api()
        forbidden = _forbidden(lab.redis.port)
        rec.check("baseline_200", post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A).status == 200)
        lab.stop_redis()

        statuses = []
        for _ in range(4):
            result = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
            statuses.append(result.status)
            if result.status == 503:
                check_503(rec, "request_during_long_outage", result, 5, forbidden)
            time.sleep(0.3)
        rec.check("all_outage_requests_fail_closed", statuses == [503, 503, 503, 503], f"statuses={statuses}")
        api_alive(rec, "during_long_outage", api)
        rec.check("readiness_503_during_long_outage", get_ready(api.port).status == 503)

        lab.start_redis()
        recovered = None
        attempts = []
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            result = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
            attempts.append(result.status)
            if result.status == 200:
                recovered = result
                break
            time.sleep(0.35)
        rec.check("recovers_to_200_automatically", recovered is not None, f"attempt_statuses={attempts}")
        rec.check("readiness_200_after_recovery", get_ready(api.port).status == 200)
        rec.evidence.update({"outage_statuses": statuses, "recovery_attempt_statuses": attempts, "recovery_attempts": len(attempts)})
        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_url", lab.redis.url),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


def drill_e(redis_binary: str | None) -> dict:
    rec = Recorder(
        "E_redis_restart_loses_counters",
        "Redis restarts empty in the middle of a window; windows reset (documented limitation) and the API keeps working.",
    )
    prefix = new_prefix("datalens:drill:e")
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.2",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "3",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "3",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=env) as lab:
        api = lab.start_api()
        forbidden = _forbidden(lab.redis.port)
        before = [post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A).status for _ in range(3)]
        rec.check("budget_spent_3_allowed", before == [200, 200, 200], f"statuses={before}")
        blocked = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_429(rec, "fourth_request_rejected", blocked, (1, 60), forbidden)
        admin = lab.admin()
        keys_before = key_count(admin, prefix, "compute")
        rec.check("three_keys_before_restart", keys_before == 3, f"keys={keys_before}")

        lab.redis.restart(fresh=True)
        admin.close()
        admin = lab.admin()
        keys_after_restart = key_count(admin, prefix, "compute")
        rec.check("redis_lost_all_counters", keys_after_restart == 0, f"keys={keys_after_restart}")

        attempts = []
        deadline = time.monotonic() + 3.0
        first_200 = None
        while time.monotonic() < deadline:
            result = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
            attempts.append(result.status)
            if result.status == 200:
                first_200 = result
                break
            if result.status == 503:
                check_503(rec, "transient_503_after_restart", result, 5, forbidden)
            time.sleep(0.35)
        rec.check("api_recovers_after_redis_restart", first_200 is not None, f"attempt_statuses={attempts}")
        rec.check("no_stale_429_after_counter_loss", 429 not in attempts, f"attempt_statuses={attempts}")
        # The fresh budget is the full 3 again: two more allowed, then 429.
        more = [post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A).status for _ in range(2)]
        rec.check("fresh_budget_allows_two_more", more == [200, 200], f"statuses={more}")
        fourth_after = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_429(rec, "fresh_budget_fourth_rejected", fourth_after, (1, 60), forbidden)
        rec.check("readiness_200_after_restart", get_ready(api.port).status == 200)
        keys_final = key_count(admin, prefix, "compute")
        pttls = [admin.pttl(key) for key in admin.scan_iter(match="{" + prefix + ":compute}:*")]
        rec.check("three_keys_after_new_window", keys_final == 3, f"keys={keys_final}")
        rec.check("keys_have_bounded_ttl", bool(pttls) and all(0 < ttl <= 61_000 for ttl in pttls), f"pttls={pttls}")
        snapshot = _metrics_snapshot(api.port)
        rec.evidence.update(
            {
                "statuses_before_restart": before + [blocked.status],
                "recovery_attempt_statuses": attempts,
                "statuses_after_restart": more + [fourth_after.status],
                "keys_before": keys_before,
                "keys_after_restart": keys_after_restart,
                "keys_final": keys_final,
                "transient_503_count": _rate_limit_requests(snapshot, outcome="rejected_503"),
                "recovery_transition": _transition_count(snapshot, "recovery"),
            }
        )
        admin.close()
        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_url", lab.redis.url),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


def drill_f(redis_binary: str | None) -> dict:
    rec = Recorder(
        "F_redis_script_command_errors",
        "Redis denies EVAL/EVALSHA/SCRIPT for the limiter user; requests must fail closed and recover after the error is removed.",
    )
    prefix = new_prefix("datalens:drill:f")
    password = "loadtest-drill-secret-password-0123456789"
    user = "loadtest_limiter"
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "10",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "10",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=env) as lab:
        admin = lab.admin()
        admin.execute_command(
            "ACL", "SETUSER", user, "on", f">{password}", "~*", "+@all", "-eval", "-evalsha", "-script"
        )
        auth_url = f"redis://{user}:{password}@127.0.0.1:{lab.redis.port}/0"
        forbidden = _forbidden(lab.redis.port, (password, user, "noperm", "evalsha"))
        api = lab.start_api(redis_url=auth_url)

        first = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_503(rec, "script_error_request", first, 5, forbidden)
        logs = api.logs()
        rec.check("log_classifies_script_error", "error_category=script" in logs, "expected error_category=script in rate-limit log")
        rec.check("log_does_not_contain_password", password not in logs)
        rec.check("log_does_not_contain_username_or_url", user not in logs and "redis://" not in logs)
        snapshot = _metrics_snapshot(api.port)
        rec.evidence["metrics_after_first"] = {
            "redis_failure_script": _redis_failures(snapshot, "script"),
            "redis_failures_total": _redis_failures(snapshot),
            "rejected_503": _rate_limit_requests(snapshot, outcome="rejected_503"),
        }
        rec.check("metrics_script_failure_counted", _redis_failures(snapshot, "script") == 1, f"script={_redis_failures(snapshot, 'script')}")
        rec.check("metrics_rejected_503_1", _rate_limit_requests(snapshot, outcome="rejected_503") == 1)

        time.sleep(0.4)
        second = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        check_503(rec, "second_script_error_request", second, 5, forbidden)
        snapshot = _metrics_snapshot(api.port)
        rec.check("second_script_failure_counted", _redis_failures(snapshot, "script") == 2, f"script={_redis_failures(snapshot, 'script')}")
        rec.check("api_alive_during_script_errors", get_health(api.port).status == 200)

        admin.execute_command("ACL", "SETUSER", user, "+eval", "+evalsha", "+script")
        time.sleep(0.4)
        recovered = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        rec.check("recovery_after_acl_fix_200", recovered.status == 200, f"status={recovered.status}")
        rec.check("readiness_200_after_recovery", get_ready(api.port).status == 200)
        after = _metrics_snapshot(api.port)
        rec.check("recovery_transition_recorded", _transition_count(after, "recovery") == 1)
        rec.check("allowed_after_recovery", _rate_limit_requests(after) == 1)
        rec.evidence["status_sequence"] = [503, 503, recovered.status]
        admin.close()

        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_password", password),
                ("limiter_username", user),
                ("redis_url", "redis://"),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


def drill_g(redis_binary: str | None) -> dict:
    rec = Recorder(
        "G_client_index_capacity_exhausted",
        "The per-namespace client index reaches its cap; new clients are refused with 429, not 503, and keys stay bounded.",
    )
    prefix = new_prefix("datalens:drill:g")
    env = {
        "DATALENS_RATE_LIMIT_MAX_CLIENTS": "3",
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.5",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.3",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "30",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "100",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "2",
    }
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=env) as lab:
        api = lab.start_api()
        forbidden = _forbidden(lab.redis.port)
        initial = {}
        for ip in (CLIENT_A, CLIENT_B, CLIENT_C):
            result = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=ip)
            initial[ip] = result.status
        rec.check("first_three_clients_allowed", list(initial.values()) == [200, 200, 200], f"statuses={initial}")

        admin = lab.admin()
        keys_at_cap = key_count(admin, prefix, "compute")
        rec.check("client_index_bounded_to_three_clients", keys_at_cap == 5, f"keys={keys_at_cap} (3 clients + index + global)")

        refused = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_D)
        check_429(rec, "fourth_client_refused", refused, (1, 2), forbidden)
        refused_again = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_D)
        check_429(rec, "fourth_client_refused_again", refused_again, (1, 2), forbidden)
        rec.check("no_key_created_for_refused_client", key_count(admin, prefix, "compute") == 5, f"keys={key_count(admin, prefix, 'compute')}")
        existing = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
        rec.check("existing_client_still_allowed", existing.status == 200, f"status={existing.status}")

        snapshot = _metrics_snapshot(api.port)
        exhausted = metrics_counter(snapshot, "rate_limit_client_index_exhausted_total", limiter="compute")
        rec.evidence["metrics_at_cap"] = {
            "client_index_exhausted": exhausted,
            "rejected_429": _rate_limit_requests(snapshot, outcome="rejected_429"),
            "rejected_503": _rate_limit_requests(snapshot, outcome="rejected_503"),
        }
        rec.check("metric_counts_two_index_exhaustions", exhausted == 2, f"count={exhausted}")
        rec.check("two_429s_counted", _rate_limit_requests(snapshot, outcome="rejected_429") == 2)
        rec.check("no_503_occurred", _rate_limit_requests(snapshot, outcome="rejected_503") == 0)
        logs = api.logs()
        rec.check("log_has_client_index_exhausted_event", "client_index_exhausted" in logs)
        rec.check("logs_do_not_contain_client_addresses", "198.51.100." not in logs)

        pttls = [admin.pttl(key) for key in admin.scan_iter(match="{" + prefix + ":compute}:*")]
        rec.check("keys_have_bounded_ttl", bool(pttls) and all(0 < ttl <= 3_000 for ttl in pttls), f"pttls={pttls}")

        time.sleep(3.4)
        rec.check("keys_expire_after_window", key_count(admin, prefix, "compute") == 0, f"keys={key_count(admin, prefix, 'compute')}")
        new_client = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_E)
        rec.check("new_client_allowed_after_index_expiry", new_client.status == 200, f"status={new_client.status}")
        keys_after = key_count(admin, prefix, "compute")
        rec.check("key_growth_bounded_after_recovery", keys_after == 3, f"keys={keys_after}")
        rec.check("readiness_200_at_end", get_ready(api.port).status == 200)
        rec.evidence.update(
            {
                "initial_statuses": initial,
                "refused_statuses": [refused.status, refused_again.status],
                "existing_client_status": existing.status,
                "new_client_after_expiry_status": new_client.status,
                "keys_at_cap": keys_at_cap,
                "keys_after_expiry": keys_after,
            }
        )
        admin.close()
        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_url", lab.redis.url),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


def drill_recovery(redis_binary: str | None) -> dict:
    rec = Recorder(
        "recovery_cycles",
        "Three normal -> outage -> recovery -> normal cycles check responsiveness, circuit recovery, connections, key bounds and metrics.",
    )
    prefix = new_prefix("datalens:drill:cycles")
    env = {
        "DATALENS_RATE_LIMIT_REDIS_TIMEOUT_SECONDS": "0.15",
        "DATALENS_RATE_LIMIT_REDIS_RETRY_SECONDS": "0.5",
        "DATALENS_RATE_LIMIT_UNAVAILABLE_RETRY_AFTER_SECONDS": "5",
        "DATALENS_COMPUTE_CLIENT_LIMIT": "1000",
        "DATALENS_COMPUTE_GLOBAL_LIMIT": "1000",
        "DATALENS_COMPUTE_RATE_WINDOW_SECONDS": "60",
    }
    cycles = 3
    with Lab(redis_binary=redis_binary, redis_started=True, prefix=prefix, env=env) as lab:
        api = lab.start_api()
        forbidden = _forbidden(lab.redis.port)
        cycle_reports = []
        for cycle in range(1, cycles + 1):
            before = _metrics_snapshot(api.port)
            normal = [post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A).status for _ in range(5)]
            rec.check(f"cycle{cycle}:normal_requests_200", normal == [200] * 5, f"statuses={normal}")

            lab.stop_redis()
            first_outage = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
            check_503(rec, f"cycle{cycle}:first_outage_request", first_outage, 5, forbidden)
            open_started = time.perf_counter()
            open_statuses = []
            for _ in range(10):
                result = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
                open_statuses.append(result.status)
            open_elapsed_ms = (time.perf_counter() - open_started) * 1000.0
            rec.check(
                f"cycle{cycle}:all_outage_requests_503",
                open_statuses == [503] * 10,
                f"statuses={open_statuses}",
            )
            rec.check(
                f"cycle{cycle}:open_circuit_responses_are_fast",
                open_elapsed_ms < 1000.0,
                f"ten_open_circuit_requests_ms={open_elapsed_ms:.1f}",
            )
            health = get_health(api.port)
            rec.check(f"cycle{cycle}:liveness_200_during_outage", health.status == 200, f"status={health.status}")
            rec.check(f"cycle{cycle}:readiness_503_during_outage", get_ready(api.port).status == 503)
            rec.check(f"cycle{cycle}:metrics_endpoint_200_during_outage", get_metrics(api.port).status == 200)

            during = _metrics_snapshot(api.port)
            delta_allowed = _rate_limit_requests(during) - _rate_limit_requests(before)
            delta_503 = _rate_limit_requests(during, outcome="rejected_503") - _rate_limit_requests(before, outcome="rejected_503")
            delta_open = _transition_count(during, "open") - _transition_count(before, "open")
            delta_failures = _redis_failures(during) - _redis_failures(before)
            rec.check(f"cycle{cycle}:outage_503_metric_exact", delta_503 == 11, f"delta_503={delta_503}")
            rec.check(f"cycle{cycle}:circuit_opened_once", delta_open == 1, f"delta_open={delta_open}")
            rec.check(
                f"cycle{cycle}:no_retry_loop_on_open_circuit",
                delta_failures == 1,
                f"delta_redis_failures={delta_failures} (one failed call; the other 10 requests short-circuited)",
            )
            rec.check(f"cycle{cycle}:normal_allowed_metric_exact", delta_allowed == 5, f"delta_allowed={delta_allowed}")

            lab.start_redis()
            time.sleep(0.6)
            attempts = []
            recovered = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                result = post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A)
                attempts.append(result.status)
                if result.status == 200:
                    recovered = True
                    break
                if result.status == 503:
                    check_503(rec, f"cycle{cycle}:recovery_probe_503", result, 5, forbidden)
                time.sleep(0.3)
            rec.check(f"cycle{cycle}:recovery_200", recovered, f"attempt_statuses={attempts}")
            renewed = [post_json(api.port, "/api/hypothesis-test", SAFE_COMPUTE_PAYLOAD, client_ip=CLIENT_A).status for _ in range(5)]
            rec.check(f"cycle{cycle}:renewed_traffic_200", renewed == [200] * 5, f"statuses={renewed}")
            rec.check(f"cycle{cycle}:readiness_200_after_recovery", get_ready(api.port).status == 200)
            rec.check(f"cycle{cycle}:liveness_200_after_recovery", get_health(api.port).status == 200)

            admin = lab.admin()
            clients_info = redis_info(admin, "clients")
            connected_clients = int(clients_info.get("connected_clients", "0") or 0)
            keys = key_count(admin, prefix, "compute")
            pttls = [admin.pttl(key) for key in admin.scan_iter(match="{" + prefix + ":compute}:*")]
            admin.close()
            rec.check(f"cycle{cycle}:keys_bounded", keys == 3, f"keys={keys}")
            rec.check(f"cycle{cycle}:keys_have_bounded_ttl", bool(pttls) and all(0 < ttl <= 61_000 for ttl in pttls), f"pttls={pttls}")
            cycle_reports.append(
                {
                    "cycle": cycle,
                    "normal_statuses": normal,
                    "outage_statuses": [first_outage.status] + open_statuses,
                    "ten_open_circuit_requests_ms": round(open_elapsed_ms, 1),
                    "delta_503": delta_503,
                    "delta_open_transitions": delta_open,
                    "delta_redis_failures": delta_failures,
                    "delta_allowed": delta_allowed,
                    "recovery_attempt_statuses": attempts,
                    "renewed_statuses": renewed,
                    "connected_clients_after_recovery": connected_clients,
                    "keys_after_recovery": keys,
                }
            )

        connected = [report["connected_clients_after_recovery"] for report in cycle_reports]
        rec.check(
            "redis_connections_not_leaked",
            bool(connected) and max(connected) - min(connected) <= 2 and connected[-1] <= connected[0] + 2,
            f"connected_clients_per_cycle={connected}",
        )
        rec.check("key_count_stable_across_cycles", all(report["keys_after_recovery"] == 3 for report in cycle_reports), f"keys={[report['keys_after_recovery'] for report in cycle_reports]}")
        rec.evidence["cycles"] = cycle_reports
        log_secret_scan(
            rec,
            lab,
            (
                ("metrics_token", METRICS_TOKEN),
                ("redis_url", lab.redis.url),
                ("client_ip", CLIENT_A),
                ("traceback", "Traceback"),
            ),
        )
    return rec.result()


DRILLS = {
    "A": drill_a,
    "B": drill_b,
    "C": drill_c,
    "D": drill_d,
    "E": drill_e,
    "F": drill_f,
    "G": drill_g,
    "recovery": drill_recovery,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", default="all", choices=["all", *DRILLS.keys()])
    parser.add_argument("--redis-server", default=None, help="Path to redis-server (default: auto-detect).")
    parser.add_argument("--output", default=None, help="Write the JSON report to this path.")
    args = parser.parse_args(argv)

    redis_binary = find_redis_server(args.redis_server)
    names = list(DRILLS) if args.scenario == "all" else [args.scenario]
    results = []
    for name in names:
        print(f"[drill] running {name}", flush=True)
        try:
            result = DRILLS[name](redis_binary)
        except Exception as exc:  # noqa: BLE001 - keep the remaining drills running
            result = {
                "name": name,
                "description": "drill raised an unexpected exception",
                "passed": False,
                "checks": [{"name": "drill_execution", "passed": False, "detail": f"{type(exc).__name__}: {exc}"}],
                "evidence": {},
            }
        results.append(result)
        print(f"[drill] {name}: {'PASS' if result['passed'] else 'FAIL'}", flush=True)
        for check in result["checks"]:
            if not check["passed"]:
                print(f"        FAILED {check['name']}: {check['detail']}", flush=True)

    payload = {
        "environment": {
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "python": platform.python_version(),
            "redis_server": redis_version(redis_binary),
            "redis_py": redis.__version__,
        },
        "drills": results,
    }
    print()
    print(f"{'drill':<42} {'result':<6} {'checks':>6}")
    print("-" * 60)
    for result in results:
        failed = sum(1 for check in result["checks"] if not check["passed"])
        print(f"{result['name'][:42]:<42} {'PASS' if result['passed'] else 'FAIL':<6} {len(result['checks']) - failed:>3}/{len(result['checks'])}")
    if args.output:
        output_path = Path(args.output)
        output_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"\n[drill] wrote {output_path}")
    return 0 if all(result["passed"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
