"""Unit tests for heartbeat-silence blending, decision-time lag, and outage policy."""

from __future__ import annotations

import unittest

from darkstore_replen_feats.outage_baseline_fallback import (
    DEGR_CONTRACT_STALE,
    DEGR_EMPTY_STREAM,
    DEGR_HEARTBEAT_SILENT,
    DEGR_STALE_SIGNAL_BLEND,
    LIVE_STREAM,
    OutageBaselineFallbackService,
)
from darkstore_replen_feats.outage_baseline_fallback.region_fallback import (
    compute_stale_signal_trust,
)
from darkstore_replen_feats.point_in_time_joiner.pit_joiner import (
    reanchor_heartbeat_to_decision,
)
from darkstore_replen_feats.sku_velocity_ingest import (
    DarkstoreHeartbeat,
    ReplenTargetSpec,
    parse_utc_timestamp,
)


class TestStaleSignalBlendAndDecisionLag(unittest.TestCase):
    """Demand-spike preservation vs. partial-signal damping and PIT lag anchoring."""

    def setUp(self) -> None:
        self.priors = {
            "city_region_temp_category": [
                {
                    "city_region": "north-beijing",
                    "temp_zone": "chilled",
                    "sku_category": "seafood_chilled",
                    "net_velocity_units_hr": 7.5,
                    "sellable_stock_qty": 19.0,
                    "spoilage_loss_rate": 0.029,
                    "remaining_shelf_hours": 22.0,
                    "price_cents_offset": 106800.0,
                    "sample_stores": 19,
                }
            ]
        }
        self.svc = OutageBaselineFallbackService(
            prior_payload=self.priors,
            max_silence_sec=180.0,
            stale_blend_window_sec=900.0,
            min_stale_trust=0.15,
            active_config_hash="h-active",
        )
        self.target = ReplenTargetSpec(
            "DS-BJ-1", "north-beijing", "SKU-SALMON", "seafood_chilled", "chilled"
        )
        self.spike_metrics = {
            "net_velocity_units_hr": 40.0,
            "sellable_stock_qty": 4.0,
            "spoilage_loss_rate": 0.02,
            "remaining_shelf_hours": 20.0,
            "price_cents_offset": 106800.0,
        }

    def test_healthy_stream_keeps_full_trust_and_live_telemetry(self) -> None:
        """A heartbeat inside the silence budget yields pure live telemetry."""
        hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T09:59:30Z"), "healthy", 30.0,
        )
        decision = self.svc.resolve_for_target(self.target, self.spike_metrics, hb)
        self.assertEqual(decision.stale_signal_trust, 1.0)
        self.assertFalse(decision.used_fallback)
        self.assertEqual(decision.degradation_codes, (LIVE_STREAM,))
        self.assertEqual(
            decision.resolved_metrics["net_velocity_units_hr"], 40.0
        )

    def test_just_stopped_heartbeat_preserves_emerging_demand_spike(self) -> None:
        """A heartbeat that only just crossed the silence budget keeps high trust."""
        hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T09:56:40Z"), "silent", 200.0,
        )
        decision = self.svc.resolve_for_target(self.target, self.spike_metrics, hb)
        # overflow = 20s of a 900s window -> trust ~0.981
        self.assertGreater(decision.stale_signal_trust, 0.97)
        self.assertIn(DEGR_HEARTBEAT_SILENT, decision.degradation_codes)
        self.assertIn(DEGR_STALE_SIGNAL_BLEND, decision.degradation_codes)
        # Blended velocity stays close to the observed spike (40), not the prior (7.5).
        self.assertGreater(decision.resolved_metrics["net_velocity_units_hr"], 39.0)
        self.assertTrue(decision.used_fallback)
        self.assertTrue(decision.prior_tier.startswith("blended:"))

    def test_long_dead_stream_damps_partial_signal_toward_prior(self) -> None:
        """A long-silent store cannot let partial residual telemetry dominate ranking."""
        hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T09:26:40Z"), "silent", 2000.0,
        )
        decision = self.svc.resolve_for_target(self.target, self.spike_metrics, hb)
        self.assertAlmostEqual(decision.stale_signal_trust, 0.15, places=6)
        # 0.15 * 40 + 0.85 * 7.5 = 12.375
        self.assertAlmostEqual(
            decision.resolved_metrics["net_velocity_units_hr"], 12.375, places=6
        )

    def test_trust_decay_is_monotonic_and_bounded(self) -> None:
        """Trust decays linearly within the blend window and floors at min_stale_trust."""
        base_ts = parse_utc_timestamp("2026-12-05T10:00:00Z")
        trust_at_budget = compute_stale_signal_trust(
            DarkstoreHeartbeat("d", "r", base_ts, "silent", 180.0),
            180.0, 900.0, 0.15,
        )
        self.assertEqual(trust_at_budget, 1.0)
        trust_mid = compute_stale_signal_trust(
            DarkstoreHeartbeat("d", "r", base_ts, "silent", 630.0),
            180.0, 900.0, 0.15,
        )
        trust_floor = compute_stale_signal_trust(
            DarkstoreHeartbeat("d", "r", base_ts, "silent", 5000.0),
            180.0, 900.0, 0.15,
        )
        self.assertTrue(0.15 < trust_mid < 1.0)
        self.assertAlmostEqual(trust_floor, 0.15, places=9)
        # Missing heartbeat collapses to floor trust.
        self.assertAlmostEqual(
            compute_stale_signal_trust(None, 180.0, 900.0, 0.15), 0.15, places=9
        )

    def test_silent_store_without_metrics_uses_full_prior(self) -> None:
        """No residual telemetry means a complete regional-prior fill with zero trust."""
        hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T09:30:00Z"), "offline", 1800.0,
        )
        decision = self.svc.resolve_for_target(self.target, None, hb)
        self.assertTrue(decision.used_fallback)
        self.assertEqual(decision.stale_signal_trust, 0.0)
        self.assertIn(DEGR_EMPTY_STREAM, decision.degradation_codes)
        self.assertEqual(
            decision.resolved_metrics["net_velocity_units_hr"], 7.5
        )

    def test_stale_contract_hash_is_recorded_on_decision(self) -> None:
        """Legacy observed fingerprint surfaces as DEGR_CONTRACT_STALE and is retained."""
        hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T09:59:30Z"), "healthy", 30.0,
        )
        decision = self.svc.resolve_for_target(
            self.target, self.spike_metrics, hb, observed_config_hash="h-legacy"
        )
        self.assertIn(DEGR_CONTRACT_STALE, decision.degradation_codes)
        self.assertEqual(decision.observed_config_hash, "h-legacy")
        self.assertEqual(decision.active_config_hash, "h-active")

    def test_blank_observed_hash_is_neutral_not_stale(self) -> None:
        """None, empty or whitespace fingerprints mean 'no hash', never contract drift."""
        hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T09:59:30Z"), "healthy", 30.0,
        )
        for blank_hash in (None, "", "   "):
            decision = self.svc.resolve_for_target(
                self.target, self.spike_metrics, hb, observed_config_hash=blank_hash
            )
            self.assertNotIn(DEGR_CONTRACT_STALE, decision.degradation_codes)
            self.assertEqual(decision.observed_config_hash, "")
        # A hash equal to the active contract is live, not stale, but is retained.
        matching = self.svc.resolve_for_target(
            self.target, self.spike_metrics, hb, observed_config_hash="h-active"
        )
        self.assertNotIn(DEGR_CONTRACT_STALE, matching.degradation_codes)
        self.assertEqual(matching.observed_config_hash, "h-active")

    def test_heartbeat_lag_reanchored_strictly_to_decision_ts(self) -> None:
        """Post-window / pre-decision heartbeats cannot leak future info into outage calls."""
        decision = parse_utc_timestamp("2026-12-05T10:00:00Z")
        # Heartbeat timestamped after decision_ts must clamp lag at zero.
        future_hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T10:20:00Z"), "healthy", -1200.0,
        )
        reanchored = reanchor_heartbeat_to_decision(future_hb, decision)
        self.assertEqual(reanchored.lag_seconds, 0.0)
        self.assertEqual(reanchored.lag_reference_ts, decision)

        past_hb = DarkstoreHeartbeat(
            "DS-BJ-1", "north-beijing",
            parse_utc_timestamp("2026-12-05T09:55:00Z"), "healthy", 300.0,
        )
        reanchored_past = reanchor_heartbeat_to_decision(past_hb, decision)
        self.assertEqual(reanchored_past.lag_seconds, 300.0)
        self.assertIsNone(reanchor_heartbeat_to_decision(None, decision))


if __name__ == "__main__":
    unittest.main()
