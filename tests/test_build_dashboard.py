import datetime as dt
import importlib.util
import inspect
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "build_dashboard.py"
SPEC = importlib.util.spec_from_file_location("build_dashboard", SCRIPT_PATH)
dashboard = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(dashboard)


class GhcrParserTests(unittest.TestCase):
    def test_parses_required_counters_and_versions(self):
        source = """
        <span>Total downloads</span><h3 title="12345">12.3K</h3>
        <div data-merge-count="7" data-date="2026-07-10"></div>
        <div data-merge-count="9" data-date="2026-07-11"></div>
        <li class="Box-row">
          <a href="?tag=latest">latest</a>
          <svg class="octicon-download"></svg> 1,234 <span class="sr-only">Version downloads</span>
          <input value="sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">
        </li>
        """
        parsed = dashboard.parse_ghcr_html(source)
        self.assertEqual(12345, parsed["total_downloads"])
        self.assertEqual(16, parsed["last_30_downloads"])
        self.assertEqual(1234, parsed["visible_versions"][0]["downloads"])

    def test_rejects_markup_without_required_counter(self):
        with self.assertRaisesRegex(ValueError, "total download counter"):
            dashboard.parse_ghcr_html('<div data-merge-count="1" data-date="2026-07-11"></div>')


class PublicInferenceUsageTests(unittest.TestCase):
    PAGE = r'''\"totalTokens\":300,\"rank\":null,\"modelsUsed\":2
    \"data\":[{\"x\":\"2026-08-12 00:00:00\",\"ys\":{\"vendor/model-a-20260801\":200,\"Others\":100}}],\"appName\":\"ZeroClaw\",\"forecast\":\"forecast-1d\"
    \"appModelAnalytics\":[{\"date\":\"2026-08-12\",\"model_permaslug\":\"vendor/model-a-20260801\",\"total_tokens\":200}],\"appName\":\"ZeroClaw\"'''

    CATALOG = {
        "data": [
            {
                "id": "vendor/model-a",
                "name": "Vendor: Model A",
                "canonical_slug": "vendor/model-a-20260801",
                "pricing": {"prompt": "0.000001", "completion": "0.000003"},
            },
            {
                "id": "vendor/model-a:free",
                "name": "Vendor: Model A (free)",
                "canonical_slug": "vendor/model-a-20260801",
                "pricing": {"prompt": "0", "completion": "0"},
            },
        ]
    }

    def test_compact_formats_billion_scale_usage(self):
        self.assertEqual("14.8B", dashboard.compact(14_847_281_097))

    def test_openrouter_uses_brand_name_in_dashboard_labels(self):
        self.assertEqual(
            "OpenRouter", dashboard.public_usage_source_name({"source": "openrouter"})
        )

    def test_public_dashboard_does_not_render_spend(self):
        renderer = inspect.getsource(dashboard.render_dashboard)
        self.assertNotIn("estimated_spend_usd", renderer)
        self.assertNotIn("OpenRouter Spend", renderer)

    def test_public_dashboard_labels_openrouter_as_last_30_days(self):
        renderer = inspect.getsource(dashboard.render_dashboard)
        self.assertIn("Tokens — Last 30 Days", renderer)
        self.assertIn("Usage — Last 30 Days", renderer)

    def test_dashboard_uses_canonical_brand_surface(self):
        renderer = inspect.getsource(dashboard.render_dashboard)
        self.assertIn('class="hero"', renderer)
        self.assertIn('href="assets/style.css"', renderer)
        self.assertIn('src="assets/zeroclaw-labs-mark.png"', renderer)
        self.assertIn('src="assets/zeroclaw-wordmark-transparent.png"', renderer)
        self.assertNotIn("card--feature", renderer)
        self.assertIn('"GHCR — 30 Days"', renderer)
        self.assertNotIn('"Homebrew — 30 Days"', renderer)
        self.assertTrue((SCRIPT_PATH.parents[1] / "assets" / "style.css").is_file())
        self.assertTrue(
            (SCRIPT_PATH.parents[1] / "assets" / "zeroclaw-labs-mark.png").is_file()
        )
        self.assertTrue(
            (SCRIPT_PATH.parents[1] / "assets" / "zeroclaw-wordmark-transparent.png").is_file()
        )

    CURRENT_PAGE = r'''\"totalTokens\":300,\"rank\":null,\"modelsUsed\":2,\"oriHarnessHref\":\"$undefined\"
    \"data\":{\"daily\":[{\"x\":\"2026-12-01 00:00:00\",\"ys\":{\"vendor/model-a-20260801\":200,\"Others\":100}}],\"weekly\":[{\"x\":\"2026-11-24\",\"ys\":{\"vendor/model-a-20260801\":900}}]},\"appName\":\"ZeroClaw\",\"forecastFromTimestamp\":1796243481885}
    \"appModelAnalytics\":[{\"date\":\"2026-12-01\",\"model_permaslug\":\"vendor/model-a-20260801\",\"total_tokens\":200}],\"appName\":\"ZeroClaw\"'''

    def test_parses_current_openrouter_page_shape(self):
        parsed = dashboard.parse_openrouter_app_page(self.CURRENT_PAGE)
        self.assertEqual(300, parsed["reported_total_tokens"])
        self.assertEqual(1, len(parsed["daily"]))
        self.assertEqual("2026-12-01 00:00:00", parsed["daily"][0]["x"])
        self.assertEqual(200, parsed["model_totals"][0]["total_tokens"])

    def test_openrouter_page_without_chart_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "daily usage chart"):
            dashboard.parse_openrouter_app_page(
                r'\"totalTokens\":300,\"rank\":null,\"modelsUsed\":2 \"appModelAnalytics\":[{\"x\":1}],\"appName\":\"ZeroClaw\"'
            )

    def test_parses_embedded_openrouter_usage(self):
        parsed = dashboard.parse_openrouter_app_page(self.PAGE)
        self.assertEqual(300, parsed["reported_total_tokens"])
        self.assertEqual(2, parsed["models_used"])
        self.assertEqual(200, parsed["daily"][0]["ys"]["vendor/model-a-20260801"])
        self.assertEqual("vendor/model-a-20260801", parsed["model_totals"][0]["model_permaslug"])

    def test_estimate_records_coverage_and_output_share_range(self):
        catalog = dashboard.openrouter_price_catalog(self.CATALOG)
        estimate = dashboard.estimate_public_usage(
            {"vendor/model-a-20260801": 200_000_000},
            catalog,
            total_tokens=300_000_000,
        )
        self.assertEqual(200_000_000, estimate["priced_tokens"])
        self.assertAlmostEqual(66.6667, estimate["pricing_coverage_pct"], places=4)
        self.assertAlmostEqual(360.0, estimate["estimated_spend_usd"])
        self.assertLess(estimate["estimated_spend_low_usd"], estimate["estimated_spend_usd"])
        self.assertGreater(estimate["estimated_spend_high_usd"], estimate["estimated_spend_usd"])

    def test_collector_emits_normalized_provider_contract(self):
        with (
            mock.patch.object(dashboard, "get_text", return_value=self.PAGE),
            mock.patch.object(dashboard, "get_json", return_value=self.CATALOG),
        ):
            source = dashboard.collect_openrouter_public_usage()
        self.assertEqual("openrouter", source["source"])
        self.assertEqual("zeroclaw", source["entity"])
        self.assertEqual(300, source["reported_total_tokens"])
        self.assertEqual(1, source["window_days"])
        self.assertIn("input_output_split", source["estimation_method"])
        self.assertAlmostEqual(0.00036, source["daily"][0]["estimated_spend_usd"])

    def test_provider_failure_does_not_suppress_healthy_sources(self):
        def failed_source():
            raise RuntimeError("provider unavailable")

        healthy = {
            "source": "provider-a",
            "entity": "zeroclaw",
            "daily": [],
            "top_models": [],
            "estimate": {},
        }
        with mock.patch.object(
            dashboard,
            "PUBLIC_USAGE_SOURCE_COLLECTORS",
            (("provider-a", lambda: healthy), ("provider-b", failed_source)),
        ):
            result = dashboard.collect_public_inference_usage()

        self.assertEqual([healthy], result["sources"])
        self.assertTrue(result["source_status"][0]["ok"])
        self.assertFalse(result["source_status"][1]["ok"])
        self.assertIn("provider unavailable", result["source_status"][1]["error"])

    def test_observed_history_uses_latest_overlapping_observation(self):
        def snapshot(generated_at, tokens, partial):
            return {
                "generated_at": generated_at,
                "public_inference_usage": {
                    "ok": True,
                    "data": {
                        "sources": [
                            {
                                "source": "provider-a",
                                "entity": "zeroclaw",
                                "daily": [
                                    {
                                        "day": "2026-08-12",
                                        "total_tokens": tokens,
                                        "priced_tokens": tokens,
                                        "pricing_coverage_pct": 100.0,
                                        "estimated_spend_usd": tokens / 100,
                                        "estimated_spend_low_usd": tokens / 200,
                                        "estimated_spend_high_usd": tokens / 50,
                                        "is_partial": partial,
                                    }
                                ],
                            }
                        ]
                    },
                },
            }

        documents = [
            (Path("early.json"), snapshot("2026-08-12T08:00:00Z", 100, True)),
            (Path("late.json"), snapshot("2026-08-13T08:00:00Z", 150, False)),
        ]
        with mock.patch.object(dashboard, "load_snapshot_documents", return_value=documents):
            rows = dashboard.observed_public_usage_history()
        self.assertEqual(1, len(rows))
        self.assertEqual(150, rows[0]["total_tokens"])
        self.assertFalse(rows[0]["is_partial"])
        self.assertEqual("2026-08-13T08:00:00Z", rows[0]["source_snapshot_at"])

    def test_sqlite_exposes_normalized_public_usage_tables(self):
        source = {
            "source": "provider-a",
            "entity": "zeroclaw",
            "source_url": "https://example.test/usage",
            "window_start": "2026-08-12",
            "window_end": "2026-08-12",
            "window_days": 1,
            "reported_total_tokens": 100,
            "models_used": 1,
            "estimate": {
                "priced_tokens": 100,
                "pricing_coverage_pct": 100.0,
                "estimated_spend_usd": 1.0,
                "estimated_spend_low_usd": 0.8,
                "estimated_spend_high_usd": 1.2,
            },
            "estimation_method": {"currency": "USD"},
            "top_models": [
                {
                    "model_key": "vendor/model",
                    "model_id": "vendor/model",
                    "model_name": "Model",
                    "tokens": 100,
                    "input_usd_per_million": 1.0,
                    "output_usd_per_million": 3.0,
                    "estimated_spend_usd": 0.00012,
                }
            ],
            "daily": [
                {
                    "day": "2026-08-12",
                    "total_tokens": 100,
                    "priced_tokens": 100,
                    "pricing_coverage_pct": 100.0,
                    "estimated_spend_usd": 1.0,
                    "estimated_spend_low_usd": 0.8,
                    "estimated_spend_high_usd": 1.2,
                    "is_partial": False,
                    "models": [],
                }
            ],
        }
        snapshot = {
            "generated_at": "2026-08-13T08:00:00Z",
            "repo": dashboard.FULL_REPO,
            "public_inference_usage": {
                "ok": True,
                "collected_at": "2026-08-13T08:00:00Z",
                "data": {"sources": [source]},
            },
        }
        history = [
            {
                "source": "provider-a",
                "entity": "zeroclaw",
                "day": "2026-08-12",
                "total_tokens": 100,
                "priced_tokens": 100,
                "pricing_coverage_pct": 100.0,
                "estimated_spend_usd": 1.0,
                "estimated_spend_low_usd": 0.8,
                "estimated_spend_high_usd": 1.2,
                "is_partial": False,
                "observed_cumulative_tokens": 100,
                "observed_cumulative_estimated_spend_usd": 1.0,
                "source_snapshot_at": "2026-08-13T08:00:00Z",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "metrics.sqlite"
            with (
                mock.patch.object(dashboard, "DATABASE_PATH", database),
                mock.patch.object(
                    dashboard,
                    "load_snapshot_documents",
                    return_value=[(Path(dashboard.ROOT) / "snapshot.json", snapshot)],
                ),
            ):
                dashboard.build_sqlite_database(
                    {"rows": [], "clone_history": [], "public_usage_history": history}
                )
            connection = sqlite3.connect(database)
            try:
                self.assertEqual(
                    ("provider-a", 100, 1.0),
                    connection.execute(
                        "select source, total_tokens, estimated_spend_usd from public_usage_windows"
                    ).fetchone(),
                )
                self.assertEqual(
                    ("2026-08-12", 100, 1.0),
                    connection.execute(
                        "select day, total_tokens, estimated_spend_usd from observed_public_usage_history"
                    ).fetchone(),
                )
            finally:
                connection.close()


class ChaossMetricTests(unittest.TestCase):
    def test_response_excludes_author_and_bots(self):
        item = {
            "createdAt": "2026-07-10T00:00:00Z",
            "closedAt": "2026-07-11T00:00:00Z",
            "author": {"login": "author", "__typename": "User"},
            "comments": {
                "nodes": [
                    {"createdAt": "2026-07-10T01:00:00Z", "author": {"login": "author", "__typename": "User"}},
                    {"createdAt": "2026-07-10T02:00:00Z", "author": {"login": "ci[bot]", "__typename": "Bot"}},
                    {"createdAt": "2026-07-10T03:00:00Z", "author": {"login": "maintainer", "__typename": "User"}},
                ]
            },
            "reviews": {"nodes": []},
        }
        summary = dashboard.summarize_responsiveness([item])
        self.assertEqual(3.0, summary["median_first_response_hours"])
        self.assertEqual(100.0, summary["responded_within_48h_pct"])
        self.assertEqual(24.0, summary["median_time_to_close_hours"])

    def test_late_unanswered_items_remain_in_48_hour_denominator(self):
        answered = {
            "createdAt": "2026-07-01T00:00:00Z",
            "closedAt": None,
            "author": {"login": "a", "__typename": "User"},
            "comments": {"nodes": [{"createdAt": "2026-07-01T01:00:00Z", "author": {"login": "b", "__typename": "User"}}]},
        }
        unanswered = {
            "createdAt": "2026-07-01T00:00:00Z",
            "closedAt": None,
            "author": {"login": "c", "__typename": "User"},
            "comments": {"nodes": []},
        }
        summary = dashboard.summarize_responsiveness([answered, unanswered])
        self.assertEqual(50.0, summary["responded_within_48h_pct"])
        self.assertEqual(1, summary["unanswered"])

    def test_recent_unanswered_item_is_pending_not_late(self):
        created = (dashboard.NOW - dt.timedelta(hours=12)).isoformat()
        pending = {
            "createdAt": created,
            "closedAt": None,
            "author": {"login": "new", "__typename": "User"},
            "comments": {"nodes": []},
        }
        summary = dashboard.summarize_responsiveness([pending])
        self.assertEqual(1, summary["pending_within_48h"])
        self.assertEqual(0, summary["response_sla_eligible"])
        self.assertIsNone(summary["responded_within_48h_pct"])

    def test_contributor_absence_factor_reaches_half_of_commits(self):
        self.assertEqual(2, dashboard.contributor_absence_factor({"a": 40, "b": 20, "c": 20, "d": 20}))
        self.assertIsNone(dashboard.contributor_absence_factor({}))


class BacklogMetricTests(unittest.TestCase):
    @staticmethod
    def item(days_old, *, association="NONE", author="someone", comments=(), reviews=None, draft=False):
        created = (dashboard.NOW - dt.timedelta(days=days_old)).isoformat()
        row = {
            "createdAt": created,
            "authorAssociation": association,
            "author": {"login": author, "__typename": "Bot" if author.endswith("[bot]") else "User"},
            "comments": {"nodes": [{"createdAt": created, "author": {"login": login, "__typename": "User"}} for login in comments]},
            "isDraft": draft,
        }
        if reviews is not None:
            row["reviews"] = {"nodes": [{"submittedAt": created, "author": {"login": login, "__typename": "User"}} for login in reviews]}
            row["reviews"]["totalCount"] = len(reviews)
        row["comments"]["totalCount"] = len(comments)
        return row

    def test_counts_only_outside_issues_unanswered_for_a_week(self):
        issues = [
            self.item(10),  # waiting
            self.item(40, comments=["someone"]),  # only the author has spoken: still waiting
            self.item(100),  # waiting
            self.item(10, comments=["maintainer"]),  # answered
            self.item(3),  # too new to count
            self.item(10, association="MEMBER", author="maintainer"),  # a maintainer's own to-do
            self.item(10, author="renovate[bot]"),  # bot-filed
        ]
        backlog = dashboard.summarize_open_backlog(issues, [])
        self.assertEqual(5, backlog["open_outside_issues"])
        self.assertEqual(3, backlog["issues_unanswered_after_7d"])
        self.assertEqual({"7 to 30 days": 1, "30 to 90 days": 1, "over 90 days": 1}, backlog["issues_unanswered_by_age"])

    def test_counts_ready_prs_with_no_review_by_age(self):
        prs = [
            self.item(1, reviews=[]),
            self.item(10, reviews=["someone"]),  # the author's own review does not count
            self.item(10, reviews=["maintainer"]),  # reviewed
            self.item(40, reviews=[], draft=True),  # drafts are not waiting on review
        ]
        backlog = dashboard.summarize_open_backlog([], prs)
        self.assertEqual(3, backlog["ready_prs"])
        self.assertEqual(1, backlog["draft_prs"])
        self.assertEqual(2, backlog["prs_awaiting_first_review"])
        self.assertEqual(1, backlog["prs_awaiting_first_review_by_age"]["under 2 days"])
        self.assertEqual(1, backlog["prs_awaiting_first_review_by_age"]["7 to 30 days"])

    def test_outside_item_excludes_maintainers_and_bots(self):
        self.assertTrue(dashboard.is_outside_item(self.item(1, association="CONTRIBUTOR")))
        self.assertTrue(dashboard.is_outside_item(self.item(1, association="NONE")))
        self.assertFalse(dashboard.is_outside_item(self.item(1, association="COLLABORATOR")))
        self.assertFalse(dashboard.is_outside_item(self.item(1, author="dependabot[bot]")))

    def test_item_with_unread_replies_is_not_called_waiting(self):
        issue = self.item(10, comments=["someone"] * 20)
        issue["comments"]["totalCount"] = 25  # a reply may sit past the first 20
        pr = self.item(10, reviews=["someone"])
        pr["reviews"]["totalCount"] = 150
        backlog = dashboard.summarize_open_backlog([issue], [pr])
        self.assertEqual(0, backlog["issues_unanswered_after_7d"])
        self.assertEqual(0, backlog["prs_awaiting_first_review"])

    def test_pending_review_does_not_count(self):
        pr = self.item(1, reviews=["maintainer"])
        pr["reviews"]["nodes"][0]["submittedAt"] = None
        self.assertEqual(1, dashboard.summarize_open_backlog([], [pr])["prs_awaiting_first_review"])

    def test_review_share_of_busiest_two(self):
        prs = [
            self.item(1, reviews=["a"]),
            self.item(1, reviews=["a", "b"]),
            self.item(1, reviews=["b"]),
            self.item(1, reviews=["c"]),
            self.item(1, reviews=[]),  # unreviewed: not in the denominator
        ]
        concentration = dashboard.summarize_review_concentration(prs)
        self.assertEqual(4, concentration["reviewed_prs"])
        self.assertEqual(3, concentration["reviewers"])
        self.assertEqual(75.0, concentration["top_two_share_pct"])


class ReleaseFilterTests(unittest.TestCase):
    def test_desktop_installers_count_and_verification_files_do_not(self):
        for name in [
            "ZeroClaw-windows-x64-setup.exe",
            "ZeroClaw-windows-x64.msi",
            "ZeroClaw-linux-amd64.deb",
            "ZeroClaw-linux-x86_64.AppImage",
            "ZeroClaw.dmg",
            "zeroclaw-x86_64-pc-windows-msvc.zip",
        ]:
            self.assertTrue(dashboard.is_payload_asset(name), name)
        for name in [
            "zeroclaw-v0.9.0-verification.tar.gz",
            "zeroclaw-v0.9.0-sbom.cdx.json",
            "zeroclaw.spdx.json",
            "SHA256SUMS",
            "zeroclaw-aarch64-apple-darwin.tar.gz.sigstore.json",
            "zeroclaw-checksums.zip",
            "zeroclaw-signatures.tar.gz",
            "ZeroClaw-v0.9.0-SBOM.tar.gz",
            "index.html",
        ]:
            self.assertFalse(dashboard.is_installable_asset(name), name)
        self.assertEqual("Windows installer", dashboard.asset_category("ZeroClaw-windows-x64-setup.exe"))
        self.assertEqual("Linux package", dashboard.asset_category("ZeroClaw-linux-amd64.deb"))

    def test_daily_release_delta_is_not_taken_across_a_definition_change(self):
        history = [
            {"day": "2026-12-01", "generated_at": "2026-12-01T06:00:00Z", "release_asset_filter": 1,
             "release_downloads": 1000, "release_payload_downloads": 900, "ghcr_downloads": 10, "zeroclaw_crate_downloads": 5},
            {"day": "2026-12-02", "generated_at": "2026-12-02T06:00:00Z", "release_asset_filter": 2,
             "release_downloads": 9000, "release_payload_downloads": 8900, "ghcr_downloads": 20, "zeroclaw_crate_downloads": 6},
            {"day": "2026-12-03", "generated_at": "2026-12-03T06:00:00Z", "release_asset_filter": 2,
             "release_downloads": 9100, "release_payload_downloads": 9000, "ghcr_downloads": 30, "zeroclaw_crate_downloads": 7},
        ]
        with (
            mock.patch.object(dashboard, "observed_clone_history", return_value=[]),
            mock.patch.object(dashboard, "observed_public_usage_history", return_value=[]),
        ):
            rows = dashboard.daily_metrics(history, release_history={})["rows"]
        self.assertIsNone(rows[1]["deltas"]["release_payload_downloads"])
        self.assertIsNone(rows[1]["aggregate_distribution_delta"])
        self.assertEqual(100, rows[2]["deltas"]["release_payload_downloads"])
        self.assertEqual(111, rows[2]["aggregate_distribution_delta"])

    def test_weekly_rate_skips_a_definition_change(self):
        start = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
        points = [
            {"generated_at": "2026-12-01T00:00:00+00:00", "downloads": 100, "asset_filter": 1},
            {"generated_at": "2026-12-02T00:00:00+00:00", "downloads": 110, "asset_filter": 1},
            {"generated_at": "2026-12-03T00:00:00+00:00", "downloads": 500, "asset_filter": 2},
            {"generated_at": "2026-12-04T00:00:00+00:00", "downloads": 510, "asset_filter": 2},
        ]
        rate = dashboard.weekly_observed_release_rate(points, start, start + dt.timedelta(days=5))
        self.assertEqual(20, rate["downloads"])
        self.assertAlmostEqual(2.0, rate["days"])


T0, T1, T2 = "2026-08-01T08:00:00+00:00", "2026-08-02T08:00:00+00:00", "2026-08-03T08:00:00+00:00"


def release(published, downloads, bootstrap=None, *, times=(T0, T1, T2), prerelease=False, filters=None, install_sh=True):
    bootstrap = bootstrap or [1] * len(times)
    filters = filters or [2] * len(times)
    return [
        {"generated_at": at, "asset_filter": asset_filter, "downloads": count, "bootstrap": boot,
         "has_install_sh": install_sh, "published_at": f"{published}T00:00:00+00:00", "prerelease": prerelease}
        for at, count, boot, asset_filter in zip(times, downloads, bootstrap, filters)
    ]


def old_releases(moving, *, total=30, gain=120, times=(T0, T1, T2)):
    """`total` releases from March; `moving` of them gain `gain` between the first two times."""
    return {
        f"v1.{index}": release(
            "2026-03-01",
            [1000, 1000 + (gain if index < moving else 1), 1000 + (gain if index < moving else 1) + 1][: len(times)],
            times=times,
        )
        for index in range(total)
    }


def with_newest(history, *, newest_gain=900):
    history["v9.0"] = release("2026-07-25", [0, newest_gain, newest_gain + 400])
    history["v8.0"] = release("2026-07-10", [0, 300, 500])
    return history


def kinds(sweeps):
    return [(sweep["start"], sweep["end"], sweep["kinds"]) for sweep in sweeps]


class ReleaseSweepTests(unittest.TestCase):
    def test_old_releases_moving_together_is_a_payload_sweep(self):
        sweeps = dashboard.release_sweeps(with_newest(old_releases(6)), [T0, T1, T2])
        self.assertEqual([(T0, T1, ["payloads"])], kinds(sweeps))
        self.assertEqual(6, sweeps[0]["old_releases_moving"])

    def test_busy_newest_releases_and_four_busy_old_ones_are_not_a_sweep(self):
        self.assertEqual([], dashboard.release_sweeps(with_newest(old_releases(4), newest_gain=5000), [T0, T1, T2]))

    def test_newest_two_stable_are_exempt_even_when_old(self):
        history = old_releases(4)
        history["v2.0"] = release("2026-05-01", [0, 900, 1000])  # newest stable, three months old
        history["v1.9"] = release("2026-04-01", [0, 900, 1000])  # second newest
        self.assertEqual([], dashboard.release_sweeps(history, [T0, T1, T2]))

    def test_young_prerelease_is_exempt(self):
        history = with_newest(old_releases(4))
        history["v9.1-beta"] = release("2026-07-20", [0, 500, 600], prerelease=True)
        self.assertEqual([], dashboard.release_sweeps(history, [T0, T1, T2]))

    def test_third_newest_counts_as_old_when_its_successor_is_young(self):
        history = old_releases(4)
        history["v9.0"] = release("2026-07-25", [0, 10, 20])
        history["v8.0"] = release("2026-07-20", [0, 10, 20])
        history["v7.0"] = release("2026-05-01", [0, 120, 130])  # third newest stable, old
        self.assertEqual([(T0, T1, ["payloads"])], kinds(dashboard.release_sweeps(history, [T0, T1, T2])))

    def test_release_published_mid_interval_does_not_shift_the_exemption(self):
        history = old_releases(4)
        history["v8.0"] = release("2026-05-01", [0, 900, 1000])
        history["v7.0"] = release("2026-04-15", [0, 120, 130])  # newest two at T0, third newest by T1
        history["v9.0"] = release("2026-08-01", [50, 100], times=(T1, T2))  # published between T0 and T1
        self.assertEqual([(T0, T1, ["payloads"])], kinds(dashboard.release_sweeps(history, [T0, T1, T2])))

    def test_unreleased_newest_tag_in_the_inventory_still_takes_a_protected_place(self):
        history = old_releases(4)
        history["v8.0"] = release("2026-05-01", [0, 900, 1000])
        history["v7.0"] = release("2026-04-15", [0, 120, 130])  # third newest once v9.0 is out
        inventory = {
            at: [{"tag": "v9.0", "published_at": "2026-08-01T12:00:00+00:00", "prerelease": False}]
            + [{"tag": tag, "published_at": points[0]["published_at"], "prerelease": False} for tag, points in history.items()]
            for at in (T1, T2)
        }
        # v9.0 has no downloads yet, so it is only in the inventory.
        self.assertEqual([], dashboard.release_sweeps(history, [T0, T1, T2]))
        self.assertEqual([(T0, T1, ["payloads"])], kinds(dashboard.release_sweeps(history, [T0, T1, T2], inventory)))

    def test_ordinary_install_script_traffic_over_a_long_gap_is_not_a_sweep(self):
        times = ("2026-12-06T15:37:00+00:00", "2026-12-08T18:17:00+00:00")
        history = {f"v1.{i}": release("2026-03-01", [10, 10], [5, 6 if i < 15 else 5], times=times) for i in range(130)}
        self.assertEqual([], dashboard.release_sweeps(history, list(times)))

    def test_a_few_downloads_over_a_short_interval_are_not_a_sweep(self):
        times = ("2026-08-01T23:50:00+00:00", "2026-08-02T00:10:00+00:00", "2026-08-03T00:10:00+00:00")
        history = old_releases(6, gain=1, times=times)
        self.assertEqual([], dashboard.release_sweeps(history, list(times)))
        history = old_releases(6, gain=30, times=times)  # 30 each in 20 minutes is a sweep
        self.assertEqual(1, len(dashboard.release_sweeps(history, list(times))))

    def test_install_script_moving_on_most_carriers_is_a_sweep(self):
        history = {f"v1.{i}": release("2026-03-01", [10, 10, 10], [5, 6 if i < 25 else 5, 6 if i < 25 else 5]) for i in range(30)}
        sweeps = dashboard.release_sweeps(history, [T0, T1, T2])
        self.assertEqual([(T0, T1, ["install.sh"])], kinds(sweeps))
        self.assertEqual((25, 30), (sweeps[0]["install_sh_releases_moving"], sweeps[0]["install_sh_releases"]))

    def test_carriers_with_no_downloads_count_in_the_install_script_share(self):
        history = {f"v1.{i}": release("2026-03-01", [10, 10, 10], [0, 1 if i < 20 else 0, 1 if i < 20 else 0]) for i in range(50)}
        self.assertEqual([], dashboard.release_sweeps(history, [T0, T1, T2]))  # 20 of 50 is under half
        history.update({f"v0.{i}": release("2025-01-01", [10, 10, 10], [0, 0, 0], install_sh=False) for i in range(50)})
        self.assertEqual([], dashboard.release_sweeps(history, [T0, T1, T2]))  # releases without it don't count

    def test_definition_change_skips_the_payload_test_but_not_the_install_script_test(self):
        history = old_releases(10)
        for points in history.values():
            points[0]["asset_filter"] = 1
            points[1]["bootstrap"] = 2
        self.assertEqual([(T0, T1, ["install.sh"])], kinds(dashboard.release_sweeps(history, [T0, T1, T2])))

    def daily(self, release_history, *, payloads=(30000, 31500, 31900), bootstrap=(50, 80, 81)):
        history = [
            {"day": at[:10], "generated_at": at, "release_asset_filter": 2, "release_downloads": total + boot,
             "release_payload_downloads": total, "release_bootstrap_downloads": boot, "ghcr_downloads": ghcr,
             "zeroclaw_crate_downloads": 5}
            for at, total, boot, ghcr in zip((T0, T1, T2), payloads, bootstrap, (100, 200, 300))
        ]
        with (
            mock.patch.object(dashboard, "observed_clone_history", return_value=[]),
            mock.patch.object(dashboard, "observed_public_usage_history", return_value=[]),
        ):
            return dashboard.daily_metrics(history, release_history=release_history)

    def test_daily_figures_leave_out_a_payload_sweep(self):
        daily = self.daily(with_newest(old_releases(6)))
        swept, normal = daily["rows"][1], daily["rows"][2]
        self.assertEqual(["payloads"], swept["release_sweep"]["kinds"])
        for key in ("release_downloads", "release_payload_downloads", "release_bootstrap_downloads"):
            self.assertIsNone(swept["deltas"][key], key)
        self.assertIsNone(swept["aggregate_distribution_delta"])
        self.assertEqual(100, swept["deltas"]["ghcr_downloads"])
        self.assertIsNone(normal["release_sweep"])
        self.assertEqual(400, normal["deltas"]["release_payload_downloads"])
        summary = dashboard.sweep_summary(daily["rows"])
        self.assertEqual("2026-08-02 (payloads)", summary["text"])
        self.assertEqual((1500, 1, 30, 1), (summary["payloads"], summary["payload_days"], summary["install_sh"], summary["install_sh_days"]))

    def test_install_script_sweep_leaves_payloads_and_distribution_alone(self):
        history = {f"v1.{i}": release("2026-03-01", [10, 10, 10], [5, 6, 6]) for i in range(30)}
        swept = self.daily(history)["rows"][1]
        self.assertEqual(["install.sh"], swept["release_sweep"]["kinds"])
        self.assertIsNone(swept["deltas"]["release_bootstrap_downloads"])
        self.assertIsNone(swept["deltas"]["release_downloads"])
        self.assertEqual(1500, swept["deltas"]["release_payload_downloads"])
        self.assertEqual(1600, swept["aggregate_distribution_delta"])

    def test_summary_does_not_join_sweeps_across_a_clean_day(self):
        rows = [{"day": day, "counters": {}, "release_sweep": sweep} for day, sweep in [
            ("2026-08-01", None), ("2026-08-02", {"kinds": ["payloads"]}), ("2026-08-03", None),
            ("2026-08-04", {"kinds": ["payloads"]}), ("2026-08-05", {"kinds": ["payloads"]}),
        ]]
        self.assertEqual("2026-08-02 (payloads); 2026-08-04 to 2026-08-05 (payloads)", dashboard.sweep_summary(rows)["text"])

    def test_summary_does_not_join_sweeps_across_a_missing_day(self):
        rows = [{"day": day, "counters": {"release_payload_downloads": total}, "release_sweep": sweep} for day, total, sweep in [
            ("2026-08-01", 1000, None), ("2026-08-02", 2000, {"kinds": ["payloads"]}), ("2026-08-05", 1500, {"kinds": ["payloads"]}),
        ]]
        summary = dashboard.sweep_summary(rows)
        self.assertEqual("2026-08-02 (payloads); 2026-08-05 (payloads)", summary["text"])
        self.assertEqual(1000, summary["payloads"])  # a fall in the counter is not counted as downloads

    def test_weekly_rate_leaves_out_payload_sweeps_only(self):
        start = dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)
        points = release("2026-03-01", [1000, 1500, 1510])
        payload_sweep = [{"start": T0, "end": T1, "kinds": ["payloads"]}]
        rate = dashboard.weekly_observed_release_rate(points, start, start + dt.timedelta(days=5), payload_sweep)
        self.assertEqual((10, 1.0, 1.0), (rate["downloads"], rate["days"], rate["excluded_days"]))
        self.assertEqual("+10 over 1.0d (1.0d left out)", dashboard.coverage_cell(rate))
        install_sh_sweep = [{"start": T0, "end": T1, "kinds": ["install.sh"]}]
        rate = dashboard.weekly_observed_release_rate(points, start, start + dt.timedelta(days=5), install_sh_sweep)
        self.assertEqual(510, rate["downloads"])

    def test_cells_say_why_there_is_no_rate(self):
        fully_left_out = {"rate": None, "days": None, "points": 2, "excluded_days": 1.0}
        self.assertEqual("n/a (left out)", dashboard.rate_cell(fully_left_out))
        self.assertEqual("n/a (1.0d left out)", dashboard.coverage_cell(fully_left_out))
        self.assertEqual("n/a (1 point)", dashboard.rate_cell({"rate": None, "points": 1, "excluded_days": 0.0}))
        self.assertEqual("n/a", dashboard.rate_cell({"rate": None, "points": 0}))

    def test_snapshot_records_checked_out_and_triggering_commits(self):
        with mock.patch.dict(dashboard.os.environ, {"GITHUB_SHA": "aaa111"}):
            with mock.patch.object(dashboard.subprocess, "run", return_value=mock.Mock(stdout="bbb222\n")):
                self.assertEqual({"commit": "bbb222", "triggered_by_commit": "aaa111"}, dashboard.collector_commits())
            with mock.patch.object(dashboard.subprocess, "run", side_effect=OSError("no git")):
                self.assertEqual({"commit": None, "triggered_by_commit": "aaa111"}, dashboard.collector_commits())
        self.assertIn("**collector_commits()", inspect.getsource(dashboard.main))

    def test_daily_metrics_uses_the_inventory_it_is_given(self):
        history = old_releases(4)
        history["v8.0"] = release("2026-05-01", [0, 900, 1000])
        history["v7.0"] = release("2026-04-15", [0, 120, 130])
        inventory = {
            at: [{"tag": "v9.0", "published_at": "2026-08-01T12:00:00+00:00", "prerelease": False}]
            + [{"tag": tag, "published_at": points[0]["published_at"], "prerelease": False} for tag, points in history.items()]
            for at in (T1, T2)
        }
        points = [{"day": at[:10], "generated_at": at} for at in (T0, T1, T2)]
        with (
            mock.patch.object(dashboard, "observed_clone_history", return_value=[]),
            mock.patch.object(dashboard, "observed_public_usage_history", return_value=[]),
        ):
            self.assertEqual([], dashboard.daily_metrics(points, release_history=history)["release_sweeps"])
            daily = dashboard.daily_metrics(points, release_history=history, release_inventory=inventory)
            self.assertEqual(["payloads"], daily["release_sweeps"][0]["kinds"])
            # With release history loaded from disk, as in production, a given inventory still wins.
            with mock.patch.object(dashboard, "load_release_history", return_value=history):
                daily = dashboard.daily_metrics(points, release_inventory=inventory)
        self.assertEqual(["payloads"], daily["release_sweeps"][0]["kinds"])

    def test_install_script_added_during_the_interval_is_not_a_carrier(self):
        history = {}
        for i in range(30):
            points = release("2026-03-01", [10, 10], [5, 6])
            if i < 20:  # 20 releases only gain install.sh during the interval
                points[0]["has_install_sh"] = False
                points[0]["bootstrap"] = 0
            history[f"v1.{i}"] = points
        self.assertEqual([], dashboard.release_sweeps(history, [T0, T1]))

    def test_docker_hub_is_no_longer_collected_or_shown(self):
        self.assertFalse(hasattr(dashboard, "collect_docker_hub"))
        self.assertNotIn("docker_hub", inspect.getsource(dashboard.render_dashboard))


class SnapshotTests(unittest.TestCase):
    def test_metric_list_is_compact_and_escapes_copy(self):
        rendered = dashboard.metric_list(
            [("Prebuilt <payloads>", 158201, "Published & cumulative")]
        )
        self.assertIn('class="metric-list"', rendered)
        self.assertIn("158,201", rendered)
        self.assertIn("Prebuilt &lt;payloads&gt;", rendered)
        self.assertIn("Published &amp; cumulative", rendered)

    def test_metric_coverage_distinguishes_source_and_tracker_windows(self):
        self.assertEqual(
            "Cumulative · includes pre-tracking activity",
            dashboard.metric_coverage("cumulative", "2026-07-02"),
        )
        self.assertEqual(
            "Current snapshot · history since 2026-07-02",
            dashboard.metric_coverage("current", "2026-07-02"),
        )
        self.assertEqual(
            "Tracked since 2026-06-18",
            dashboard.metric_coverage("observed", "2026-06-18"),
        )

    def test_daily_close_prefers_completeness_then_recency(self):
        history = [
            {"day": "2026-07-11", "generated_at": "2026-07-11T08:00:00Z", "stars": 10, "forks": 2},
            {"day": "2026-07-11", "generated_at": "2026-07-11T09:00:00Z", "stars": 11, "forks": None},
            {"day": "2026-07-12", "generated_at": "2026-07-12T08:00:00Z", "stars": 12, "forks": 3},
        ]
        closes = dashboard.close_by_utc_day(history)
        self.assertEqual("2026-07-11T08:00:00Z", closes[0]["generated_at"])
        self.assertEqual("2026-07-12", closes[1]["day"])

    def test_core_validation_rejects_missing_required_field(self):
        with self.assertRaisesRegex(ValueError, "traffic.clones_14d"):
            dashboard.validate_source_data(
                "github_repo",
                {
                    "stars": 1,
                    "open_issues": 2,
                    "open_pull_requests": 3,
                    "traffic": {"views_14d": 4},
                },
            )

    def test_asset_classification_excludes_signatures(self):
        self.assertTrue(dashboard.is_payload_asset("zeroclaw-x86_64-unknown-linux-gnu.tar.gz"))
        self.assertFalse(dashboard.is_payload_asset("zeroclaw-x86_64.sigstore.json"))
        self.assertFalse(dashboard.is_payload_asset("install.sh"))


if __name__ == "__main__":
    unittest.main()
