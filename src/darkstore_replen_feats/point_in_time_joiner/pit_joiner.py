"""Point-in-Time strict cutoff filter and isolated per-entity feature assembly."""

from __future__ import annotations

from datetime import datetime
from typing import Sequence

from darkstore_replen_feats.binning_schema_bridge.contracts import CANONICAL_COLUMNS
from darkstore_replen_feats.binning_schema_bridge.service import BinningSchemaBridgeService
from darkstore_replen_feats.outage_baseline_fallback.service import OutageBaselineFallbackService
from darkstore_replen_feats.point_in_time_joiner.contracts import (
    DEGR_FUTURE_LEAK_DROPPED,
    AssembledFeatureRow,
)
from darkstore_replen_feats.sku_velocity_ingest.contracts import (
    DarkstoreHeartbeat,
    ReplenTargetSpec,
    SkuVelocityEvent,
    parse_utc_timestamp,
)
from darkstore_replen_feats.welford_scaler_ops.service import WelfordScalerService


def filter_events_before_cutoff(
    events: Sequence[SkuVelocityEvent],
    decision_ts: datetime,
) -> tuple[list[SkuVelocityEvent], list[SkuVelocityEvent]]:
    """Split events into strictly past (event_ts < decision_ts) and future leaks."""
    valid_past: list[SkuVelocityEvent] = []
    future_leaks: list[SkuVelocityEvent] = []
    for ev in events:
        if ev.event_ts < decision_ts:
            valid_past.append(ev)
        else:
            future_leaks.append(ev)
    valid_past.sort(key=lambda item: (item.event_ts, item.event_id))
    return valid_past, future_leaks


def reanchor_heartbeat_to_decision(
    heartbeat: DarkstoreHeartbeat | None,
    decision_ts: datetime,
) -> DarkstoreHeartbeat | None:
    """Recompute heartbeat silence lag strictly against the Point-in-Time decision_ts.

    Ingestion initially anchors lag to the window end. The outage decision must use
    the decision moment instead, so any heartbeat arriving between window end and
    decision_ts (or timestamped in the future relative to decision_ts) cannot leak
    post-decision information into the outage determination.
    """
    if heartbeat is None:
        return None
    lag_sec = max(0.0, (decision_ts - heartbeat.last_heartbeat_ts).total_seconds())
    return DarkstoreHeartbeat(
        darkstore_id=heartbeat.darkstore_id,
        city_region=heartbeat.city_region,
        last_heartbeat_ts=heartbeat.last_heartbeat_ts,
        stream_status=heartbeat.stream_status,
        lag_seconds=lag_sec,
        lag_reference_ts=decision_ts,
    )


def _dominant_observed_config_hash(
    past_events: Sequence[SkuVelocityEvent],
    bridge_service: BinningSchemaBridgeService,
) -> str:
    """Derive the fingerprint that observed events were bridged under.

    Events themselves only carry a schema version; once bridged they are evaluated
    against the active snapshot. When the active fingerprint differs from the hash
    stamped on already-cached/persisted telemetry, the caller records that stale
    fingerprint. Here we expose the active hash so the row can distinguish
    live-contract observations from re-bridged legacy ones.
    """
    if not past_events:
        return ""
    return bridge_service.active_config_hash


def compute_replen_urgency_score(
    canonical_metrics: dict[str, float],
    bin_indices: dict[str, int],
    velocity_zscore: float = 0.0,
    stale_signal_trust: float = 1.0,
) -> tuple[float, dict[str, float]]:
    """Compute deterministic replenishment urgency score in [0.0, 10.0].

    The score fuses sell-through dynamics (velocity z-score demand spike), stock
    cover pressure, shelf-life urgency and monotonic bin signals, then applies a
    spoilage penalty. When the underlying telemetry is stale/partial the
    ``stale_signal_trust`` damps the demand-driven components so incomplete
    sell-through cannot push a product artificially high in the ranking.
    """
    trust = max(0.0, min(1.0, float(stale_signal_trust)))
    velocity = max(0.0, canonical_metrics.get("net_velocity_units_hr", 0.0))
    stock = max(0.0, canonical_metrics.get("sellable_stock_qty", 0.0))
    spoilage = max(0.0, min(1.0, canonical_metrics.get("spoilage_loss_rate", 0.0)))
    shelf_h = max(0.5, canonical_metrics.get("remaining_shelf_hours", 12.0))

    hours_of_cover = stock / max(0.5, velocity)
    cover_pressure = max(0.0, min(5.0, 6.0 - hours_of_cover))
    # Demand spike: positive velocity z-score signals accelerating sell-through.
    spike = max(0.0, min(4.5, float(velocity_zscore)))
    demand_pressure = 1.2 * spike * trust
    spoilage_penalty = spoilage * 3.0
    bin_boost = 0.25 * float(bin_indices.get("velocity_bin", 0)) * (0.5 + 0.5 * trust)
    shelf_urgency = max(0.0, min(2.0, 12.0 / shelf_h))
    raw_score = (
        cover_pressure
        + demand_pressure
        + bin_boost
        + shelf_urgency
        - spoilage_penalty
    )
    score = round(max(0.0, min(10.0, raw_score)), 6)
    factors = {
        "hours_of_cover": round(hours_of_cover, 6),
        "cover_pressure": round(cover_pressure, 6),
        "velocity_zscore": round(float(velocity_zscore), 6),
        "demand_pressure": round(demand_pressure, 6),
        "spoilage_penalty": round(spoilage_penalty, 6),
        "bin_boost": round(bin_boost, 6),
        "shelf_urgency": round(shelf_urgency, 6),
        "stale_signal_trust": round(trust, 6),
        "raw_score": round(raw_score, 6),
    }
    return score, factors


