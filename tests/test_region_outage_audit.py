"""Unit tests for region/temp-zone full-outage audit alerts and stale fingerprint lineage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from darkstore_replen_feats.core import ReplenWalDatabase
from darkstore_replen_feats.point_in_time_joiner import (
    AssembledFeatureFrame,
    AssembledFeatureRow,
    PitCutoffViolationSummary,
)
from darkstore_replen_feats.replen_frame_audit import (
    ALERT_FALLBACK_RATIO,
    ALERT_REGION_TEMP_ZONE_FULL_OUTAGE,
    ReplenFrameAuditService,
)
from darkstore_replen_feats.replen_frame_audit.frame_audit import (
    detect_region_temp_zone_full_outages,
)

ACTIVE_HASH = "hash-active-01"
LEGACY_HASH = "hash-legacy-00"


def _row(
    store: str,
    region: str,
    zone: str,
    silent: bool,
    config_hash: str = ACTIVE_HASH,
    observed_hash: str = "",
) -> AssembledFeatureRow:
    return AssembledFeatureRow(
        darkstore_id=store,
        city_region=region,
        sku_id=f"SKU-{store}",
        sku_category="leafy_veg",
        temp_zone=zone,
        contract_version="v3",
        config_hash=config_hash,
        event_count_used=0 if silent else 2,
        future_events_dropped=0,
        used_fallback=silent,
        prior_tier="city_region_temp_category" if silent else "live_telemetry",
        degradation_codes=("DEGR_HEARTBEAT_SILENT",) if silent else ("LIVE_STREAM",),
        canonical_metrics={"net_velocity_units_hr": 10.0},
        zscores={"net_velocity_units_hr": 0.0},
        bin_indices={"velocity_bin": 2},
        replen_urgency_score=3.5,
        stale_signal_trust=0.2 if silent else 1.0,
        observed_config_hash=observed_hash,
    )


def _frame(rows: list[AssembledFeatureRow], frame_id: str = "FRM-X") -> AssembledFeatureFrame:
    return AssembledFeatureFrame(
        frame_id=frame_id,
        decision_ts="2026-12-05T10:00:00Z",
        contract_version="v3",
        config_hash=ACTIVE_HASH,
        rows=tuple(rows),
        pit_summary=PitCutoffViolationSummary(
            decision_ts="2026-12-05T10:00:00Z",
            total_candidate_events=4,
            accepted_before_cutoff=4,
            dropped_future_leak_events=0,
        ),
    )


class TestRegionTempZoneFullOutageAudit(unittest.TestCase):
    """Full regional/temperature-tier outage alerts even when fleet-wide ratio is low."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = ReplenWalDatabase(Path(self.tmp_dir.name) / "outage_audit.db")
        # High threshold so the fleet-wide fallback ratio never trips on its own.
        self.audit = ReplenFrameAuditService(
            db=self.db, max_fallback_ratio_alert=0.90, active_config_hash=ACTIVE_HASH
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_full_outage_alert_fires_under_low_overall_fallback_ratio(self) -> None:
        """One fully-silent region/zone group alerts despite a sub-threshold global ratio."""
        rows = [
            # north-beijing/chilled: single store, fully silent (1 of 4 rows = 25%).
            _row("DS-BJ-1", "north-beijing", "chilled", silent=True),
            _row("DS-SH-1", "east-shanghai", "chilled", silent=False),
            _row("DS-SH-2", "east-shanghai", "chilled", silent=False),
            _row("DS-SZ-1", "south-shenzhen", "frozen", silent=False),
        ]
        frame = _frame(rows, "FRM-LOCAL-OUTAGE")
        record = self.audit.record_frame(frame)
        self.assertLessEqual(record.fallback_ratio, 0.25)
        self.assertTrue(record.alert_triggered)
        self.assertIn(ALERT_REGION_TEMP_ZONE_FULL_OUTAGE, record.alert_reasons)
        self.assertNotIn(ALERT_FALLBACK_RATIO, record.alert_reasons)
        outages = record.lineage_summary["region_temp_zone_full_outages"]
        self.assertEqual(
            outages,
            [
                {
                    "city_region": "north-beijing",
                    "temp_zone": "chilled",
                    "darkstore_count": 1,
                    "darkstore_ids": ["DS-BJ-1"],
                }
            ],
        )

    def test_partial_outage_in_group_does_not_alert(self) -> None:
        """A group with at least one live store is not a full outage."""
        rows = [
            _row("DS-BJ-1", "north-beijing", "chilled", silent=True),
            _row("DS-BJ-2", "north-beijing", "chilled", silent=False),
        ]
        self.assertEqual(detect_region_temp_zone_full_outages(_frame(rows)), [])
        record = self.audit.record_frame(_frame(rows, "FRM-PARTIAL"))
        self.assertFalse(record.alert_triggered)
        self.assertEqual(record.alert_reasons, ())

    def test_multiple_distinct_stores_silent_in_same_group(self) -> None:
        """All darkstores of one region/zone being silent reports every affected store."""
        rows = [
            _row("DS-BJ-1", "north-beijing", "chilled", silent=True),
            _row("DS-BJ-2", "north-beijing", "chilled", silent=True),
            _row("DS-SH-1", "east-shanghai", "chilled", silent=False),
        ]
        record = self.audit.record_frame(_frame(rows, "FRM-MULTI"))
        outages = record.lineage_summary["region_temp_zone_full_outages"]
        self.assertEqual(len(outages), 1)
        self.assertEqual(outages[0]["darkstore_ids"], ["DS-BJ-1", "DS-BJ-2"])
        self.assertEqual(outages[0]["darkstore_count"], 2)

    def test_same_region_different_temp_zones_evaluated_independently(self) -> None:
        """Outage is scoped to (region, temp_zone); a live sibling zone does not mask it."""
        rows = [
            _row("DS-BJ-1", "north-beijing", "chilled", silent=True),
            _row("DS-BJ-2", "north-beijing", "frozen", silent=False),
        ]
        outages = detect_region_temp_zone_full_outages(_frame(rows))
        self.assertEqual(len(outages), 1)
        self.assertEqual(outages[0]["temp_zone"], "chilled")

    def test_stale_fingerprint_lineage_counted_in_audit(self) -> None:
        """Rows re-scored under a new contract retain and report the legacy fingerprint."""
        rows = [
            _row(
                "DS-BJ-1", "north-beijing", "chilled", silent=False,
                config_hash=ACTIVE_HASH, observed_hash=LEGACY_HASH,
            ),
            _row("DS-SH-1", "east-shanghai", "chilled", silent=False),
        ]
        record = self.audit.record_frame(_frame(rows, "FRM-STALE"))
        self.assertEqual(record.lineage_summary["stale_contract_rows"], 1)
        self.assertEqual(
            record.lineage_summary["stale_observed_hashes"], {LEGACY_HASH: 1}
        )
        signature_entry = record.lineage_summary["row_signatures"][0]
        self.assertEqual(signature_entry["observed_config_hash"], LEGACY_HASH)


if __name__ == "__main__":
    unittest.main()
