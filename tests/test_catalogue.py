import unittest
from io import BytesIO
from pathlib import Path
import tempfile
from unittest.mock import Mock

from astropy.table import Table
import numpy as np

from gaia_live_sky.catalogue import (FIELDS, MAP_NSIDE, PROFILES, CatalogueError, TapClient,
                       accumulate, parse_votable, projection_lookup, tile_bounds, tile_query)


class CatalogueTests(unittest.TestCase):
    def test_esa_releases_validate_metadata_and_execute_a_query_without_login(self):
        for profile, schema in [("public", "gaiadr4"), ("dr3", "gaiadr3")]:
            with self.subTest(profile=profile):
                client = TapClient(profile)
                self.addCleanup(client.close)
                self.assertIsNone(client.session.auth)
                self.assertNotIn("Authorization", client.session.headers)
                self.assertEqual(client.profile["tap"], "https://gea.esac.esa.int/tap-server/tap")
                self.assertEqual(client.profile["table"], schema + ".gaia_source")
                session = Mock()
                session.get.return_value = Mock(status_code=200, content=b"<availability><available>true</available></availability>")
                client.session = session
                columns = Table({"column_name": FIELDS.split(","), "datatype": ["long"] * 6})
                source = Table({"source_id": np.array([9007199254740993], dtype=np.int64)})
                client.query = Mock(side_effect=[(columns, False), (source, False)])
                client.connect()
                session.post.assert_not_called()
                self.assertIn(schema + ".gaia_source", client.query.call_args_list[0].args[0])
                self.assertEqual(client.query.call_args_list[1].args[0],
                                 f"SELECT TOP 1 source_id FROM {schema}.gaia_source")

    def test_maintenance_missing_columns_and_empty_release_do_not_pass_readiness(self):
        for available, columns, rows in [(False, FIELDS.split(","), 1),
                                          (True, ["source_id"], 1),
                                          (True, FIELDS.split(","), 0)]:
            with self.subTest(available=available, columns=columns, rows=rows):
                client = TapClient("public")
                self.addCleanup(client.close)
                client.session = Mock()
                payload = b"<availability><available>true</available></availability>" if available else b"<html>Maintenance</html>"
                client.session.get.return_value = Mock(status_code=200, content=payload)
                metadata = Table({"column_name": columns, "datatype": ["long"] * len(columns)})
                source = Table({"source_id": np.array([42] * rows, dtype=np.int64)})
                client.query = Mock(side_effect=[(metadata, False), (source, False)])
                with self.assertRaises(CatalogueError):
                    client.connect()

    def test_dr3_mirror_is_explicit_and_uses_a_separate_cache(self):
        esa, mirror = TapClient("dr3"), TapClient("dr3-aip")
        self.addCleanup(esa.close)
        self.addCleanup(mirror.close)
        self.assertEqual(esa.profile["table"], mirror.profile["table"])
        self.assertNotEqual(esa.cache_identity(13, 4)[0], mirror.cache_identity(13, 4)[0])
        self.assertEqual(PROFILES["dr3-aip"]["tap"], "https://gaia.aip.de/tap")

    def test_aip_map_query_uses_saved_async_job_instead_of_sync_endpoint(self):
        client = TapClient("dr3-aip")
        self.addCleanup(client.close)
        client.session = Mock()
        job = client.profile["tap"] + "/async/tile-job"
        client.session.post.return_value = Mock(status_code=303, headers={"Location": job})
        payload = b'''<VOTABLE version="1.3"><RESOURCE type="results">
          <INFO name="QUERY_STATUS" value="OK"/><TABLE><FIELD name="source_id" datatype="long"/>
          <DATA><TABLEDATA><TR><TD>9007199254740993</TD></TR></TABLEDATA></DATA></TABLE>
          </RESOURCE></VOTABLE>'''
        results = f'<results><result id="votable" href="{job}/results/votable"/></results>'.encode()
        client.session.get.side_effect = [Mock(text="COMPLETED"), Mock(content=results), Mock(content=payload)]
        with tempfile.TemporaryDirectory() as folder:
            raw = Path(folder) / "tile.vot"
            table, overflow = client.query("SELECT TOP 1 source_id FROM gaiadr3.gaia_source", raw)
            self.assertTrue(raw.with_suffix(".job.json").exists())
            self.assertEqual(raw.read_bytes(), payload)
        self.assertEqual(int(table["source_id"][0]), 9007199254740993)
        self.assertFalse(overflow)
        self.assertEqual(client.session.post.call_args.args[0], client.profile["tap"] + "/async")

    def test_rejected_sync_query_is_not_reported_as_archive_unavailability(self):
        from gaia_live_sky.catalogue import ArchiveUnavailable
        client = TapClient("dr3-aip")
        self.addCleanup(client.close)
        client.session = Mock()
        client.session.post.return_value = Mock(status_code=400)
        with self.assertRaises(CatalogueError) as error:
            client.query("SELECT TOP 1 source_id FROM gaiadr3.gaia_source")
        self.assertNotIsInstance(error.exception, ArchiveUnavailable)
        self.assertIn("HTTP 400", str(error.exception))

    def test_partitions_cover_all_source_id_space_exactly(self):
        last = 0
        for pixel in range(12 * 4 ** 4):
            low, high = tile_bounds(4, pixel)
            self.assertEqual(low, last)
            self.assertIsInstance(low, int)
            last = high
        self.assertEqual(last, 12 * 4 ** 12 * 2 ** 35)

    def test_children_exactly_partition_a_parent(self):
        for level in (4, 5, 6):
            with self.subTest(level=level):
                low, high = tile_bounds(level, 1234)
                children = [tile_bounds(level + 1, 1234 * 4 + i) for i in range(4)]
                self.assertEqual(children[0][0], low)
                self.assertEqual(children[-1][1], high)
                self.assertTrue(all(a[1] == b[0] for a, b in zip(children, children[1:])))

    def test_query_magnitude_is_inclusive_and_ids_are_not_floats(self):
        q = tile_query("gaiadr4.gaia_source", 4, 1234, 13)
        self.assertIn("phot_g_mean_mag <= 13.000000", q)
        low, high = tile_bounds(4, 1234)
        self.assertIn(str(low), q)
        self.assertIn(str(high), q)
        self.assertNotIn("e+", q)

    def sample(self):
        low, _ = tile_bounds(4, 1234)
        return Table({"source_id": np.array([low+1, low+2, low+3], dtype=np.int64),
                      "l": [0., 180., 0.], "b": [0., 0., 89.],
                      "phot_g_mean_mag": [13., 12., 10.],
                      "phot_bp_mean_mag": [14., np.nan, 11.],
                      "phot_rp_mean_mag": [12., 11., 10.]})

    def test_actual_galactic_positions_and_colour_coverage(self):
        metric = accumulate(self.sample(), 4, 1234, 13)
        self.assertEqual(metric["sources"], 3)
        self.assertEqual(sum(metric["counts"]), 3)
        self.assertEqual(sum(metric["colour_counts"]), 2)
        self.assertEqual(metric["coloured"], 2)
        self.assertEqual(len(metric["pixels"]), 3)

    def test_invalid_and_duplicate_ids_are_rejected(self):
        table = self.sample()
        table["source_id"][1] = table["source_id"][0]
        with self.assertRaises(CatalogueError):
            accumulate(table, 4, 1234, 13)
        table = self.sample()
        table["source_id"] = np.asarray(table["source_id"], dtype=float)
        with self.assertRaises(CatalogueError):
            accumulate(table, 4, 1234, 13)

    def test_wrong_magnitude_is_rejected(self):
        table = self.sample(); table["phot_g_mean_mag"][0] = 13.01
        with self.assertRaises(CatalogueError):
            accumulate(table, 4, 1234, 13)

    def test_votable_overflow_is_not_accepted_as_completion(self):
        low, _ = tile_bounds(4, 1234)
        xml = f'''<VOTABLE version="1.3"><RESOURCE type="results">
          <INFO name="QUERY_STATUS" value="OK"/><TABLE>
          <FIELD name="source_id" ID="datalinkID" datatype="long"/><DATA><TABLEDATA><TR><TD>{low+1}</TD></TR></TABLEDATA></DATA>
          </TABLE><INFO name="QUERY_STATUS" value="OVERFLOW"/></RESOURCE></VOTABLE>'''.encode()
        table, overflow = parse_votable(xml)
        self.assertTrue(overflow)
        self.assertEqual(int(table["source_id"][0]), low+1)

    def test_tap_error_and_maintenance_html_are_rejected(self):
        for payload in [b"<html>Maintenance</html>", b'<VOTABLE><RESOURCE><INFO name="QUERY_STATUS" value="ERROR"/></RESOURCE></VOTABLE>']:
            with self.assertRaises(CatalogueError):
                parse_votable(payload)

    def test_projection_has_only_valid_pixels_inside_mollweide(self):
        lookup = projection_lookup(200, 100)
        valid = lookup != 0xffffffff
        self.assertTrue(valid[50, 100])
        self.assertFalse(valid[0, 0])
        self.assertTrue(np.all(lookup[valid] < 12 * MAP_NSIDE ** 2))


if __name__ == "__main__":
    unittest.main()
