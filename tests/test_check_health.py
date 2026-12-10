import datetime as dt
import importlib.util
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_health.py"
SPEC = importlib.util.spec_from_file_location("check_health", SCRIPT_PATH)
health = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(health)


def row(day, at, ghcr=10, releases=5, crates=1):
    return {
        "day": day,
        "snapshot_at": at,
        "deltas": {"ghcr_downloads": ghcr, "release_downloads": releases, "crates_downloads": crates},
    }


class SnapshotProblemTests(unittest.TestCase):
    def test_reports_failed_source_and_failed_public_usage_source(self):
        snapshot = {
            "ghcr": {"ok": True, "data": {}},
            "homebrew": {"ok": False, "error": "HTTPError: 503"},
            "public_inference_usage": {
                "ok": True,
                "data": {"source_status": [{"source": "openrouter", "ok": False, "error": "ValueError: no chart"}]},
            },
        }
        problems = health.snapshot_problems(snapshot)
        self.assertEqual(len(problems), 2)
        self.assertIn("homebrew", problems[0])
        self.assertIn("openrouter", problems[1])

    @staticmethod
    def traffic(generated_at, views_end, clones_end):
        return {
            "generated_at": generated_at,
            "github_repo": {
                "ok": True,
                "data": {
                    "traffic": {
                        "views_daily": [{"timestamp": f"{views_end}T00:00:00Z"}] if views_end else [],
                        "clones_daily": [{"timestamp": f"{clones_end}T00:00:00Z"}] if clones_end else [],
                    }
                },
            },
        }

    def test_stalled_traffic_window_is_reported(self):
        problems = health.snapshot_problems(self.traffic("2026-09-29T12:00:00+00:00", "2026-09-23", "2026-09-23"))
        self.assertEqual(len(problems), 2)
        self.assertIn("2026-09-23", problems[0])

    def test_stalled_clone_feed_is_reported_while_views_advance(self):
        problems = health.snapshot_problems(self.traffic("2026-12-02T12:00:00+00:00", "2026-11-30", "2026-10-31"))
        self.assertEqual(len(problems), 1)
        self.assertIn("clones_daily", problems[0])

    def test_empty_traffic_series_is_reported(self):
        problems = health.snapshot_problems(self.traffic("2026-12-02T12:00:00+00:00", None, "2026-11-30"))
        self.assertEqual(len(problems), 1)
        self.assertIn("views_daily is empty", problems[0])

    def test_usual_traffic_lag_is_fine(self):
        self.assertEqual(health.snapshot_problems(self.traffic("2026-12-02T02:18:46+00:00", "2026-11-30", "2026-11-30")), [])

    def test_missing_homebrew_window_is_reported(self):
        snapshot = {"homebrew": {"ok": True, "data": {"install": {"30d": {"count": "1"}, "90d": {"count": "2"}, "365d": None}}}}
        problems = health.snapshot_problems(snapshot)
        self.assertEqual(len(problems), 1)
        self.assertIn("365d", problems[0])

    def test_healthy_snapshot_has_no_problems(self):
        snapshot = {"ghcr": {"ok": True}, "public_inference_usage": {"ok": True, "data": {"source_status": [{"ok": True}]}}}
        self.assertEqual(health.snapshot_problems(snapshot), [])


def latest_on(day):
    return {"generated_at": f"{day}T12:00:00+00:00"}


