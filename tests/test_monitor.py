import copy
import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gaia_live_sky.monitor import MonitorError, make_query, parse_counts, schema_filter, fetch_counts


class HistogramTests(unittest.TestCase):
    def setUp(self):
        self.response = {
            "timed_out": False, "_shards": {"failed": 0},
            "aggregations": {"queries": {"buckets": [
                {"key": 1000, "doc_count": 0}, {"key": 1500, "doc_count": 3},
            ]}},
        }

    def test_half_open_bins(self):
        body = make_query("event_time", [{"term": {"type": "query"}}], 2000, 1)
        bounds = body["query"]["bool"]["filter"][-1]["range"]["event_time"]
        self.assertEqual(bounds, {"gte": 1000, "lt": 2000, "format": "epoch_millis"})
        hist = body["aggs"]["queries"]["date_histogram"]
        self.assertEqual(hist["fixed_interval"], "500ms")
        self.assertEqual(hist["extended_bounds"], {"min": 1000, "max": 1500})

    def test_dr4_launch_counts_in_both_all_gaia_and_the_dr4_subset(self):
        def metric(count, total):
            return {"doc_count": count, "total": {"value": total}, "values": {"value": count}}
        response = {"timed_out": False, "_shards": {"failed": 0},
                    "aggregations": {"queries": {"buckets": [
                        {"key": 1000, "doc_count": 2, "returned_rows": metric(2, 100),
                         "comparison": {"doc_count": 0, "returned_rows": metric(0, 0)}},
                        {"key": 1500, "doc_count": 12, "returned_rows": metric(12, 6100),
                         "comparison": {"doc_count": 10, "returned_rows": metric(10, 6000)}}]}}}
        client = Mock()
        client.elastic_request.return_value = response
        filters = [{"terms": {"request_type.keyword": ["sync", "async"]}}]
        snapshot = fetch_counts(client, "gaia-data-stream*", "@timestamp", filters,
                                window_s=1, end_ms=2000, rows_field="returned_rows",
                                comparison_filter=schema_filter("gaiadr4"))
        self.assertEqual([r["count"] for r in snapshot["rows"]], [2, 12])
        self.assertEqual([r["count"] for r in snapshot["comparison_rows"]], [0, 10])
        self.assertEqual([r["rows_returned"] for r in snapshot["comparison_rows"]], [0, 6000])
        self.assertEqual([r["end_ms"] for r in snapshot["rows"]],
                         [r["end_ms"] for r in snapshot["comparison_rows"]])
        body = client.elastic_request.call_args.args[2]
        self.assertEqual(body["query"]["bool"]["filter"][:-1], filters)
        self.assertEqual(body["aggs"]["queries"]["aggs"]["comparison"]["filter"], schema_filter("gaiadr4"))

        response["aggregations"]["queries"]["buckets"][0]["comparison"]["doc_count"] = 3
        with self.assertRaises(MonitorError):
            fetch_counts(client, "gaia-data-stream*", "@timestamp", filters,
                         window_s=1, end_ms=2000, rows_field="returned_rows",
                         comparison_filter=schema_filter("gaiadr4"))

    def test_final_dr4_scope_matches_whole_schema_tokens(self):
        pattern = schema_filter("gaiadr4")["regexp"]["request_schemas_used.keyword"]["value"]
        for value in ["gaiadr4", "gaiadr4,external", "external,gaiadr4", "gaiadr3,gaiadr4,external", "external, gaiadr4 "]:
            with self.subTest(value=value):
                self.assertIsNotNone(re.fullmatch(pattern, value))
        for value in ["gaiadr3", "other_release", "gaiadr40", "gaiadr4_backup", "user_gaiadr4", ""]:
            with self.subTest(value=value):
                self.assertIsNone(re.fullmatch(pattern, value))

    def test_zero_is_a_valid_count_only_in_a_complete_response(self):
        rows = parse_counts(self.response, 1000, 2000)
        self.assertEqual([r["count"] for r in rows], [0, 3])
        self.assertEqual(rows[-1]["end_ms"], 2000)

    def test_incomplete_searches_are_not_zeros(self):
        for mutation in [
            {"timed_out": True}, {"_shards": {"failed": 1}},
            {"_shards": {}}, {"_clusters": {"skipped": 1}},
        ]:
            with self.subTest(mutation=mutation):
                result = copy.deepcopy(self.response)
                result.update(mutation)
                with self.assertRaises(MonitorError):
                    parse_counts(result, 1000, 2000)

    def test_missing_duplicate_and_misaligned_bins_fail(self):
        for keys in [[1000], [1000, 1000], [1000, 1600], [1500, 1000]]:
            with self.subTest(keys=keys):
                result = copy.deepcopy(self.response)
                result["aggregations"]["queries"]["buckets"] = [
                    {"key": key, "doc_count": 0} for key in keys
                ]
                with self.assertRaises(MonitorError):
                    parse_counts(result, 1000, 2000)

    def test_unscoped_queries_and_unaligned_windows_fail(self):
        for filters, end, window in [([], 2000, 1), ([{}], 2001, 1), ([{}], 2000, 0.6)]:
            with self.subTest(filters=filters, end=end, window=window):
                with self.assertRaises(ValueError):
                    make_query("event_time", filters, end, window)

    def test_rows_are_aggregated_with_query_counts(self):
        body = make_query("event_time", [{"term": {"type": "query"}}], 2000, 1,
                          rows_field="returned_rows")
        metric = body["aggs"]["queries"]["aggs"]["returned_rows"]
        self.assertEqual(metric["filter"], {"range": {"returned_rows": {"gte": 0}}})
        self.assertEqual(metric["aggs"]["total"], {"sum": {"field": "returned_rows"}})

    def test_missing_rows_and_zero_rows_are_distinct(self):
        result = copy.deepcopy(self.response)
        buckets = result["aggregations"]["queries"]["buckets"]
        buckets[0].update(doc_count=1, returned_rows={"doc_count": 0,
            "total": {"value": 0}, "values": {"value": 0}})
        buckets[1].update(returned_rows={"doc_count": 2,
            "total": {"value": 0}, "values": {"value": 2}})
        rows = parse_counts(result, 1000, 2000, include_rows=True)
        self.assertEqual(rows[0]["queries_missing_rows"], 1)
        self.assertEqual(rows[0]["queries_with_rows"], 0)
        self.assertEqual(rows[1]["queries_with_rows"], 2)
        self.assertEqual(rows[1]["queries_missing_rows"], 1)
        self.assertEqual(rows[1]["rows_returned"], 0)

    def test_invalid_or_missing_row_metrics_are_rejected(self):
        for metric in [None, {"doc_count": 0, "total": {"value": 10}, "values": {"value": 0}},
                       {"doc_count": 0, "total": {"value": -1}, "values": {"value": 0}},
                       {"doc_count": 0, "total": {"value": 0}, "values": {"value": 2}}]:
            with self.subTest(metric=metric):
                result = copy.deepcopy(self.response)
                for bucket in result["aggregations"]["queries"]["buckets"]:
                    bucket["returned_rows"] = metric
                with self.assertRaises(MonitorError):
                    parse_counts(result, 1000, 2000, include_rows=True)


if __name__ == "__main__":
    unittest.main()
