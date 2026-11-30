"""Read-only archive query-event monitoring. No TAP jobs are submitted."""

from datetime import datetime, timezone
from urllib.parse import quote, urlsplit
import math
import re
import time

import requests


def schema_filter(schema_name, field="request_schemas_used.keyword"):
    """Match a whole schema token, including comma-separated schema lists."""
    if not isinstance(schema_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema_name):
        raise ValueError("Use a single schema identifier.")
    return {"regexp": {field: {"value": f"([^,]+,)*[ ]*{schema_name}[ ]*(,[^,]+)*"}}}


class MonitorError(RuntimeError):
    """An unavailable or incomplete measurement, never a zero count."""


class StatisticsClient:
    def __init__(self, base_url, transport="kibana", session=None):
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.netloc or parts.username or parts.password:
            raise ValueError("Use an HTTPS base URL without credentials.")
        if parts.query or parts.fragment or transport not in {"kibana", "elasticsearch"}:
            raise ValueError("Invalid base URL or transport.")
        self.base_url = base_url.rstrip("/")
        self.transport = transport
        self.session = session if session is not None else requests.Session()

    def close(self):

        self.session.auth = None
        self.session.headers.pop("Authorization", None)
        self.session.cookies.clear()
        self.session.close()

    def _json(self, method, path, **kwargs):
        try:
            response = self.session.request(
                method, self.base_url + path, timeout=(5, 10),
                allow_redirects=False, **kwargs,
            )
        except requests.RequestException:

            raise MonitorError("Statistics request failed or timed out.") from None
        if response.status_code != 200:
            raise MonitorError(f"Statistics endpoint returned HTTP {response.status_code}.")
        try:
            return response.json()
        except ValueError:
            raise MonitorError("Expected JSON; a login page or proxy response was returned.") from None

    def data_views(self):
        if self.transport != "kibana":
            raise ValueError("Data views are a Kibana API; use field_caps for Elasticsearch.")
        return self._json("GET", "/api/data_views").get("data_view", [])

    def guest_login(self):
        if self.transport != "kibana":
            raise ValueError("Guest login is for Kibana.")
        root = self.base_url.split("/s/", 1)[0]
        route = root + "/internal/security/login"
        try:
            response = self.session.post(
                route, json={"providerType": "anonymous", "providerName": "anonymous1",
                             "currentURL": root + "/login"},
                headers={"kbn-xsrf": "true", "x-elastic-internal-origin": "Kibana"},
                timeout=(5, 10), allow_redirects=False,
            )
        except requests.RequestException:
            raise MonitorError("Guest login failed or timed out.") from None
        if response.status_code != 200:
            raise MonitorError(f"Guest login returned HTTP {response.status_code}.")

    def data_view(self, view_id):
        return self._json("GET", "/api/data_views/data_view/" + quote(view_id, safe=""))["data_view"]

    def elastic_request(self, index, operation, body, params=None):
        if not isinstance(index, str) or not index.strip() or index.strip() == "*":
            raise ValueError("Set the verified archive event index/data-view pattern first.")
        path = quote(index, safe="*,-_.") + "/" + operation
        if self.transport == "elasticsearch":
            return self._json("POST", "/" + path, json=body, params=params or {})
        if operation != "_search":
            raise ValueError("Guest access supports dashboard search; inspect data-view fields for metadata.")


        query_params = {"index": index, "body": body}
        if params:
            query_params["allow_partial_search_results"] = False
        result = self._json(
            "POST", "/internal/search/es",
            headers={"kbn-xsrf": "true", "x-elastic-internal-origin": "Kibana"},
            json={"params": query_params},
        )
        if result.get("isPartial") or result.get("isRunning"):
            raise MonitorError("Kibana search is still running or partial.")
        if "rawResponse" not in result:
            raise MonitorError("Kibana search did not return a complete response.")
        return result["rawResponse"]

    def field_caps(self, index):
        return self.elastic_request(index, "_field_caps", {"fields": ["*"]})["fields"]

    def latest_event(self, index, time_field, filters):
        body = {"size": 0, "timeout": "5s", "query": {"bool": {"filter": [
            *filters, {"range": {time_field: {"gte": "now-24h"}}},
        ]}}, "aggs": {"latest": {"max": {"field": time_field}}}}
        result = self.elastic_request(index, "_search", body, {"allow_partial_search_results": "false"})
        if result.get("timed_out") is not False or result.get("_shards", {}).get("failed") != 0:
            raise MonitorError("Freshness search was incomplete.")
        return result["aggregations"]["latest"].get("value")


