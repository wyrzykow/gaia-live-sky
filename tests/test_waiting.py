from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from gaia_live_sky.server import Application
from gaia_live_sky.catalogue import CatalogueError

MODULE = "gaia_live_sky.server"


class WaitingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch(MODULE + ".threading.Thread.start"), patch(
                MODULE + ".projection_lookup", return_value=np.zeros(1)):
            self.app = Application(Path(temp.name))
        self.addCleanup(self.app.process_lock.close)

    def test_unavailable_archive_waits_with_bounded_retries_and_can_be_paused(self):
        clients = [Mock() for _ in range(5)]
        for client in clients:
            client.connect.side_effect = CatalogueError("Catalogue is not yet published")
        seen = []
        def wait(seconds):
            seen.append((seconds, self.app.phase, self.app.message))
            self.assertFalse(self.app.local_monitor()["available"])
            self.assertEqual(self.app.local_monitor()["rows"], [])
            if len(seen) == 5:
                self.app.pause.set()
                return True
            return False
        with patch(MODULE + ".TapClient", side_effect=clients) as factory, patch.object(
                self.app.pause, "wait", side_effect=wait):
            self.app.scan()
        self.assertEqual([s[0] for s in seen], [5, 10, 20, 30, 30])
        self.assertTrue(all(s[1:] == ("waiting", "Waiting for the archive") for s in seen))
        self.assertTrue(all(call.args == ("public",) for call in factory.call_args_list))
        self.assertEqual(self.app.phase, "paused")
        self.assertEqual(len(self.app.events), 0)
        for client in clients:
            client.close.assert_called_once_with()

    def test_waiting_scan_recovers_without_another_start_and_keeps_current_map(self):
        unavailable, recovered = Mock(), Mock()
        unavailable.connect.side_effect = CatalogueError("No source rows yet")
        self.app.total_sources = 123
        def wait(seconds):
            self.assertEqual(self.app.phase, "waiting")
            self.assertEqual(self.app.total_sources, 123)
            return False
        with patch(MODULE + ".TapClient", side_effect=[unavailable, recovered]), patch.object(
                self.app.pause, "wait", side_effect=wait) as waiting, patch.object(
                self.app, "load_cache", return_value=self.app.data) as cached, patch.object(
                self.app, "tasks", return_value=[]):
            self.app.scan()
        waiting.assert_called_once_with(5)
        cached.assert_called_once_with(recovered)
        self.assertNotIn(self.app.phase, {"error", "waiting"})
        unavailable.close.assert_called_once_with()
        recovered.close.assert_called_once_with()

    def test_corrupt_saved_data_remains_a_real_error(self):
        with patch(MODULE + ".TapClient"), patch.object(self.app, "load_cache",
                side_effect=CatalogueError("A cached raw result is missing or changed")), patch.object(
                self.app.pause, "wait") as waiting:
            self.app.scan()
        self.assertEqual(self.app.phase, "error")
        self.assertIn("cached raw result", self.app.message)
        waiting.assert_not_called()

    def test_pending_job_waits_and_recovers_without_counting_a_failed_query(self):
        from gaia_live_sky.tap_jobs import JobPending
        pending, recovered = Mock(), Mock()
        pending.profile = {"table": "gaiadr4.gaia_source"}
        pending.query.side_effect = JobPending("Job status is temporarily unavailable")
        self.app.key = "saved-live"
        (self.app.data / "raw").mkdir()
        def wait(seconds):
            self.assertEqual(self.app.phase, "waiting")
            self.assertEqual(self.app.message, "Waiting for the archive")
            return False
        with patch(MODULE + ".TapClient", side_effect=[pending, recovered]), patch.object(
                self.app.pause, "wait", side_effect=wait) as waiting, patch.object(
                self.app, "load_cache", return_value=self.app.data), patch.object(
                self.app, "tasks", side_effect=[[(4, 1234)], []]):
            self.app.scan()
        waiting.assert_called_once_with(5)
        self.assertNotIn(self.app.phase, {"error", "waiting"})
        self.assertEqual(len(self.app.events), 0)
        recovered.query.assert_not_called()
