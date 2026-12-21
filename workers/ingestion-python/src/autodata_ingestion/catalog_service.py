"""Provider-neutral, cache-first catalog resolution."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256
import inspect
import json
import logging
import os
import re
import time
from copy import deepcopy
from threading import Event, RLock, Thread
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote, urlencode
from uuid import uuid4


from . import selector_job
from .catalog_market import NON_US_MODEL_QUALIFIER, explicit_source_region, model_visible_in_market
from .vehicle_identity import _extract_engine_displacement, _normalize_trim, engine_variant_for_row


_LOG = logging.getLogger(__name__)


def _configuration_scope_hash(request):
    field = request.get if isinstance(request, Mapping) else lambda name, default="": getattr(request, name, default)
    identity = {
        "scope": "configurations", "year": str(int(field("year"))),
        "make": str(field("make")).strip().casefold(),
        "model": str(field("model")).strip().casefold(),
        "region": str(field("region", "US")).strip().upper(),
    }
    return sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def _configuration_budget_event(request, control, state):
    """Correlate worker termination without exposing source or selector data."""
    try:
        reason = control.stop_reason or "none"
        if state not in {"started", "finished"} or reason not in {"none", "request_limit", "elapsed", "cancelled", "rate_limited"}:
            return
        attempted = 12 - control.remaining_attempts
        if not 0 <= attempted <= 12:
            return
        _LOG.warning(
            "catalog configuration budget scope_hash=%s attempt=%s state=%s stop_reason=%s attempted_requests=%d elapsed_ms=%d",
            _configuration_scope_hash(request), control.attempt, state, reason,
            attempted, max(0, int((time.monotonic() - control.started_at) * 1000)),
        )
    except Exception:  # noqa: BLE001 - logging cannot change hydration
        return


def _configuration_diagnostic(request, *, provider="aggregate", stage, outcome, error=None, row_count=-1):
    """Log fixed-field anomalies without making telemetry a hydration dependency."""
    try:
        field = request.get if isinstance(request, Mapping) else lambda name, default="": getattr(request, name, default)
        if field("scope") != "configurations":
            return
        if stage not in {"provider_configuration", "provider_resolution", "provider_projection", "row_persistence", "coverage_persistence"}:
            return
        if outcome not in {"unconfigured", "failed", "incomplete", "not_persisted"}:
            return
        scope_hash = _configuration_scope_hash(request)
        if not isinstance(provider, str):
            provider = getattr(getattr(provider, "client", None), "provider", "unknown")
        if not isinstance(provider, str) or provider not in {"bankone", "banktwo", "aggregate"}:
            provider = "unknown"
        error_type = "none"
        if error is not None:
            error_type = type(error).__name__
            if error_type not in {
                "TimeoutError", "ConnectionError", "OSError", "ValueError", "TypeError", "KeyError",
                "SourceConnectorError", "S3Error", "OperationalError", "InterfaceError", "IntegrityError",
                "ReadOnlySqlTransaction", "InsufficientPrivilege", "UndefinedTable", "UndefinedColumn",
                "_ConfigurationHydrationStopped", "_ConfigurationProviderBudgetExhausted",
            }:
                error_type = "OtherError"
        row_count = row_count if type(row_count) is int and row_count >= -1 else -1
        _LOG.warning(
            "catalog configuration diagnostic scope_hash=%s provider=%s stage=%s outcome=%s error_type=%s row_count=%d",
            scope_hash, provider, stage, outcome, error_type, row_count,
        )
    except Exception:  # noqa: BLE001 - diagnostics must not change source/persistence behavior
        return


@dataclass(frozen=True)
class CatalogRequest:
    year: int
    make: str
    model: str
    region: str = "US"
    engine: str | float | None = None
    trim: str | None = None
    scope: str = "catalog"

    def __post_init__(self) -> None:
        if int(self.year) < 1886 or int(self.year) > 2100:
            raise ValueError("catalog year is outside the supported range")
        for name in ("make", "model", "region"):
            if not str(getattr(self, name)).strip():
                raise ValueError(f"catalog {name} is required")


@dataclass(frozen=True)
class CatalogResult:
    rows: tuple[dict[str, Any], ...]
    complete: bool
    missing_scopes: tuple[str, ...] = ()
    provenance: tuple[dict[str, Any], ...] = ()
    cache_hit: bool = False


def canonical_catalog_id(row: Mapping[str, Any]) -> str:
    """Return a stable provider-neutral ID from canonical selector fields."""

    identity = {
        key: _canonical_value(row.get(key))
        for key in ("year", "make", "model", "region", "engine", "trim")
        if row.get(key) not in (None, "")
    }
    # Identity persistence also accepts a displacement supplied only in the label.
    if "engine" not in identity and isinstance(row.get("engine_label"), str):
        displacement = _extract_engine_displacement(row["engine_label"])
        if displacement is not None:
            identity["engine"] = displacement
    if row.get("engine") or row.get("engine_label") or row.get("engine_variant"):
        if variant := engine_variant_for_row(row):
            identity["engine_variant"] = variant.casefold()
    digest = sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return f"catalog:{digest[:24]}"


class CacheFirstCatalogService:
    """Resolve a catalog request from complete cache data before providers."""

    def __init__(
        self,
        *,
        cache_reader: Callable[[CatalogRequest], Mapping[str, Any] | None],
        providers: Iterable[Any],
        cache_writer: Callable[[CatalogResult], Any] | None = None,
    ):
        self._cache_reader = cache_reader
        self._providers = tuple(providers)
        self._cache_writer = cache_writer

    def resolve(
        self, request: CatalogRequest, *, on_progress: Callable[[CatalogResult], None] | None = None,
        parallel: bool = False,
    ) -> CatalogResult:
        cached = self._cache_reader(request)
        if _is_complete(cached):
            result = _result_from_payload(cached, cache_hit=True, scope=request.scope)
            return result

        rows: list[dict[str, Any]] = []
        missing = set(_missing_scopes(cached))
        provenance: list[dict[str, Any]] = []
        complete = False
        completed_providers = 0
        if isinstance(cached, Mapping):
            rows.extend(_canonical_rows(cached.get("rows", cached.get("records", [])), scope=request.scope))
            provenance.extend(_provenance(cached.get("provenance", ())))

        reads = None
        if parallel:
            reads = _read_provider_pair(request, self._providers, on_progress)
            # Progress was emitted in completion order. Merge in provider order.
            on_progress = None
        for index, provider in enumerate(self._providers):
            try:
                payload = reads[index].result() if reads is not None else _call_provider(provider, request)
            except (_SelectorDeepeningStopped, selector_job.SelectorJobStopped):
                raise
            except _ConfigurationProviderBudgetExhausted as error:
                _configuration_diagnostic(request, provider=provider, stage="provider_resolution", outcome="incomplete", error=error)
                missing.add("provider")
                continue
            except Exception as error:  # noqa: BLE001 - one source may be unavailable while another is usable
                _configuration_diagnostic(request, provider=provider, stage="provider_resolution", outcome="failed", error=error)
                missing.add("provider")
                continue
            try:
                normalized_rows = _canonical_rows(payload.get("rows", payload.get("records", ())), scope=request.scope)
                rows = _merge_rows(rows, normalized_rows)
                provider_provenance = _provenance(payload.get("provenance", ()))
                provenance.extend(provider_provenance)
                missing.update(_missing_scopes(payload))
                provider_complete = bool(payload.get("complete")) and not _missing_scopes(payload)
            except Exception as error:
                _configuration_diagnostic(request, provider=provider, stage="provider_projection", outcome="failed", error=error)
                raise
            if provider_complete:
                complete = True
                completed_providers += 1
                has_more_coverage = index + 1 < len(self._providers) or (
                    request.scope == "years" and completed_providers < len(self._providers)
                )
                if on_progress is not None and provider_provenance and has_more_coverage and (
                    normalized_rows or request.scope == "years"
                ):
                    on_progress(CatalogResult(
                        rows=tuple(normalized_rows),
                        complete=False,
                        missing_scopes=(request.scope,),
                        provenance=tuple(provider_provenance),
                    ))
            else:
                _configuration_diagnostic(request, provider=provider, stage="provider_resolution", outcome="incomplete", row_count=len(normalized_rows))
        if request.scope in {"makes", "models", "configurations"} or any(
            getattr(getattr(provider, "deepening_control", None), "initial_selector_budget", False)
            for provider in self._providers
        ):
            complete = bool(self._providers) and completed_providers == len(self._providers)
            if not complete:
                missing.add(request.scope)
        if complete:
            missing.clear()

        result = CatalogResult(
            rows=tuple(rows),
            complete=complete,
            missing_scopes=tuple(sorted(missing)),
            provenance=tuple(_dedupe_provenance(provenance)),
        )
        if self._cache_writer is not None:
            self._cache_writer(result)
        return result


_HYDRATION_LOCK = RLock()
_HYDRATION_RESULTS: dict[str, tuple[float, dict[str, Any]]] = {}
# Incomplete, failed, or nondurable hydration results are only replayed briefly so a
# polling caller does not re-traverse providers on every request, while a
# transient source failure (rate limit, upstream outage) must never brick
# the scope for the lifetime of the process.
_HYDRATION_INCOMPLETE_TTL_SECONDS = 20.0


def _empty_selector_progress(result: Mapping[str, Any]) -> bool:
    """A healthy supplier returned no rows while the other supplier is incomplete."""
    return (not result.get("complete") and not result.get("rows") and bool(result.get("provenance"))
            and result.get("scope") in {"makes", "models", "configurations"})


def _configuration_completion_cached(result: Mapping[str, Any]) -> bool:
    coverage = result.get("coverage")
    return bool(result.get("complete")) and (
        result.get("status") == "cache_hit"
        or (isinstance(coverage, Mapping) and coverage.get("status") == "persisted")
    )


def _remember_configuration_result(key: str, result: dict[str, Any]) -> None:
    with _HYDRATION_LOCK:
        previous = _HYDRATION_RESULTS.get(key)
        if previous is None or _configuration_completion_cached(result) or not _configuration_completion_cached(previous[1]):
            _HYDRATION_RESULTS[key] = (time.monotonic(), deepcopy(result))


class _ArticleCatalogProgress:
    """Publish throttled, durable progress for one vehicle article catalog."""

    _MIN_PUBLISH_INTERVAL_SECONDS = 0.5
    _MIN_PROCESSED_DELTA = 100

    def __init__(self, request: Mapping[str, Any]):
        self.request = request
        self.last_published = 0.0
        self.last_published_processed = 0
        self.last_state: tuple[Any, ...] | None = None

    def publish(self, payload: Mapping[str, Any], *, force: bool = False) -> None:
        phase = str(payload.get("phase") or "starting").strip() or "starting"
        processed = max(0, int(payload.get("processed_units") or 0))
        total = max(0, int(payload.get("total_units") or 0))
        title = str(payload.get("current_title") or "").strip()
        article_id = str(payload.get("current_article_id") or "").strip()
        detail = str(payload.get("detail") or "").strip()
        state = (phase, processed, total, title, article_id, detail)
        now = time.monotonic()
        if not force and state == self.last_state:
            return
        if (
            not force
            and now - self.last_published < self._MIN_PUBLISH_INTERVAL_SECONDS
            and processed - self.last_published_processed < self._MIN_PROCESSED_DELTA
        ):
            return
        _update_article_catalog_progress(
            self.request,
            status="running",
            phase=phase,
            processed_units=processed,
            total_units=total,
            current_article_id=article_id,
            current_title=title,
            detail=detail,
        )
        self.last_published = now
        self.last_published_processed = processed
        self.last_state = state

    def start(self) -> None:
        year = str(self.request.get("year") or "selected year")
        make = str(self.request.get("make") or "selected make")
        model = str(self.request.get("model") or "selected model")
        self.publish(
            {
                "phase": "resolving",
                "detail": f"Preparing the full article list for {year} {make} {model}…",
            },
            force=True,
        )

    def complete(self, records: Iterable[Mapping[str, Any]]) -> None:
        rows = [record for record in records if isinstance(record, Mapping)]
        total = len(rows)
        last = rows[-1].get("article", {}) if rows else {}
        if not isinstance(last, Mapping):
            last = {}
        _update_article_catalog_progress(
            self.request,
            status="completed",
            phase="complete",
            processed_units=total,
            total_units=total,
            current_article_id=str(last.get("article_id") or ""),
            current_title=str(last.get("title") or ""),
            detail=f"Catalog ready — {total:,} articles indexed.",
        )

    def failed(self, detail: str) -> None:
        _update_article_catalog_progress(
            self.request,
            status="failed",
            phase="failed",
            processed_units=0,
            total_units=0,
            detail=detail,
        )


def ensure_catalog_hydration(serialized_request: str) -> dict[str, Any]:
    """Resolve one bounded catalog scope behind the internal HTTP boundary.

    The API supplies this route only after its durable read found a missing or
    incomplete scope. The idempotency key therefore represents the exact
    request scope and prevents repeated provider traversal while the worker
    process is alive. Tests and other callers can provide ``cache``; deployed
    workers use explicitly configured provider base URLs.
    """

    request = json.loads(serialized_request or "{}")
    if not isinstance(request, dict):
        raise ValueError("catalog hydration request must be an object")
    key = str(request.get("idempotency_key", "")).strip()
    if not key:
        raise ValueError("catalog hydration idempotency_key is required")
    scope = str(request.get("scope", "")).strip()
    if scope not in {"years", "makes", "models", "configurations", "articles", "article"}:
        raise ValueError("catalog hydration scope is invalid")

    if scope in {"articles", "article"}:
        return _ensure_lifecycle_catalog(request)

    with _HYDRATION_LOCK:
        previous = _HYDRATION_RESULTS.get(key)
        if previous is not None:
            cached_at, cached_result = previous
            complete = (_configuration_completion_cached(cached_result) if scope == "configurations"
                        else cached_result.get("complete"))
            ttl = _HYDRATION_INCOMPLETE_TTL_SECONDS
            if selector_job.local_connectors() and _empty_selector_progress(cached_result):
                ttl = selector_job.LOCAL_EMPTY_RETRY_SECONDS
            if complete or time.monotonic() - cached_at < ttl:
                return deepcopy(cached_result)

    cached = request.get("cache")
    if not isinstance(cached, Mapping):
        cached = {"complete": False, "missing_scopes": [scope], "rows": []}
    if _is_complete(cached):
        resolved = _result_from_payload(cached, cache_hit=True, scope=scope)
        result = {
            "status": "cache_hit",
            "hydration_key": key,
            "scope": scope,
            "complete": True,
            "missing_scopes": [],
            "rows": list(resolved.rows),
            "provenance": list(resolved.provenance),
        }
        with _HYDRATION_LOCK:
            _HYDRATION_RESULTS[key] = (time.monotonic(), deepcopy(result))
        return result

    if scope in {"years", "makes", "models"}:
        return _ensure_initial_selector(request, key)

    result = {
        "status": "accepted",
        "hydration_key": key,
        "scope": scope,
        "complete": False,
        "missing_scopes": [scope],
        "rows": [],
    }
    stage = "provider_configuration"
    resolved = None
    configuration_control = _ConfigurationHydrationControl()
    progress_rows = ()
    progress_persistence = None

    def persist_progress(progress: CatalogResult) -> None:
        nonlocal stage, progress_rows, progress_persistence
        stage = "row_persistence"
        configuration_control.remaining()
        persistence = _persist_resolved_catalog_rows(progress.rows, scope=scope, provenance=progress.provenance)
        if persistence.get("status") == "persisted":
            progress_rows, progress_persistence = progress.rows, persistence
        configuration_control.remaining()
        stage = "resolve"

    _configuration_budget_event(request, configuration_control, "started")
    try:
        providers = _configured_catalog_providers(deepening_control=configuration_control)
        if not providers:
            _configuration_diagnostic(request, stage="provider_configuration", outcome="unconfigured", row_count=0)
        else:
            stage = "request_validation"
            request_model = CatalogRequest(
                int(request.get("year", 2000)),
                str(request.get("make", "unknown")),
                str(request.get("model", "unknown")),
                str(request.get("region", "US")),
                request.get("engine"),
                request.get("trim"),
                scope,
            )
            service = CacheFirstCatalogService(
                cache_reader=lambda _request: cached,
                providers=providers,
            )
            stage = "resolve"
            resolved = service.resolve(
                request_model, on_progress=persist_progress,
                parallel=len(providers) == 2 and selector_job.local_connectors(),
            )
            configuration_control.remaining()
            stage = "row_persistence"
            persistence = progress_persistence
            if persistence is None or resolved.rows != progress_rows:
                persistence = _persist_resolved_catalog_rows(
                    resolved.rows, scope=scope, provenance=resolved.provenance,
                )
            stage = "coverage_persistence"
            configuration_control.remaining()
            coverage = {"status": "not_complete"}
            if not resolved.rows or persistence.get("status") == "persisted":
                coverage = _persist_hydration_scope(request, resolved)
            if not (isinstance(coverage, Mapping) and coverage.get("status") == "persisted"):
                _configuration_diagnostic(request, stage="coverage_persistence", outcome="not_persisted", row_count=len(resolved.rows))
            result = {
                "status": "cache_hit" if resolved.cache_hit else "hydrated",
                "hydration_key": key,
                "scope": scope,
                "complete": resolved.complete,
                "missing_scopes": list(resolved.missing_scopes),
                "rows": list(resolved.rows),
                "provenance": list(resolved.provenance),
                "persistence": persistence,
                "coverage": coverage,
            }
    except _ConfigurationHydrationStopped as error:
        _configuration_diagnostic(
            request, stage="provider_resolution" if stage == "resolve" else stage,
            outcome="incomplete", error=error,
            row_count=len(resolved.rows) if resolved is not None else -1,
        )
        _remember_configuration_result(key, result)
        raise
    except Exception as error:
        # Provider/projection failures already carry the bank-specific event.
        if stage != "resolve":
            _configuration_diagnostic(
                request, stage=stage, outcome="failed", error=error,
                row_count=len(resolved.rows) if resolved is not None else -1,
            )
        if stage != "request_validation":
            _remember_configuration_result(key, result)
        raise
    finally:
        _configuration_budget_event(request, configuration_control, "finished")
    _remember_configuration_result(key, result)
    return result


def _year_provider_key():
    from .source_connector_client import source_connector_registry

    providers = source_connector_registry()
    # Match retries from the same configured supplier endpoints without
    # retaining credentials or combining checkpoints from another roster.
    settings = sorted((key, client.base_url) for key, client in providers.items())
    return sha256(json.dumps(settings, separators=(",", ":")).encode()).hexdigest()


def _ensure_initial_selector(request, key):
    # Validate in the parent before acquiring admission or starting any process.
    scope = str(request["scope"]).strip()
    request = {**request, "scope": scope}
    model = CatalogRequest(int(request.get("year", 2000)), str(request.get("make", "unknown")),
                           "unknown", str(request.get("region", "US")), scope=scope)
    if len(model.make) > 256 or len(model.region) > 32:
        raise ValueError("catalog selector exceeds input limit")
    result = {"status": "deferred", "hydration_key": key, "scope": scope,
              "complete": False, "missing_scopes": [scope], "rows": [], "retry_after_seconds": 30}
    if not _configured_catalog_providers():
        result["status"] = "accepted"
        return result
    token = selector_job.ADMISSION.acquire(request)
    if token is None:
        result["stop_reason"] = "admission"
        retry_after_ms = selector_job.ADMISSION.retry_after_ms(request)
        if retry_after_ms is not None:
            result["admission_retry_after_ms"] = retry_after_ms
        return result
    provider_deadline = time.monotonic() + 20
    # Keep a write allowance for evidence the owned child returns on time.
    # The child still has the full provider deadline and cannot use this reserve.
    persistence_deadline = provider_deadline + 2
    complete = False
    stage = "resolve"
    try:
        year_provider_key = _year_provider_key() if scope == "years" else None

        def persist_progress(payload):
            # A verified provider can supply choices before the next dispatch.
            # Leave completion to the final result from all configured sources.
            try:
                progress = CatalogResult(
                    rows=tuple(_canonical_rows(payload["rows"], scope=scope)),
                    complete=False,
                    provenance=tuple(_provenance(payload["provenance"])),
                    missing_scopes=(scope,),
                )
                _persist_hydration_scope(
                    request, progress, deadline=persistence_deadline, progress=True, year_provider_key=year_provider_key,
                )
            except selector_job.SelectorJobStopped:
                return
            except Exception as error:
                _LOG.warning("catalog selector progress persistence failed scope=%s error_type=%s",
                             scope, type(error).__name__)

        normalized = {"scope": scope, "year": model.year, "make": model.make,
                      "region": model.region}
        payload = selector_job.run_owned(normalized, provider_deadline, on_progress=persist_progress)
        selector_job.SelectorJobControl(persistence_deadline).remaining()
        resolved = CatalogResult(rows=tuple(_canonical_rows(payload["rows"], scope=scope)),
                                 complete=payload["complete"],
                                 provenance=tuple(_provenance(payload["provenance"])),
                                 missing_scopes=tuple(payload["missing_scopes"]))
        stage = "coverage_persistence"
        # Initial selectors are sparse: makes/models rows live in the scoped
        # marker, never the full vehicle/S3 evidence persistence pipeline.
        if scope == "years" and not resolved.complete:
            # Verified progress is staged separately. Keep the legacy
            # manifest empty until every configured supplier has finished.
            coverage = {"status": "skipped_incomplete_years", "row_count": 0}
            persistence = dict(coverage)
        else:
            coverage = _persist_hydration_scope(
                request, resolved, deadline=persistence_deadline, year_provider_key=year_provider_key,
            )
            persistence = {"status": "selector_scope_only", "row_count": 0}
        selector_job.SelectorJobControl(persistence_deadline).remaining()
        complete = resolved.complete
        result.update(status="hydrated", complete=complete, missing_scopes=list(resolved.missing_scopes),
                      rows=list(resolved.rows), provenance=list(resolved.provenance), coverage=coverage,
                      persistence=persistence)
        if complete or scope != "years":
            result.pop("retry_after_seconds", None)
    except selector_job.SelectorJobStopped as error:
        result["stop_reason"] = error.reason
    except Exception as error:
        if not isinstance(error, ValueError):
            _LOG.error("catalog selector ensure failed scope=%s stage=%s error_type=%s",
                       scope, stage, type(error).__name__)
        raise
    finally:
        selector_job.ADMISSION.release(
            token, complete=complete, rate_limited=result.get("stop_reason") == "rate_limited",
            empty_progress=_empty_selector_progress(result),
        )
    with _HYDRATION_LOCK:
        _HYDRATION_RESULTS[key] = (time.monotonic(), deepcopy(result))
    return result


_DEEPEN_LOCK = RLock()
_DEEPEN_IN_FLIGHT: set[str] = set()
_DEEPEN_CONTROL: _SelectorDeepeningControl | None = None
# Keep the dispatch floor across successful, failed and canceled runs.
_DEEPEN_NEXT_DISPATCH = 0.0


class _SelectorDeepeningStopped(Exception):
    """End background traversal without treating its budget as source failure."""


class _ConfigurationHydrationStopped(_SelectorDeepeningStopped):
    """Local stop; never proof that a supplier failed or a scope is complete."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__("configuration hydration stopped: " + reason)


