"""Frame audit builder, SQLite WAL ledger persistence, and atomic JSON snapshot writer."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from darkstore_replen_feats.core.replen_wal_db import (
    ReplenWalDatabase,
    atomic_write_json,
    utc_now_iso,
)
from darkstore_replen_feats.outage_baseline_fallback.contracts import DEGR_HEARTBEAT_SILENT
from darkstore_replen_feats.point_in_time_joiner.contracts import AssembledFeatureFrame
from darkstore_replen_feats.replen_frame_audit.contracts import (
    ALERT_CONFIG_HASH_MISMATCH,
    ALERT_FALLBACK_RATIO,
    ALERT_REGION_TEMP_ZONE_FULL_OUTAGE,
    AuditExportReport,
    FrameAuditRecord,
)


def detect_region_temp_zone_full_outages(frame: AssembledFeatureFrame) -> list[dict[str, Any]]:
    """Find (city_region, temp_zone) groups where every distinct darkstore is silenced.

    A group counts as fully out when all unique darkstores contributing rows to that
    group carry the heartbeat-silent degradation. This fires regardless of the
    frame-wide fallback ratio, because an entire regional/temperature tier losing
    live telemetry is operationally critical even when it is a small slice of the
    total fleet.
    """
    group_all_stores: dict[tuple[str, str], set[str]] = defaultdict(set)
    group_silent_stores: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in frame.rows:
        key = (row.city_region, row.temp_zone)
        group_all_stores[key].add(row.darkstore_id)
        if DEGR_HEARTBEAT_SILENT in row.degradation_codes:
            group_silent_stores[key].add(row.darkstore_id)

    full_outages: list[dict[str, Any]] = []
    for key in sorted(group_all_stores):
        all_stores = group_all_stores[key]
        silent_stores = group_silent_stores[key]
        if all_stores and all_stores == silent_stores:
            full_outages.append(
                {
                    "city_region": key[0],
                    "temp_zone": key[1],
                    "darkstore_count": len(all_stores),
                    "darkstore_ids": sorted(all_stores),
                }
            )
    return full_outages


def build_audit_record_from_frame(
    frame: AssembledFeatureFrame,
    expected_config_hash: str,
    max_fallback_ratio_alert: float,
) -> FrameAuditRecord:
    """Compute degradation counts, fallback ratio, and lineage metadata for a frame."""
    total_rows = len(frame.rows)
    fallback_rows = sum(1 for row in frame.rows if row.used_fallback)
    fallback_ratio = (fallback_rows / total_rows) if total_rows > 0 else 0.0

    degr_counter: Counter[str] = Counter()
    prior_tiers: Counter[str] = Counter()
    source_versions: Counter[str] = Counter()
    stale_rows = 0
    observed_hashes: Counter[str] = Counter()
    for row in frame.rows:
        for code in row.degradation_codes:
            degr_counter[code] += 1
        prior_tiers[row.prior_tier] += 1
        source_versions[row.contract_version] += 1
        if row.is_contract_stale:
            stale_rows += 1
            observed_hashes[row.observed_config_hash] += 1

    hash_matched = (
        not expected_config_hash or frame.config_hash == expected_config_hash
    )

    full_outages = detect_region_temp_zone_full_outages(frame)

    alert_reasons: list[str] = []
    if fallback_ratio > max_fallback_ratio_alert:
        alert_reasons.append(ALERT_FALLBACK_RATIO)
    if not hash_matched:
        alert_reasons.append(ALERT_CONFIG_HASH_MISMATCH)
    if full_outages:
        alert_reasons.append(ALERT_REGION_TEMP_ZONE_FULL_OUTAGE)
    alert_triggered = bool(alert_reasons)

    lineage_summary: dict[str, Any] = {
        "expected_config_hash": expected_config_hash,
        "hash_matched": hash_matched,
        "prior_tier_counts": dict(sorted(prior_tiers.items())),
        "contract_versions": dict(sorted(source_versions.items())),
        "pit_dropped_future_events": frame.pit_summary.dropped_future_leak_events,
        "quarantined_event_ids": list(frame.pit_summary.quarantined_event_ids),
        "stale_contract_rows": stale_rows,
        "stale_observed_hashes": dict(sorted(observed_hashes.items())),
        "region_temp_zone_full_outages": full_outages,
        "row_signatures": [
            {
                "darkstore_id": r.darkstore_id,
                "sku_id": r.sku_id,
                "row_signature": r.signature_hash(),
                "observed_config_hash": r.observed_config_hash,
                "stale_signal_trust": round(r.stale_signal_trust, 6),
            }
            for r in frame.rows
        ],
    }

    return FrameAuditRecord(
        frame_id=frame.frame_id,
        decision_ts=frame.decision_ts,
        contract_version=frame.contract_version,
        config_hash=frame.config_hash,
        total_rows=total_rows,
        fallback_rows=fallback_rows,
        fallback_ratio=fallback_ratio,
        alert_triggered=alert_triggered,
        alert_reasons=tuple(alert_reasons),
        degradation_counts=dict(sorted(degr_counter.items())),
        lineage_summary=lineage_summary,
        created_at=utc_now_iso(),
    )


def persist_audit_record(db: ReplenWalDatabase, record: FrameAuditRecord) -> None:
    """Upsert a frame audit record inside a BEGIN IMMEDIATE WAL transaction."""
    with db.immediate_tx() as conn:
        conn.execute(
            """
            INSERT INTO replen_frame_audit_ledger (
                frame_id, decision_ts, contract_version, config_hash,
                total_rows, fallback_rows, fallback_ratio,
                degradation_counts_json, lineage_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(frame_id) DO UPDATE SET
                decision_ts = excluded.decision_ts,
                contract_version = excluded.contract_version,
                config_hash = excluded.config_hash,
                total_rows = excluded.total_rows,
                fallback_rows = excluded.fallback_rows,
                fallback_ratio = excluded.fallback_ratio,
                degradation_counts_json = excluded.degradation_counts_json,
                lineage_json = excluded.lineage_json,
                created_at = excluded.created_at
            """,
            (
                record.frame_id,
                record.decision_ts,
                record.contract_version,
                record.config_hash,
                record.total_rows,
                record.fallback_rows,
                record.fallback_ratio,
                json.dumps(record.degradation_counts, sort_keys=True),
                json.dumps(
                    {
                        "alert_triggered": record.alert_triggered,
                        "alert_reasons": list(record.alert_reasons),
                        "lineage_summary": record.lineage_summary,
                    },
                    sort_keys=True,
                ),
                record.created_at,
            ),
        )


def query_recent_audit_records(
    db: ReplenWalDatabase,
    limit: int = 20,
) -> list[FrameAuditRecord]:
    """Fetch most recent audit records ordered by created_at DESC."""
    bounded = max(1, min(500, int(limit)))
    with db.read_conn() as conn:
        rows = conn.execute(
            """
            SELECT frame_id, decision_ts, contract_version, config_hash,
                   total_rows, fallback_rows, fallback_ratio,
                   degradation_counts_json, lineage_json, created_at
            FROM replen_frame_audit_ledger
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (bounded,),
        ).fetchall()

    records: list[FrameAuditRecord] = []
    for row in rows:
        degr_counts = json.loads(row["degradation_counts_json"])
        lineage_blob = json.loads(row["lineage_json"])
        records.append(
            FrameAuditRecord(
                frame_id=str(row["frame_id"]),
                decision_ts=str(row["decision_ts"]),
                contract_version=str(row["contract_version"]),
                config_hash=str(row["config_hash"]),
                total_rows=int(row["total_rows"]),
                fallback_rows=int(row["fallback_rows"]),
                fallback_ratio=float(row["fallback_ratio"]),
                alert_triggered=bool(lineage_blob.get("alert_triggered", False)),
                alert_reasons=tuple(lineage_blob.get("alert_reasons", ())),
                degradation_counts={str(k): int(v) for k, v in degr_counts.items()},
                lineage_summary=dict(lineage_blob.get("lineage_summary", {})),
                created_at=str(row["created_at"]),
            )
        )
    return records


def write_audit_export_snapshot(
    target_path: str | Path,
    records: list[FrameAuditRecord],
    active_config_hash: str,
) -> AuditExportReport:
    """Atomically export audit records as a deterministic JSON snapshot."""
    exported_at = utc_now_iso()
    payload = {
        "exported_at": exported_at,
        "active_config_hash": active_config_hash,
        "record_count": len(records),
        "records": [rec.to_dict() for rec in records],
    }
    written = atomic_write_json(target_path, payload)
    return AuditExportReport(
        export_path=str(written),
        record_count=len(records),
        active_config_hash=active_config_hash,
        exported_at=exported_at,
    )
