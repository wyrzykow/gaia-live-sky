"""Map restart lifecycle and preservation of validated query results."""
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from gaia_live_sky.server import Application


class RestartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # No remote statistics thread or archive jobs are needed for these tests.
        with patch("gaia_live_sky.server.threading.Thread.start"), patch("gaia_live_sky.server.projection_lookup", return_value=np.zeros(1)):
            self.app = Application(Path(temp.name))
        self.addCleanup(self.app.process_lock.close)
        self.settings = {"profile": "dr3", "magnitude": 13, "order": 3}

    def old_worker(self):
        waiting, release = threading.Event(), threading.Event()
        def run():
            self.app.pause.wait(2)
            waiting.set()
            release.wait(2)
        self.app.worker = threading.Thread(target=run)
        self.app.worker.start()
        self.addCleanup(release.set)
        return waiting, release

    def test_switch_finishes_old_request_and_preserves_map_until_new_archive_responds(self):
        app = self.app
        app.counts[0] = app.total_sources = 123
        app.cached_display_cursor, app.key = 7, "previous-map"
        original = dict(app.config)
        waiting, release = self.old_worker()
        target = {"profile": "dr3", "magnitude": 13, "order": 4}
        with patch.object(app, "scan") as scan:
            self.assertTrue(app.switch(target)["ok"])
            self.assertTrue(waiting.wait(1))
            self.assertEqual(app.state("build")["phase"], "switching")
            self.assertEqual(app.config, original)
            self.assertFalse(app.switch(target)["ok"])
            scan.assert_not_called()
            release.set()
            app.worker.join(2)
            self.assertFalse(app.worker.is_alive())
            scan.assert_called_once_with()
        self.assertEqual(app.config["profile"], "dr3")
        self.assertEqual(app.total_sources, 123)
        self.assertEqual(int(app.counts.sum()), 123)
        self.assertEqual(app.key, "previous-map")
        self.assertEqual(app.cached_display_cursor, 7)
        self.assertFalse(app.pause.is_set())
        self.assertFalse(app.switching)

    def test_pause_cancels_pending_switch_and_retains_previous_catalogue(self):
        app = self.app
        app.total_sources = 123
        original = dict(app.config)
        waiting, release = self.old_worker()
        with patch.object(app, "scan") as scan:
            app.switch({"profile": "dr3", "order": 4})
            self.assertTrue(waiting.wait(1))
            app.pause_scan()
            release.set()
            app.worker.join(2)
            scan.assert_not_called()
        self.assertEqual(app.config, original)
        self.assertEqual(app.phase, "paused")
        self.assertEqual(app.total_sources, 123)

    def test_finest_level_covers_sky_once_and_tracks_partial_coverage(self):
        app = self.app
        app.config = app.scan_settings({"profile": "public", "order": 6})
        tasks = list(app.tasks())
        self.assertEqual(len(tasks), 49152)
        self.assertEqual({level for level, _ in tasks}, {6})
        self.assertEqual(sorted(pixel for _, pixel in tasks), list(range(49152)))
        app.apply_metrics({"pixels": [], "sources": 0, "mapped": 0}, 6)
        self.assertEqual(app.completed_fraction, 1 / 49152)
        with self.assertRaises(ValueError):
            app.scan_settings({"order": 7})

    def test_waiting_for_dr4_names_requested_catalogue_and_retained_dr3_map(self):
        from gaia_live_sky.catalogue import PROFILES
        app = self.app
        app.total_sources = 123
        app.profile = dict(PROFILES["dr3"])
        app.phase = "waiting"
        state = app.state("release")
        self.assertEqual(state["requested_catalogue"], PROFILES["public"]["label"])
        self.assertTrue(state["previous_map"])
        self.assertEqual(state["profile"], PROFILES["dr3"])
        app.profile = dict(PROFILES["public"])
        self.assertFalse(app.state("release")["previous_map"])

    def test_restart_waits_for_old_worker_then_resets_map_without_flushing_stats(self):
        app = self.app
        app.counts[0] = app.total_sources = 123
        app.cached_display_cursor, app.key = 7, "old-index"
        app.events.append({"time": 0, "rows": 12, "ok": True})
        generation = app.archive.generation
        waiting, release = self.old_worker()
        with patch.object(app, "scan") as scan:
            self.assertTrue(app.restart(self.settings)["ok"])
            self.assertTrue(waiting.wait(1))
            self.assertEqual(app.state("build")["phase"], "restarting")
            self.assertEqual(app.config["profile"], "public")
            self.assertEqual(app.total_sources, 123)
            self.assertFalse(app.restart(self.settings)["ok"])
            self.assertFalse(app.start(self.settings)["ok"])
            scan.assert_not_called()
            release.set()
            app.worker.join(2)
            self.assertFalse(app.worker.is_alive())
            scan.assert_called_once_with()
        self.assertEqual(app.total_sources, 0)
        self.assertEqual(int(app.counts.sum()), 0)
        self.assertEqual(app.cached_display_cursor, 0)
        self.assertIsNone(app.key)
        self.assertFalse(app.pause.is_set())
        self.assertEqual(len(app.events), 1)
        self.assertEqual(app.archive.generation, generation)

    def test_pause_cancels_pending_restart_without_losing_current_map(self):
        app = self.app
        app.total_sources, app.cached_display_cursor = 123, 7
        waiting, release = self.old_worker()
        with patch.object(app, "scan") as scan:
            app.restart(self.settings)
            self.assertTrue(waiting.wait(1))
            app.pause_scan()
            release.set()
            app.worker.join(2)
            scan.assert_not_called()
        self.assertEqual(app.phase, "paused")
        self.assertEqual(app.total_sources, 123)
        self.assertEqual(app.cached_display_cursor, 7)

    def test_invalid_restart_does_not_interrupt_scan(self):
        with self.assertRaises(ValueError):
            self.app.restart({**self.settings, "magnitude": float("nan")})
        self.assertFalse(self.app.pause.is_set())
        self.assertFalse(self.app.restarting)

    def test_live_cached_rebuild_pauses_and_resumes_without_duplicates_or_queries(self):
        app = self.app
        client = Mock()
        client.cache_identity.return_value = ("saved-live", {"table": "gaiadr3.gaia_source"})
        client.profile = {"label": "DR3"}
        original_files = {}
        for pixel in range(2):
            path = app.data / f"tile-{pixel}.vot"
            path.write_bytes(f"saved raw tile {pixel}".encode())
            original_files[path] = path.read_bytes()
            metric = {"pixels": [pixel], "counts": [3], "colour_counts": [2],
                      "colour_sums": [1.5], "sources": 3, "mapped": 3}
            with app.db() as db:
                db.execute("INSERT INTO tiles(profile,level,pixel,status,raw_file,sha256,metrics) VALUES (?,?,?,?,?,?,?)",
                           ("saved-live", 3, pixel, "complete", path.name,
                            hashlib.sha256(path.read_bytes()).hexdigest(), json.dumps(metric)))
        app.rebuild_cached = True
        with patch.object(app.pause, "wait", side_effect=[False, True]):
            app.load_cache(client)
        self.assertEqual(app.total_sources, 3)
        self.assertEqual(app.cached_display_cursor, 1)
        self.assertTrue(app.rebuild_cached)
        with patch.object(app.pause, "wait", return_value=False):
            app.load_cache(client)
        self.assertEqual(app.total_sources, 6)
        self.assertEqual(int(app.counts.sum()), 6)
        self.assertEqual(app.completed, 2)
        self.assertFalse(app.rebuild_cached)
        self.assertEqual(len(app.events), 0)
        client.query.assert_not_called()
        for path, content in original_files.items():
            self.assertEqual(path.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
