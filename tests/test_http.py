import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from http.server import ThreadingHTTPServer

import numpy as np

from gaia_live_sky.server import Application, Handler


class LocalServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with patch("gaia_live_sky.server.threading.Thread.start"), patch(
                "gaia_live_sky.server.projection_lookup", return_value=np.zeros(1)):
            self.app = Application(Path(self.temp.name))
        self.addCleanup(self.app.process_lock.close)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.app = self.app
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def test_packaged_assets_include_map_credit_and_public_catalogues(self):
        with urlopen(self.base + "/", timeout=3) as response:
            html = response.read().decode()
        self.assertIn('value="public"', html)
        self.assertIn('value="dr3"', html)
        self.assertIn('<option value="6">49,152 · finest tiles</option>', html)
        with urlopen(self.base + "/app.js", timeout=3) as response:
            javascript = response.read().decode()
        self.assertIn("Credit: ESA/Gaia/DPAC/Lukasz Wyrzykowski (Warsaw).", javascript)
        with urlopen(self.base + "/api/state", timeout=3) as response:
            state = json.load(response)
        self.assertEqual(state["monitor"]["selection"], "gaiadr4")
        self.assertEqual(state["config"]["profile"], "public")

    def test_foreign_origin_cannot_control_scanner(self):
        request = Request(self.base + "/api/start", data=b'{}', headers={
            "Content-Type": "application/json", "Origin": "https://example.com"})
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        self.assertIsNone(self.app.worker)

    def test_invalid_body_and_local_statistics_flush(self):
        headers = {"Content-Type": "application/json", "Origin": self.base}
        request = Request(self.base + "/api/start", data=b'[]', headers=headers)
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=3)
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        request = Request(self.base + "/api/stats/flush", data=b'{}', headers=headers)
        with urlopen(request, timeout=3) as response:
            self.assertEqual(json.load(response)["stats_generation"], 1)

    def test_second_cache_writer_is_rejected(self):
        with self.assertRaises(RuntimeError):
            Application(Path(self.temp.name))
