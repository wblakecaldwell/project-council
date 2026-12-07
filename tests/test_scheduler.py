"""Scheduler tests: build the launchd plist and crontab lines without installing anything."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import __main__ as cli
from engine import config, scheduler


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.paths = config.Paths(tempfile.mkdtemp(prefix="council-sched-"))
        self.addCleanup(shutil.rmtree, self.paths.base, True)

    def test_parse_times(self):
        self.assertEqual(scheduler.parse_times("07:00"), [(7, 0)])
        self.assertEqual(scheduler.parse_times("19:00, 7:00,19:00"), [(7, 0), (19, 0)])
        for bad in ("7", "24:00", "07:60", "07:00,", "noon"):
            with self.assertRaises(SystemExit):
                scheduler.parse_times(bad)

    def test_plist_twice_a_day_keeps_the_mac_awake(self):
        times, wd = scheduler._when("daily", "sun", "07:00,19:00")
        p = scheduler.plist(self.paths, times, wd)
        self.assertEqual(p["StartCalendarInterval"], [{"Hour": 7, "Minute": 0}, {"Hour": 19, "Minute": 0}])
        self.assertEqual(p["ProgramArguments"][:2], ["/usr/bin/caffeinate", "-i"])
        self.assertEqual(p["ProgramArguments"][-3:], ["-m", "engine", "run"])
        self.assertEqual(p["EnvironmentVariables"]["PROJECT_COUNCIL_DIR"], str(self.paths.base))

    def test_plist_weekly(self):
        times, wd = scheduler._when("weekly", "wed", "06:30")
        p = scheduler.plist(self.paths, times, wd)
        self.assertEqual(p["StartCalendarInterval"], [{"Hour": 6, "Minute": 30, "Weekday": 3}])

    def test_cron_one_line_per_time_no_caffeinate(self):
        times, wd = scheduler._when("daily", "sun", "07:00,19:30")
        lines = scheduler.cron_lines(self.paths, times, wd)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("0 7 * * * "))
        self.assertTrue(lines[1].startswith("30 19 * * * "))
        self.assertTrue(all(scheduler.MARK in l and "caffeinate" not in l for l in lines))

    def test_cron_escapes_percent_and_rejects_newlines(self):
        times, wd = scheduler._when("daily", "sun", "07:00")
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/opt/100%safe"}):
            lines = scheduler.cron_lines(self.paths, times, wd)
        self.assertIn("100\\%safe", lines[0])
        for bad in ("/usr/bin\n* * * * * id", "/usr/bin\recho"):
            with mock.patch.dict(os.environ, {"PATH": bad}):
                with self.assertRaises(SystemExit):
                    scheduler.cron_lines(self.paths, times, wd)

    def test_remove_handles_missing_crontab_no_existing_crontab_and_invalid_council_schedule(self):
        # Missing crontab binary -> friendly SystemExit
        with mock.patch.object(scheduler.sys, "platform", "linux"), \
                mock.patch("subprocess.run", side_effect=FileNotFoundError("crontab")):
            with self.assertRaises(SystemExit) as ctx:
                scheduler.main(self.paths, "remove")
        self.assertIn("crontab", str(ctx.exception))

        # No existing crontab (crontab -l exits 1) -> does NOT pipe "\n" to crontab -
        no_tab = subprocess.CompletedProcess(["crontab", "-l"], 1, "", "no crontab for user")
        with mock.patch.object(scheduler.sys, "platform", "linux"), \
                mock.patch("subprocess.run", return_value=no_tab) as run_mock:
            self.assertEqual(scheduler.main(self.paths, "remove"), 0)
        self.assertEqual(run_mock.call_count, 1)

        # Invalid schedule in council.json still allows `schedule remove`
        self.paths.council.write_text(json.dumps({
            "pack": "woodworking",
            "schedule": {"every": "bogus", "day": "nope", "time": "99:99"},
        }))
        with mock.patch.object(scheduler.sys, "platform", "linux"), \
                mock.patch("subprocess.run", return_value=no_tab):
            self.assertEqual(cli.main(["--dir", str(self.paths.base), "schedule", "remove"]), 0)

    def test_describe(self):
        self.assertEqual(scheduler.describe("daily", "sun", [(7, 0), (19, 0)]), "every day at 07:00 and 19:00")
        self.assertEqual(scheduler.describe("weekly", "sun", [(6, 0)]), "every Sun at 06:00")


if __name__ == "__main__":
    unittest.main()
