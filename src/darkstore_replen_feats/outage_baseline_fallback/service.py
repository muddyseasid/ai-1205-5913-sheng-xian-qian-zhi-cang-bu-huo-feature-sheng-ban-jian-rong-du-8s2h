"""Service facade for darkstore outage detection, baseline fallback, and cache invalidation."""

from __future__ import annotations

from typing import Any, Mapping

from darkstore_replen_feats.outage_baseline_fallback.contracts import FallbackDecision
from darkstore_replen_feats.outage_baseline_fallback.region_fallback import (
    PriorCatalogIndex,
    resolve_target_with_outage_policy,
)
from darkstore_replen_feats.sku_velocity_ingest.contracts import (
    DarkstoreHeartbeat,
    ReplenTargetSpec,
)


class OutageBaselineFallbackService:
    """Resolves regional baseline priors and tracks contract-hash cache invalidations."""

    def __init__(
        self,
        prior_payload: Mapping[str, Any] | None = None,
        max_silence_sec: float = 180.0,
        active_config_hash: str = "init-v3",
        stale_blend_window_sec: float = 900.0,
        min_stale_trust: float = 0.15,
    ) -> None:
        if max_silence_sec <= 0.0:
            raise ValueError("max_silence_sec must be positive")
        if stale_blend_window_sec <= 0.0:
            raise ValueError("stale_blend_window_sec must be positive")
        if not 0.0 <= min_stale_trust <= 1.0:
            raise ValueError("min_stale_trust must lie within [0.0, 1.0]")
        self._raw_payload = dict(prior_payload or {})
        self._prior_index = PriorCatalogIndex(self._raw_payload)
        self.max_silence_sec = float(max_silence_sec)
        self.stale_blend_window_sec = float(stale_blend_window_sec)
        self.min_stale_trust = float(min_stale_trust)
        self._active_config_hash = active_config_hash
        self._decision_cache: dict[tuple[str, str, str], FallbackDecision] = {}
        self._invalidation_count: int = 0

    @property
    def active_config_hash(self) -> str:
        """Return currently bound contract config_hash."""
        return self._active_config_hash

    @property
    def cache_size(self) -> int:
        """Return number of cached fallback decisions for current config_hash."""
        return len(self._decision_cache)

    @property
    def invalidation_count(self) -> int:
        """Return number of times prior cache was invalidated by contract hash change."""
        return self._invalidation_count

    def notify_contract_hash_changed(self, new_config_hash: str) -> bool:
        """Invalidate cached fallback resolutions when contract config_hash changes.

        Any fallback result computed under a previous fingerprint is unsafe to reuse
        because the binning edges and canonicalization changed, so the whole decision
        cache is dropped and the prior index rebuilt.
        """
        if not new_config_hash:
            raise ValueError("new_config_hash cannot be empty")
        if new_config_hash != self._active_config_hash:
            self._active_config_hash = new_config_hash
            self._decision_cache.clear()
            self._prior_index = PriorCatalogIndex(self._raw_payload)
            self._invalidation_count += 1
            return True
        return False

    def reload_priors(self, prior_payload: Mapping[str, Any]) -> None:
        """Replace prior catalog and clear cached decisions."""
        self._raw_payload = dict(prior_payload)
        self._prior_index = PriorCatalogIndex(self._raw_payload)
        self._decision_cache.clear()

    def resolve_for_target(
        self,
        target: ReplenTargetSpec,
        observed_metrics: Mapping[str, float] | None,
        heartbeat: DarkstoreHeartbeat | None,
        observed_config_hash: str | None = None,
        use_cache: bool = False,
    ) -> FallbackDecision:
        """Resolve live or regional-fallback metrics for a single darkstore-SKU target."""
        cache_key = (target.darkstore_id, target.sku_id, self._active_config_hash)
        if use_cache and cache_key in self._decision_cache:
            return self._decision_cache[cache_key]

        decision = resolve_target_with_outage_policy(
            target=target,
            observed_metrics=observed_metrics,
            heartbeat=heartbeat,
            prior_index=self._prior_index,
            max_silence_sec=self.max_silence_sec,
            active_config_hash=self._active_config_hash,
            observed_config_hash=observed_config_hash,
            stale_blend_window_sec=self.stale_blend_window_sec,
            min_stale_trust=self.min_stale_trust,
        )
        if use_cache:
            self._decision_cache[cache_key] = decision
        return decision
