"""Comprehensive test suite for the Server Disk Capacity Monitor CLI."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

# Ensure project root is importable regardless of working directory.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import alerts


def make_snap(
    day_str: str,
    host: str = "srv-01",
    used: str | int | float = 500,
    total: str | int | float = 1000,
    inode: str | int | float = 50,
) -> alerts.Snapshot:
    return alerts.Snapshot(
        day=date.fromisoformat(day_str),
        host=host,
        used_gb=Decimal(str(used)),
        total_gb=Decimal(str(total)),
        inode_pct=Decimal(str(inode)),
    )


class TestUtilizationPctRule(unittest.TestCase):
    def _rule(self, threshold: str = "85", hysteresis: str = "3", rule_id: str = "1") -> dict:
        return {
            "id": rule_id,
            "host": "srv-01",
            "type": "utilization_pct",
            "threshold_pct": Decimal(threshold),
            "hysteresis_pct": Decimal(hysteresis),
        }

    def test_exact_threshold_triggers_and_hysteresis_blocks_refire(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=849, total=1000),  # 84.9% - no fire
            make_snap("2026-09-02", used=850, total=1000),  # 85.0% - fires
            make_snap("2026-09-03", used=880, total=1000),  # 88.0% - active, no fire
            make_snap("2026-09-04", used=820, total=1000),  # 82.0% - exact reset boundary, stays active
            make_snap("2026-09-05", used=860, total=1000),  # 86.0% - still active, no fire
            make_snap("2026-09-06", used=819, total=1000),  # 81.9% < 82% - resets
            make_snap("2026-09-07", used=850, total=1000),  # 85.0% - fires again
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                "2026-09-02  1  srv-01  utilization_pct >= 85%",
                "2026-09-07  1  srv-01  utilization_pct >= 85%",
            ],
        )

    def test_exact_arithmetic_avoids_float_precision_bug(self) -> None:
        # 246 / 300 = 0.82 exactly; float math can drift below 82.0% and falsely reset.
        snaps = [
            make_snap("2026-09-01", used=255, total=300),  # 85.0% - fires
            make_snap("2026-09-02", used=246, total=300),  # 82.0% exact - must NOT reset
            make_snap("2026-09-03", used=260, total=300),  # 86.67% - must NOT re-fire
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-01"])

    def test_zero_hysteresis_rearms_immediately_below_threshold(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=850, total=1000),  # fires
            make_snap("2026-09-02", used=849, total=1000),  # resets (< 85)
            make_snap("2026-09-03", used=850, total=1000),  # fires again
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule(hysteresis="0")])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-01", "2026-09-03"])

    def test_multiple_utilization_rules_on_same_host_track_independent_state(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=820, total=1000),  # triggers rule 1 (80%)
            make_snap("2026-09-02", used=910, total=1000),  # triggers rule 2 (90%)
        ]
        rules = [
            self._rule(threshold="80", hysteresis="2", rule_id="1"),
            self._rule(threshold="90", hysteresis="2", rule_id="2"),
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, rules)
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                "2026-09-01  1  srv-01  utilization_pct >= 80%",
                "2026-09-02  2  srv-01  utilization_pct >= 90%",
            ],
        )

    def test_decimal_threshold_and_hysteresis_formatting(self) -> None:
        snaps = [
            make_snap("2026-09-01", used="85.50", total=100),  # 85.5% exact -> fires
            make_snap("2026-09-02", used="83.00", total=100),  # 83.0% exact reset boundary -> stays active
            make_snap("2026-09-03", used="82.99", total=100),  # < 83.0% -> resets
            make_snap("2026-09-04", used="85.50", total=100),  # fires again
        ]
        fired = alerts.evaluate_all(
            {"srv-01": snaps}, [self._rule(threshold="85.50", hysteresis="2.50")]
        )
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                "2026-09-01  1  srv-01  utilization_pct >= 85.5%",
                "2026-09-04  1  srv-01  utilization_pct >= 85.5%",
            ],
        )

    def test_high_precision_decimal_beyond_28_digits(self) -> None:
        threshold = "85.0000000000000000000000000001"
        snaps = [
            make_snap("2026-09-01", used="85", total=100),  # strictly below threshold
            make_snap("2026-09-02", used=threshold, total=100),  # exact match -> FIRES
            make_snap("2026-09-03", used="82.0000000000000000000000000001", total=100),  # exact reset -> stays active
            make_snap("2026-09-04", used="82", total=100),  # strictly below reset -> rearms
            make_snap("2026-09-05", used=threshold, total=100),  # FIRES again
        ]
        fired = alerts.evaluate_all(
            {"srv-01": snaps}, [self._rule(threshold=threshold, hysteresis="3")]
        )
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                f"2026-09-02  1  srv-01  utilization_pct >= {threshold}%",
                f"2026-09-05  1  srv-01  utilization_pct >= {threshold}%",
            ],
        )

    def test_hysteresis_greater_than_threshold_never_resets(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=800, total=1000),  # fires
            make_snap("2026-09-02", used=0, total=1000),  # 0% is not < -10%
            make_snap("2026-09-03", used=900, total=1000),  # still active
        ]
        fired = alerts.evaluate_all(
            {"srv-01": snaps}, [self._rule(threshold="80", hysteresis="90")]
        )
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-01"])

    def test_disk_resize_uses_each_day_total_gb(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=850, total=1000),  # 85% -> fires
            make_snap("2026-09-02", used=850, total=2000),  # resized -> 42.5% -> resets
            make_snap("2026-09-03", used=1700, total=2000),  # 85% -> fires again
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-01", "2026-09-03"])


class TestDailyGrowthGbRule(unittest.TestCase):
    def _rule(self, min_delta: str = "40", streak_days: int = 2) -> dict:
        return {
            "id": "2",
            "host": "srv-01",
            "type": "daily_growth_gb",
            "min_delta_gb": Decimal(min_delta),
            "streak_days": streak_days,
        }

    def test_streak_fires_once_and_rearms_after_break(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=100),
            make_snap("2026-09-02", used=140),  # +40 (streak 1)
            make_snap("2026-09-03", used=180),  # +40 (streak 2 -> FIRES)
            make_snap("2026-09-04", used=230),  # +50 (streak 3 -> active, no fire)
            make_snap("2026-09-05", used=250),  # +20 (streak broken)
            make_snap("2026-09-06", used=295),  # +45 (streak 1)
            make_snap("2026-09-07", used=340),  # +45 (streak 2 -> FIRES again)
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                "2026-09-03  2  srv-01  daily_growth_gb >= 40GB (2d)",
                "2026-09-07  2  srv-01  daily_growth_gb >= 40GB (2d)",
            ],
        )

    def test_missing_calendar_day_breaks_streak(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=100),
            make_snap("2026-09-02", used=150),  # +50 (streak 1)
            # 2026-09-03 missing
            make_snap("2026-09-04", used=250),  # gap of 2 days -> resets streak
            make_snap("2026-09-05", used=300),  # +50 (streak 1, not 2)
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual(fired, [])

    def test_streak_of_one_day_does_not_repeat_on_consecutive_days(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=100),
            make_snap("2026-09-02", used=150),  # +50 -> FIRES
            make_snap("2026-09-03", used=210),  # +60 -> already active, no fire
            make_snap("2026-09-04", used=220),  # +10 -> resets
            make_snap("2026-09-05", used=270),  # +50 -> FIRES again
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule(streak_days=1)])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-02", "2026-09-05"])

    def test_active_streak_rearms_after_missing_day_and_negative_or_zero_growth(self) -> None:
        snaps = [
            make_snap("2026-09-01", used="10.0"),
            make_snap("2026-09-02", used="10.3"),  # +0.3 -> FIRES (streak_days=1)
            # 2026-09-03 missing -> resets active streak
            make_snap("2026-09-04", used="11.0"),  # gap=2 -> reset, does not fire on jump
            make_snap("2026-09-05", used="11.3"),  # +0.3 exact (avoids float 0.1+0.2 drift) -> FIRES
            make_snap("2026-09-06", used="11.3"),  # +0.0 -> resets
            make_snap("2026-09-07", used="11.0"),  # -0.3 -> stays reset
            make_snap("2026-09-08", used="11.3"),  # +0.3 -> FIRES again
        ]
        fired = alerts.evaluate_all(
            {"srv-01": snaps}, [self._rule(min_delta="0.3", streak_days=1)]
        )
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                "2026-09-02  2  srv-01  daily_growth_gb >= 0.3GB (1d)",
                "2026-09-05  2  srv-01  daily_growth_gb >= 0.3GB (1d)",
                "2026-09-08  2  srv-01  daily_growth_gb >= 0.3GB (1d)",
            ],
        )

    def test_leap_year_and_year_boundary_consecutive_days(self) -> None:
        snaps = [
            make_snap("2024-02-28", used=100),
            make_snap("2024-02-29", used=140),  # +40 (streak 1)
            make_snap("2024-03-01", used=180),  # +40 (streak 2 -> FIRES)
            make_snap("2026-12-30", used=200),
            make_snap("2026-12-31", used=250),  # +50 (streak 1)
            make_snap("2027-01-01", used=300),  # +50 (streak 2 -> FIRES)
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual([a.day.isoformat() for a in fired], ["2024-03-01", "2027-01-01"])


class TestDaysToFullRule(unittest.TestCase):
    def _rule(self, lookback: int = 4, max_days: str = "5") -> dict:
        return {
            "id": "3",
            "host": "srv-01",
            "type": "days_to_full",
            "lookback_days": lookback,
            "max_days_left": Decimal(max_days),
        }

    def test_waits_for_lookback_transitions_and_fires_once_at_boundary(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=700, total=1000),
            make_snap("2026-09-02", used=750, total=1000),
            make_snap("2026-09-03", used=800, total=1000),
            make_snap("2026-09-04", used=820, total=1000),  # only 3 transitions -> skip
            make_snap("2026-09-05", used=850, total=1000),  # growth=150/4=37.5, rem=150 -> 4.0d <= 5 -> FIRES
            make_snap("2026-09-06", used=890, total=1000),  # growth=140/4=35, rem=110 -> 3.14d -> active, no fire
            make_snap("2026-09-07", used=600, total=1000),  # disk cleaned -> negative growth -> resets
            make_snap("2026-09-08", used=650, total=1000),
            make_snap("2026-09-09", used=700, total=1000),
            make_snap("2026-09-10", used=750, total=1000),
            make_snap("2026-09-11", used=800, total=1000),  # growth=200/4=50, rem=200 -> 4.0d <= 5 -> FIRES again
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                "2026-09-05  3  srv-01  days_to_full <= 5d (4d)",
                "2026-09-11  3  srv-01  days_to_full <= 5d (4d)",
            ],
        )

    def test_zero_or_negative_growth_never_fires(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=990, total=1000),
            make_snap("2026-09-02", used=990, total=1000),
            make_snap("2026-09-03", used=990, total=1000),
            make_snap("2026-09-04", used=990, total=1000),
            make_snap("2026-09-05", used=990, total=1000),  # zero growth
            make_snap("2026-09-06", used=985, total=1000),  # negative growth
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual(fired, [])

    def test_normalizes_growth_across_missing_calendar_day(self) -> None:
        # 2 transitions spanning 3 calendar days: growth=60 over 3 days = 20 GB/day.
        # Remaining = 120 GB -> 120 / 20 = 6.0 days (> 5) -> must NOT fire.
        snaps = [
            make_snap("2026-09-01", used=820, total=1000),
            make_snap("2026-09-02", used=850, total=1000),
            # 2026-09-03 missing
            make_snap("2026-09-04", used=880, total=1000),
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule(lookback=2, max_days="5")])
        self.assertEqual(fired, [])

    def test_already_full_disk_with_positive_growth_fires(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=980, total=1000),
            make_snap("2026-09-02", used=990, total=1000),
            make_snap("2026-09-03", used=1005, total=1000),  # over-allocated, remaining clamped to 0
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule(lookback=2, max_days="5")])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-03"])

    def test_fewer_than_lookback_plus_one_rows_never_fires(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=900, total=1000),
            make_snap("2026-09-02", used=950, total=1000),
            make_snap("2026-09-03", used=999, total=1000),
        ]
        self.assertEqual(alerts.evaluate_all({"srv-01": snaps}, [self._rule(lookback=3)]), [])
        self.assertEqual(alerts.evaluate_all({"srv-01": snaps[:1]}, [self._rule(lookback=1)]), [])

    def test_exact_boundary_avoids_float_division_drift(self) -> None:
        # Growth=17 over 7 days = 17/7 GB/day, remaining=17 GB -> exact 7.0 days left.
        # In float math, 17 / (17 / 7) = 7.000000000000001 > 7, which would miss firing.
        snaps = [
            make_snap("2026-09-01", used=100, total=134),
            make_snap("2026-09-02", used=102, total=134),
            make_snap("2026-09-03", used=105, total=134),
            make_snap("2026-09-04", used=107, total=134),
            make_snap("2026-09-05", used=110, total=134),
            make_snap("2026-09-06", used=112, total=134),
            make_snap("2026-09-07", used=114, total=134),
            make_snap("2026-09-08", used=117, total=134),
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule(lookback=7, max_days="7")])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-08"])

    def test_zero_max_days_left_only_fires_when_full_and_growing(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=990, total=1000),
            make_snap("2026-09-02", used=999, total=1000),  # remaining=1 > 0 -> no fire
            make_snap("2026-09-03", used=1000, total=1000),  # remaining=0, growth=+10 -> fires
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule(lookback=1, max_days="0")])
        self.assertEqual(
            [a.format_line() for a in fired],
            ["2026-09-03  3  srv-01  days_to_full <= 0d (1d)"],
        )

    def test_rearms_when_days_left_exceeds_max_without_negative_growth(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=900, total=1000),
            make_snap("2026-09-02", used=920, total=1000),  # g=20, rem=80 -> 4d <= 5 -> FIRES
            make_snap("2026-09-03", used=921, total=1000),  # g=1, rem=79 -> 79d > 5 -> resets
            make_snap("2026-09-04", used=941, total=1000),  # g=20, rem=59 -> 2.95d <= 5 -> FIRES again
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule(lookback=1, max_days="5")])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-02", "2026-09-04"])


class TestInodeDivergenceRule(unittest.TestCase):
    def _rule(self, min_gap: str = "25") -> dict:
        return {
            "id": "4",
            "host": "srv-01",
            "type": "inode_divergence",
            "min_gap_pct": Decimal(min_gap),
        }

    def test_already_high_on_first_day_does_not_fire_until_crossing(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=300, total=1000, inode=70),    # gap=40% on day 1 -> no fire
            make_snap("2026-09-02", used=300, total=1000, inode=75),    # gap=45%, prev not below -> no fire
            make_snap("2026-09-03", used=500, total=1000, inode=74.9),  # gap=24.9% -> below
            make_snap("2026-09-04", used=500, total=1000, inode=75.0),  # gap=25.0% exact -> FIRES
            make_snap("2026-09-05", used=500, total=1000, inode=80.0),  # gap=30.0% -> stays high, no fire
            make_snap("2026-09-06", used=500, total=1000, inode=70.0),  # gap=20.0% -> below
            make_snap("2026-09-07", used=500, total=1000, inode=76.0),  # gap=26.0% -> FIRES again
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual(
            [a.format_line() for a in fired],
            [
                "2026-09-04  4  srv-01  inode_divergence >= 25%",
                "2026-09-07  4  srv-01  inode_divergence >= 25%",
            ],
        )

    def test_exact_boundary_avoids_float_precision_bug(self) -> None:
        # 84 / 300 = 28.0% exact; in float math, 53.0 - (84 / 300 * 100) = 24.999999999999996 < 25.
        snaps = [
            make_snap("2026-09-01", used=150, total=300, inode=50),  # gap=0% -> below
            make_snap("2026-09-02", used=84, total=300, inode=53),   # gap=25.0% exact -> FIRES
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-02"])

    def test_crossing_across_missing_calendar_day_still_fires(self) -> None:
        snaps = [
            make_snap("2026-09-01", used=500, total=1000, inode=60),  # gap=10% -> below
            # 2026-09-02 missing
            make_snap("2026-09-03", used=500, total=1000, inode=80),  # gap=30% -> FIRES
        ]
        fired = alerts.evaluate_all({"srv-01": snaps}, [self._rule()])
        self.assertEqual([a.day.isoformat() for a in fired], ["2026-09-03"])


class TestDataLoadingSortingAndCLI(unittest.TestCase):
    def test_whitespace_in_csv_out_of_order_dates_and_natural_rule_id_sort(self) -> None:
        csv_content = (
            "date, host, used_gb, total_gb, inode_pct\n"
            "2026-09-02, srv-a, 900, 1000, 50.0\n"
            "2026-09-01, srv-a, 700, 1000, 50.0\n"
            "2026-09-02, srv-b, 900, 1000, 50.0\n"
        )
        rules_content = [
            {"id": "10", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
            {"id": "2", "host": "srv-b", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "usage.csv"
            rules_path = Path(tmp) / "rules.json"
            csv_path.write_text(csv_content, encoding="utf-8")
            rules_path.write_text(json.dumps(rules_content), encoding="utf-8")

            snaps = alerts.load_snapshots(csv_path, warnings_out=io.StringIO())
            rules = alerts.load_rules(rules_path)
            fired = alerts.evaluate_all(snaps, rules)

            # Rule "2" must sort before Rule "10" on the same date, and columns align cleanly.
            self.assertEqual(
                alerts.format_alerts(fired),
                [
                    "2026-09-02  2   srv-b  utilization_pct >= 85%",
                    "2026-09-02  10  srv-a  utilization_pct >= 85%",
                ],
            )

    def test_bad_csv_rows_and_duplicates_warn_without_crashing(self) -> None:
        csv_content = (
            "date,host,used_gb,total_gb,inode_pct\n"
            "2026-09-01,srv-a,900,0,50\n"       # invalid: total_gb == 0
            "not-a-date,srv-a,900,1000,50\n"    # invalid date
            "2026-09-01,srv-a,700,1000,50\n"    # valid
            "2026-09-01,srv-a,860,1000,50\n"    # duplicate -> latest row wins (860)
            "\n"                                # blank line
        )
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "usage.csv"
            csv_path.write_text(csv_content, encoding="utf-8")
            warnings = io.StringIO()
            snaps = alerts.load_snapshots(csv_path, warnings_out=warnings)

            self.assertEqual(len(snaps["srv-a"]), 1)
            self.assertEqual(snaps["srv-a"][0].used_gb, Decimal("860"))
            self.assertIn("total_gb must be > 0", warnings.getvalue())
            self.assertIn("duplicate snapshot", warnings.getvalue())

    def test_invalid_inputs_raise_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(alerts.ConfigError):
                alerts.load_rules(bad_json)

            bad_csv = Path(tmp) / "missing_col.csv"
            bad_csv.write_text("date,host,used_gb,total_gb\n2026-09-01,a,1,2\n", encoding="utf-8")
            with self.assertRaises(alerts.ConfigError):
                alerts.load_snapshots(bad_csv, warnings_out=io.StringIO())

    def test_no_alerts_produces_empty_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "usage.csv"
            rules_path = Path(tmp) / "rules.json"
            csv_path.write_text(
                "date,host,used_gb,total_gb,inode_pct\n2026-09-01,srv-a,100,1000,10\n",
                encoding="utf-8",
            )
            rules_path.write_text(
                json.dumps([{"id": "1", "host": "other-host", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}]),
                encoding="utf-8",
            )
            res = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "alerts.py"), str(csv_path), str(rules_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, "")
            self.assertEqual(res.stderr, "")

    def test_bom_crlf_extra_reordered_columns_quoted_spaces_and_leading_blank_line(self) -> None:
        csv_bytes = (
            "\ufeff\r\n"
            "  extra_left , inode_pct , total_gb , date , used_gb , host , extra_right  \r\n"
            " ignored , 60.0 , 1000 , 2026-09-02 , 900 , \"srv-a\" , note1 \r\n"
            " ignored , 50.0 , 1000 , 2026-09-01 , 700 , \"srv-a\" , note2 \r\n"
            " badrow \r\n"
        ).encode("utf-8")
        rules_bytes = json.dumps(
            [{"id": "r1", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}]
        ).encode("utf-8-sig")

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "bom_crlf.csv"
            rules_path = Path(tmp) / "bom_rules.json"
            csv_path.write_bytes(csv_bytes)
            rules_path.write_bytes(rules_bytes)

            warnings = io.StringIO()
            snaps = alerts.load_snapshots(csv_path, warnings_out=warnings)
            rules = alerts.load_rules(rules_path)
            fired = alerts.evaluate_all(snaps, rules)

            self.assertEqual(
                alerts.format_alerts(fired),
                ["2026-09-02  r1  srv-a  utilization_pct >= 85%"],
            )
            # Leading blank line is line 1, header is line 2, badrow is physical line 5.
            self.assertIn("skipping line 5", warnings.getvalue())

    def test_mixed_rule_id_sorting_and_multiple_rules_per_host(self) -> None:
        snaps = {
            "srv-a": [
                make_snap("2026-09-01", host="srv-a", used=700, total=1000, inode=50),
                make_snap("2026-09-02", host="srv-a", used=900, total=1000, inode=90),
            ],
            "unmonitored-host": [
                make_snap("2026-09-01", host="unmonitored-host", used=999, total=1000, inode=99),
            ],
        }
        rules = [
            {"id": "r2", "host": "srv-a", "type": "daily_growth_gb", "min_delta_gb": Decimal("100"), "streak_days": 1},
            {"id": "10", "host": "srv-a", "type": "daily_growth_gb", "min_delta_gb": Decimal("150"), "streak_days": 1},
            {"id": "r1", "host": "srv-a", "type": "utilization_pct", "threshold_pct": Decimal("85"), "hysteresis_pct": Decimal("3")},
            {"id": "2", "host": "srv-a", "type": "utilization_pct", "threshold_pct": Decimal("80"), "hysteresis_pct": Decimal("2")},
            {"id": "²", "host": "missing-host", "type": "utilization_pct", "threshold_pct": Decimal("80"), "hysteresis_pct": Decimal("2")},
        ]
        # Also verify Unicode digit ID does not crash rule_id_sort_key when evaluated.
        rules.append({"id": "²", "host": "srv-a", "type": "utilization_pct", "threshold_pct": Decimal("88"), "hysteresis_pct": Decimal("2")})
        fired = alerts.evaluate_all(snaps, rules)
        self.assertEqual(
            [a.rule_id for a in fired],
            ["2", "10", "r1", "r2", "²"],
        )

    def test_invalid_rule_definitions_raise_config_error(self) -> None:
        bad_rule_sets = [
            {},  # not a list
            ["not-an-object"],
            [{"id": "1", "host": "srv-a"}],  # missing common key 'type'
            [{"id": None, "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}],
            [{"id": True, "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}],
            [{"id": "   ", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}],
            [{"id": "1", "host": None, "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}],
            [{"id": "1", "host": "   ", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}],
            [{"id": "1", "host": "srv-a", "type": 123}],
            [{"id": "1", "host": "srv-a", "type": "unknown_rule"}],
            [{"id": "1", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85}],  # missing hysteresis_pct
            [
                {"id": "1", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
                {"id": 1, "host": "srv-b", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
            ],
            [{"id": "1", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 0, "hysteresis_pct": 3}],
            [{"id": "1", "host": "srv-a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": -1}],
            [{"id": "1", "host": "srv-a", "type": "daily_growth_gb", "min_delta_gb": -1, "streak_days": 1}],
            [{"id": "1", "host": "srv-a", "type": "daily_growth_gb", "min_delta_gb": 10, "streak_days": 0}],
            [{"id": "1", "host": "srv-a", "type": "days_to_full", "lookback_days": 2, "max_days_left": -1}],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            rules_path = Path(tmp) / "rules.json"
            for bad in bad_rule_sets:
                rules_path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(alerts.ConfigError, msg=f"Expected ConfigError for {bad!r}"):
                    alerts.load_rules(rules_path)

    def test_cli_exit_codes_for_errors_and_empty_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            valid_csv = tmp_dir / "valid.csv"
            valid_csv.write_text("date,host,used_gb,total_gb,inode_pct\n2026-09-01,srv-a,100,1000,10\n", encoding="utf-8")
            empty_rules = tmp_dir / "empty.json"
            empty_rules.write_text("[]", encoding="utf-8")
            broken_json = tmp_dir / "broken.json"
            broken_json.write_text("[", encoding="utf-8")
            missing_col_csv = tmp_dir / "missing_col.csv"
            missing_col_csv.write_text("date,host,used_gb,total_gb\n", encoding="utf-8")
            bad_utf8 = tmp_dir / "bad_utf8.csv"
            bad_utf8.write_bytes(b"\xff\xfe\x00\x00")

            # Empty rules -> success with empty stdout
            ok_res = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "alerts.py"), str(valid_csv), str(empty_rules)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok_res.returncode, 0)
            self.assertEqual(ok_res.stdout, "")

            # Error cases -> non-zero exit code, empty stdout, informative stderr
            for csv_arg, rules_arg in [
                (tmp_dir / "missing.csv", empty_rules),
                (valid_csv, tmp_dir / "missing.json"),
                (valid_csv, broken_json),
                (missing_col_csv, empty_rules),
                (bad_utf8, empty_rules),
            ]:
                err_res = subprocess.run(
                    [sys.executable, str(PROJECT_ROOT / "alerts.py"), str(csv_arg), str(rules_arg)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(err_res.returncode, 0)
                self.assertEqual(err_res.stdout, "")
                self.assertTrue(err_res.stderr.strip())

    def test_cli_end_to_end_matches_brief_sample_output(self) -> None:
        res = subprocess.run(
            [
                sys.executable,
                str(PROJECT_ROOT / "alerts.py"),
                str(PROJECT_ROOT / "disk_usage.csv"),
                str(PROJECT_ROOT / "rules.json"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stderr, "")
        self.assertEqual(
            res.stdout.strip().splitlines(),
            [
                "2026-09-03  1  db-prod-01   utilization_pct >= 85%",
                "2026-09-05  2  app-node-02  daily_growth_gb >= 40GB (2d)",
                "2026-09-06  3  db-prod-01   days_to_full <= 5d (4d)",
                "2026-09-08  4  app-node-02  inode_divergence >= 25%",
            ],
        )

    def test_security_and_malformed_json_rules_rejected(self) -> None:
        raw_bad_payloads = [
            '[{"id":"1","host":"a","type":"utilization_pct","threshold_pct":NaN,"hysteresis_pct":1}]',
            '[{"id":"1","host":"a","type":"utilization_pct","threshold_pct":Infinity,"hysteresis_pct":1}]',
            '[{"id":"1","host":"a","type":"utilization_pct","threshold_pct":-Infinity,"hysteresis_pct":1}]',
            '[{"id":"1","host":"a","type":"utilization_pct","threshold_pct":85,"threshold_pct":50,"hysteresis_pct":1}]',
            '[{"id":"1\\n2026-09-02  9  evil","host":"a","type":"utilization_pct","threshold_pct":85,"hysteresis_pct":1}]',
            '[{"id":"1","host":"a\\x1b[31m","type":"utilization_pct","threshold_pct":85,"hysteresis_pct":1}]',
            '[{"id":"1","host":"a","type":"utilization_pct","threshold_pct":1e-400,"hysteresis_pct":1}]',
            '[{"id":"1","host":"a","type":"daily_growth_gb","min_delta_gb":"1e10000","streak_days":1}]',
            '[{"id":"1","host":"a","type":"daily_growth_gb","min_delta_gb":"1_000","streak_days":1}]',
            '[{"id":"1","host":"a","type":"daily_growth_gb","min_delta_gb":10,"streak_days":2.0000000000000000000000000001}]',
            '[{"id":"1","host":"a","type":"daily_growth_gb","min_delta_gb":10,"streak_days":1000000001}]',
            '[{"id":"1","a":' + ("9" * 5000) + "}]",
            ("[" * 20000) + ("]" * 20000),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            rules_path = Path(tmp) / "rules.json"
            for payload in raw_bad_payloads:
                rules_path.write_text(payload, encoding="utf-8")
                with self.assertRaises(alerts.ConfigError, msg=f"Expected ConfigError for {payload[:80]!r}"):
                    alerts.load_rules(rules_path)

            # Valid JSON high-precision float stays exact (not truncated via IEEE-754 float).
            rules_path.write_text(
                '[{"id":"1","host":"a","type":"utilization_pct","threshold_pct":85.12345678901234567890,"hysteresis_pct":1}]',
                encoding="utf-8",
            )
            loaded = alerts.load_rules(rules_path)
            self.assertEqual(loaded[0]["threshold_pct"], Decimal("85.1234567890123456789"))

            # Bundled rules.json loads all 4 supported rule types cleanly.
            bundled = alerts.load_rules(PROJECT_ROOT / "rules.json")
            self.assertEqual(
                [r["type"] for r in bundled],
                ["utilization_pct", "daily_growth_gb", "days_to_full", "inode_divergence"],
            )

    def test_security_and_invalid_csv_rows_handled_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # Duplicate required header -> ConfigError
            dup_hdr = tmp_dir / "dup_hdr.csv"
            dup_hdr.write_text("date,host,used_gb,total_gb,inode_pct,used_gb\n", encoding="utf-8")
            with self.assertRaises(alerts.ConfigError):
                alerts.load_snapshots(dup_hdr, warnings_out=io.StringIO())

            # Empty and whitespace-only CSV -> ConfigError
            empty_csv = tmp_dir / "empty.csv"
            empty_csv.write_text("   \n\t\n", encoding="utf-8")
            with self.assertRaises(alerts.ConfigError):
                alerts.load_snapshots(empty_csv, warnings_out=io.StringIO())

            # NUL byte CSV: raises ConfigError on Python <3.11 or skips row with warning on 3.11+.
            nul_csv = tmp_dir / "nul.csv"
            nul_csv.write_bytes(b"date,host,used_gb,total_gb,inode_pct\n2026-09-01,\x00a,10,100,50\n")
            nul_warnings = io.StringIO()
            try:
                nul_snaps = alerts.load_snapshots(nul_csv, warnings_out=nul_warnings)
            except alerts.ConfigError:
                pass
            else:
                self.assertEqual(nul_snaps, {})
                self.assertIn("control characters", nul_warnings.getvalue())

            # Row-level invalid/malicious values skipped with warnings; valid rows kept.
            mixed_csv = tmp_dir / "mixed.csv"
            mixed_csv.write_text(
                "date,host,used_gb,total_gb,inode_pct\n"
                '2026-09-01,"srv\nfake",10,100,50\n'
                "2026-09-01,srv\x1b[31m,10,100,50\n"
                "2026-09-01,srv-a,NaN,100,50\n"
                "2026-09-01,srv-a,Infinity,100,50\n"
                "2026-09-01,srv-a,1_000,1000,50\n"
                "2026-09-01,srv-a,1e10000,1000,50\n"
                "2026-09-01,srv-a,1e-10000,1000,50\n"
                "2026-09-01,srv-a,1e1000000000,1000,50\n"
                "2026-09-01,srv-a,-1,100,50\n"
                "2026-09-01,srv-a,10,100,-0.1\n"
                "2026-09-01,srv-a,10,100,100.1\n"
                "2026-02-29,srv-a,10,100,50\n"
                "20260901,srv-a,10,100,50\n"
                "2026-W36-1,srv-a,10,100,50\n"
                "2024-02-29,srv-ok,-0.0,100,0\n"
                "2024-03-01,srv-ok,100,100,100\n",
                encoding="utf-8",
            )
            warnings = io.StringIO()
            snaps = alerts.load_snapshots(mixed_csv, warnings_out=warnings)
            self.assertEqual(list(snaps.keys()), ["srv-ok"])
            self.assertEqual(len(snaps["srv-ok"]), 2)
            self.assertEqual(snaps["srv-ok"][0].used_gb, Decimal(0))
            self.assertEqual(snaps["srv-ok"][0].inode_pct, Decimal(0))
            self.assertEqual(snaps["srv-ok"][1].inode_pct, Decimal(100))
            self.assertIn("control characters", warnings.getvalue())
            self.assertIn("YYYY-MM-DD", warnings.getvalue())

    def test_header_only_csv_and_huge_numeric_rule_id_sort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdr_csv = Path(tmp) / "hdr.csv"
            rules_path = Path(tmp) / "rules.json"
            hdr_csv.write_text("date,host,used_gb,total_gb,inode_pct\n", encoding="utf-8")
            rules_path.write_text("[]", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "alerts.py"), str(hdr_csv), str(rules_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, "")
            self.assertEqual(res.stderr, "")

        huge_id = "9" * 5000
        ids = [huge_id, "r1", "10", "2", "1", "01", "00", "0"]
        ids.sort(key=alerts.rule_id_sort_key)
        self.assertEqual(ids, ["0", "00", "01", "1", "2", "10", huge_id, "r1"])

    def test_cli_directory_help_and_bad_arg_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_rules = Path(tmp) / "empty.json"
            empty_rules.write_text("[]", encoding="utf-8")
            dir_res = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "alerts.py"), tmp, str(empty_rules)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dir_res.returncode, 1)
            self.assertEqual(dir_res.stdout, "")
            self.assertTrue(dir_res.stderr.strip())

        for extra_args in ([], ["only_one.csv"], ["a.csv", "b.json", "extra"]):
            bad_res = subprocess.run(
                [sys.executable, str(PROJECT_ROOT / "alerts.py"), *extra_args],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(bad_res.returncode, 2)

        help_res = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "alerts.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("disk_usage_csv", help_res.stdout)

    def test_format_number_edge_cases(self) -> None:
        self.assertEqual(alerts.format_number(Decimal("0")), "0")
        self.assertEqual(alerts.format_number(Decimal("-0.0")), "0")
        self.assertEqual(alerts.format_number(Decimal("100.00")), "100")
        self.assertEqual(alerts.format_number(Decimal("85.50")), "85.5")
        self.assertEqual(alerts.format_number(Decimal("1e5")), "100000")
        self.assertEqual(alerts.format_number(Decimal("1e-10")), "0.0000000001")
        self.assertEqual(
            alerts.format_number(Decimal("1" + "0" * 28 + ".50")),
            "1" + "0" * 28 + ".5",
        )


if __name__ == "__main__":
    unittest.main()
