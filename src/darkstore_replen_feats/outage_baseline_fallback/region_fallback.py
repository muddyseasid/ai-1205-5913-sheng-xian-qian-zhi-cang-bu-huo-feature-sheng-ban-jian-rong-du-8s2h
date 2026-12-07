"""Hierarchical city-region and temperature-zone prior resolver with stale-signal blending."""

from __future__ import annotations

from typing import Any, Mapping

from darkstore_replen_feats.outage_baseline_fallback.contracts import (
    DEGR_CONTRACT_STALE,
    DEGR_EMPTY_STREAM,
    DEGR_HEARTBEAT_SILENT,
    DEGR_PARTIAL_IMPUTE,
    DEGR_STALE_SIGNAL_BLEND,
    LIVE_STREAM,
    PRIOR_METRIC_KEYS,
    FallbackDecision,
    RegionBaselinePrior,
)
from darkstore_replen_feats.sku_velocity_ingest.contracts import (
    DarkstoreHeartbeat,
    ReplenTargetSpec,
)

DEFAULT_GLOBAL_PRIORS: dict[str, dict[str, float]] = {
    "chilled": {
        "net_velocity_units_hr": 12.0,
        "sellable_stock_qty": 32.0,
        "spoilage_loss_rate": 0.035,
        "remaining_shelf_hours": 24.0,
        "price_cents_offset": 101500.0,
    },
    "frozen": {
        "net_velocity_units_hr": 8.0,
        "sellable_stock_qty": 65.0,
        "spoilage_loss_rate": 0.006,
        "remaining_shelf_hours": 96.0,
        "price_cents_offset": 103000.0,
    },
    "ambient": {
        "net_velocity_units_hr": 5.0,
        "sellable_stock_qty": 45.0,
        "spoilage_loss_rate": 0.020,
        "remaining_shelf_hours": 72.0,
        "price_cents_offset": 101000.0,
    },
}


def compute_stale_signal_trust(
    heartbeat: DarkstoreHeartbeat | None,
    max_silence_sec: float,
    stale_blend_window_sec: float,
    min_stale_trust: float,
) -> float:
    """Trust weight in [0, 1] for residual live signals after the heartbeat goes silent.

    The weight is 1.0 while the heartbeat is within the silence budget. Once the lag
    exceeds ``max_silence_sec`` it decays linearly toward ``min_stale_trust`` over the
    blend window, so a *just-stopped* heartbeat still carries most of a freshly
    emerging demand spike while long-dead streams collapse onto the regional prior.

    All lag arithmetic is anchored on the heartbeat's decision-time lag; no future
    timestamp participates in the result.
    """
    if heartbeat is None:
        return float(min_stale_trust)
    lag = max(0.0, float(heartbeat.lag_seconds))
    if lag <= max_silence_sec:
        return 1.0
    overflow = lag - max_silence_sec
    window = max(1.0, float(stale_blend_window_sec))
    decay = min(1.0, overflow / window)
    trust = 1.0 - decay * (1.0 - float(min_stale_trust))
    return max(float(min_stale_trust), min(1.0, trust))


class PriorCatalogIndex:
    """In-memory hierarchical lookup tables for darkstore regional priors."""

    def __init__(self, prior_payload: Mapping[str, Any] | None = None) -> None:
        self.snapshot_id = str((prior_payload or {}).get("prior_snapshot_id", "BUILTIN-PRIOR"))
        self.tier1: dict[tuple[str, str, str], RegionBaselinePrior] = {}
        self.tier2: dict[tuple[str, str], RegionBaselinePrior] = {}
        self.tier3: dict[str, RegionBaselinePrior] = {}
        self._load_priors(prior_payload or {})

    def _extract_metrics(self, row: Mapping[str, Any]) -> dict[str, float]:
        return {
            key: float(row[key])
            for key in PRIOR_METRIC_KEYS
            if key in row
        }

    def _load_priors(self, payload: Mapping[str, Any]) -> None:
        for row in payload.get("city_region_temp_category", ()):
            region = str(row["city_region"]).strip()
            zone = str(row["temp_zone"]).strip().lower()
            cat = str(row["sku_category"]).strip()
            self.tier1[(region, zone, cat)] = RegionBaselinePrior(
                tier="city_region_temp_category",
                city_region=region,
                temp_zone=zone,
                sku_category=cat,
                metrics=self._extract_metrics(row),
                sample_stores=int(row.get("sample_stores", 1)),
            )

        for row in payload.get("city_region_temp", ()):
            region = str(row["city_region"]).strip()
            zone = str(row["temp_zone"]).strip().lower()
            self.tier2[(region, zone)] = RegionBaselinePrior(
                tier="city_region_temp",
                city_region=region,
                temp_zone=zone,
                sku_category="*",
                metrics=self._extract_metrics(row),
                sample_stores=int(row.get("sample_stores", 1)),
            )

        for row in payload.get("global_temp", ()):
            zone = str(row["temp_zone"]).strip().lower()
            self.tier3[zone] = RegionBaselinePrior(
                tier="global_temp",
                city_region="*",
                temp_zone=zone,
                sku_category="*",
                metrics=self._extract_metrics(row),
                sample_stores=int(row.get("sample_stores", 1)),
            )

        for zone, defaults in DEFAULT_GLOBAL_PRIORS.items():
            if zone not in self.tier3:
                self.tier3[zone] = RegionBaselinePrior(
                    tier="global_temp_builtin",
                    city_region="*",
                    temp_zone=zone,
                    sku_category="*",
                    metrics=dict(defaults),
                    sample_stores=100,
                )

    def lookup(self, target: ReplenTargetSpec) -> RegionBaselinePrior:
        """Resolve best-matching baseline prior using strict 3-tier hierarchy."""
        key1 = (target.city_region, target.temp_zone, target.sku_category)
        if key1 in self.tier1:
            return self.tier1[key1]
        key2 = (target.city_region, target.temp_zone)
        if key2 in self.tier2:
            return self.tier2[key2]
        return self.tier3[target.temp_zone]


