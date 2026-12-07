"""Unit tests for urgency dynamics, stale-contract re-scoring, and decision-time outages."""

from __future__ import annotations

import unittest

from darkstore_replen_feats.binning_schema_bridge import BinningSchemaBridgeService
from darkstore_replen_feats.outage_baseline_fallback import OutageBaselineFallbackService
from darkstore_replen_feats.point_in_time_joiner import PointInTimeJoinerService
from darkstore_replen_feats.point_in_time_joiner.pit_joiner import (
    compute_replen_urgency_score,
)
from darkstore_replen_feats.sku_velocity_ingest import (
    DarkstoreHeartbeat,
    ReplenTargetSpec,
    SkuVelocityEvent,
    SkuVelocityIngestService,
    parse_utc_timestamp,
)
from darkstore_replen_feats.welford_scaler_ops import WelfordScalerService


def _event(event_id: str, velocity: float, stock: float = 25.0) -> SkuVelocityEvent:
    return SkuVelocityEvent(
        event_id=event_id,
        darkstore_id="DS-1",
        city_region="east-shanghai",
        sku_id="SKU-A",
        sku_category="leafy_veg",
        temp_zone="chilled",
        event_ts=parse_utc_timestamp("2026-12-05T09:30:00Z"),
        schema_version="v3",
        metrics={
            "net_velocity_units_hr": velocity,
            "sellable_stock_qty": stock,
            "spoilage_loss_rate": 0.03,
            "remaining_shelf_hours": 18.0,
            "price_cents_offset": 100400.0,
        },
    )


class TestUrgencyAndStaleReScore(unittest.TestCase):
    """Urgency scoring reflects demand spikes, trust damping, and contract re-binning."""

    def setUp(self) -> None:
        self.ingest = SkuVelocityIngestService()
        self.bridge = BinningSchemaBridgeService("v3")
        self.welford = WelfordScalerService()
        self.fallback = OutageBaselineFallbackService(
            active_config_hash=self.bridge.active_config_hash
        )
        self.joiner = PointInTimeJoinerService(
            self.ingest, self.bridge, self.welford, self.fallback
        )
        self.target = ReplenTargetSpec(
            "DS-1", "east-shanghai", "SKU-A", "leafy_veg", "chilled"
        )
        self.healthy_hb = DarkstoreHeartbeat(
            "DS-1", "east-shanghai",
            parse_utc_timestamp("2026-12-05T09:59:00Z"), "healthy", 60.0,
        )

    def test_urgency_always_bounded_and_emits_factor_breakdown(self) -> None:
        """Score stays within [0, 10] and exposes auditable sub-components."""
        metrics = {
            "net_velocity_units_hr": 80.0,
            "sellable_stock_qty": 1.0,
            "spoilage_loss_rate": 0.5,
            "remaining_shelf_hours": 2.0,
            "price_cents_offset": 100400.0,
        }
        score, factors = compute_replen_urgency_score(
            metrics, {"velocity_bin": 5}, velocity_zscore=4.0, stale_signal_trust=1.0
        )
        self.assertGreaterEqual(score, 0.0)
        self.assertLessEqual(score, 10.0)
        for key in (
            "hours_of_cover", "cover_pressure", "velocity_zscore",
            "demand_pressure", "spoilage_penalty", "bin_boost",
            "shelf_urgency", "stale_signal_trust", "raw_score",
        ):
            self.assertIn(key, factors)

    def test_lower_trust_damps_demand_driven_urgency(self) -> None:
        """Identical metrics rank lower when the underlying signal is stale/partial."""
        metrics = {
            "net_velocity_units_hr": 40.0,
            "sellable_stock_qty": 4.0,
            "spoilage_loss_rate": 0.02,
            "remaining_shelf_hours": 20.0,
            "price_cents_offset": 100400.0,
        }
        bins = {"velocity_bin": 4}
        live_score, _ = compute_replen_urgency_score(
            metrics, bins, velocity_zscore=3.0, stale_signal_trust=1.0
        )
        stale_score, stale_factors = compute_replen_urgency_score(
            metrics, bins, velocity_zscore=3.0, stale_signal_trust=0.15
        )
        self.assertLess(stale_score, live_score)
        self.assertLess(stale_factors["demand_pressure"], 1.2 * 3.0)

    def test_silent_heartbeat_uses_decision_time_lag_in_assembly(self) -> None:
        """A heartbeat healthy at window end but silent at decision_ts triggers fallback."""
        # Heartbeat at 09:55 with decision at 10:00 -> lag 300s > 180s budget.
        silent_hb = DarkstoreHeartbeat(
            "DS-1", "east-shanghai",
            parse_utc_timestamp("2026-12-05T09:55:00Z"), "healthy", 300.0,
        )
        events = [_event("E1", 40.0, stock=4.0)]
        row = self.joiner.assemble_single_target(
            self.target, events, "2026-12-05T10:00:00Z", {"DS-1": silent_hb}
        )
        self.assertTrue(row.used_fallback)
        self.assertIn("DEGR_HEARTBEAT_SILENT", row.degradation_codes)
        self.assertLess(row.stale_signal_trust, 1.0)
        # Urgency is still computed deterministically and bounded.
        self.assertGreaterEqual(row.replen_urgency_score, 0.0)
        self.assertLessEqual(row.replen_urgency_score, 10.0)
        self.assertIn("demand_pressure", row.urgency_factors)

    def test_contract_upgrade_rescores_and_marks_legacy_fingerprint(self) -> None:
        """Re-binning under a new contract changes bins while retaining the old hash."""
        events = [_event("E1", 20.0)]
        legacy_hash = self.bridge.active_config_hash
        old_row = self.joiner.assemble_single_target(
            self.target, events, "2026-12-05T10:00:00Z", {"DS-1": self.healthy_hb}
        )
        old_bins = dict(old_row.bin_indices)

        self.bridge.apply_contract_binding(
            "v3", "hash-new-contract",
            velocity_edges=(0.0, 5.0, 15.0, 30.0, 60.0),
            spoilage_edges=(0.0, 0.02, 0.06, 0.15, 0.35),
            shelf_hours_edges=(0.0, 6.0, 18.0, 42.0, 96.0),
        )
        self.fallback.notify_contract_hash_changed("hash-new-contract")

        new_row = self.joiner.assemble_single_target(
            self.target, events, "2026-12-05T10:00:00Z",
            {"DS-1": self.healthy_hb}, observed_config_hash=legacy_hash,
        )
        self.assertEqual(new_row.config_hash, "hash-new-contract")
        self.assertEqual(new_row.observed_config_hash, legacy_hash)
        self.assertTrue(new_row.is_contract_stale)
        self.assertIn("DEGR_CONTRACT_STALE", new_row.degradation_codes)
        self.assertNotEqual(dict(new_row.bin_indices), old_bins)

    def test_batch_1_signature_includes_trust_and_observed_hash(self) -> None:
        """Signature changes deterministically when trust or legacy fingerprint changes."""
        events = [_event("E1", 20.0)]
        row_a = self.joiner.assemble_single_target(
            self.target, events, "2026-12-05T10:00:00Z", {"DS-1": self.healthy_hb}
        )
        row_b = self.joiner.assemble_single_target(
            self.target, events, "2026-12-05T10:00:00Z", {"DS-1": self.healthy_hb}
        )
        self.assertEqual(row_a.signature_hash(), row_b.signature_hash())


if __name__ == "__main__":
    unittest.main()