def make_query(time_field, filters, end_ms, window_s=120, rows_field=None):
    """Counts in [t - 500 ms, t), sampled at UTC-aligned bin ends t."""
    if not isinstance(time_field, str) or not time_field.strip():
        raise ValueError("Set the verified event timestamp field.")
    if not isinstance(filters, list) or not filters or not all(isinstance(f, dict) for f in filters):
        raise ValueError("Supply verified filters selecting one event per archive query.")
    if not math.isfinite(window_s) or not 0.5 <= window_s <= 600:
        raise ValueError("Choose a window between 0.5 and 600 seconds.")
    window_ms = round(window_s * 1000)
    if window_ms % 500 or end_ms % 500:
        raise ValueError("Window and end must align to 500 ms.")
    start_ms = end_ms - window_ms
    body = {
        "size": 0,
        "track_total_hits": False,
        "timeout": "5s",
        "query": {"bool": {"filter": [
            *filters, {"range": {time_field: {
                "gte": start_ms, "lt": end_ms, "format": "epoch_millis",
            }}},
        ]}},
        "aggs": {"queries": {"date_histogram": {
            "field": time_field, "fixed_interval": "500ms", "time_zone": "UTC",
            "min_doc_count": 0,
            "extended_bounds": {"min": start_ms, "max": end_ms - 500},
        }}},
    }
    if rows_field is not None:
        if not isinstance(rows_field, str) or not rows_field.strip():
            raise ValueError("Set the verified numeric rows-returned field.")
        body["aggs"]["queries"]["aggs"] = {"returned_rows": {
            "filter": {"range": {rows_field: {"gte": 0}}},
            "aggs": {"total": {"sum": {"field": rows_field}},
                     "values": {"value_count": {"field": rows_field}}},
        }}
    return body


def parse_counts(result, start_ms, end_ms, include_rows=False):
    if result.get("timed_out") is not False:
        raise MonitorError("Search timed out or is missing its completion indicator.")
    if result.get("_shards", {}).get("failed") != 0:
        raise MonitorError("Search has failed shards or missing shard status.")
    clusters = result.get("_clusters", {})
    if any(clusters.get(key, 0) for key in ("failed", "partial", "skipped", "running")):
        raise MonitorError("Cross-cluster search is incomplete.")
    try:
        buckets = result["aggregations"]["queries"]["buckets"]
        expected = list(range(start_ms, end_ms, 500))
        if [b["key"] for b in buckets] != expected:
            raise ValueError("incomplete bins")
        counts = [b["doc_count"] for b in buckets]
        if any(type(c) is not int or c < 0 for c in counts):
            raise ValueError("invalid counts")
    except (KeyError, TypeError, ValueError):
        raise MonitorError("Missing, misaligned, or invalid 500 ms histogram bins.") from None
    rows = [{"start_ms": key, "end_ms": key + 500, "count": count}
            for key, count in zip(expected, counts)]
    if include_rows:
        try:
            for row, bucket in zip(rows, buckets):
                metric = bucket["returned_rows"]
                reported = metric["doc_count"]
                total = metric["total"]["value"]
                if (type(reported) is not int or not 0 <= reported <= row["count"]
                        or metric["values"]["value"] != reported
                        or isinstance(total, bool) or not isinstance(total, (int, float))
                        or not math.isfinite(total) or total < 0 or total != int(total)
                        or (reported == 0 and total != 0)):
                    raise ValueError("invalid rows-returned aggregation")
                row.update(rows_returned=int(total), queries_with_rows=reported,
                           queries_missing_rows=row["count"] - reported)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise MonitorError("Missing or invalid rows-returned metrics.") from None
    return rows


def fetch_counts(client, index, time_field, filters, window_s=120, lag_s=0, rows_field=None,
                 end_ms=None, comparison_filter=None):
    if not math.isfinite(lag_s) or lag_s < 0:
        raise ValueError("Lag must be nonnegative and finite.")
    if end_ms is None:
        end_ms = math.floor((time.time() - lag_s) * 2) * 500
    body = make_query(time_field, filters, end_ms, window_s, rows_field=rows_field)
    if comparison_filter is not None:
        if rows_field is None:
            raise ValueError("Comparison requires the rows-returned metric.")
        metrics = body["aggs"]["queries"]["aggs"]
        metrics["comparison"] = {"filter": comparison_filter, "aggs": dict(metrics)}
    result = client.elastic_request(
        index, "_search", body, {"allow_partial_search_results": "false"},
    )
    rows = parse_counts(result, end_ms - round(window_s * 1000), end_ms,
                        include_rows=rows_field is not None)
    snapshot = {"fetched_at_utc": datetime.now(timezone.utc).isoformat(), "rows": rows}
    if comparison_filter is not None:
        try:
            buckets = [{"key": b["key"], **b["comparison"]}
                       for b in result["aggregations"]["queries"]["buckets"]]
            subset = {**result, "aggregations": {"queries": {"buckets": buckets}}}
            compared = parse_counts(subset, end_ms - round(window_s * 1000), end_ms, include_rows=True)
            if any(b["count"] > a["count"] or b["rows_returned"] > a["rows_returned"]
                   for a, b in zip(rows, compared)):
                raise ValueError("Comparison is not a subset")
        except (KeyError, TypeError, ValueError):
            raise MonitorError("Missing or inconsistent release-comparison metrics.") from None
        snapshot["comparison_rows"] = compared
    return snapshot