class DailyProblemTests(unittest.TestCase):
    def test_skipped_day_is_a_warning_not_a_failure(self):
        rows = [row("2026-11-30", "2026-11-30T19:06:05+00:00"), row("2026-12-02", "2026-12-02T02:18:46+00:00")]
        self.assertEqual(health.daily_problems(rows, latest_on("2026-12-02"), stalled_days=2), [])
        warnings = health.daily_warnings(rows)
        self.assertEqual(len(warnings), 1)
        self.assertIn("1 UTC day(s)", warnings[0])

    def test_normal_drift_is_not_reported(self):
        rows = [row("2026-11-29", "2026-11-29T15:29:41+00:00"), row("2026-11-30", "2026-11-30T19:06:05+00:00")]
        self.assertEqual(health.daily_problems(rows, latest_on("2026-11-30"), stalled_days=2), [])
        self.assertEqual(health.daily_warnings(rows), [])

    def test_counter_stalled_for_two_days_is_reported(self):
        rows = [
            row("2026-10-28", "2026-10-28T12:00:00+00:00", ghcr=0),
            row("2026-10-29", "2026-10-29T12:00:00+00:00", ghcr=0),
        ]
        problems = health.daily_problems(rows, latest_on("2026-10-29"), stalled_days=2)
        self.assertEqual(len(problems), 1)
        self.assertIn("ghcr_downloads", problems[0])

    def test_quiet_crate_is_not_reported(self):
        rows = [
            row("2026-10-28", "2026-10-28T12:00:00+00:00", crates=0),
            row("2026-10-29", "2026-10-29T12:00:00+00:00", crates=0),
        ]
        self.assertEqual(health.daily_problems(rows, latest_on("2026-10-29"), stalled_days=2), [])

    def test_one_zero_day_is_not_reported(self):
        rows = [
            row("2026-10-28", "2026-10-28T12:00:00+00:00", ghcr=0),
            row("2026-10-29", "2026-10-29T12:00:00+00:00"),
        ]
        self.assertEqual(health.daily_problems(rows, latest_on("2026-10-29"), stalled_days=2), [])

    def test_empty_or_stale_daily_series_is_reported(self):
        self.assertEqual(["daily.json has no rows"], health.daily_problems([], latest_on("2026-12-02"), stalled_days=2))
        rows = [row("2026-11-29", "2026-11-29T12:00:00+00:00"), row("2026-11-30", "2026-11-30T12:00:00+00:00")]
        problems = health.daily_problems(rows, latest_on("2026-12-02"), stalled_days=2)
        self.assertEqual(len(problems), 1)
        self.assertIn("not rebuilt", problems[0])


class SweepWarningTests(unittest.TestCase):
    def rows(self, sweep, *, on_newest=True):
        rows = [row("2026-12-06", "2026-12-06T15:37:09+00:00"), row("2026-12-07", "2026-12-07T15:00:00+00:00")]
        rows[-1 if on_newest else 0]["release_sweep"] = sweep
        return rows

    def test_install_script_sweep_warns_about_install_script_only(self):
        rows = self.rows({"kinds": ["install.sh"], "old_releases_moving": 0, "install_sh_releases_moving": 130, "install_sh_releases": 130})
        warnings = health.daily_warnings(rows)
        self.assertEqual(1, len(warnings))
        self.assertIn("install.sh moved on 130 of 130 releases", warnings[0])
        self.assertIn("install.sh figure left out", warnings[0])
        self.assertNotIn("weekly", warnings[0])
        self.assertEqual([], health.daily_problems(rows, latest_on("2026-12-07"), stalled_days=2))

    def test_payload_sweep_warns_about_rates_too(self):
        warnings = health.daily_warnings(self.rows({"kinds": ["payloads"], "old_releases_moving": 33}))
        self.assertIn("33 old releases", warnings[0])
        self.assertIn("weekly rates", warnings[0])

    def test_older_sweep_is_not_repeated(self):
        self.assertEqual([], health.daily_warnings(self.rows({"kinds": ["payloads"], "old_releases_moving": 30}, on_newest=False)))


class FreshnessTests(unittest.TestCase):
    def test_stale_snapshot_is_reported(self):
        now = dt.datetime(2026, 12, 4, 0, 0, tzinfo=dt.timezone.utc)
        problems = health.freshness_problems({"generated_at": "2026-12-02T02:18:46+00:00"}, now, 36)
        self.assertEqual(len(problems), 1)

    def test_recent_snapshot_is_fine(self):
        now = dt.datetime(2026, 12, 2, 20, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(health.freshness_problems({"generated_at": "2026-12-02T02:18:46+00:00"}, now, 36), [])


if __name__ == "__main__":
    unittest.main()