class _ConfigurationHydrationControl:
    """One per-ensure dispatch/body budget, independent of selector pacing.

    The separately armed runtime watchdog covers DNS/header opener stalls.
    """

    configuration_budget = True

    def __init__(self):
        self.cancelled = Event()
        self.started_at = time.monotonic()
        self.deadline = self.started_at + 20.0
        self.remaining_attempts = 12
        self._lock = RLock()
        self.attempt = uuid4().hex[:16]
        self.stop_reason = None

    def stop(self, reason):
        with self._lock:
            self.stop_reason = self.stop_reason or reason
            self.cancelled.set()
            raise _ConfigurationHydrationStopped(self.stop_reason)

    def remaining(self):
        if self.cancelled.is_set():
            self.stop("cancelled")
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            self.stop("elapsed")
        return seconds

    def before_request(self):
        with self._lock:
            remaining = self.remaining()
            if self.remaining_attempts <= 0:
                self.stop("request_limit")
            self.remaining_attempts -= 1
            return remaining


class _ConfigurationProviderBudgetExhausted(Exception):
    """One provider's share ended while the overall lookup can continue."""


class _ConfigurationProviderBudget:
    configuration_budget = True

    def __init__(self, control):
        self._control = control
        # Reserve half the shared time and attempts for the independent provider.
        self._deadline = (control.started_at + control.deadline) / 2
        self._remaining_attempts = control.remaining_attempts // 2

    def remaining(self):
        overall = self._control.remaining()
        provider = self._deadline - time.monotonic()
        if provider <= 0:
            raise _ConfigurationProviderBudgetExhausted()
        return min(overall, provider)

    def before_request(self):
        remaining = self.remaining()
        if self._remaining_attempts <= 0:
            raise _ConfigurationProviderBudgetExhausted()
        self._remaining_attempts -= 1
        return min(remaining, self._control.before_request())

    def stop(self, reason):
        self._control.stop(reason)


