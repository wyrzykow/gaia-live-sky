"""Explicit queue-full status with bounded retries and saved job reuse."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from gaia_live_sky.catalogue import ArchiveBusy, TapClient
from gaia_live_sky.server import Application

CAT = "gaia_live_sky.catalogue"
SERVER = "gaia_live_sky.server"


class QueueTests(unittest.TestCase):
    def response(self, retry=None):
        return Mock(status_code=429, headers={"Retry-After": retry} if retry else {},
                    text="User (anonymous) has reached the maximum number of jobs allowed per user in the queue (50).")

    def test_full_anonymous_queue_has_explicit_status_and_retry_after(self):
        error = ArchiveBusy.from_response(self.response("17"))
        self.assertEqual(error.retry_after, 17)
        self.assertIn("Anonymous", str(error))
        self.assertIn("50 jobs", str(error))
        self.assertIn("HTTP 429", str(error))
        self.assertEqual(ArchiveBusy.from_response(self.response()).retry_after, 30)

    def test_retry_after_http_date_is_respected(self):
        with patch(CAT + ".time.time", return_value=100):
            error = ArchiveBusy.from_response(self.response("Thu, 01 Jan 1970 00:01:50 GMT"))
        self.assertEqual(error.retry_after, 10)

    def test_sync_quota_error_preserves_reason(self):
        client = TapClient("public")
        self.addCleanup(client.close)
        client.session = Mock()
        client.session.post.return_value = self.response("7")
        with self.assertRaises(ArchiveBusy) as error:
            client.query("SELECT TOP 1 source_id FROM gaiadr4.gaia_source")
        self.assertEqual(error.exception.retry_after, 7)

    def test_scanner_waits_for_quota_then_recovers_automatically(self):
        with tempfile.TemporaryDirectory() as folder, patch(SERVER + ".threading.Thread.start"), patch(SERVER + ".projection_lookup", return_value=np.zeros(1)):
            app = Application(Path(folder))
            try:
                busy, recovered = Mock(), Mock()
                busy.connect.side_effect = ArchiveBusy.from_response(self.response("7"))
                def wait(seconds):
                    self.assertIn("50 jobs", app.message)
                    self.assertEqual(app.phase, "waiting")
                    self.assertEqual(seconds, 7)
                    return False
                with patch(SERVER + ".TapClient", side_effect=[busy, recovered]), patch(SERVER + ".time.monotonic", return_value=100), patch.object(app.pause, "wait", side_effect=wait) as waiting, patch.object(app, "load_cache", return_value=app.data), patch.object(app, "tasks", return_value=[]):
                    app.scan()
                waiting.assert_called_once_with(7)
                self.assertNotEqual(app.phase, "waiting")
                self.assertEqual(app.archive_retry_seconds, 1)
            finally:app.process_lock.close()
