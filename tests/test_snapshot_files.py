"""The sweep detector fed from snapshot files on disk, the way the daily run feeds it.

The other sweep tests hand it ready-made inputs, so they can't see a mistake in the code that builds
those inputs from snapshots.
"""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def load_script(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


dashboard = load_script("build_dashboard")
health = load_script("check_health")


def days_left_out(rows, key):
    """Days after the first whose change in `key` is missing."""
    return [row["day"] for row in rows[1:] if row["deltas"][key] is None]


class StoredHistoryTests(unittest.TestCase):
    """Stored snapshots are never edited, so a different answer here means the code changed. If the
    rule changed on purpose, check the new days against the data and update the list."""

    LAST_DAY = "2026-12-09"  # newer snapshots are ignored, so tomorrow's data can't fail this
    SWEEPS = [  # day, kinds, old releases moving, install.sh moving, releases carrying install.sh
        ("2026-07-31", ["payloads"], 5, 7, 125),
        ("2026-08-01", ["payloads"], 5, 7, 125),
        ("2026-08-02", ["payloads"], 19, 29, 125),
        ("2026-08-03", ["payloads"], 33, 29, 125),
        ("2026-08-04", ["payloads"], 32, 30, 126),
        ("2026-08-05", ["payloads"], 33, 30, 126),
        ("2026-08-06", ["payloads"], 33, 30, 126),
        ("2026-08-07", ["payloads"], 33, 30, 126),
        ("2026-08-08", ["payloads"], 6, 30, 126),
        ("2026-12-08", ["install.sh"], 0, 130, 130),
    ]

    def test_stored_history_flags_exactly_the_known_sweeps(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in dashboard.SNAPSHOT_DIR.glob("*.json"):
                if path.name[:10] <= self.LAST_DAY:
                    Path(tmp, path.name).symlink_to(path)
            with mock.patch.object(dashboard, "SNAPSHOT_DIR", Path(tmp)):
                rows = dashboard.daily_metrics(dashboard.load_snapshot_history())["rows"]

        self.assertEqual(159, len(rows), "the stored days up to 2026-12-09 have changed")
        self.assertEqual(("2026-07-02", self.LAST_DAY), (rows[0]["day"], rows[-1]["day"]))
        fields = ("kinds", "old_releases_moving", "install_sh_releases_moving", "install_sh_releases")
        found = [(row["day"], *(row["release_sweep"][field] for field in fields)) for row in rows if row["release_sweep"]]
        self.assertEqual(self.SWEEPS, found)

        payload_days = [day for day, kinds, *_ in self.SWEEPS if "payloads" in kinds]
        # On 2026-12-04 the definition of a payload changed, so that change is missing too.
        self.assertEqual([*payload_days, "2026-12-04"], days_left_out(rows, "release_payload_downloads"))
        self.assertEqual([*payload_days, "2026-12-08"], days_left_out(rows, "release_bootstrap_downloads"))
        summary = dashboard.sweep_summary(rows)
        self.assertEqual((40548, 9), (summary["payloads"], summary["payload_days"]))
        self.assertEqual((5385, 10), (summary["install_sh"], summary["install_sh_days"]))


class CollectorRunTests(unittest.TestCase):
    """main() once a day in an empty folder, with a fake release list, stub repo and GHCR counters, and no
    network. The collector writes each snapshot, reads them all back, and builds the daily series and
    the page from them."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.data = self.root / "data"
        self.releases = {}  # tag: [published_at, payload downloads, install.sh downloads]
        for patch in (
            mock.patch.multiple(
                dashboard,
                ROOT=self.root,
                DATA_DIR=self.data,
                SNAPSHOT_DIR=self.data / "snapshots",
                LATEST_PATH=self.data / "latest.json",
                DAILY_PATH=self.data / "daily.json",
                DATABASE_PATH=self.data / "metrics.sqlite",
                INDEX_PATH=self.root / "index.html",
                run=self.fake_gh,
                # The collector won't publish without these two sources.
                collect_github_repo=lambda: {
                    "stars": 1, "open_issues": 1, "open_pull_requests": 1, "traffic": {"views_14d": 1, "clones_14d": 1},
                },
                collect_ghcr=lambda: {"total_downloads": 1, "last_30_daily": []},
            ),
            mock.patch.object(dashboard.urllib.request, "urlopen", side_effect=OSError("no network in tests")),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def fake_gh(self, args, *, input_text=None):
        if f"repos/{dashboard.FULL_REPO}/releases?per_page=100" not in args:
            raise OSError("no network in tests")
        return json.dumps([
            {
                "tag_name": tag, "name": tag, "draft": False, "prerelease": False, "published_at": published_at,
                "assets": [
                    {"name": "zeroclaw-x86_64-unknown-linux-gnu.tar.gz", "download_count": payload},
                    {"name": "install.sh", "download_count": script},
                ],
            }
            for tag, (published_at, payload, script) in self.releases.items()
        ])

    def download(self, tags, *, payload=0, script=0):
        for tag in tags:
            self.releases[tag][1] += payload
            self.releases[tag][2] += script

    def collect(self, day):
        now = dt.datetime.fromisoformat(f"{day}T08:00:00+00:00")
        with mock.patch.object(dashboard, "NOW", now), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, dashboard.main())

    def test_sweeps_are_found_in_what_the_collector_wrote(self):
        old = [f"v1.{i}" for i in range(48)]
        # install.sh has been fetched from the first 24; the rest carry it with no downloads.
        self.releases = {tag: ["2026-03-01T00:00:00Z", 100, 3 if i < 24 else 0] for i, tag in enumerate(old)}
        self.releases["v7.0"] = ["2026-06-01T00:00:00Z", 400, 0]
        self.releases["v8.0"] = ["2026-07-01T00:00:00Z", 900, 0]
        self.collect("2026-09-01")

        # Five old releases move together. The fifth, v7.0, counts as old only because v9.0 is out, and
        # with no downloads yet v9.0 is only in the full release list.
        self.releases["v9.0"] = ["2026-09-02T01:00:00Z", 0, 0]
        self.download([*old[:4], "v7.0"], payload=60)
        self.download(["v8.0"], payload=500)
        self.collect("2026-09-02")

        # An ordinary day: install.sh moves on 24 of the 50 releases that carry it, which is under half
        # only if the 26 with no install.sh downloads are counted.
        self.download(old[:24], script=1)
        self.download(["v8.0"], payload=10)
        self.download(["v9.0"], payload=700)
        self.collect("2026-09-03")

        # install.sh moves on 30 of 51, now that v9.0 is listed.
        self.download(old[:30], script=1)
        self.download(["v9.0"], payload=900)
        self.collect("2026-09-04")

        # A second payload sweep, this time inside the window v9.0's weekly rate is taken from.
        self.download(old[:5], payload=60)
        self.download(["v9.0"], payload=1000)
        self.collect("2026-09-05")

        rows = json.loads((self.data / "daily.json").read_text())["rows"]
        self.assertEqual([f"2026-09-0{n}" for n in range(1, 6)], [row["day"] for row in rows])
        sweeps = [row["release_sweep"] for row in rows]
        self.assertEqual(
            [None, ["payloads"], None, ["install.sh"], ["payloads"]], [sweep and sweep["kinds"] for sweep in sweeps]
        )
        self.assertEqual(5, sweeps[1]["old_releases_moving"])
        self.assertEqual((30, 51), (sweeps[3]["install_sh_releases_moving"], sweeps[3]["install_sh_releases"]))

        keys = ("release_payload_downloads", "release_bootstrap_downloads", "release_downloads")
        self.assertEqual(
            [(None, None, None), (710, 24, 734), (900, None, None), (None, None, None)],
            [tuple(row["deltas"][key] for key in keys) for row in rows[1:]],
        )

        page = (self.root / "index.html").read_text()
        for text in (
            "Found: 2026-09-02 (payloads); 2026-09-04 (install.sh); 2026-09-05 (payloads).",
            "+900 over 1.0d (1.0d left out)",  # v9.0's weekly rate skips the second payload sweep
        ):
            self.assertTrue(text in page, f"not on the page: {text}")

        warned = [
            any("look like an automated sweep" in text for text in health.daily_warnings(rows[:n]))
            for n in range(1, len(rows) + 1)
        ]
        self.assertEqual([False, True, False, True, True], warned)


if __name__ == "__main__":
    unittest.main()