class _SelectorDeepeningControl:
    """Bound dispatch/body reads across providers; urllib headers use socket timeouts."""

    def __init__(self):
        self.cancelled = Event()
        self.deadline = time.monotonic() + 120.0
        self.remaining_attempts = 12

    def remaining(self) -> float:
        seconds = self.deadline - time.monotonic()
        if self.cancelled.is_set() or seconds <= 0:
            raise _SelectorDeepeningStopped()
        return seconds

    def before_request(self) -> float:
        global _DEEPEN_NEXT_DISPATCH

        if self.remaining_attempts <= 0:
            raise _SelectorDeepeningStopped()
        while True:
            remaining = self.remaining()
            with _DEEPEN_LOCK:
                delay = _DEEPEN_NEXT_DISPATCH - time.monotonic()
                if delay <= 0:
                    self.remaining_attempts -= 1
                    _DEEPEN_NEXT_DISPATCH = time.monotonic() + 6.0
                    return self.remaining()
            self.cancelled.wait(min(delay, remaining))


def cancel_selector_deepening() -> None:
    """Stop future background calls/writes; in-flight HTTP may finish first."""

    with _DEEPEN_LOCK:
        if _DEEPEN_CONTROL is not None:
            _DEEPEN_CONTROL.cancelled.set()


