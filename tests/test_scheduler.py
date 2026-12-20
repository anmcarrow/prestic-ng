import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from prestic.prestic import (
    BaseHandler,
    Profile,
    ServiceHandler,
    _is_scheduled_run_within_window,
    _local_wall_timestamps,
    _reschedule_after_scheduled_run,
)


class SchedulerTests(unittest.TestCase):
    def test_schedule_calculation_handles_hour_day_month_and_year_boundaries(self):
        cases = [
            ("hourly", datetime(2024, 12, 31, 23, 59), datetime(2025, 1, 1, 0, 0)),
            ("daily at 02:00", datetime(2024, 12, 31, 23), datetime(2025, 1, 1, 2)),
            ("weekly at 02:00", datetime(2025, 1, 5, 3), datetime(2025, 1, 6, 2)),
            ("monthly at 00:00", datetime(2024, 12, 31, 23), datetime(2025, 1, 1, 0)),
            ("*:30", datetime(2025, 1, 1, 23, 45), datetime(2025, 1, 2, 0, 30)),
            ("mon,tue at 08:15", datetime(2025, 1, 7, 9), datetime(2025, 1, 13, 8, 15)),
        ]

        for schedule, reference, expected in cases:
            with self.subTest(schedule=schedule):
                task = Profile("backup", {"schedule": schedule})
                self.assertEqual(task.find_next_run(reference), expected)

    def test_invalid_schedules_fail_with_profile_context(self):
        for schedule in (
            "not a schedule",
            "daily at 25:00",
            "daily at 10:60",
            "daily mon at 02:00",
            "hourly at 02:00",
        ):
            with self.subTest(schedule=schedule), self.assertRaisesRegex(
                ValueError, "invalid schedule for profile backup"
            ):
                Profile("backup", {"schedule": schedule})

    def test_cyclic_profile_inheritance_fails_instead_of_looping(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.ini"
            config.write_text(
                "[first]\ninherit = second\n\n[second]\ninherit = first\n",
                encoding="utf-8",
            )

            with patch("prestic.prestic.PROG_HOME", root / "home"), self.assertRaisesRegex(
                ValueError, "cyclic profile inheritance"
            ):
                BaseHandler(config)

    def test_missed_run_window_defaults_to_24_hours_and_can_be_unlimited(self):
        scheduled_for = datetime(2025, 1, 1, 2)
        scheduled_timestamp = scheduled_for.timestamp()
        task = Profile("backup")
        self.assertTrue(
            _is_scheduled_run_within_window(
                task, scheduled_for, scheduled_timestamp + 24 * 60 * 60
            )
        )
        self.assertFalse(
            _is_scheduled_run_within_window(
                task, scheduled_for, scheduled_timestamp + 24 * 60 * 60 + 1
            )
        )
        self.assertFalse(
            _is_scheduled_run_within_window(
                task, scheduled_for, scheduled_timestamp - 1
            )
        )

        unlimited = Profile("backup", {"missed-run-window": "0"})
        self.assertTrue(
            _is_scheduled_run_within_window(
                unlimited, scheduled_for, scheduled_timestamp + 30 * 24 * 60 * 60
            )
        )

    def test_clock_rollback_does_not_schedule_the_same_occurrence_again(self):
        task = Profile("backup", {"schedule": "daily at 02:00"})
        scheduled_for = datetime(2025, 1, 2, 2)

        _reschedule_after_scheduled_run(
            task,
            scheduled_for,
            datetime(2025, 1, 2, 1, 30),
        )

        self.assertEqual(task.next_run, datetime(2025, 1, 3, 2))

    def test_multiple_overdue_tasks_each_run_once_and_old_misses_are_skipped(self):
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.run_task = Mock()
        now = datetime.now().replace(second=0, microsecond=0)
        tasks = [
            Profile("first", {"schedule": "hourly"}),
            Profile("second", {"schedule": "hourly"}),
        ]
        for task in tasks:
            task.next_run = now - timedelta(hours=2)
            handler.run_scheduled_task(task)

        self.assertEqual(handler.run_task.call_count, 2)
        self.assertTrue(all(task.next_run > datetime.now() for task in tasks))

        too_old = Profile("too-old", {"schedule": "hourly"})
        too_old.next_run = datetime.now() - timedelta(hours=25)
        handler.run_scheduled_task(too_old)

        self.assertEqual(handler.run_task.call_count, 2)
        self.assertGreater(too_old.next_run, datetime.now())

    @unittest.skipUnless(hasattr(time, "tzset"), "local TZ override requires tzset")
    def test_dst_skips_nonexistent_time_and_runs_repeated_time_once(self):
        previous_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/New_York"
            time.tzset()
            spring = Profile("spring", {"schedule": "daily at 02:30"})
            self.assertEqual(
                spring.find_next_run(datetime(2025, 3, 8, 3)),
                datetime(2025, 3, 10, 2, 30),
            )

            fall = Profile("fall", {"schedule": "daily at 01:30"})
            self.assertEqual(
                fall.find_next_run(datetime(2025, 11, 2, 0, 45)),
                datetime(2025, 11, 2, 1, 30),
            )
            self.assertEqual(
                fall.find_next_run(datetime(2025, 11, 2, 1, 40)),
                datetime(2025, 11, 3, 1, 30),
            )
            repeated_timestamps = _local_wall_timestamps(datetime(2025, 11, 2, 1, 30))
            self.assertEqual(len(repeated_timestamps), 2)
            self.assertTrue(
                _is_scheduled_run_within_window(
                    fall,
                    datetime(2025, 11, 2, 1, 30),
                    repeated_timestamps[1] + 10 * 60,
                )
            )
        finally:
            if previous_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous_tz
            time.tzset()


if __name__ == "__main__":
    unittest.main()
