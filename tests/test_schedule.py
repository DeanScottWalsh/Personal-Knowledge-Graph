import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import gui  # noqa: E402


class ScheduleTests(unittest.TestCase):
    def test_schedule_defaults_to_monthly_and_accepts_known_values(self):
        self.assertEqual(gui.normalize_generation_schedule(None), "monthly")
        self.assertEqual(gui.normalize_generation_schedule(""), "monthly")
        self.assertEqual(gui.normalize_generation_schedule("nonsense"), "monthly")
        self.assertEqual(gui.normalize_generation_schedule("Daily"), "daily")
        self.assertEqual(gui.normalize_generation_schedule(" weekly "), "weekly")
        self.assertEqual(gui.normalize_generation_schedule("monthly"), "monthly")

    def test_due_times_for_daily_weekly_and_monthly(self):
        self.assertEqual(
            gui.generation_due_at("daily", "2026-12-01T10:00:00"),
            datetime(2026, 12, 2, 10, 0, 0),
        )
        self.assertEqual(
            gui.generation_due_at("weekly", "2026-12-01T10:00:00"),
            datetime(2026, 12, 8, 10, 0, 0),
        )
        self.assertEqual(
            gui.generation_due_at("monthly", "2026-12-15T09:30:00"),
            datetime(2027, 1, 15, 9, 30, 0),
        )
        # End-of-month dates clamp to the last day of the next month.
        self.assertEqual(
            gui.generation_due_at("monthly", "2026-01-31T09:30:00"),
            datetime(2026, 2, 28, 9, 30, 0),
        )
        self.assertIsNone(gui.generation_due_at("monthly", None))


if __name__ == "__main__":
    unittest.main()