def _schedule_selector_deepening(
    request: Mapping[str, Any], scope: str, rows: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Persist full vehicle rows behind a sparse makes/models scope.

    Selector rows for makes and models lack the model/configuration fields
    the identity store requires, so a scoped read alone can never populate
    the API's selector tables. Walk the scope to configurations in a
    detached thread and persist each complete vehicle row as it lands.
    """

    global _DEEPEN_CONTROL

    year = int(request.get("year", 0))
    region = str(request.get("region") or "US").strip().upper()
    make = str(request.get("make", "")).strip()
    key = "|".join((scope, str(year), make.casefold(), region))
    with _DEEPEN_LOCK:
        if key in _DEEPEN_IN_FLIGHT:
            return {"status": "already_running", "key": key}
        if _DEEPEN_IN_FLIGHT:
            return {"status": "busy", "key": key}
        control = _SelectorDeepeningControl()
        _DEEPEN_IN_FLIGHT.add(key)
        _DEEPEN_CONTROL = control
    try:
        Thread(
            target=_deepen_selector_scope,
            args=(dict(request), scope, [dict(row) for row in rows], key, control),
            name=f"catalog-deepen-{key}",
            daemon=True,
        ).start()
    except BaseException:
        with _DEEPEN_LOCK:
            _DEEPEN_IN_FLIGHT.discard(key)
            _DEEPEN_CONTROL = None
        raise
    return {"status": "scheduled", "key": key}


def _deepen_selector_scope(
    request: Mapping[str, Any], scope: str, rows: list[dict[str, Any]], key: str,
    control: _SelectorDeepeningControl,
) -> None:
    global _DEEPEN_CONTROL

    try:
        control.remaining()
        providers = _configured_catalog_providers(deepening_control=control)
        if not providers:
            return
        service = CacheFirstCatalogService(
            cache_reader=lambda _request: {"complete": False, "missing_scopes": [], "rows": []},
            providers=providers,
        )
        year = int(request.get("year", 0))
        region = str(request.get("region") or "US")
        if scope == "makes":
            makes = sorted({str(row.get("make")) for row in rows if row.get("make")})
        else:
            makes = [str(request.get("make", "")).strip()]
        for make in makes:
            control.remaining()
            if not make:
                continue
            try:
                models_result = service.resolve(
                    CatalogRequest(year, make, "unknown", region, scope="models")
                )
            except _SelectorDeepeningStopped:
                raise
            except Exception:  # noqa: BLE001 - one make must not stop the walk
                continue
            models = sorted({str(row.get("model")) for row in models_result.rows if row.get("model")})
            for model in models:
                control.remaining()
                try:
                    configurations = service.resolve(
                        CatalogRequest(year, make, model, region, scope="configurations")
                    )
                except _SelectorDeepeningStopped:
                    raise
                except Exception:  # noqa: BLE001 - skip an unavailable model
                    continue
                if configurations.rows:
                    control.remaining()
                    try:
                        _persist_resolved_catalog_rows(
                            configurations.rows,
                            scope="configurations",
                            provenance=configurations.provenance,
                        )
                    except Exception as error:  # noqa: BLE001 - one model must not stop the walk
                        _configuration_diagnostic(
                            {"scope": "configurations", "year": year, "make": make, "model": model, "region": region},
                            stage="row_persistence", outcome="failed", error=error,
                            row_count=len(configurations.rows),
                        )
    except _SelectorDeepeningStopped:
        pass
    finally:
        with _DEEPEN_LOCK:
            _DEEPEN_IN_FLIGHT.discard(key)
            _DEEPEN_CONTROL = None


def _load_autoapitwo_article_detail(
    request: Mapping[str, Any], vehicle: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch one selected Banktwo article through the shared v1 contract."""

    from dataclasses import replace

    from .procedure_normalize import normalize_procedure_article
    from .procedure_images import localize_procedure_images
    from .source_adapters import adapt_source_resource
    from .source_bundle import normalize_source_bundle
    from .source_connector_client import source_connector_registry

    connector = source_connector_registry().get("banktwo")
    if connector is None:
        raise RuntimeError("Banktwo source connector is not configured")
    requested_source_id = str(request.get("source_article_id") or "").strip()
    source_vehicle_ref = _resolve_source_vehicle_ref(connector, request, vehicle)
    descriptor = _find_source_article(connector, source_vehicle_ref, request)
    resource_refs = [descriptor.get("resource_ref")]
    resource_refs.extend([descriptor.get("labor_resource_ref")])
    resource_refs.extend(descriptor.get("asset_resource_refs") or [])
    resources = []
    for resource_ref in resource_refs:
        if not resource_ref:
            continue
        resource = connector.read_resource(str(resource_ref)).to_source_resource()
        resources.append(resource)
    if not resources:
        raise RuntimeError("Banktwo article has no readable source resource")
    artifacts = [adapt_source_resource(resource) for resource in resources]
    bundle = normalize_source_bundle(
        artifacts,
        str(vehicle.get("region") or "US"),
        expected_vehicle=dict(vehicle),
    )
    if bundle.vehicle is None or not bundle.articles:
        raise RuntimeError("AutoAPItwo article did not normalize for the requested vehicle")
    normalized_articles = []
    for article in bundle.articles:
        normalized = normalize_procedure_article(article)
        requested_article_id = str(descriptor.get("_requested_article_id") or "").strip()
        if requested_article_id:
            # The caller's persisted lineage ID is authoritative when a v1
            # opaque reference resolves an older catalog entry.
            normalized["article_id"] = requested_article_id
        try:
            normalized = localize_procedure_images(normalized, vehicle=vehicle)
        except Exception:  # noqa: BLE001 - preserve readable text if object storage is unavailable
            pass
        normalized_articles.append(normalized)
    normalized_articles = tuple(normalized_articles)
    bundle = replace(bundle, articles=normalized_articles)
    if os.getenv("AUTODATA_SOURCE_PERSIST", "1") == "1":
        from .bundle_persistence import persist_source_bundle

        persist_source_bundle(bundle, artifacts, adapter_name="autoapitwo")
    evidence_by_id = {
        str(item["evidence_id"]): item
        for item in bundle.evidence
        if item.get("evidence_id")
    }
    records = []
    for article in bundle.articles:
        records.append(
            {
                "kind": "article",
                "vehicle_key": bundle.vehicle.get("vehicle_key"),
                "vehicle_identity": dict(bundle.vehicle),
                "article": dict(article),
                "evidence": (
                    [evidence_by_id[str(article["evidence_id"])] ]
                    if article.get("evidence_id")
                    and str(article["evidence_id"]) in evidence_by_id
                    else []
                ),
            }
        )
    return records, {
        "mode": "autoapitwo_article_detail",
        "content_source": "autoapitwo",
        "traversal": "selected_article_only",
        "vehicle_count": 1,
        "materialized_records": len(records),
        "index_read_count": len(descriptor.get("_catalog_request_ids", ())),
        "targeted_article_fetch_count": 1,
        "targeted_labor_fetch_count": int(bool(descriptor.get("labor_resource_ref"))),
    }


def _resolve_source_vehicle_ref(
    connector: Any, request: Mapping[str, Any], vehicle: Mapping[str, Any]
) -> str:
    """Resolve exactly one source vehicle without guessing among candidates."""

    supplied = str(request.get("source_vehicle_ref") or "").strip()
    if supplied:
        return supplied
    from .source_connector_client import SourceConnectorError

    selector: dict[str, Any] = {
        "year": int(vehicle.get("model_year", vehicle.get("year"))),
        "make": str(vehicle["make"]),
        "model": str(vehicle["model"]),
        "region": str(vehicle.get("region") or "US"),
    }
    configuration = " ".join(
        str(value).strip()
        for value in (vehicle.get("trim"), vehicle.get("engine"), vehicle.get("drivetrain"))
        if value not in (None, "")
    )
    if configuration:
        selector["configuration"] = configuration
    resolution = connector.resolve_vehicle(selector)
    candidates = resolution.body.get("candidates", ())
    if len(candidates) != 1:
        raise SourceConnectorError("AMBIGUOUS" if candidates else "NOT_FOUND")
    return str(candidates[0]["opaque_ref"])


def _source_article_pages(connector: Any, source_vehicle_ref: str) -> tuple[list[Any], list[dict[str, Any]]]:
    """Read article pages in source order, rejecting repeated or stalled cursors."""

    pages: list[Any] = []
    articles: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(1000):
        page = connector.list_articles(source_vehicle_ref, cursor)
        pages.append(page)
        articles.extend(dict(item) for item in page.body["articles"])
        if page.complete:
            return pages, articles
        cursor = page.next_cursor
        if cursor is None or cursor in seen:
            from .source_connector_client import SourceConnectorError

            raise SourceConnectorError("INVALID_UPSTREAM_RESPONSE")
        seen.add(cursor)
    from .source_connector_client import SourceConnectorError

    raise SourceConnectorError("INVALID_UPSTREAM_RESPONSE")


def _find_source_article(
    connector: Any, source_vehicle_ref: str, request: Mapping[str, Any]
) -> dict[str, Any]:
    """Select one list entry by its opaque ref or by a unique title search."""

    from .source_connector_client import SourceConnectorError

    requested_id = str(request.get("source_article_id") or request.get("article_id") or "").strip()
    title = str(request.get("title") or "").strip().casefold()
    pages: list[Any] = []
    articles: list[dict[str, Any]] = []
    if requested_id:
        pages, articles = _source_article_pages(connector, source_vehicle_ref)
        legacy_suffix = requested_id.rsplit(":", 1)[-1]
        matches = [
            item for item in articles
            if item["opaque_ref"] == requested_id
            or item["opaque_ref"] == legacy_suffix
            or item["opaque_ref"].endswith(f":{legacy_suffix}")
        ]
        if not matches and title:
            # A historical AutoData ID may refer to an old provider key. Use
            # the exact persisted title to map it to the new opaque ref.
            matches = _search_source_articles(connector, source_vehicle_ref, title)
    else:
        if not title:
            raise SourceConnectorError("INVALID_INPUT")
        matches = _search_source_articles(connector, source_vehicle_ref, str(request.get("title")))
    if len(matches) != 1:
        raise SourceConnectorError("AMBIGUOUS" if matches else "NOT_FOUND")
    selected = dict(matches[0])
    selected["_requested_article_id"] = requested_id
    selected["_catalog_request_ids"] = [page.request_id for page in pages]
    return selected


def _search_source_articles(connector: Any, source_vehicle_ref: str, query: str) -> list[dict[str, Any]]:
    """Search all v1 pages and keep exact title matches in returned order."""

    from .source_connector_client import SourceConnectorError

    normalized_title = query.strip().casefold()
    matches: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(1000):
        page = connector.search_articles(source_vehicle_ref, query, cursor)
        matches.extend(
            dict(item) for item in page.body["articles"]
            if str(item.get("title") or "").strip().casefold() == normalized_title
        )
        if page.complete:
            return matches
        cursor = page.next_cursor
        if cursor is None or cursor in seen:
            raise SourceConnectorError("INVALID_UPSTREAM_RESPONSE")
        seen.add(cursor)
    raise SourceConnectorError("INVALID_UPSTREAM_RESPONSE")

def _hydrate_article_catalog(request: Mapping[str, Any], key: str) -> dict[str, Any]:
    """Persist one vehicle's article index without fetching article bodies."""

    from .article_intake import VehicleTarget
    from .worker import _load_autoapi_job_catalog

    progress = _ArticleCatalogProgress(request)
    progress.start()
    primary_error = None
    progress.publish(
        {
            "phase": "source_autoapi",
            "detail": "Trying to retrieve the full article list from AutoAPI…",
        },
        force=True,
    )
    try:
        year = int(request["year"])
        make = str(request["make"]).strip()
        model = str(request["model"]).strip()
        region = str(request.get("region") or "US").strip()
        vehicle = {
            "model_year": year,
            "year": year,
            "make": make,
            "model": model,
            "region": region,
        }
        for field in ("trim", "engine", "drivetrain"):
            if request.get(field) not in (None, ""):
                vehicle[field] = request[field]
        target_engine = vehicle.get("engine")
        if isinstance(target_engine, str) and target_engine.strip():
            stripped_engine = target_engine.strip()
            try:
                float(stripped_engine)
            except ValueError:
                pass
            else:
                target_engine = f"{stripped_engine}L"
        target = VehicleTarget(
            make,
            model,
            year,
            region,
            vehicle.get("trim"),
            None,
            vehicle.get("drivetrain"),
            target_engine,
        )
        vehicle.update(target.as_dict())
        vehicle["model_year"] = year
        # An empty query is the important boundary: _load_autoapi_job_catalog
        # reads the index and persists list_only rows, but its selected-article
        # loop is entered only when a query selects one or more article IDs.
        records, metadata = _load_autoapi_job_catalog(vehicle, target, query="")
    except Exception as error:  # noqa: BLE001 - try the second source
        primary_error = error
    if primary_error is None and not records:
        primary_error = RuntimeError("primary article catalog was empty")

    if primary_error is not None:
        primary_detail = _source_failure_detail("AutoAPI", primary_error)
        progress.publish(
            {
                "phase": "source_autoapi_failed",
                "detail": f"{primary_detail} Trying to retrieve the full article list from AutoAPItwo…",
            },
            force=True,
        )
        progress.publish(
            {
                "phase": "source_autoapitwo",
                "detail": "Trying to retrieve the full article list from AutoAPItwo…",
            },
            force=True,
        )
        try:
            records, metadata = _invoke_autoapitwo_article_catalog_loader(
                request, vehicle, progress
            )
        except Exception as fallback_error:  # noqa: BLE001 - source failure is a retryable miss
            fallback_detail = _source_failure_detail("AutoAPItwo", fallback_error)
            progress.failed(f"{primary_detail} {fallback_detail}")
            return {
                "status": "source_unavailable",
                "hydration_key": key,
                "scope": "articles",
                "complete": False,
                "missing_scopes": ["articles"],
                "rows": [],
                "metadata": {
                    "reason": type(fallback_error).__name__,
                    "primary_source_reason": type(primary_error).__name__,
                    "detail": f"{primary_detail} {fallback_detail}",
                },
            }
    else:
        progress.publish(
            {
                "phase": "source_autoapi_complete",
                "processed_units": len(records),
                "total_units": len(records),
                "detail": f"AutoAPI returned {len(records):,} article records. Saving the catalog…",
            },
            force=True,
        )

    rows = [dict(record) for record in records if isinstance(record, Mapping)]
    if rows:
        progress.complete(rows)
    else:
        progress.failed("No articles were returned for this vehicle.")
    return {
        "status": "hydrated" if rows else "source_miss",
        "hydration_key": key,
        "scope": "articles",
        "complete": bool(rows),
        "missing_scopes": [] if rows else ["articles"],
        "rows": rows,
        "metadata": metadata if isinstance(metadata, Mapping) else {},
    }


def _invoke_autoapitwo_article_catalog_loader(
    request: Mapping[str, Any],
    vehicle: Mapping[str, Any],
    progress: _ArticleCatalogProgress,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Call the loader while keeping older provider test doubles compatible."""

    loader = _load_autoapitwo_article_catalog
    try:
        parameters = inspect.signature(loader).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_progress = "progress" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if accepts_progress:
        return loader(request, vehicle, progress=progress)
    return loader(request, vehicle)


def _load_autoapitwo_article_catalog(
    request: Mapping[str, Any],
    vehicle: Mapping[str, Any],
    *,
    progress: _ArticleCatalogProgress | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Persist a vehicle's Banktwo v1 article index without reading content."""

    from .source_adapters import SourceResource, adapt_source_resource
    from .source_bundle import normalize_source_bundle
    from .source_connector_client import source_connector_registry

    connector = source_connector_registry().get("banktwo")
    if connector is None:
        raise RuntimeError("Banktwo source connector is not configured")
    source_vehicle_ref = _resolve_source_vehicle_ref(connector, request, vehicle)
    pages, source_articles = _source_article_pages(connector, source_vehicle_ref)
    if not pages or not pages[-1].complete:
        raise RuntimeError("Banktwo article index is incomplete")
    provider_id = pages[0].persisted_provider
    source_revision = pages[0].source_revision
    source_locator = pages[0].source_locator or (
        f"{connector.base_url}/v1/vehicles/{quote(source_vehicle_ref, safe='')}/articles"
    )
    articles = [
        {
            "id": f"{provider_id}:{source_vehicle_ref}:{item['opaque_ref']}",
            "title": item["title"],
            "bucket": item.get("category"),
            "component": item.get("component"),
            "resource_ref": item.get("resource_ref"),
            "labor_resource_ref": item.get("labor_resource_ref"),
            "asset_resource_refs": item.get("asset_resource_refs", []),
        }
        for item in source_articles
    ]

    total_articles = len(articles)
    if progress is not None:
        progress.publish(
            {
                "phase": "normalizing",
                "processed_units": 0,
                "total_units": total_articles,
                "detail": f"Building catalog — 0/{total_articles:,} articles prepared…",
            },
            force=True,
        )

    records: list[dict[str, Any]] = []
    bundles: list[tuple[Any, list[Any]]] = []
    processed_articles = 0
    year = int(vehicle.get("model_year", vehicle.get("year")))
    source_engine = vehicle.get("engine_displacement_l", vehicle.get("engine"))
    source_engine_number = _engine_number(source_engine)
    if source_engine_number is not None:
        source_engine = f"{source_engine_number:.1f}L"
    payload = {
        "kind": "vehicle",
        "year": year,
        "make": str(vehicle["make"]),
        "model": str(vehicle["model"]),
        "region": str(vehicle.get("region") or "US"),
        "engine": source_engine,
        "articleDetails": articles,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    resource = SourceResource.from_bytes(
        source_locator,
        source_revision,
        raw,
        "application/json",
        locator=source_locator,
        metadata={
            "provider": provider_id,
            "source_provider": "banktwo",
            "vehicle_id": source_vehicle_ref,
            "request_ids": [page.request_id for page in pages],
            "page_locators": [page.source_locator for page in pages if page.source_locator],
        },
    )
    artifact = adapt_source_resource(resource)
    bundle = normalize_source_bundle(
        [artifact],
        str(vehicle.get("region") or "US"),
        expected_vehicle=dict(vehicle),
        preserve_article_order=True,
    )
    if bundle.vehicle is not None:
        evidence_by_id = {
            str(item["evidence_id"]): item
            for item in bundle.evidence
            if item.get("evidence_id")
        }
        for article in bundle.articles:
            processed_articles += 1
            records.append(
                {
                    "kind": "article",
                    "vehicle_key": bundle.vehicle.get("vehicle_key"),
                    "vehicle_identity": dict(bundle.vehicle),
                    "article": dict(article),
                    "evidence": (
                        [evidence_by_id[str(article["evidence_id"])] ]
                        if article.get("evidence_id")
                        and str(article["evidence_id"]) in evidence_by_id
                        else []
                    ),
                }
            )
            if progress is not None:
                progress.publish(
                    {
                        "phase": "normalizing",
                        "processed_units": processed_articles,
                        "total_units": total_articles,
                        "current_article_id": str(article.get("article_id") or ""),
                        "current_title": str(article.get("title") or "Untitled article"),
                        "detail": (
                            f"Building catalog — Processing article "
                            f"{processed_articles:,}/{total_articles:,} — "
                            f"{article.get('title') or 'Untitled article'}"
                        ),
                    }
                )
        bundles.append((bundle, [artifact]))

    if progress is not None:
        progress.publish(
            {
                "phase": "persisting",
                "processed_units": processed_articles,
                "total_units": total_articles,
                "detail": f"Saving {processed_articles:,} catalog articles…",
            },
            force=True,
        )
    if os.getenv("AUTODATA_SOURCE_PERSIST", "1") == "1":
        from .bundle_persistence import persist_source_bundle

        for bundle, artifacts in bundles:
            persist_source_bundle(bundle, artifacts, adapter_name="autoapitwo")
    return records, {
        "mode": "autoapitwo_article_index",
        "content_source": "autoapitwo",
        "traversal": "vehicle_article_index",
        "vehicle_count": int(bool(bundle.vehicle)),
        "materialized_records": len(records),
        "index_read_count": len(pages),
        "targeted_article_fetch_count": 0,
        "targeted_labor_fetch_count": 0,
    }


def _source_failure_detail(source: str, error: BaseException) -> str:
    """Convert provider failures into concise, actionable UI status text."""

    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and current not in chain and len(chain) < 8:
        chain.append(current)
        current = current.__cause__ or current.__context__
    status = next(
        (
            int(getattr(item, attribute))
            for item in chain
            for attribute in ("code", "status", "status_code")
            if str(getattr(item, attribute, "")).isdigit()
        ),
        None,
    )
    text = " ".join(
        str(getattr(item, "reason", "") or item).casefold()
        for item in chain
    ).replace("_", " ")
    if status == 429 or "rate limit" in text or "too many requests" in text:
        reason = "rate limited"
    elif status == 401 or "expired" in text or "authentication" in text or "unauthorized" in text:
        reason = "authentication expired or unauthorized"
    elif status == 403 or "forbidden" in text:
        reason = "forbidden"
    elif status in {408, 504} or "timed out" in text or "timeout" in text:
        reason = "server timed out"
    elif status is not None and status >= 500:
        reason = "source server unavailable"
    elif "redirect" in text:
        reason = "unexpected redirect"
    elif "ambiguous" in text:
        reason = "matched more than one source item"
    elif "no matching" in text or "did not resolve" in text or "no vehicle" in text:
        reason = "returned no matching vehicle"
    elif "empty" in text or "not found" in text or "no article" in text:
        reason = "returned no matching articles"
    elif "incomplete" in text and "article" in text:
        reason = "article index was incomplete"
    elif "source read failed" in text:
        reason = "source read failed"
    else:
        reason = "request failed"
    suffix = f" (HTTP {status})" if status is not None else ""
    return f"{source} failed — {reason}{suffix}."


def _update_article_catalog_progress(
    request: Mapping[str, Any],
    *,
    status: str,
    phase: str,
    processed_units: int,
    total_units: int,
    current_article_id: str = "",
    current_title: str = "",
    detail: str = "",
) -> None:
    """Best-effort progress write; source hydration must not fail on UI telemetry."""

    if os.getenv("AUTODATA_SOURCE_PERSIST", "1") != "1":
        return
    vehicle_id = str(request.get("vehicle_id") or "").strip()
    year = int(request.get("year", 0) or 0)
    make = str(request.get("make") or "").strip()
    model = str(request.get("model") or "").strip()
    region = str(request.get("region") or "US").strip().upper()
    scope_key = (
        f"articles:vehicle:{vehicle_id}"
        if vehicle_id
        else "|".join(("articles", str(year), make.casefold(), model.casefold(), region))
    )
    processed = max(0, int(processed_units))
    total = max(0, int(total_units))
    if status == "completed":
        percent = 100
    elif total:
        percent = min(99, max(0, round(processed * 100 / total)))
    else:
        percent = 0
    try:
        import psycopg
        from autodata_ingestion.bundle_persistence import _resolve_database_address

        host, port_text = _resolve_database_address().rsplit(":", 1)
        with psycopg.connect(
            host=host,
            port=int(port_text),
            dbname=os.getenv("AUTODATA_POSTGRES_DB", "autodata"),
            user=os.getenv("AUTODATA_POSTGRES_USER", "autodata"),
            password=os.getenv("AUTODATA_POSTGRES_PASSWORD", "local-dev-only"),
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO vehicle_catalog_hydration_scopes
                        (scope_key, scope, model_year, make, model, region, vehicle_id,
                         status, phase, processed_units, total_units,
                         current_article_id, current_title, progress_detail, progress_percent)
                    VALUES (%s, 'articles', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (scope_key) DO UPDATE SET
                        status = EXCLUDED.status,
                        phase = EXCLUDED.phase,
                        processed_units = EXCLUDED.processed_units,
                        total_units = EXCLUDED.total_units,
                        current_article_id = EXCLUDED.current_article_id,
                        current_title = EXCLUDED.current_title,
                        progress_detail = EXCLUDED.progress_detail,
                        progress_percent = EXCLUDED.progress_percent,
                        updated_at = now()
                    """,
                    (
                        scope_key,
                        year,
                        make,
                        model,
                        region,
                        vehicle_id,
                        status,
                        phase,
                        processed,
                        total,
                        current_article_id,
                        current_title,
                        detail,
                        percent,
                    ),
                )
            connection.commit()
    except Exception:
        return


def _engine_number(value: Any) -> float | None:
    matches = re.findall(r"\d+(?:\.\d+)?", str(value or ""))
    if not matches:
        return None
    decimal_matches = [match for match in matches if "." in match]
    return float(decimal_matches[-1] if decimal_matches else matches[0])


def _persist_resolved_catalog_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    scope: str,
    provenance: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Write provider-neutral selector rows through the canonical identity store."""

    if os.getenv("AUTODATA_SOURCE_PERSIST", "1") != "1":
        return {"status": "disabled", "row_count": 0}
    default_region = os.getenv("AUTODATA_SOURCE_REGION", "US").strip().upper() or "US"
    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        if scope == "configurations" and item.get("region") in (None, ""):
            item["region"] = default_region
        normalized_rows.append(item)
    persistable = [
        item
        for item in normalized_rows
        if all(item.get(key) not in (None, "") for key in ("year", "make", "model", "region"))
    ]
    if not persistable:
        return {"status": "no_persistable_rows", "row_count": 0}
    from .vehicle_selection_persistence import persist_vehicle_selection_list

    first = next(iter(provenance), {})
    source_uri = str(first.get("source_uri") or first.get("uri") or f"autodata://catalog/{scope}")
    source_version = str(first.get("source_version") or "catalog-hydration-v1")
    result = persist_vehicle_selection_list(
        persistable,
        source_uri=source_uri,
        source_version=source_version,
        region=str(persistable[0].get("region") or "US"),
        trusted_source_markets=scope == "configurations",
    )
    return {"status": "persisted", "row_count": len(persistable), **result}


def _owned_year_records(rows) -> list[dict[str, Any]]:
    records = {}
    for row in rows:
        year = row["year"]
        if type(year) is not int or not 1886 <= year <= 2100:
            raise ValueError("source year is outside the supported range")
        mappings = row.get("provider_mappings", ())
        if not mappings:
            raise ValueError("source year lacks page provenance")
        for mapping in mappings:
            if not all(mapping.get(name) for name in ("provider", "source_uri", "source_version")):
                raise ValueError("source year lacks page provenance")
            identity = (mapping["provider"], mapping["source_version"], year)
            records.setdefault(identity, {
                "provider": identity[0], "source_version": identity[1],
                "year": year, "source_uri": mapping["source_uri"],
                **({"page_number": mapping["page_number"]} if "page_number" in mapping else {}),
            })
    return list(records.values())


def _write_year_checkpoint(cursor, result, records, provider_key, jsonb):
    providers = {}
    observed_pages = set()
    for observation in result.provenance:
        provider = observation.get("provider")
        if not all(observation.get(name) for name in ("provider", "source_uri", "source_version")):
            raise ValueError("verified year coverage lacks provider provenance")
        suppliers = providers.setdefault(provider, {"records": [], "provenance": []})
        suppliers["provenance"].append(observation)
        metadata = observation.get("metadata")
        page_number = metadata.get("page_number") if isinstance(metadata, Mapping) else None
        observed_pages.add((provider, observation["source_version"], observation["source_uri"], page_number))
    if not providers or any(
        (record["provider"], record["source_version"], record["source_uri"], record.get("page_number")) not in observed_pages
        for record in records
    ):
        raise ValueError("verified year coverage lacks provider provenance")
    for record in records:
        providers[record["provider"]]["records"].append(record)
    status = "completed" if result.complete else "partial"
    checkpoint = {"provider_key": provider_key, "provider_years": providers}
    cursor.execute(
        """
        INSERT INTO vehicle_catalog_syncs
            (provider, source_version, traversal_version, status, checkpoint, row_count, completed_at)
        VALUES ('workshop', 'global-years', 'initial-selector-v1', %s, %s, %s,
                CASE WHEN %s = 'completed' THEN now() END)
        ON CONFLICT (provider, source_version, traversal_version) DO UPDATE SET
            status = EXCLUDED.status,
            (checkpoint, row_count) = (
                WITH merged AS (
                    SELECT CASE
                        WHEN EXCLUDED.status = 'completed'
                            OR vehicle_catalog_syncs.checkpoint->>'provider_key' IS DISTINCT FROM EXCLUDED.checkpoint->>'provider_key'
                            THEN EXCLUDED.checkpoint->'provider_years'
                        ELSE (vehicle_catalog_syncs.checkpoint->'provider_years') || (EXCLUDED.checkpoint->'provider_years')
                    END AS providers
                )
                SELECT jsonb_set(EXCLUDED.checkpoint, '{provider_years}', merged.providers),
                    (SELECT count(DISTINCT remembered.year)
                     FROM jsonb_each(merged.providers) AS supplier
                     CROSS JOIN LATERAL jsonb_to_recordset(supplier.value->'records') AS remembered(year integer))
                FROM merged
            ),
            completed_at = EXCLUDED.completed_at,
            updated_at = now()
        WHERE EXCLUDED.status = 'completed' OR vehicle_catalog_syncs.status <> 'completed'
            OR vehicle_catalog_syncs.checkpoint->>'provider_key' IS DISTINCT FROM EXCLUDED.checkpoint->>'provider_key'
        """, (status, jsonb(checkpoint), len({record["year"] for record in records}), status),
    )


def _persist_hydration_scope(
    request: Mapping[str, Any], result: CatalogResult, *, deadline: float | None = None,
    progress: bool = False, year_provider_key: str | None = None,
) -> dict[str, Any]:
    """Persist a durable completeness marker for a successful scoped read."""

    # Empty rows are allowed: a complete provider enumeration with no matching
    # cars still proves the scope was walked and must clear API hydrating.
    scope = str(request.get("scope", "")).strip()
    selector_scope = scope in {"makes", "models"}
    year_progress = scope == "years" and progress and year_provider_key is not None and deadline is not None
    if (not result.complete and not selector_scope and not year_progress) or os.getenv("AUTODATA_SOURCE_PERSIST", "1") != "1":
        return {"status": "not_complete"}
    from .catalog_sync import _conninfo
    from .source_connector_client import catalog_selector_slug

    year = int(request.get("year", 0))
    make = str(request.get("make", "")).strip()
    model = str(request.get("model", "")).strip()
    region = str(request.get("region", "US")).strip().upper()
    scope_key = "|".join((scope, str(year), make.casefold(), model.casefold(), region))
    import psycopg
    from psycopg.types.json import Jsonb

    conninfo = _conninfo()
    if deadline is not None:
        remaining = selector_job.SelectorJobControl(deadline).remaining()
        # Reserve connect/commit time; do not start a write at the deadline.
        if remaining < 2:
            raise selector_job.SelectorJobStopped("elapsed")
        milliseconds = min(1000, max(1, int((remaining - 1) * 1000)))
        conninfo.update(connect_timeout=1,
                        options=f"-c statement_timeout={milliseconds} -c lock_timeout=250")
    with psycopg.connect(**conninfo) as connection:
        with connection.cursor() as cursor:
            if deadline is not None:
                selector_job.SelectorJobControl(deadline - 1).remaining()
            if selector_scope:
                selector_rows = []
                for row in result.rows:
                    row_make = str(row.get("make") or "").strip()
                    row_model = str(row.get("model") or "").strip()
                    row_region = str(row.get("region") or region).strip().upper()
                    source_region = str(row.get("source_region") or "").strip().upper()
                    valid_make = row_make.casefold() == make.casefold() or (
                        bool(make) and bool(make_slug := catalog_selector_slug(make))
                        and catalog_selector_slug(row_make) == make_slug
                    )
                    if (
                        row.get("year") != year or not row_make or row_region != region
                        or (source_region and source_region != region)
                        or (scope == "models" and (not valid_make or not row_model))
                    ):
                        raise ValueError("source selector row does not match requested catalog scope")
                    item = {"year": year, "make": row_make}
                    if source_region:
                        item["source_region"] = source_region
                    if scope == "models":
                        item["model"] = row_model
                    selector_rows.append(item)
                cursor.execute(
                    """
                    INSERT INTO vehicle_catalog_hydration_scopes
                        (scope_key, scope, model_year, make, model, region, provenance,
                         selector_rows, completion_version)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (scope_key) DO UPDATE
                    SET provenance = (
                            SELECT COALESCE(jsonb_agg(DISTINCT item), '[]'::jsonb)
                            FROM (
                                SELECT item FROM jsonb_array_elements(EXCLUDED.provenance) AS current(item)
                                UNION ALL
                                SELECT item FROM jsonb_array_elements(vehicle_catalog_hydration_scopes.provenance) AS prior(item)
                                WHERE CASE WHEN prior.item->'metadata'->>'coverage_basis'=%s THEN NOT EXISTS (
                                    SELECT 1 FROM jsonb_array_elements(EXCLUDED.provenance) AS replacement(proof)
                                    WHERE replacement.proof->'metadata'->>'coverage_basis'=%s
                                ) ELSE EXCLUDED.completion_version=0 END
                            ) AS merged
                        ),
                        selector_rows = CASE WHEN EXCLUDED.completion_version = 1
                            THEN EXCLUDED.selector_rows
                            ELSE (SELECT COALESCE(jsonb_agg(DISTINCT item), '[]'::jsonb)
                                  FROM jsonb_array_elements(vehicle_catalog_hydration_scopes.selector_rows
                                       || EXCLUDED.selector_rows) AS merged(item)) END,
                        completion_version = EXCLUDED.completion_version,
                        updated_at = now()
                    WHERE NOT %s OR vehicle_catalog_hydration_scopes.completion_version = 0
                    """,
                    (scope_key, scope, year, make, model, region, Jsonb(list(result.provenance)),
                     Jsonb(selector_rows), 1 if result.complete else 0,
                     _BANKTWO_MAKE_COVERAGE, _BANKTWO_MAKE_COVERAGE, progress),
                )
                if scope == "makes" and region == "US" and cursor.rowcount > 0 and (selector_rows or result.complete):
                    # Share the API's committed-catalog listener. The key carries no rows.
                    cursor.execute("SELECT pg_notify('autodata_workshop_index', %s)", (f"makes:{year}:US",))
            else:
                if deadline is not None and scope == "years":
                    records = _owned_year_records(result.rows)
                    if year_provider_key is not None:
                        selector_job.SelectorJobControl(deadline - 1).remaining()
                        _write_year_checkpoint(cursor, result, records, year_provider_key, Jsonb)
                    if result.complete:
                        # Keep the legacy manifest in the same transaction as
                        # the true coverage record, even for an empty result.
                        years = sorted({record["year"] for record in records})
                        projection_hash = sha256(json.dumps(years, separators=(",", ":")).encode()).hexdigest()
                        selector_job.SelectorJobControl(deadline - 1).remaining()
                        cursor.execute(
                            """
                            INSERT INTO vehicle_catalog_years
                                (provider, source_version, year, source_uri, response_hash)
                            SELECT provider, source_version, year, source_uri, %s
                            FROM jsonb_to_recordset(%s) AS years(
                                provider text, source_version text, year integer, source_uri text)
                            ON CONFLICT (provider, source_version, year) DO UPDATE
                            SET source_uri = EXCLUDED.source_uri,
                                response_hash = EXCLUDED.response_hash,
                                fetched_at = now(), updated_at = now()
                            """, (projection_hash, Jsonb(records)),
                        )
                else:
                    cursor.execute(
                        """
                        INSERT INTO vehicle_catalog_hydration_scopes
                            (scope_key, scope, model_year, make, model, region, provenance, completion_version)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (scope_key) DO UPDATE
                        SET provenance = EXCLUDED.provenance,
                            completion_version = GREATEST(vehicle_catalog_hydration_scopes.completion_version, EXCLUDED.completion_version),
                            updated_at = now()
                        """,
                        (scope_key, scope, year, make, model, region, Jsonb(list(result.provenance)),
                         1 if scope == "configurations" else 0),
                    )
        if deadline is not None:
            selector_job.SelectorJobControl(deadline - 1).remaining()
        connection.commit()
    return {"status": "persisted", "scope_key": scope_key}


_BANKTWO_MAKE_COVERAGE = "banktwo_complete_make_labels_v1"
_UNLOOKED_BANKTWO_MAKE = object()


def _banktwo_make_provenance(pages, year, origin):
    from .source_connector_client import catalog_selector_slug

    if not pages or not pages[-1].complete or any(
        page.provider != "banktwo" or page.complete != (index == len(pages) - 1)
        for index, page in enumerate(pages)
    ):
        return []
    candidates = {}
    for page in pages:
        for item in page.body["items"]:
            label = item.get("make")
            if item.get("year") != year or not isinstance(label, str) or not (slug := catalog_selector_slug(label)):
                return []
            candidates.setdefault(slug, set()).add(label)
    last = pages[-1]
    return [{
        "provider": last.persisted_provider,
        "source_uri": last.source_locator or f"{origin}/v1/catalog/makes",
        "source_version": last.source_revision,
        "retrieved_at": last.fetched_at,
        "metadata": {
            "coverage_basis": _BANKTWO_MAKE_COVERAGE,
            "connector_origin": origin,
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "page_number": len(pages),
            "request_id": last.request_id,
            "exact_make_labels": {slug: next(iter(labels)) for slug, labels in candidates.items() if len(labels) == 1},
        },
    }]


def _stored_banktwo_make_label(request, origin):
    from .catalog_sync import _conninfo
    from .source_connector_client import catalog_selector_slug
    import psycopg

    slug = catalog_selector_slug(request.make)
    if not slug or os.getenv("AUTODATA_SOURCE_PERSIST", "1") != "1":
        return None
    try:
        conninfo = _conninfo()
        conninfo.update(connect_timeout=1, options="-c statement_timeout=300 -c default_transaction_read_only=on")
        with psycopg.connect(**conninfo) as connection:
            row = connection.execute("""
                SELECT proof->'metadata'->'exact_make_labels'->>(%s::text)
                FROM vehicle_catalog_hydration_scopes scope
                CROSS JOIN LATERAL jsonb_array_elements(scope.provenance) proof
                WHERE scope.model_year=%s AND scope.region=%s AND scope.scope IN ('makes','models')
                  AND proof->>'provider'='autoapitwo'
                  AND proof->'metadata'->>'coverage_basis'=%s
                  AND proof->'metadata'->>'connector_origin'=%s
                ORDER BY proof->'metadata'->>'verified_at' DESC NULLS LAST LIMIT 1
                """, (slug, request.year, request.region.strip().upper(), _BANKTWO_MAKE_COVERAGE, origin)).fetchone()
    except (OSError, ValueError, psycopg.Error):
        return None
    label = row[0] if row else None
    return label if isinstance(label, str) and catalog_selector_slug(label) == slug else None


def _banktwo_model_make_hint(request, origin):
    """Find a stored make spelling also observed at this supplier in a nearby year."""
    from .catalog_sync import _conninfo
    from .source_connector_client import catalog_selector_slug
    import psycopg

    slug = catalog_selector_slug(request.make)
    if not slug or os.getenv("AUTODATA_SOURCE_PERSIST", "1") != "1":
        return None
    region = request.region.strip().upper()
    try:
        conninfo = _conninfo()
        conninfo.update(connect_timeout=1, options="-c statement_timeout=300 -c default_transaction_read_only=on")
        with psycopg.connect(**conninfo) as connection:
            row = connection.execute("""
                WITH snapshot AS (
                    SELECT min(item->>'make') AS label
                    FROM vehicle_catalog_hydration_scopes scope
                    CROSS JOIN LATERAL jsonb_array_elements(scope.selector_rows) item
                    WHERE scope.scope='makes' AND scope.model_year=%s AND scope.region=%s
                      AND scope.completion_version=1
                      AND trim(both '-' from regexp_replace(lower(item->>'make'), '[^a-z0-9]+', '-', 'g'))=%s
                    HAVING count(DISTINCT item->>'make')=1
                )
                SELECT label FROM snapshot
                WHERE EXISTS (
                    SELECT 1 FROM vehicle_catalog_hydration_scopes scope
                    CROSS JOIN LATERAL jsonb_array_elements(scope.provenance) proof
                    WHERE scope.model_year BETWEEN %s AND %s AND scope.region=%s AND scope.scope IN ('makes','models')
                      AND proof->>'provider'='autoapitwo'
                      AND proof->'metadata'->>'coverage_basis'=%s
                      AND proof->'metadata'->>'connector_origin'=%s
                      AND proof->'metadata'->'exact_make_labels'->>(%s::text)=snapshot.label
                )
                """, (request.year, region, slug, request.year - 3, request.year + 3, region,
                      _BANKTWO_MAKE_COVERAGE, origin, slug)).fetchone()
    except (OSError, ValueError, psycopg.Error):
        return None
    label = row[0] if row else None
    return label if isinstance(label, str) and catalog_selector_slug(label) == slug else None


def _configured_catalog_providers(*, deepening_control: _SelectorDeepeningControl | _ConfigurationHydrationControl | None = None) -> tuple[Any, ...]:
    from .source_connector_client import source_connector_registry

    clients = tuple(source_connector_registry().values())
    if len(clients) == 2 and getattr(deepening_control, "configuration_budget", False):
        first, second = clients
        # Concurrent loopback reads get equal shares. Sequential reads can pass
        # the unused portion of the first supplier's budget to its peer.
        peer_budget = _ConfigurationProviderBudget(deepening_control) if selector_job.local_connectors() else deepening_control
        return (_SourceCatalogProvider(first, deepening_control=_ConfigurationProviderBudget(deepening_control)),
                _SourceCatalogProvider(second, deepening_control=peer_budget))
    return tuple(_SourceCatalogProvider(client, deepening_control=deepening_control) for client in clients)


def _resolve_initial_catalog(request, control, *, on_progress=None):
    providers = _configured_catalog_providers(deepening_control=control)
    if request.scope == "makes" and len(providers) > 1:
        # Leave one paced dispatch interval and three seconds for a peer response.
        first_deadline = control.deadline - control.dispatch_interval - 3
        if (request.region.strip().upper() == "US"
                and tuple(provider.client.provider for provider in providers) == ("bankone", "banktwo")):
            bankone, banktwo = providers
            if not _banktwo_only_catalog_year(request.year):
                return _resolve_paced_selectors(request, control, bankone, banktwo, first_deadline, on_progress)
            providers = (bankone, _read_preferred_makes(request, banktwo, first_deadline, on_progress))
        else:
            first, *peers = providers
            providers = (partial(first.resolve_catalog, provider_deadline=first_deadline), *peers)
    elif (on_progress is not None and request.scope == "models"
        and tuple(provider.client.provider for provider in providers) == ("bankone", "banktwo")):
        bankone, banktwo = providers
        if selector_job.local_connectors():
            first_deadline = control.deadline - control.dispatch_interval - 3
            return _resolve_paced_selectors(request, control, bankone, banktwo, first_deadline, on_progress)
        providers = (bankone, _read_preferred_models(request, banktwo, control, on_progress))
    return CacheFirstCatalogService(cache_reader=lambda _: None, providers=providers).resolve(
        request, on_progress=on_progress,
    )


def _resolve_paced_selectors(request, control, bankone, banktwo, first_deadline, on_progress):
    """Let the second supplier use the next paced slot while the first read is pending."""
    first_dispatch = control.share_dispatch()

    def read_first(request):
        try:
            return bankone.resolve_catalog(request, provider_deadline=first_deadline)
        finally:
            first_dispatch.set()

    def read_peer(request):
        if not first_dispatch.wait(control.remaining()):
            control.stop("elapsed")
        return banktwo.resolve_catalog(request)

    return CacheFirstCatalogService(
        cache_reader=lambda _: None, providers=(read_first, read_peer),
    ).resolve(request, on_progress=on_progress, parallel=True)


def _read_provider_pair(request, providers, on_progress):
    """Publish the first nonempty complete response while its peer is in flight."""
    with ThreadPoolExecutor(max_workers=2) as executor:
        reads = tuple(executor.submit(_call_provider, provider, request) for provider in providers)
        for read in as_completed(reads):
            error = read.exception()
            if isinstance(error, (selector_job.SelectorJobStopped, _SelectorDeepeningStopped)):
                raise error
            if error is not None or on_progress is None:
                continue
            payload = read.result()
            if _is_complete(payload) and payload.get("rows") and payload.get("provenance"):
                on_progress(CatalogResult(
                    rows=tuple(_canonical_rows(payload["rows"], scope=request.scope)),
                    complete=False,
                    missing_scopes=(request.scope,),
                    provenance=tuple(_provenance(payload["provenance"])),
                ))
                break
        return reads


def _banktwo_only_catalog_year(year: int) -> bool:
    """Use complete year coverage for the current roster to choose a first supplier."""
    from .catalog_sync import _conninfo
    import psycopg

    if os.getenv("AUTODATA_SOURCE_PERSIST", "1") != "1":
        return False
    try:
        conninfo = _conninfo()
        conninfo.update(connect_timeout=1, options="-c statement_timeout=300 -c default_transaction_read_only=on")
        with psycopg.connect(**conninfo) as connection:
            proof = connection.execute("""
                SELECT 1 FROM vehicle_catalog_syncs
                WHERE provider='workshop' AND source_version='global-years'
                  AND traversal_version='initial-selector-v1' AND status='completed' AND completed_at IS NOT NULL
                  AND checkpoint->>'provider_key'=%s
                  AND jsonb_typeof(checkpoint#>'{provider_years,autoapi,records}')='array'
                  AND jsonb_typeof(checkpoint#>'{provider_years,autoapi,provenance}')='array'
                  AND jsonb_typeof(checkpoint#>'{provider_years,autoapitwo,provenance}')='array'
                  AND checkpoint#>'{provider_years,autoapi,provenance}' <> '[]'::jsonb
                  AND checkpoint#>'{provider_years,autoapitwo,provenance}' <> '[]'::jsonb
                  AND NOT ((checkpoint#>'{provider_years,autoapi,records}') @>
                           jsonb_build_array(jsonb_build_object('year',%s::integer)))
                  AND (checkpoint#>'{provider_years,autoapitwo,records}') @>
                      jsonb_build_array(jsonb_build_object('year',%s::integer))
                """, (_year_provider_key(), year, year)).fetchone()
    except (OSError, ValueError, psycopg.Error):
        return False
    return proof is not None


def _read_preferred_makes(request, banktwo, deadline, on_progress):
    from .source_connector_client import SourceConnectorError

    try:
        payload = banktwo.resolve_catalog(request, provider_deadline=deadline)
    except (SourceConnectorError, ValueError):
        payload = {"rows": [], "complete": False, "missing_scopes": ["makes"]}
    if on_progress is not None and payload["complete"]:
        rows = _canonical_rows(payload["rows"], scope="makes")
        provenance = _provenance(payload["provenance"])
        if rows and provenance:
            on_progress(CatalogResult(
                rows=tuple(rows), complete=False, missing_scopes=("makes",),
                provenance=tuple(provenance),
            ))

    def return_resolved(_request):
        return payload

    return return_resolved


def _read_preferred_models(request, banktwo, control, on_progress):
    """Try the proved model route once before the normal supplier merge."""
    from .source_connector_client import SourceConnectorError

    label = _stored_banktwo_make_label(request, banktwo.client.base_url)
    if not label:
        return partial(banktwo.resolve_catalog, model_make=None)
    try:
        first_read = banktwo.client.catalog(
            "models", {"year": request.year, "make": label},
            timeout=min(2.0, control.remaining()), read_control=control, recover_labels=False,
        )
    except SourceConnectorError as error:
        if error.status == 429:
            control.stop("rate_limited")
        # Retry an indeterminate transport failure in the normal slot with the
        # remaining budget. Replay a definite HTTP failure without another call.
        first_read = None if error.status is None and error.retryable else error
    read = partial(banktwo.resolve_catalog, model_make=label, first_model_read=first_read)
    if first_read is not None and not isinstance(first_read, SourceConnectorError) and first_read.complete:
        payload = read(request)
        rows = _canonical_rows(payload["rows"], scope="models")
        provenance = _provenance(payload["provenance"])
        if rows and provenance:
            on_progress(CatalogResult(
                rows=tuple(rows), complete=False, missing_scopes=("models",),
                provenance=tuple(provenance),
            ))

        def return_resolved(_request):
            return payload

        return return_resolved
    return read


def _bankone_service_trim(item: Mapping[str, Any]) -> str | None:
    # Older catalogs also use source_label for descriptions. Only the exact
    # trim + engine pair identifies a service option before rows are merged.
    trim, engine = item.get("source_label"), item.get("engine")
    if not isinstance(trim, str) or trim != trim.strip() or not re.fullmatch(r"[A-Za-z0-9 ./()&+'-]{1,80}", trim):
        return None
    if not isinstance(engine, str) or item.get("configuration") != f"{trim} {engine}":
        return None
    if engine != "Electric" and not re.fullmatch(r"(?:0\.[1-9]|[1-9][0-9]*\.[0-9])L", engine):
        return None
    return _normalize_trim(trim)


class _SourceCatalogProvider:
    """Project contract rows into the existing canonical catalog shape."""

    def __init__(self, client: Any, *, deepening_control: _SelectorDeepeningControl | _ConfigurationHydrationControl | None = None):
        self.client = client
        self.deepening_control = deepening_control

    def resolve_catalog(
        self, request: CatalogRequest, *, model_make=_UNLOOKED_BANKTWO_MAKE, first_model_read=None,
        provider_deadline=None,
    ) -> Mapping[str, Any]:
        from .source_connector_client import SourceCatalogAbsence

        scope = request.scope if request.scope in {"years", "makes", "models", "configurations"} else "configurations"
        # `year` is a required CatalogRequest field, but years are an
        # unfiltered index and must not receive that synthetic placeholder.
        selector: dict[str, Any] = {}
        if scope != "years":
            selector["year"] = request.year
        if scope in {"models", "configurations"}:
            selector["make"] = request.make
        if scope == "configurations":
            selector["model"] = request.model
        owned_banktwo = (getattr(self.deepening_control, "initial_selector_budget", False)
                         and getattr(self.client, "provider", None) == "banktwo")
        make_pages = []
        prove_model_make = False
        if owned_banktwo and scope == "models":
            label = (_stored_banktwo_make_label(request, self.client.base_url)
                     if model_make is _UNLOOKED_BANKTWO_MAKE else model_make)
            if label:
                selector["make"] = label
            else:
                prove_model_make = True
        rows: list[dict[str, Any]] = []
        provenance: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        requested_region = request.region.strip().upper()
        for page_number in range(1, 1001):
            if self.deepening_control is None:
                page = self.client.catalog(scope, selector, cursor)
            else:
                from .source_connector_client import SourceConnectorError

                timeout = (self.deepening_control.remaining()
                           if getattr(self.deepening_control, "initial_selector_budget", False)
                           else self.deepening_control.before_request())
                if provider_deadline is not None:
                    timeout = min(timeout, provider_deadline - self.deepening_control.clock())
                    if timeout <= 0:
                        break
                try:
                    options = {}
                    if getattr(self.deepening_control, "initial_selector_budget", False):
                        options["read_control"] = self.deepening_control
                    if owned_banktwo and scope == "models":
                        options["on_make_pages"] = make_pages.extend
                        if first_model_read is not None:
                            options["first_model_read"] = first_model_read
                            first_model_read = None
                    if prove_model_make and cursor is None:
                        page, selector["make"] = self.client.catalog_models_with_make_proof(
                            request.year, request.make, read_control=self.deepening_control, on_make_pages=make_pages.extend,
                            make_hint=_banktwo_model_make_hint(request, self.client.base_url),
                            region=requested_region,
                        )
                    else:
                        page = self.client.catalog(
                            scope, selector, cursor, timeout=timeout,
                            before_additional_request=self.deepening_control.before_request,
                            **options,
                        )
                except SourceConnectorError as error:
                    if (getattr(self.deepening_control, "configuration_budget", False)
                            or getattr(self.deepening_control, "initial_selector_budget", False)):
                        if error.status == 429:
                            self.deepening_control.stop("rate_limited")
                        # Deadline body errors are wrapped by the connector;
                        # classify expired/cancelled work before supplier errors.
                        self.deepening_control.remaining()
                        if provider_deadline is not None and error.retryable:
                            break
                    if error.status == 429:
                        raise _SelectorDeepeningStopped() from error
                    raise
                self.deepening_control.remaining()
            if isinstance(page, SourceCatalogAbsence):
                if cursor is not None or rows:
                    raise ValueError("source parent absence contradicted prior child pages")
                return {
                    "rows": [], "complete": True, "missing_scopes": [],
                    "provenance": [{
                        "provider": parent.persisted_provider,
                        "source_uri": parent.source_locator or f"{self.client.base_url}/v1/catalog/{page.parent_scope}",
                        "source_version": parent.source_revision,
                        "retrieved_at": parent.fetched_at,
                        "metadata": {
                            "request_id": parent.request_id, "wire_provider": parent.provider,
                            "coverage_basis": "complete_parent_absence",
                            "requested_scope": page.requested_scope,
                            "requested_selector": dict(page.requested_selector),
                            "parent_scope": page.parent_scope,
                            "parent_selector": dict(page.parent_selector),
                            "missing_field": page.missing_field, "missing_value": page.missing_value,
                        },
                    } for parent in page.pages] + _banktwo_make_provenance(make_pages, request.year, self.client.base_url),
                }
            if owned_banktwo and scope == "makes":
                make_pages.append(page)
            source_uri = f"{self.client.base_url}/v1/catalog/{scope}"
            metadata = {"request_id": page.request_id, "wire_provider": page.provider}
            if scope == "years":
                metadata["page_number"] = page_number
                if cursor is not None:
                    source_uri += "?" + urlencode({"cursor": cursor})
            source_uri = page.source_locator or source_uri
            provenance.append({
                "provider": page.persisted_provider,
                "source_uri": source_uri,
                "source_version": page.source_revision,
                "retrieved_at": page.fetched_at,
                "metadata": metadata,
            })
            for item in page.body["items"]:
                if scope == "years":
                    year = item.get("year")
                    if type(year) is not int or not 1886 <= year <= 2100:
                        raise ValueError("source year is missing or outside the supported range")
                fields_by_scope = {
                    "years": ("year",),
                    "makes": ("year", "make"),
                    "models": ("year", "make", "model"),
                    "configurations": ("year", "make", "model", "engine", "drivetrain", "region"),
                }
                row = {
                    key: item[key]
                    for key in fields_by_scope[scope]
                    if key in item
                }
                if scope == "models" and not model_visible_in_market(item, requested_region):
                    continue
                if scope in {"makes", "models", "configurations"}:
                    # The requested region is a placement fallback. Preserve
                    # the supplier's independently reported market separately.
                    source_region = explicit_source_region(item.get("region"))
                    if source_region:
                        if scope == "makes" and source_region != requested_region:
                            continue
                        row["source_region"] = source_region
                if (scope == "configurations" and requested_region == "US" and
                        not row.get("source_region") and re.search(NON_US_MODEL_QUALIFIER, str(row.get("model", "")))):
                    # A requested region is only a placement fallback. A
                    # country-qualified row needs independent US evidence.
                    continue
                if scope == "configurations":
                    row.setdefault("region", item.get("region") or request.region)
                if scope == "configurations" and "configuration" in item:
                    row["engine_label"] = item["configuration"]
                    if page.provider == "bankone" and (trim := _bankone_service_trim(item)):
                        row["trim"] = trim
                row["provider_mappings"] = [{
                    "provider": page.persisted_provider,
                    "entity_type": "car",
                    "provider_id": item["opaque_ref"],
                    "provider_label": item["label"],
                }]
                if scope == "configurations" or getattr(self.deepening_control, "initial_selector_budget", False):
                    row["provider_mappings"][0].update(
                        source_uri=source_uri,
                        source_version=page.source_revision,
                    )
                    if scope == "configurations" and row.get("source_region"):
                        row["provider_mappings"][0].update(source_provider=page.provider, source_region=row["source_region"])
                    if scope == "years":
                        row["provider_mappings"][0]["page_number"] = page_number
                rows.append(row)
            if page.complete:
                # Completeness belongs to the requested selector scope. Sparse
                # scope rows remain available to selectors; full-vehicle
                # persistence performs its own field check.
                return {"rows": rows, "complete": True,
                        "provenance": provenance + _banktwo_make_provenance(make_pages, request.year, self.client.base_url),
                        "missing_scopes": []}
            cursor = page.next_cursor
            if cursor is None or cursor in seen:
                raise ValueError("source catalog pagination did not advance")
            seen.add(cursor)
        else:
            raise ValueError("source catalog exceeded pagination limit")
        return {"rows": rows, "complete": False, "provenance": provenance, "missing_scopes": [scope]}


def _call_provider(provider: Any, request: CatalogRequest) -> Mapping[str, Any]:
    if request.scope == "articles":
        if callable(provider):
            result = provider(request)
        elif hasattr(provider, "resolve_catalog"):
            result = provider.resolve_catalog(request)
        elif hasattr(provider, "fetch_article_catalog"):
            result = _call_with_optional_request(provider.fetch_article_catalog, request)
        else:
            raise TypeError(
                "article catalog provider must expose a list-only article catalog method"
            )
    elif callable(provider):
        result = provider(request)
    elif hasattr(provider, "resolve_catalog"):
        result = provider.resolve_catalog(request)
    elif request.scope in {"makes", "models", "configurations"} and hasattr(provider, "fetch_catalog_scope"):
        result = provider.fetch_catalog_scope(request)
    elif hasattr(provider, "fetch_catalog_snapshot"):
        result = _call_with_optional_request(provider.fetch_catalog_snapshot, request)
    elif hasattr(provider, "fetch_catalog"):
        result = _call_with_optional_request(provider.fetch_catalog, request)
    else:
        raise TypeError("catalog provider must be callable or expose a catalog method")
    if hasattr(result, "to_provider_response"):
        result = result.to_provider_response()
    if not isinstance(result, Mapping):
        raise TypeError("catalog provider must return a mapping")
    return result


def _call_with_optional_request(method: Callable[..., Any], request: CatalogRequest) -> Any:
    parameters = inspect.signature(method).parameters
    return method() if not parameters else method(request)


def _is_complete(payload: Mapping[str, Any] | None) -> bool:
    return isinstance(payload, Mapping) and payload.get("complete") is True and not _missing_scopes(payload)


def _result_from_payload(
    payload: Mapping[str, Any], *, cache_hit: bool, scope: str = "configurations"
) -> CatalogResult:
    rows = tuple(_canonical_rows(payload.get("rows", payload.get("records", ())), scope=scope))
    return CatalogResult(
        rows=rows,
        complete=True,
        provenance=tuple(_dedupe_provenance(_provenance(payload.get("provenance", ())))),
        cache_hit=cache_hit,
    )


def _canonical_rows(values: Any, *, scope: str = "configurations") -> list[dict[str, Any]]:
    if isinstance(values, Mapping):
        values = values.get("rows", values.get("records", ()))
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes, Mapping)):
        return []
    rows: list[dict[str, Any]] = []
    for value in values:
        if not isinstance(value, Mapping):
            continue
        row = {
            key: value[key]
            for key in (
                "year", "make", "model", "region", "source_region", "engine", "engine_label",
                "engine_variant", "trim", "body_style", "drivetrain", "provider_mappings",
            )
            if value.get(key) not in (None, "")
        }
        required = {
            "years": {"year"},
            "makes": {"year", "make"},
            "models": {"year", "make", "model"},
            "configurations": {"year", "make", "model", "region"},
        }.get(scope, {"year", "make", "model", "region"})
        if not required.issubset(row):
            continue
        row["catalog_id"] = canonical_catalog_id(row)
        rows.append(row)
    return _merge_rows([], rows)


def _merge_rows(existing: list[dict[str, Any]], additions: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = [dict(row) for row in existing]
    by_id = {row["catalog_id"]: row for row in result if row.get("catalog_id")}
    for addition in additions:
        row = dict(addition)
        row["catalog_id"] = canonical_catalog_id(row)
        current = by_id.get(row["catalog_id"])
        if current is None:
            by_id[row["catalog_id"]] = row
            result.append(row)
        else:
            incoming = {key: value for key, value in row.items() if value not in (None, "")}
            if "provider_mappings" in incoming:
                incoming["provider_mappings"] = _merge_provider_mappings(
                    current.get("provider_mappings", ()), incoming["provider_mappings"]
                )
            current.update(incoming)
    return result


def _merge_provider_mappings(existing: Any, additions: Any) -> list[dict[str, Any]]:
    """Keep distinct source identities when providers share a canonical row."""

    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for value in (*_mapping_sequence(existing), *_mapping_sequence(additions)):
        if not isinstance(value, Mapping):
            continue
        mapping = dict(value)
        key = (
            str(mapping.get("provider", "")),
            str(mapping.get("entity_type", "")),
            str(mapping.get("provider_id", "")),
        )
        existing_mapping = by_key.get(key)
        # An early page may have placed a row in the requested market before
        # a later observation of the same source ID declared its own market.
        if existing_mapping is None or (mapping.get("source_region") and not existing_mapping.get("source_region")):
            by_key[key] = mapping
    return list(by_key.values())


def _mapping_sequence(value: Any) -> tuple[Any, ...]:
    if isinstance(value, Mapping):
        return (value,)
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        return tuple(value)
    return ()


def _missing_scopes(payload: Mapping[str, Any] | None) -> tuple[str, ...]:
    if not isinstance(payload, Mapping):
        return ()
    values = payload.get("missing_scopes", ())
    if isinstance(values, str):
        values = (values,)
    if not isinstance(values, Iterable):
        return ()
    return tuple(sorted({str(value).strip() for value in values if str(value).strip()}))


def _provenance(values: Any) -> list[dict[str, Any]]:
    if isinstance(values, Mapping):
        values = (values,)
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes)):
        return []
    result = []
    for value in values:
        if isinstance(value, Mapping):
            result.append({key: value[key] for key in ("provider", "source_uri", "uri", "source_version", "content_sha256", "hash", "retrieved_at", "metadata") if key in value})
    return result


def _dedupe_provenance(values: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = []
    seen = set()
    for value in values:
        key = (value.get("provider"), value.get("source_uri", value.get("uri")), value.get("content_sha256", value.get("hash")))
        metadata = value.get("metadata")
        if isinstance(metadata, Mapping) and type(metadata.get("page_number")) is int:
            key += (value.get("source_version"), metadata["page_number"])
        if key not in seen:
            seen.add(key)
            result.append(dict(value))
    return result


def _canonical_value(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    return value


__all__ = [
    "CatalogRequest",
    "CatalogResult",
    "CacheFirstCatalogService",
    "canonical_catalog_id",
    "ensure_catalog_hydration",
    "cancel_selector_deepening",
]


class LifecycleAcknowledgement(dict):
    def __init__(self,value,*,http_status):
        super().__init__(value);self.http_status=http_status


class LifecycleIdentityReview(ValueError):
    http_status=409
    def __init__(self):super().__init__("ARTICLE_BINDING_REVIEW_REQUIRED")


class LifecycleSchedulingUnavailable(RuntimeError):
    http_status=503


class _SchedulingBudget:
    """One total SQL budget; expiration removes authority to commit."""
    def __init__(self):
        import threading,time
        # Reserve response/rollback overhead inside the two-second HTTP budget.
        self.deadline=time.monotonic()+1.8
        self.expired=threading.Event()
        self.lock=threading.Lock()
        self.connections=set()

    def remaining(self):
        import time
        seconds=self.deadline-time.monotonic()
        if self.expired.is_set() or seconds<=0:
            raise LifecycleSchedulingUnavailable("ARTICLE_SCHEDULING_UNAVAILABLE")
        return seconds

    def register(self,conn):
        with self.lock:self.connections.add(conn)

    def unregister(self,conn):
        with self.lock:self.connections.discard(conn)

    def abort(self):
        from threading import Thread
        self.expired.set()
        with self.lock:connections=tuple(self.connections)
        def cancel(conn):
            try:
                safe=getattr(conn,"cancel_safe",None)
                if safe is not None:safe(timeout=.1)
                else:conn.cancel()
            except Exception:pass
        for conn in connections:Thread(target=cancel,args=(conn,),daemon=True).start()

    def apply(self,cur):
        milliseconds=max(1,int((self.remaining()-.02)*1000))
        # PostgreSQL 17 enforces this deadline even while the client is idle
        # immediately before COMMIT. Cancellation alone is not sticky there:
        # a paused client could otherwise commit after its HTTP caller timed out.
        cur.execute("""SELECT set_config('statement_timeout',%s,true),
                    set_config('lock_timeout',%s,true),
                    set_config('transaction_timeout',%s,true),
                    set_config('idle_in_transaction_session_timeout',%s,true)""",
                    (str(milliseconds),)*4)
        self.remaining()


class _SchedulingCursor:
    def __init__(self,cur,budget):self.cur=cur;self.budget=budget
    def __enter__(self):self.cur.__enter__();return self
    def __exit__(self,*args):return self.cur.__exit__(*args)
    def execute(self,*args,**kwargs):
        self.budget.apply(self.cur)
        self.cur.execute(*args,**kwargs)
        self.budget.remaining()
        return self
    def fetchone(self):self.budget.remaining();return self.cur.fetchone()
    def fetchall(self):self.budget.remaining();return self.cur.fetchall()
    def __getattr__(self,name):return getattr(self.cur,name)


class _SchedulingConnection:
    def __init__(self,conn,budget):
        self.conn=conn;self.budget=budget;budget.register(conn)
    def __enter__(self):
        try:
            self.budget.remaining();self.conn.__enter__();return self
        except BaseException:
            self.conn.close();self.budget.unregister(self.conn);raise
    def __exit__(self,kind,error,tb):
        import sys
        try:
            if kind is None:
                try:
                    # Refresh the remaining server timeout immediately before
                    # commit. Expired background work must roll back instead.
                    with self.conn.cursor() as cur:self.budget.apply(cur)
                except BaseException:
                    self.conn.__exit__(*sys.exc_info());raise
            return self.conn.__exit__(kind,error,tb)
        finally:self.budget.unregister(self.conn)
    def cursor(self,*args,**kwargs):return _SchedulingCursor(self.conn.cursor(*args,**kwargs),self.budget)
    def execute(self,*args,**kwargs):return self.cursor().execute(*args,**kwargs)
    def __getattr__(self,name):return getattr(self.conn,name)


class _SchedulingRepository:
    def __init__(self,repo,budget):self.repo=repo;self.budget=budget
    def connect(self):
        self.budget.remaining()
        conn=self.repo.connect()
        try:self.budget.remaining()
        except BaseException:conn.close();raise
        return _SchedulingConnection(conn,self.budget)


def _ensure_lifecycle_catalog(request,*,repo=None):
    from concurrent.futures import ThreadPoolExecutor,TimeoutError
    from .worker import ArticleRepository
    budget=_SchedulingBudget()
    executor=ThreadPoolExecutor(max_workers=1)
    future=executor.submit(_ensure_lifecycle_catalog_with_budget,request,repo=_SchedulingRepository(repo or ArticleRepository(),budget))
    try:
        result=future.result(timeout=budget.remaining())
        budget.remaining()
        return result
    except TimeoutError:
        budget.abort()
        raise LifecycleSchedulingUnavailable("ARTICLE_SCHEDULING_UNAVAILABLE") from None
    finally:executor.shutdown(wait=False,cancel_futures=True)


def _ensure_lifecycle_catalog_with_budget(request,*,repo=None):
    """Only durable SQL scheduling: no source, asset, model or process cache IO."""
    from uuid import UUID
    from psycopg.rows import dict_row
    from .source_job_persistence import ensure_article_job
    from .catalog_coverage import ensure_article_catalog_jobs
    from .worker import ArticleRepository
    repo=repo or ArticleRepository()
    try:
        requested_scope=UUID(str(request.get("vehicle_id")))
    except (ValueError,TypeError):raise LifecycleIdentityReview() from None
    try:
        with repo.connect() as conn,conn.cursor(row_factory=dict_row) as cur:
            config=cur.execute("SELECT vehicle_id,vehicle_configuration_id FROM vehicle_configurations WHERE vehicle_configuration_id=%s",(requested_scope,)).fetchone()
            vehicle=config["vehicle_id"] if config else requested_scope
            configuration=config["vehicle_configuration_id"] if config else None
            if request.get("vehicle_configuration_id"):
                supplied=UUID(str(request["vehicle_configuration_id"]))
                if config and supplied!=configuration:raise LifecycleIdentityReview()
                proof=cur.execute("SELECT vehicle_configuration_id FROM vehicle_configurations WHERE vehicle_id=%s AND vehicle_configuration_id=%s",(vehicle,supplied)).fetchone()
                if not proof:raise LifecycleIdentityReview()
                configuration=supplied
            if request["scope"]=="article":
                try:requested_article=UUID(str(request.get("canonical_article_id") or request.get("article_id")))
                except (ValueError,TypeError):raise LifecycleIdentityReview() from None
                article=cur.execute("""SELECT a.* FROM canonical_articles a WHERE a.canonical_article_id=%s
                    OR a.canonical_article_id=(SELECT canonical_article_id FROM canonical_article_aliases WHERE catalog_article_id=%s)""",(requested_article,requested_article)).fetchall()
                if len(article)!=1 or article[0]["vehicle_id"]!=vehicle or article[0]["vehicle_configuration_id"]!=configuration:
                    raise LifecycleIdentityReview()
                article=article[0]
                # Supplied opaque bindings can only narrow a proven identity.
                for wire,column in (("provider","provider_slug"),("source_vehicle_ref","source_vehicle_ref"),("source_article_ref","source_article_ref")):
                    if wire in request and request[wire]!=article[column]:raise LifecycleIdentityReview()
        if request["scope"]=="articles":
            results=ensure_article_catalog_jobs(repo,vehicle_id=vehicle,vehicle_configuration_id=configuration)
            rows=[_ensure_wire(item) for item in results]
            active=any(r.state in {"pending","processing"} or (r.state=="failed" and r.retry_after_seconds is not None) for r in results)
            complete=bool(results) and all(r.state=="completed" for r in results)
            state="queued" if active else "completed" if complete else "needs_review" if any(r.state=="needs_review" for r in results) else "failed"
            return LifecycleAcknowledgement({"jobs":rows,"state":state},http_status=202 if active else 200 if complete else 409)
        result=ensure_article_job(repo,article["canonical_article_id"],normalization_version=article["target_normalization_version"],rewrite_profile_version=article["target_rewrite_profile_version"])
        wire=_ensure_wire(result)
        if result.state=="processing":
            from .article_lifecycle_store import load_article_state
            wire["state"]=load_article_state(repo,result.canonical_article_id)["processing_state"]
        status=409 if result.state in {"needs_review","dead_letter"} else (200 if result.source_revision_id or result.published_revision_id or result.state=="completed" else 202)
        return LifecycleAcknowledgement(wire,http_status=status)
    except LifecycleIdentityReview:raise
    except (KeyError,ValueError):raise LifecycleIdentityReview() from None
    except Exception:raise LifecycleSchedulingUnavailable("ARTICLE_SCHEDULING_UNAVAILABLE") from None


def _ensure_wire(result):
    return {"job_id":str(result.job_id),"state":{"pending":"queued","dead_letter":"failed"}.get(result.state,result.state),
        "canonical_article_id":str(result.canonical_article_id) if result.canonical_article_id else None,
        "source_revision_id":str(result.source_revision_id) if result.source_revision_id else None,
        "retry_after_seconds":result.retry_after_seconds if result.retry_after_seconds is not None else (1 if result.state in {"pending","processing"} else None)}
