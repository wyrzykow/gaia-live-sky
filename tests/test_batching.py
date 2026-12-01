"""Batching conserves map data, counts real jobs and resumes saved work."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
from astropy.table import Table

from gaia_live_sky.server import Application
from gaia_live_sky.catalogue import TapClient, CatalogueError, accumulate, tile_bounds, tile_query, MAX_ROWS
from gaia_live_sky.batching import plan_batches, run_tiles

MODULE = "gaia_live_sky.server"


class BatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch(MODULE + ".threading.Thread.start"), patch(MODULE + ".projection_lookup", return_value=np.zeros(1)):
            self.app = Application(Path(temp.name))
        self.addCleanup(self.app.process_lock.close)
        self.app.config = self.app.scan_settings({"hps_per_query": 2})
        self.app.key = "batch-fixture"
        self.folder = self.app.data / self.app.key
        (self.folder / "raw").mkdir(parents=True)
        self.tiles = [(4, 10), (4, 11)]
        ids = [tile_bounds(4, hp)[0] + 1 for hp in (10, 11)]
        self.table = Table({"source_id": np.array(ids, dtype=np.int64), "l": [0., 180.], "b": [0., 20.],
                            "phot_g_mean_mag": [12., 13.], "phot_bp_mean_mag": [13., 14.], "phot_rp_mean_mag": [11., 12.]})
        self.client = Mock()
        self.client.profile = {"table": "gaiadr4.gaia_source"}
        self.client.cache_identity.return_value = (self.app.key, {"table": "gaiadr4.gaia_source"})

    def reply(self, query, raw, max_rows=MAX_ROWS):
        import re
        low = int(re.search(r"source_id >= (\d+)", query)[1])
        high = int(re.search(r"source_id < (\d+)", query)[1])
        ids = np.asarray(self.table["source_id"])
        result = self.table[(ids >= low) & (ids < high)]
        raw.write_bytes(b"complete fixture " + str(len(result)).encode())
        return result, False

    def run_batch(self):
        with patch.object(self.app, "tasks", return_value=self.tiles):
            run_tiles(self.app, self.client, self.folder, accumulate)

    def test_pair_is_one_job_with_two_cached_tiles_and_resumes_without_rereading(self):
        self.client.query.side_effect = self.reply
        self.run_batch()
        self.assertEqual(self.app.total_sources, 2)
        self.assertEqual(self.app.completed, 2)
        self.assertEqual(self.app.completed_fraction, 2 / 3072)
        self.assertEqual(len(self.app.events), 1)
        self.assertEqual(self.app.events[0]["rows"], 2)
        self.client.query.assert_called_once()
        self.assertIn("TOP 40001", self.client.query.call_args.args[0])
        self.assertEqual(self.client.query.call_args.kwargs["max_rows"], 40000)
        with self.app.db() as db:
            rows = list(db.execute("SELECT * FROM tiles"))
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["status"] for row in rows}, {"complete"})
        self.assertEqual(len({row["raw_file"] for row in rows}), 1)
        before = self.app.counts.copy(), self.app.colour_sums.copy()
        self.app.config["hps_per_query"] = 1
        self.app.load_cache(self.client)
        self.assertEqual(self.app.total_sources, 2)
        np.testing.assert_array_equal(self.app.counts, before[0])
        np.testing.assert_array_equal(self.app.colour_sums, before[1])
        self.client.query.assert_called_once()
        with self.app.db() as db:
            inventory = list(db.execute("SELECT * FROM tiles"))
        self.assertEqual(list(plan_batches([], 2, inventory, self.app.data)), [])

    def test_standard_mode_has_same_map_with_two_actual_queries(self):
        self.app.config["hps_per_query"] = 1
        self.client.query.side_effect = self.reply
        self.run_batch()
        self.assertEqual(self.app.total_sources, 2)
        self.assertEqual(self.app.completed, 2)
        self.assertEqual(len(self.app.events), 2)
        self.assertEqual(self.client.query.call_count, 2)
        expected = accumulate(self.table[:1], 4, 10, 13)
        expected2 = accumulate(self.table[1:], 4, 11, 13)
        self.assertEqual(int(self.app.counts.sum()), sum(expected["counts"]) + sum(expected2["counts"]))

    def test_overflowed_pair_falls_back_to_two_complete_reads(self):
        def reply(query, raw, **kwargs):
            table, _ = self.reply(query, raw, **kwargs)
            return table, self.client.query.call_count == 1
        self.client.query.side_effect = reply
        self.run_batch()
        self.assertEqual(self.client.query.call_count, 3)
        self.assertEqual(self.app.total_sources, 2)
        self.assertEqual(self.app.completed, 2)
        self.assertEqual(len(self.app.events), 3)
        with self.app.db() as db:
            rows = list(db.execute("SELECT * FROM tiles"))
        self.assertEqual({row["status"] for row in rows}, {"complete"})
        self.assertEqual(len({row["raw_file"] for row in rows}), 2)

    def test_invalid_second_tile_cannot_commit_first_tile(self):
        self.table["phot_g_mean_mag"][1] = 14
        self.client.query.side_effect = self.reply
        with patch.object(self.app.stop, "wait", return_value=False), self.assertRaises(CatalogueError):
            self.run_batch()
        self.assertEqual(self.app.total_sources, 0)
        self.assertEqual(self.app.completed, 0)
        self.assertEqual(int(self.app.counts.sum()), 0)
        with self.app.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tiles WHERE status='complete'").fetchone()[0], 0)

    def test_saved_pair_resumes_as_same_pair_after_selecting_standard_mode(self):
        filename = self.app.key + "/raw/4_10-11.vot"
        path = (self.app.data / filename).with_suffix(".job.json")
        path.write_text(json.dumps({"job_url": "https://example.org/tap/async/1", "phase": "EXECUTING"}))
        inventory = [{"level": level, "pixel": hp, "status": "running", "raw_file": filename} for level, hp in self.tiles]
        self.assertEqual(list(plan_batches(self.tiles, 1, inventory, self.app.data)), [tuple(self.tiles)])
        path.write_text(json.dumps({"submission_pending": True}))
        self.assertEqual(list(plan_batches(self.tiles, 1, inventory, self.app.data)), [tuple(self.tiles)])

    def test_unbatched_tiles_and_missing_partners_stay_single(self):
        inventory = [{"level": 4, "pixel": 10, "status": "unbatched", "raw_file": None}]
        self.assertEqual(list(plan_batches(self.tiles, 2, inventory, self.app.data)), [((4, 10),), ((4, 11),)])
        self.assertEqual(list(plan_batches([(4, 10)], 2, [], self.app.data)), [((4, 10),)])

    def test_pairs_cover_the_finest_sky_exactly_once(self):
        self.app.config["order"] = 6
        tasks = list(self.app.tasks())
        groups = list(plan_batches(tasks, 2, [], self.app.data))
        self.assertEqual(len(groups), 24576)
        self.assertEqual(len({tile for group in groups for tile in group}), 49152)
        self.assertTrue(all(b[1] == a[1] + 1 and a[1] % 2 == 0 for a, b in groups))

    def test_invalid_batch_sizes_and_unaligned_pairs_are_rejected(self):
        for value in [0, 3, 2.5, True]:
            with self.assertRaises(ValueError):
                self.app.scan_settings({"hps_per_query": value})
        with self.assertRaises(ValueError):
            tile_query("gaiadr4.gaia_source", 4, 11, 13, 2)

    def test_dense_member_is_split_without_discarding_its_complete_neighbour(self):
        low, _ = tile_bounds(4, 10)
        other, _ = tile_bounds(4, 11)
        self.table = Table({"source_id": np.array([low+1, low+2, low+3, other+1], dtype=np.int64),
                            "l": [0.] * 4, "b": [0.] * 4, "phot_g_mean_mag": [12.] * 4,
                            "phot_bp_mean_mag": [13.] * 4, "phot_rp_mean_mag": [11.] * 4})
        def reply(*args, **kwargs):
            result = self.reply(*args, **kwargs)
            self.app.pause.set()
            return result
        self.client.query.side_effect = reply
        with patch("gaia_live_sky.batching.MAX_ROWS", 2):
            self.run_batch()
        self.assertEqual(self.app.total_sources, 1)
        self.assertEqual(self.app.completed, 1)
        with self.app.db() as db:
            states = {row[0]: row[1] for row in db.execute("SELECT pixel,status FROM tiles")}
        self.assertEqual(states, {10: "split", 11: "complete"})

    def test_empty_neighbour_is_a_complete_tile_with_zero_sources(self):
        self.table = self.table[:1]
        self.client.query.side_effect = self.reply
        self.run_batch()
        self.assertEqual(self.app.total_sources, 1)
        self.assertEqual(self.app.completed, 2)
        with self.app.db() as db:
            rows = {r[0]: r[1] for r in db.execute("SELECT pixel,rows FROM tiles")}
        self.assertEqual(rows, {10: 1, 11: 0})

    def test_incomplete_saved_pair_cannot_launch_a_replacement_job(self):
        filename = self.app.key + "/raw/4_10-11.vot"
        path = (self.app.data / filename).with_suffix(".job.json")
        path.write_text(json.dumps({"job_url": "https://example.org/tap/async/1", "phase": "EXECUTING"}))
        inventory = [{"level": 4, "pixel": 10, "status": "running", "raw_file": filename}]
        with self.assertRaises(CatalogueError):
            list(plan_batches(self.tiles, 1, inventory, self.app.data))

    def test_interrupted_overflow_pair_retains_no_partial_tile_counts(self):
        def reply(*args, **kwargs):
            table, _ = self.reply(*args, **kwargs)
            self.app.pause.set()
            return table, True
        self.client.query.side_effect = reply
        self.run_batch()
        self.assertEqual(self.app.total_sources, 0)
        with self.app.db() as db:
            rows = list(db.execute("SELECT * FROM tiles"))
        self.assertEqual({row["status"] for row in rows}, {"unbatched"})
        self.assertTrue(all(row["rows"] is None for row in rows))
        self.assertEqual(list(plan_batches(self.tiles, 2, rows, self.app.data)), [((4, 10),), ((4, 11),)])
