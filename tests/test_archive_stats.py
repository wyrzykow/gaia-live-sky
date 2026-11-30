import sys
from pathlib import Path
import unittest
import tempfile
from unittest.mock import Mock, patch

from gaia_live_sky.monitor import schema_filter
from gaia_live_sky.archive_stats import ArchiveMonitor, ArchiveSnapshots


class ArchiveSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.store = ArchiveSnapshots()
        self.good = {"selection": "all", "available": True, "scope": "archive",
                     "rows": [{"end_ms": 1000500, "count": 2, "rows_returned": 19}],
                     "fetched_at_utc": "2026-11-27T17:00:00+00:00", "message": "all releases"}

    def test_two_tabs_with_different_filters_cannot_overwrite_each_other(self):
        self.store.request()
        self.store.request("gaiadr4")
        self.store.publish(self.good)
        self.store.publish({"selection": "gaiadr4", "available": False, "rows": []})
        for _ in range(10):
            self.assertFalse(self.store.request("gaiadr4")["available"])
            self.assertEqual(self.store.request(), self.good)

    def test_failed_refresh_retains_exact_values_timestamps_and_freshness(self):
        self.store.publish(self.good)
        for _ in range(3):
            self.store.failure(None, "Statistics request timed out.")
            snapshot = self.store.request()
            self.assertTrue(snapshot["available"])
            self.assertTrue(snapshot["stale"])
            self.assertEqual(snapshot["rows"], self.good["rows"])
            self.assertEqual(snapshot["fetched_at_utc"], self.good["fetched_at_utc"])
            self.assertEqual(snapshot["chart_now_ms"], 1000500)
        self.store.publish(self.good)
        self.assertNotIn("stale", self.store.request())

    def test_failed_release_cannot_reuse_all_gaia_measurements(self):
        self.store.publish(self.good)
        self.store.failure("gaiadr4", "Request failed.")
        self.assertFalse(self.store.request("gaiadr4")["available"])
        self.assertEqual(self.store.request("gaiadr4")["rows"], [])
        self.assertEqual(self.store.request(), self.good)

    def test_pending_and_recovered_release_are_isolated_by_schema(self):
        self.store.publish({**self.good, "selection": "gaiadr4"})
        self.assertFalse(self.store.request("gaiadr3")["available"])
        self.assertTrue(self.store.request("gaiadr4")["available"])

    def test_active_scopes_are_polled_fairly_and_closed_tabs_expire(self):
        with patch("gaia_live_sky.archive_stats.time.monotonic", return_value=100):
            self.store.request("gaiadr4")
            self.store.request()
            self.assertEqual(self.store.next_schema(), "gaiadr4")
            self.assertIsNone(self.store.next_schema())
        with patch("gaia_live_sky.archive_stats.time.monotonic", return_value=116):
            self.store.request()
            self.assertIsNone(self.store.next_schema())
        with patch("gaia_live_sky.archive_stats.time.monotonic", return_value=132):
            self.assertEqual(self.store.next_schema(), "gaiadr4")

    def test_flush_clears_all_scopes_and_rejects_in_flight_measurements(self):
        generation = self.store.generation
        self.store.publish(self.good, generation)
        self.store.publish({**self.good, "selection": "gaiadr4"}, generation)
        self.assertEqual(self.store.clear(), generation + 1)
        self.assertFalse(self.store.request()["available"])
        self.assertFalse(self.store.request("gaiadr4")["available"])
        self.assertFalse(self.store.publish(self.good, generation))
        self.assertFalse(self.store.failure(None, "Old request failed", generation))
        self.assertFalse(self.store.request()["available"])
        self.assertTrue(self.store.publish(self.good, self.store.generation))
        self.assertTrue(self.store.request()["available"])


class ArchiveStatsTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.feed = ArchiveMonitor(self.client)

    def test_final_release_monitor_is_independent_of_map_schema(self):
        from gaia_live_sky.server import Application
        with tempfile.TemporaryDirectory() as directory, patch("gaia_live_sky.server.threading.Thread.start"):
            app = Application(Path(directory))
            try:
                app.profile = {"schema": "another_release"}
                app.archive_schema = "another_release"
                self.assertEqual(app.state("release")["monitor"]["selection"], "gaiadr4")
                self.assertEqual(app.state("dr3")["monitor"]["selection"], "gaiadr3")
                compared = app.state("compare")["monitor"]
                self.assertEqual(compared["selection"], "all")
                self.assertTrue(compared["compare"])
            finally:
                app.process_lock.close()

    def test_missing_release_is_unavailable_and_not_zero_activity(self):
        self.client.latest_event.return_value = None
        with patch("gaia_live_sky.archive_stats.fetch_counts") as fetch:
            result = self.feed.snapshot("gaiadr4")
        self.assertFalse(result["available"])
        self.assertEqual(result["rows"], [])
        self.assertIn("Waiting for the archive", result["message"])
        self.assertEqual(result["empty_message"], "Waiting for the archive")
        fetch.assert_not_called()
        filters = self.client.latest_event.call_args.args[2]
        self.assertIn(schema_filter("gaiadr4"), filters)

    def test_all_gaia_is_a_separate_explicit_scope(self):
        self.client.latest_event.return_value = None
        result = self.feed.snapshot()
        self.assertEqual(result["selection"], "all")
        self.assertEqual(self.client.latest_event.call_args.args[2],
                         [{"terms": {"request_type.keyword": ["sync", "async"]}}])

    def test_delayed_window_includes_the_latest_event_at_its_actual_time(self):
        latest = 1_000_123
        self.client.latest_event.return_value = latest
        rows = [{"end_ms": 1_000_500, "count": 2, "rows_returned": 19}]
        with patch("gaia_live_sky.archive_stats.time.time", return_value=2_000), \
             patch("gaia_live_sky.archive_stats.fetch_counts", return_value={"rows": rows}) as fetch:
            result = self.feed.snapshot()
        end = fetch.call_args.kwargs["end_ms"]
        self.assertLessEqual(end - 500, latest)
        self.assertLess(latest, end)
        self.assertEqual(result["rows"], rows)
        self.assertTrue(result["delayed"])
        self.assertEqual(result["chart_now_ms"], end)
        self.assertEqual(result["delay_s"], 999.877)
        self.assertIn("latest recorded interval", result["message"])

    def test_fresh_feed_uses_wall_clock_window(self):
        self.client.latest_event.return_value = 1_999_100
        with patch("gaia_live_sky.archive_stats.time.time", return_value=2_000.8), \
             patch("gaia_live_sky.archive_stats.fetch_counts", return_value={"rows": []}) as fetch:
            result = self.feed.snapshot("gaiadr4")
        self.assertFalse(result["delayed"])
        self.assertEqual(fetch.call_args.kwargs["end_ms"], 2_000_500)

    def test_missing_release_is_rechecked_and_can_become_live(self):
        self.client.latest_event.side_effect = [None, 2_000_000]
        with patch("gaia_live_sky.archive_stats.time.monotonic", return_value=100), \
             patch("gaia_live_sky.archive_stats.time.time", return_value=2001), \
             patch("gaia_live_sky.archive_stats.fetch_counts", return_value={"rows": []}):
            self.assertFalse(self.feed.snapshot("gaiadr4")["available"])
            self.assertFalse(self.feed.snapshot("gaiadr4")["available"])
            self.assertEqual(self.client.latest_event.call_count, 1)
            with patch("gaia_live_sky.archive_stats.time.monotonic", return_value=106):
                self.assertTrue(self.feed.snapshot("gaiadr4")["available"])

    def test_release_freshness_is_never_reused_for_all_releases(self):
        self.client.latest_event.side_effect = [None, 1_999_000]
        with patch("gaia_live_sky.archive_stats.time.time", return_value=2000), \
             patch("gaia_live_sky.archive_stats.fetch_counts", return_value={"rows": []}):
            self.assertFalse(self.feed.snapshot("gaiadr4")["available"])
            self.assertTrue(self.feed.snapshot()["available"])
        self.assertEqual(self.client.latest_event.call_count, 2)


if __name__ == "__main__":
    unittest.main()