def _is_heartbeat_silent(
    heartbeat: DarkstoreHeartbeat | None,
    max_silence_sec: float,
) -> bool:
    """Determine outage status strictly from decision-time lag and explicit status."""
    if heartbeat is None:
        return True
    if heartbeat.stream_status in {"silent", "offline", "stalled"}:
        return True
    return float(heartbeat.lag_seconds) > float(max_silence_sec)


def resolve_target_with_outage_policy(
    target: ReplenTargetSpec,
    observed_metrics: Mapping[str, float] | None,
    heartbeat: DarkstoreHeartbeat | None,
    prior_index: PriorCatalogIndex,
    max_silence_sec: float,
    active_config_hash: str,
    observed_config_hash: str | None = None,
    stale_blend_window_sec: float = 900.0,
    min_stale_trust: float = 0.15,
) -> FallbackDecision:
    """Determine outage status, apply regional baseline fallback, and emit degradation codes.

    Policy summary:
      * Healthy heartbeat + complete metrics -> pure live telemetry.
      * Healthy heartbeat + partial metrics   -> per-column prior imputation.
      * Silent heartbeat + no metrics         -> full regional prior.
      * Silent heartbeat + residual metrics   -> trust-weighted blend that preserves
        freshly emerging demand spikes while damping long-stale, partial signals so
        they cannot dominate the replenishment ranking.
    """
    codes: list[str] = []
    lag_sec = (
        heartbeat.lag_seconds
        if heartbeat is not None
        else float(max_silence_sec + 1.0)
    )
    hb_silent = _is_heartbeat_silent(heartbeat, max_silence_sec)
    if hb_silent:
        codes.append(DEGR_HEARTBEAT_SILENT)

    # An empty/blank fingerprint means telemetry carried no contract hash, which is
    # neutral: only a concrete hash differing from the active one signals drift.
    normalized_observed_hash = (
        observed_config_hash.strip()
        if isinstance(observed_config_hash, str) and observed_config_hash.strip()
        else None
    )
    stale_contract = (
        normalized_observed_hash is not None
        and normalized_observed_hash != active_config_hash
    )
    if stale_contract:
        codes.append(DEGR_CONTRACT_STALE)

    prior = prior_index.lookup(target)
    has_live_metrics = bool(observed_metrics)

    if not has_live_metrics:
        codes.append(DEGR_EMPTY_STREAM)
        return FallbackDecision(
            darkstore_id=target.darkstore_id,
            sku_id=target.sku_id,
            used_fallback=True,
            degradation_codes=tuple(codes),
            prior_tier=prior.tier,
            resolved_metrics=dict(prior.metrics),
            imputed_fields=PRIOR_METRIC_KEYS,
            active_config_hash=active_config_hash,
            heartbeat_lag_seconds=lag_sec,
            stale_signal_trust=0.0,
            observed_config_hash=normalized_observed_hash or "",
        )

    trust = compute_stale_signal_trust(
        heartbeat=heartbeat,
        max_silence_sec=max_silence_sec,
        stale_blend_window_sec=stale_blend_window_sec,
        min_stale_trust=min_stale_trust,
    )

    merged: dict[str, float] = {}
    imputed: list[str] = []
    blended_fields: list[str] = []

    for key in PRIOR_METRIC_KEYS:
        observed_present = observed_metrics is not None and key in observed_metrics
        if not hb_silent:
            # Live window: trust observed telemetry, impute only genuinely missing keys.
            if observed_present:
                merged[key] = float(observed_metrics[key])
            else:
                merged[key] = float(prior.metrics[key])
                imputed.append(key)
            continue

        # Silent window: every available column is blended with the regional prior
        # using the decayed trust weight; missing columns come wholly from the prior.
        if observed_present:
            observed_val = float(observed_metrics[key])
            prior_val = float(prior.metrics[key])
            merged[key] = trust * observed_val + (1.0 - trust) * prior_val
            blended_fields.append(key)
        else:
            merged[key] = float(prior.metrics[key])
            imputed.append(key)

    if hb_silent and blended_fields:
        codes.append(DEGR_STALE_SIGNAL_BLEND)
    if imputed and not hb_silent:
        codes.append(DEGR_PARTIAL_IMPUTE)
    if not codes:
        codes.append(LIVE_STREAM)

    used_fallback = bool(imputed) or hb_silent
    if not used_fallback:
        effective_tier = "live_telemetry"
        trust_out = 1.0
    elif not blended_fields:
        effective_tier = prior.tier
        trust_out = trust
    else:
        effective_tier = f"blended:{prior.tier}"
        trust_out = trust

    return FallbackDecision(
        darkstore_id=target.darkstore_id,
        sku_id=target.sku_id,
        used_fallback=used_fallback,
        degradation_codes=tuple(codes),
        prior_tier=effective_tier,
        resolved_metrics=merged,
        imputed_fields=tuple(imputed + blended_fields),
        active_config_hash=active_config_hash,
        heartbeat_lag_seconds=lag_sec,
        stale_signal_trust=trust_out,
        observed_config_hash=normalized_observed_hash or "",
    )