def assemble_isolated_target_row(
    target: ReplenTargetSpec,
    entity_events: Sequence[SkuVelocityEvent],
    decision_ts: datetime,
    heartbeat: DarkstoreHeartbeat | None,
    bridge_service: BinningSchemaBridgeService,
    welford_service: WelfordScalerService,
    fallback_service: OutageBaselineFallbackService,
    observed_config_hash: str | None = None,
) -> AssembledFeatureRow:
    """Assemble one SKU-store row purely from its own pre-cutoff history (batch-invariant)."""
    past_events, future_events = filter_events_before_cutoff(entity_events, decision_ts)
    # Outage lag is anchored to the decision moment, never to window end or "now".
    decision_heartbeat = reanchor_heartbeat_to_decision(heartbeat, decision_ts)
    active_hash = bridge_service.active_config_hash
    contract_ver = bridge_service.active_snapshot.schema_version

    bridged_rows = [
        bridge_service.bridge_metrics(
            raw_metrics=ev.metrics,
            source_version=ev.schema_version,
            expected_config_hash=active_hash,
        )
        for ev in past_events
    ]

    observed_summary: dict[str, float] | None = None
    zscores: dict[str, float] = {col: 0.0 for col in CANONICAL_COLUMNS}
    velocity_zscore = 0.0

    if bridged_rows:
        canonical_dicts = [row.canonical_metrics for row in bridged_rows]
        stats_by_col = welford_service.reduce_feature_rows(
            rows=canonical_dicts,
            feature_names=CANONICAL_COLUMNS,
        )
        observed_summary = {}
        for col in CANONICAL_COLUMNS:
            if col in stats_by_col and stats_by_col[col].moments.count > 0:
                observed_summary[col] = stats_by_col[col].latest_value
                zscores[col] = round(stats_by_col[col].zscore, 6)
        velocity_zscore = zscores.get("net_velocity_units_hr", 0.0)

    # Track which fingerprint the residual observations belong to. When the caller
    # supplies a legacy fingerprint that differs from the active contract the row is
    # re-bridged/re-scored under the new contract but the old fingerprint is retained.
    legacy_observed_hash = observed_config_hash or ""
    effective_observed_hash = (
        legacy_observed_hash
        if legacy_observed_hash and legacy_observed_hash != active_hash
        else (_dominant_observed_config_hash(past_events, bridge_service) if past_events else "")
    )

    fallback_decision = fallback_service.resolve_for_target(
        target=target,
        observed_metrics=observed_summary,
        heartbeat=decision_heartbeat,
        observed_config_hash=(legacy_observed_hash or None),
        use_cache=False,
    )

    if fallback_decision.used_fallback:
        zscores = {
            col: (0.0 if col in fallback_decision.imputed_fields else zscores.get(col, 0.0))
            for col in CANONICAL_COLUMNS
        }
        # Imputed/blended velocity has no trustworthy own-history z-score.
        if "net_velocity_units_hr" in fallback_decision.imputed_fields:
            velocity_zscore = 0.0

    final_metrics = dict(fallback_decision.resolved_metrics)
    # Re-bin under the active (new) contract even when telemetry carried an old hash.
    bin_indices = bridge_service.bin_canonical_vector(
        canonical_metrics=final_metrics,
        expected_config_hash=active_hash,
    )
    codes = list(fallback_decision.degradation_codes)
    if future_events and DEGR_FUTURE_LEAK_DROPPED not in codes:
        codes.append(DEGR_FUTURE_LEAK_DROPPED)

    urgency, urgency_factors = compute_replen_urgency_score(
        canonical_metrics=final_metrics,
        bin_indices=bin_indices,
        velocity_zscore=velocity_zscore,
        stale_signal_trust=fallback_decision.stale_signal_trust,
    )
    return AssembledFeatureRow(
        darkstore_id=target.darkstore_id,
        city_region=target.city_region,
        sku_id=target.sku_id,
        sku_category=target.sku_category,
        temp_zone=target.temp_zone,
        contract_version=contract_ver,
        config_hash=active_hash,
        event_count_used=len(past_events),
        future_events_dropped=len(future_events),
        used_fallback=fallback_decision.used_fallback,
        prior_tier=fallback_decision.prior_tier,
        degradation_codes=tuple(codes),
        canonical_metrics=final_metrics,
        zscores=zscores,
        bin_indices=bin_indices,
        replen_urgency_score=urgency,
        stale_signal_trust=fallback_decision.stale_signal_trust,
        observed_config_hash=effective_observed_hash,
        urgency_factors=urgency_factors,
    )
