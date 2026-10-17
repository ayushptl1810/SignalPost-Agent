"""Ephemeral, key-gated search pool for candidate websites.

No usage state or result payload is persisted here.  Provider adapters remain
plain ``urllib`` implementations from ``search.providers``.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .providers import make_provider

PROVIDER_ENV = {
    "brave": ("BRAVE_API_KEY", "BRAVE_API_KEYS", "BRAVE_SEARCH_API_KEY", "BRAVE_SEARCH_API_KEYS"),
    "serper": ("SERPER_API_KEY", "SERPER_API_KEYS"),
    "tavily": ("TAVILY_API_KEY", "TAVILY_API_KEYS"),
    "serpapi": ("SERPAPI_API_KEY", "SERPAPI_API_KEYS"),
}
GENERIC_PROVIDER_KEY_ENV = "SIGNALPOST_SEARCH_API_KEY"
GENERIC_PROVIDER_ENV = "SIGNALPOST_SEARCH_PROVIDER"
SUPPORTED_PROVIDERS = frozenset(PROVIDER_ENV)
PROVIDER_COST_PER_QUERY = {
    "brave": 0.005,
    "serper": 0.001,
    "serpapi": 0.001,
    "tavily": 0.001,
    "linkup": 0.001,
}


def _key_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _env_keys(names: tuple[str, ...], environ: dict[str, str] | None = None) -> list[str]:
    source = os.environ if environ is None else environ
    result: list[str] = []
    for name in names:
        for value in re.split(r"[\s,]+", str(source.get(name) or "")):
            value = value.strip()
            if value and value not in result:
                result.append(value)
    return result


@dataclass
class OptionalProviderMember:
    provider: str
    key: str
    adapter: Any
    disabled: bool = False
    attempts: int = 0
    failures: int = 0

    @property
    def key_id(self) -> str:
        return _key_id(self.key)


class OptionalSearchPool:
    def __init__(self, members: list[OptionalProviderMember], *, max_queries: int = 1000) -> None:
        self.members = members
        self.max_queries = max(0, int(max_queries))
        self.queries = 0
        self.failures: dict[str, int] = {}
        self.circuits: set[str] = set()
        self.by_provider: dict[str, int] = {}
        self.errors: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    @classmethod
    def from_environment(cls, *, max_queries: int = 1000, environ: dict[str, str] | None = None, factory: Callable[[str, str], Any] = make_provider) -> "OptionalSearchPool":
        members: list[OptionalProviderMember] = []
        source = os.environ if environ is None else environ
        seen: set[tuple[str, str]] = set()

        def add_member(provider: str, key: str) -> None:
            identity = (provider, key)
            if identity in seen:
                return
            seen.add(identity)
            try:
                adapter = factory(provider, key)
            except Exception:
                # A malformed optional provider configuration cannot affect the batch.
                return
            members.append(OptionalProviderMember(provider, key, adapter))

        for provider, names in PROVIDER_ENV.items():
            for key in _env_keys(names, environ):
                add_member(provider, key)
        generic_provider = str(source.get(GENERIC_PROVIDER_ENV) or "").strip().casefold()
        if generic_provider in SUPPORTED_PROVIDERS:
            for key in _env_keys((GENERIC_PROVIDER_KEY_ENV,), environ):
                add_member(generic_provider, key)
        return cls(members, max_queries=max_queries)

    @staticmethod
    def _retry_after_seconds(exc: BaseException) -> float:
        headers = getattr(exc, "headers", {}) or {}
        raw = next((value for key, value in headers.items() if str(key).casefold() == "retry-after"), None)
        try:
            return min(2.0, max(0.0, float(raw)))
        except (TypeError, ValueError):
            return 0.0

    def _next_member(self, attempted: set[str]) -> OptionalProviderMember | None:
        with self._lock:
            if self.queries >= self.max_queries:
                return None
            return next(
                (
                    member
                    for member in self.members
                    if not member.disabled
                    and member.provider not in self.circuits
                    and member.key_id not in attempted
                ),
                None,
            )

    def _begin_attempt(self, member: OptionalProviderMember) -> bool:
        with self._lock:
            if self.queries >= self.max_queries:
                return False
            self.queries += 1
            member.attempts += 1
            self.by_provider[member.provider] = self.by_provider.get(member.provider, 0) + 1
            return True

    def _record_error(self, member: OptionalProviderMember, exc: BaseException, *, repeated_rate_limit: bool) -> None:
        status = getattr(exc, "status", None)
        with self._lock:
            if status == 429 and not repeated_rate_limit:
                # The first rate limit is retried once and does not poison the
                # member or provider circuit.
                return
            member.failures += 1
            self.failures[member.provider] = self.failures.get(member.provider, 0) + 1
            if status in {401, 403} or (status == 429 and repeated_rate_limit):
                member.disabled = True
            if self.failures[member.provider] >= 3:
                self.circuits.add(member.provider)
            self.errors.append(
                {
                    "provider": member.provider,
                    "key_id": member.key_id,
                    "error": type(exc).__name__,
                    "status": status,
                    "retry": bool(status == 429 and repeated_rate_limit),
                }
            )

    def _record_success(self, member: OptionalProviderMember) -> None:
        with self._lock:
            member.failures = 0
            self.failures[member.provider] = 0

    def search(self, query: str, *, timeout: float = 15.0, count: int = 3) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        attempted: set[str] = set()
        operation: dict[str, Any] = {
            "search_queries": 0,
            "provider_attempts": 0,
            "cost_estimate_usd": 0.0,
            "query": query,
            "retry_count": 0,
        }
        while True:
            member = self._next_member(attempted)
            if member is None:
                break
            attempted.add(member.key_id)
            rate_limit_retried = False
            while True:
                if not self._begin_attempt(member):
                    break
                operation["provider_attempts"] += 1
                operation["cost_estimate_usd"] += PROVIDER_COST_PER_QUERY.get(member.provider, 0.0)
                operation["search_queries"] = 1
                try:
                    results, provider_operation = member.adapter.search(
                        query,
                        country="no",
                        language="no",
                        count=count,
                        timeout=timeout,
                    )
                    self._record_success(member)
                    operation.update(
                        {
                            "provider": member.provider,
                            "key_id": member.key_id,
                            "bytes": int(provider_operation.get("bytes") or 0),
                            "latency_ms": int(provider_operation.get("latency_ms") or 0),
                        }
                    )
                    if not results:
                        operation["empty_results"] = True
                    return results, operation
                except Exception as exc:  # noqa: BLE001 - optional provider failures fail open
                    status = getattr(exc, "status", None)
                    if status == 429 and not rate_limit_retried:
                        rate_limit_retried = True
                        operation["retry_count"] += 1
                        delay = self._retry_after_seconds(exc)
                        if delay:
                            time.sleep(delay)
                        continue
                    self._record_error(member, exc, repeated_rate_limit=bool(status == 429 and rate_limit_retried))
                    operation["last_error"] = type(exc).__name__
                    operation["last_error_status"] = status
                    break
        if not operation["search_queries"]:
            if self.members and self.queries >= self.max_queries:
                operation["error"] = "query_budget_exhausted"
            else:
                operation["error"] = "no_keys" if not self.members else "search_unavailable"
        else:
            operation["error"] = "query_budget_exhausted" if self.queries >= self.max_queries else "search_unavailable"
        return [], operation

    def report(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configured_members": len(self.members),
                "queries": self.queries,
                "provider_attempts": dict(self.by_provider),
                "circuits_open": sorted(self.circuits),
                "errors": list(self.errors),
                "members": [
                    {
                        "provider": member.provider,
                        "key_id": member.key_id,
                        "attempts": member.attempts,
                        "failures": member.failures,
                        "disabled": member.disabled,
                    }
                    for member in self.members
                ],
            }


__all__ = ["OptionalProviderMember", "OptionalSearchPool", "PROVIDER_ENV"]
