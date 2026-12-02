"""Fresh restart deletes only the selected build and preserves job safety."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
import requests

from gaia_live_sky.server import Application
from gaia_live_sky.catalogue import PROFILES, CatalogueError
from gaia_live_sky.reset_cache import reset_live_cache

MODULE = "gaia_live_sky.server"
RESET = "gaia_live_sky.reset_cache"


class FreshRestartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch(MODULE + ".threading.Thread.start"), patch(MODULE + ".projection_lookup", return_value=np.zeros(1)):
            self.app = Application(Path(temp.name))
        self.addCleanup(self.app.process_lock.close)
        self.config = self.app.scan_settings({"profile": "public", "magnitude": 13, "order": 4})
        self.profile = PROFILES["public"]
        self.app.total_sources = 123
        self.app.counts[0] = 123
        self.app.key = "1" * 20
        self.selected = self.seed("1" * 20, 13)
        self.other = self.seed("2" * 20, 12)
        (self.app.data / "archival").mkdir()
        (self.app.data / "archival/original.fits").write_bytes(b"stored backup")

    def seed(self, key, mag):
        folder = self.app.data / key
        (folder / "raw").mkdir(parents=True)
        (folder / "raw/tile.vot").write_bytes(b"downloaded sources")
        spec = {**self.profile, "magnitude_limit": mag, "query_order": 4}
        with self.app.db() as db:
            db.execute("INSERT INTO profiles VALUES (?,?,?)", (key, json.dumps(spec), "today"))
            db.execute("INSERT INTO tiles(profile,level,pixel,status,raw_file) VALUES (?,?,?,?,?)", (key, 4, 1, "complete", key + "/raw/tile.vot"))
        return folder

    def record(self, **fields):
        path = self.selected / "raw/tile.job.json"
        path.write_text(json.dumps({"tap": self.profile["tap"], **fields}))
        return path

    def test_restart_removes_selected_data_and_starts_fresh_without_touching_other_builds(self):
        self.record(phase="COMPLETED", job_url=self.profile["tap"] + "/async/1")
        self.app.events.append({"time": 0, "rows": 12})
        with patch.object(self.app, "scan") as scan:
            self.app.restart_scan(None, self.config)
        scan.assert_called_once()
        self.assertFalse(self.selected.exists())
        self.assertTrue((self.other / "raw/tile.vot").exists())
        self.assertTrue((self.app.data / "archival/original.fits").exists())
        self.assertEqual(self.app.total_sources, 0)
        self.assertEqual(int(self.app.counts.sum()), 0)
        self.assertEqual(len(self.app.events), 1)
        with self.app.db() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM profiles")], ["2" * 20])
            self.assertEqual([r[0] for r in db.execute("SELECT profile FROM tiles")], ["2" * 20])

    def test_active_job_is_aborted_and_confirmed_before_cache_is_deleted(self):
        url = self.profile["tap"] + "/async/1"
        self.record(phase="EXECUTING", job_url=url)
        session = Mock()
        session.get.side_effect = [Mock(status_code=200, text="EXECUTING"), Mock(status_code=200, text="ABORTED")]
        with patch(RESET + ".requests.Session") as factory:
            factory.return_value.__enter__.return_value = session
            reset_live_cache(self.app, self.config)
        session.post.assert_called_once_with(url + "/phase", data={"PHASE": "ABORT"}, timeout=(5, 10), allow_redirects=False)
        self.assertFalse(self.selected.exists())

    def test_unknown_submission_retains_cache_and_blocks_replacement(self):
        self.record(submission_pending=True)
        with patch.object(self.app, "scan") as scan:
            self.app.restart_scan(None, self.config)
        scan.assert_not_called()
        self.assertEqual(self.app.phase, "error")
        self.assertEqual(self.app.total_sources, 123)
        self.assertTrue((self.selected / "raw/tile.vot").exists())
        self.assertIn("unknown outcome", self.app.message)

    def test_unreachable_active_job_retains_cache_and_blocks_replacement(self):
        self.record(phase="EXECUTING", job_url=self.profile["tap"] + "/async/1")
        session = Mock()
        session.get.side_effect = requests.Timeout()
        with patch(RESET + ".requests.Session") as factory, patch.object(self.app, "scan") as scan:
            factory.return_value.__enter__.return_value = session
            self.app.restart_scan(None, self.config)
        scan.assert_not_called()
        self.assertEqual(self.app.phase, "error")
        self.assertTrue(self.selected.exists())
        self.assertEqual(self.app.total_sources, 123)

    def test_reserved_backup_directory_cannot_be_deleted_as_a_live_cache(self):
        spec = {**self.profile, "magnitude_limit": 13, "query_order": 4}
        with self.app.db() as db:
            db.execute("INSERT INTO profiles VALUES (?,?,?)", ("archival", json.dumps(spec), "today"))
        with self.assertRaises(CatalogueError):
            reset_live_cache(self.app, self.config)
        self.assertTrue((self.app.data / "archival/original.fits").exists())
        self.assertTrue(self.selected.exists())

    def test_authenticated_restart_signs_in_for_job_abort_then_logs_out(self):
        url = self.profile["tap"] + "/async/1"
        self.record(phase="EXECUTING", job_url=url)
        self.app.login = Mock()
        session = Mock()
        session.get.side_effect = [Mock(status_code=200, text="EXECUTING"), Mock(status_code=200, text="ABORTED")]
        with patch(RESET + ".requests.Session") as factory:
            factory.return_value.__enter__.return_value = session
            reset_live_cache(self.app, self.config)
        self.app.login.sign_in.assert_called_once_with(session, self.profile["tap"])
        self.app.login.sign_out.assert_called_once_with(session, self.profile["tap"])
        self.assertFalse(self.selected.exists())
