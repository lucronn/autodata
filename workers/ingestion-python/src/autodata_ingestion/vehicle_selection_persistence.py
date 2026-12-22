"""Durable persistence for vehicle selector source lists."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from dataclasses import replace
from typing import Any, Iterable, Mapping

from .bundle_persistence import (
    _persist_artifact_rows,
    _persist_extraction_evidence,
    _persist_snapshots,
    _resolve_database_address,
    _stable_uuid,
    store_source_artifacts,
)
from .source_adapters import SourceArtifact, SourceResource, adapt_source_resource
from .source_bundle import SourceBundle
from .vehicle_identity import canonicalize_vehicle_observation, persisted_vehicle_key, vehicle_configuration_key
from .vehicle_identity_persistence import persist_vehicle_identity_resolution


def persist_vehicle_selection_list(
    values: Iterable[Mapping[str, Any] | str],
    *,
    source_uri: str = "input://vehicle-list",
    source_version: str = "vehicle-list-v1",
    region: str | None = None,
    address: str | None = None,
    trusted_source_markets: bool = False,
) -> dict[str, Any]:
    """Persist a vehicle list as source evidence and identity graph facts.

    The list itself is an immutable source snapshot. Each row becomes a
    separately addressable evidence record and identity observation, so a
    later richer row can add a configuration under the same base vehicle
    without creating a duplicate family. Persistence is intentionally
    explicit; callers must opt into it because source storage requires the
    configured object-store and database credentials.
    """

    raw_values = list(values)
    if not raw_values:
        raise ValueError("vehicle selection list cannot be empty")
    payload = json.dumps(raw_values, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    resource = SourceResource.from_bytes(
        source_uri,
        source_version,
        payload,
        "application/json",
        metadata={"source_kind": "vehicle_selection_list"},
    )
    artifact = adapt_source_resource(resource)
    artifacts: list[SourceArtifact] = [artifact]
    store_source_artifacts(artifacts)

    import psycopg
    from psycopg.types.json import Jsonb

    resolved_address = _resolve_database_address(address)
    host, separator, port = resolved_address.rpartition(":")
    if not separator:
        host, port = address, "5432"
    conninfo = {
        "host": host,
        "port": int(port),
        "dbname": os.getenv("AUTODATA_POSTGRES_DB", "autodata"),
        "user": os.getenv("AUTODATA_POSTGRES_USER", "autodata"),
        "password": os.getenv("AUTODATA_POSTGRES_PASSWORD", "local-dev-only"),
    }
    now = datetime.now(UTC).replace(microsecond=0)
    source_region = str(region).strip().upper() if region is not None else None
    observations = []
    evidence_items = []
    for index, raw_value in enumerate(raw_values):
        canonical_input = _with_default_region(raw_value, source_region)
        observation = canonicalize_vehicle_observation(canonical_input)
        if observation.region is None and source_region is not None:
            observation = replace(observation, region=source_region)
        if observation.region is None:
            raise ValueError(
                f"vehicle selection row {index} requires region or a default region"
            )
        evidence_items.append(
            {
                "evidence_id": _stable_uuid(
                    f"vehicle-list-evidence:{resource.content_sha256}:{index}"
                ),
                "content_sha256": resource.content_sha256,
                "locator": f"vehicle-list[{index}]",
                "extracted_text": json.dumps(
                    observation.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                "confidence": 1.0,
                "reviewer_state": "pending",
            }
        )
        observations.append((raw_value, observation, evidence_items[-1]))

    bundle = SourceBundle(
        status="ready",
        vehicle=None,
        specifications=(),
        models=(),
        powertrains=(),
        parts=(),
        articles=(),
        documents=(),
        diagrams=(),
        evidence=tuple(evidence_items),
        quarantined=(),
        conflicts=(),
    )
    with psycopg.connect(**conninfo) as connection:
        with connection.cursor() as cursor:
            snapshot_ids = _persist_snapshots(
                cursor, artifacts, "vehicle-list", now, Jsonb
            )
            _persist_artifact_rows(cursor, artifacts, snapshot_ids, bundle, now, Jsonb)
            _persist_extraction_evidence(
                cursor,
                artifacts,
                snapshot_ids,
                {item["evidence_id"]: item for item in evidence_items},
                bundle.status,
                now,
            )
            if trusted_source_markets:
                _restore_verified_engine_trims(cursor, observations)
            results = []
            snapshot_id = snapshot_ids[resource.content_sha256]
            for raw_value, observation, evidence in observations:
                result = persist_vehicle_identity_resolution(
                    cursor,
                    observation,
                    source_snapshot_id=snapshot_id,
                    extraction_evidence_id=evidence["evidence_id"],
                    source_locator=evidence["locator"],
                    evidence_locator=evidence["locator"],
                    evidence_confidence=evidence["confidence"],
                    reviewer_state=evidence["reviewer_state"],
                    source_watermark=source_version,
                    raw_observation=raw_value,
                    engine_variant_market_verified=(
                        trusted_source_markets
                        and observation.engine_variant is not None
                        and _connector_declared_market(raw_value, observation.region)
                    ),
                    jsonb=Jsonb,
                )
                results.append(
                    {
                        "vehicle_id": result.vehicle_id,
                        "vehicle_key": result.vehicle_key,
                        "vehicle_identity_base_id": result.vehicle_identity_base_id,
                        "vehicle_configuration_id": result.vehicle_configuration_id,
                        "configuration_key": result.configuration_key,
                        "observation_id": result.vehicle_identity_observation_id,
                        "resolution_status": result.resolution_status,
                    }
                )
            connection.commit()
    return {
        "status": "persisted",
        "source_snapshot_id": snapshot_ids[resource.content_sha256],
        "source_uri": source_uri,
        "source_version": source_version,
        "observations": results,
        "observation_count": len(results),
    }


def _restore_verified_engine_trims(cursor, observations):
    """Replay an exact engine-family split without modifying the source evidence."""
    candidates = {
        index: vehicle_configuration_key(persisted_vehicle_key(obs), None, obs.engine_displacement_l)
        for index, (_, obs, _) in enumerate(observations)
        if obs.engine_displacement_l is not None and not obs.trim and not obs.engine_variant
    }
    if not candidates:
        return
    # A provider reference alone can be shared across markets or generations.
    # Require the retired displacement-only key and its exact, reviewed successor.
    cursor.execute(
        """
        SELECT old.configuration_key, m.provider_id, m.provider_label, c.trim
        FROM vehicle_configurations old
        JOIN vehicle_configurations c USING (vehicle_id, vehicle_identity_base_id, engine_displacement_l)
        JOIN vehicle_identity_bases b USING (vehicle_id, vehicle_identity_base_id)
        JOIN vehicle_provider_mappings m ON m.vehicle_id=c.vehicle_id
            AND m.vehicle_configuration_id=c.vehicle_configuration_id
        JOIN source_snapshots s ON s.source_snapshot_id=m.source_snapshot_id
        JOIN extraction_evidence e ON e.extraction_evidence_id=m.extraction_evidence_id
            AND e.source_snapshot_id=m.source_snapshot_id
        WHERE old.configuration_key=ANY(%s) AND old.trim IS NULL AND old.engine_variant IS NULL
            AND old.reviewer_state='rejected' AND c.reviewer_state<>'rejected' AND b.reviewer_state<>'rejected'
            AND m.provider='banktwo' AND m.entity_type='car' AND m.mapping_status='verified'
            AND m.raw_mapping->>'disambiguated_from'=old.vehicle_configuration_id::text
            AND m.raw_mapping->>'engine_family'=c.trim AND c.engine_variant IS NULL
            AND s.takedown_status='active' AND e.reviewer_state<>'rejected'
        """,
        (list(set(candidates.values())),),
    )
    matches = {}
    for key, ref, label, trim in cursor.fetchall():
        matches.setdefault(key, {}).setdefault((ref, label), set()).add(trim)
    for index, key in candidates.items():
        if key not in matches:
            continue
        # Falling back to the plain key would reactivate a rejected configuration.
        raw, observation, evidence = observations[index]
        sources = raw.get("provider_mappings") if isinstance(raw, Mapping) else None
        if not isinstance(sources, list) or len(sources) != 1 or not isinstance(sources[0], Mapping):
            raise ValueError("verified engine split requires one exact source match")
        source = sources[0]
        ref, label = source.get("provider_id"), source.get("provider_label")
        if (source.get("provider") != "autoapitwo" or source.get("entity_type") != "car"
                or not isinstance(ref, str) or not ref or not isinstance(label, str) or not label
                or raw.get("engine") != label or raw.get("engine_label") != label
                or source.get("source_provider", "banktwo") != "banktwo"
                or source.get("source_region", observation.region) != observation.region
                or raw.get("source_region", observation.region) != observation.region):
            raise ValueError("verified engine split requires one exact source match")
        trims = matches[key].get((ref, label), set())
        if len(trims) != 1:
            raise ValueError("verified engine split requires one exact source match")
        observations[index] = (raw, replace(observation, trim=next(iter(trims))), evidence)


def _connector_declared_market(value: Mapping[str, Any] | str, region: str) -> bool:
    if not isinstance(value, Mapping) or value.get("source_region") != region:
        return False
    mappings = value.get("provider_mappings")
    if not isinstance(mappings, list):
        return False
    return any(
        isinstance(mapping, Mapping)
        and mapping.get("source_provider") in ("bankone", "banktwo")
        and mapping.get("source_region") == region
        and all(isinstance(mapping.get(key), str) and mapping[key] for key in ("provider_id", "source_uri", "source_version"))
        for mapping in mappings
    )


def _with_default_region(value: Mapping[str, Any] | str, region: str | None) -> Mapping[str, Any] | str:
    if region is None or isinstance(value, str):
        return value
    result = dict(value)
    result.setdefault("region", region)
    return result


__all__ = ["persist_vehicle_selection_list"]
