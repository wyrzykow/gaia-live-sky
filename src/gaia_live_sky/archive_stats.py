"""Read archive-wide rates with explicit release scope and indexing delay."""
import math
import time

from .monitor import fetch_counts, schema_filter

INDEX = "gaia-data-stream*"
ROWS_FIELD = "request_rows_returned_number"


def age_label(seconds):
    if seconds < 60:
        return f"{seconds:.0f} s"
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes} min {seconds:02d} s"


class ArchiveSnapshots:
    """Independent measurements for each scope, shared safely across browser tabs.

    The caller holds the application lock around these short operations.
    Network requests happen outside that lock.
    """
    def __init__(self):
        self.snapshots = {}
        self.requested = {}
        self.attempted = {}
        self.generation = 0

    def clear(self):
        self.generation += 1
        self.snapshots.clear()
        self.attempted.clear()
        return self.generation

    def request(self, schema=None):
        selection = schema or "all"
        self.requested[selection] = time.monotonic()
        return dict(self.snapshots.get(selection, {
            "available": False, "rows": [], "scope": "archive", "selection": selection,
            "message": "Connecting to ESDC · " + selection,
            "empty_message": "Checking the selected ESDC statistics…"}))

    def next_schema(self, default="gaiadr4"):
        now = time.monotonic()
        active = [key for key, requested in self.requested.items() if now - requested < 15]
        selection = min(active or [default], key=lambda key: self.attempted.get(key, -math.inf))
        self.attempted[selection] = now
        return None if selection == "all" else selection

    def publish(self, snapshot, generation=None):
        if generation is not None and generation != self.generation:
            return False
        self.snapshots[snapshot["selection"]] = snapshot
        return True

    def failure(self, schema, detail, generation=None):
        if generation is not None and generation != self.generation:
            return False
        selection = schema or "all"
        previous = self.snapshots.get(selection)
        if previous and previous["available"]:
            snapshot = {**previous, "stale": True, "delayed": True,
                        "chart_now_ms": previous["rows"][-1]["end_ms"],
                        "message": detail + " Retrying · showing the last valid measurement."}
        else:
            snapshot = {"available": False, "rows": [], "scope": "archive",
                        "selection": selection, "stale": True,
                        "empty_message": "ESDC statistics unavailable · retrying",
                        "message": detail + " Retrying; missing data are not zeros."}
        return self.publish(snapshot, generation)


class ArchiveMonitor:
    def __init__(self, client):
        self.client = client
        self.latest = {}

    def snapshot(self, schema=None):
        filters = [{"terms": {"request_type.keyword": ["sync", "async"]}}]
        if schema is not None:
            filters.append(schema_filter(schema))
        label = "ESDC Gaia archive · " + (f"{schema} only" if schema else "all releases")
        checked, latest = self.latest.get(schema, (-math.inf, None))

        interval = 5
        if time.monotonic() - checked >= interval:
            latest = self.client.latest_event(INDEX, "@timestamp", filters)
            self.latest[schema] = (time.monotonic(), latest)
        selection = schema or "all"
        if latest is None:
            return {"available": False, "scope": "archive", "selection": selection,
                    "rows": [], "message": label + " · no matching events in the past 24 h",
                    "empty_message": f"No {schema or 'Gaia'} events in the ESDC feed (24 h)",
                    "delayed": False}
        now_ms = math.floor(time.time() * 2) * 500
        age_s = max(0, (now_ms - latest) / 1000)
        delayed = age_s > 5


        end_ms = min(now_ms, (math.floor(latest / 500) + 1) * 500) if delayed else now_ms
        data = fetch_counts(self.client, INDEX, "@timestamp", filters,
                            rows_field=ROWS_FIELD, end_ms=end_ms,
                            comparison_filter=schema_filter("gaiadr4") if schema is None else None)
        if delayed:
            detail = f"latest event {age_label(age_s)} ago · latest recorded interval"
        else:
            detail = f"latest event {age_label(age_s)} ago"
        return {**data, "available": True, "scope": "archive", "selection": selection,
                "message": label + " · " + detail,
                "latest_event_ms": latest, "delay_s": age_s,
                "chart_now_ms": end_ms, "delayed": delayed,
                "window_queries": sum(r["count"] for r in data["rows"]),
                "window_dr4_queries": sum(r["count"] for r in data.get("comparison_rows", [])) if schema is None else None}
