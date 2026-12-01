"""Loopback-only web app: real Gaia queries, progressive map, live telemetry."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from collections import deque
from datetime import datetime, timezone
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser

import numpy as np

HERE = Path(__file__).resolve().parent
from .monitor import StatisticsClient, MonitorError
from .archive_stats import ArchiveMonitor, ArchiveSnapshots, ARCHIVE_POLL_SECONDS
from .catalogue import (TapClient, CatalogueError, ArchiveUnavailable, MAX_ROWS, MAP_NSIDE, PROFILES,
                        tile_query, accumulate, projection_lookup)
from .colours import rgb_map
from .locking import lock_file
from .tap_jobs import JobPending, SubmissionUncertain


def utc():
    return datetime.now(timezone.utc).isoformat()


class Application:
    def __init__(self, data_dir):
        self.data = data_dir
        self.data.mkdir(parents=True, exist_ok=True)
        self.process_lock = (self.data / "application.lock").open("a+")
        try:
            lock_file(self.process_lock)
        except BlockingIOError:
            self.process_lock.close()
            raise RuntimeError("Another galaxy-map process is already using this cache.") from None
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.pause = threading.Event()
        self.worker = None
        self.restarting = False
        self.switching = False
        self.restart_cancelled = False
        self.rebuild_cached = False
        self.cached_display_cursor = 0
        self.config = {"profile": "public", "magnitude": 13.0, "order": 4}
        self.profile = None
        self.key = None
        self.specification = None
        self.phase = "ready"
        self.message = "Ready to build from the public Gaia archive."
        self.active = None
        self.counts = np.zeros(12 * MAP_NSIDE ** 2, dtype=np.int64)
        self.colour_counts = self.counts.copy()
        self.colour_sums = np.zeros(len(self.counts), dtype=float)
        self.version = 0
        self.total_sources = self.mapped = self.completed = 0
        self.completed_fraction = 0.0
        self.events = deque(maxlen=20000)
        self.archive = ArchiveSnapshots()
        self.archive_wake = threading.Event()
        self.archive_schema = "gaiadr4"
        self.db_path = self.data / "inventory.sqlite3"
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tiles
                (profile TEXT, level INTEGER, pixel INTEGER, status TEXT, adql TEXT,
                 started TEXT, completed TEXT, raw_file TEXT, sha256 TEXT,
                 rows INTEGER, metrics TEXT, error TEXT,
                 PRIMARY KEY(profile,level,pixel))""")
            db.execute("""CREATE TABLE IF NOT EXISTS profiles
                (id TEXT PRIMARY KEY, specification TEXT, created TEXT)""")
        self.lookup = projection_lookup().tobytes()
        self.archive_thread = threading.Thread(target=self.monitor_archive, daemon=True)
        self.archive_thread.start()

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def scan_settings(body):
        profile = body.get("profile", "public")
        magnitude = float(body.get("magnitude", 13))
        order = int(body.get("order", 4))
        if (profile not in PROFILES or not math.isfinite(magnitude)
                or not 3 <= magnitude <= 16 or order not in (3, 4, 5, 6)):
            raise ValueError("Unsupported catalogue, magnitude, or HEALPix resolution.")
        return {"profile": profile, "magnitude": magnitude, "order": order}


    def start(self, body):
        config = self.scan_settings(body)
        with self.lock:
            if self.worker is not None and self.worker.is_alive():
                return {"ok": False, "message": "A scan is already running; pause it before changing settings."}
            self.config = config
            self.pause.clear()
            self.phase, self.message = "connecting", "Checking archive metadata and catalogue access…"
            self.worker = threading.Thread(target=self.scan, daemon=True)
            self.worker.start()
        return {"ok": True}

    def switch(self, body):
        return self.restart(body, preserve_map=True)

    def restart(self, body, preserve_map=False):
        config = self.scan_settings(body)
        with self.lock:
            if self.restarting:
                return {"ok": False, "message": "A catalogue change or restart is already in progress."}
            previous = self.worker
            self.pause.set()
            self.restarting, self.restart_cancelled = True, False
            self.switching = preserve_map
            self.worker = threading.Thread(target=self.restart_scan, args=(previous, config, preserve_map), daemon=True)
            self.worker.start()
        return {"ok": True, "message": ("Switching catalogue after the current request finishes. The previous map is retained until the archive responds."
                                        if preserve_map else "Restarting the map after the current request finishes. Saved data are retained.")}

    def restart_scan(self, previous, config, preserve_map=False):


        if previous is not None:
            previous.join()
        with self.lock:
            self.restarting = self.switching = False
            if self.stop.is_set() or self.restart_cancelled:
                self.phase, self.message = "paused", ("Catalogue switch cancelled. Resume continues the current map."
                                                      if preserve_map else "Restart cancelled. Resume continues the current map.")
                return
            self.config = config
            if not preserve_map:
                self.counts.fill(0); self.colour_counts.fill(0); self.colour_sums.fill(0)
                self.total_sources = self.mapped = self.completed = 0
                self.completed_fraction = 0.0
                self.key = self.profile = self.specification = self.active = None
                self.cached_display_cursor = 0
                self.rebuild_cached = True
                self.version += 1
            self.pause.clear()
            self.phase, self.message = "connecting", ("Checking the selected archive; retaining the previous map…"
                                                        if preserve_map else "Restarting from the first partition; reusing saved data…")
        self.scan()

    def pause_scan(self):
        with self.lock:
            self.pause.set()
            if self.restarting:
                self.restart_cancelled = True
        return {"ok": True, "message": "Finishing the current request, then pausing."}


    def load_cache(self, client):
        key, specification = client.cache_identity(self.config["magnitude"], self.config["order"])
        directory = self.data / key
        (directory / "raw").mkdir(parents=True, exist_ok=True)
        with self.lock:
            preserve_display = self.rebuild_cached and self.key == key
            self.key, self.specification, self.profile = key, specification, client.profile
            if not preserve_display:
                self.counts.fill(0); self.colour_counts.fill(0); self.colour_sums.fill(0)
                self.total_sources = self.mapped = self.completed = self.cached_display_cursor = 0
                self.completed_fraction = 0.0
            self.version += 1
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO profiles VALUES (?,?,?)", (key, json.dumps(specification), utc()))
            cached = list(db.execute("SELECT * FROM tiles WHERE profile=? AND status='complete' ORDER BY level,pixel", (key,)))
        for row in cached[self.cached_display_cursor:]:
            path = self.data / row["raw_file"]
            if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
                raise CatalogueError("A cached raw result is missing or changed; inspect the inventory.")
            if self.rebuild_cached:
                with self.lock:
                    self.phase, self.message = "running", "Rebuilding map from validated saved partitions…"
                    self.active = {"order": row["level"], "pixel": row["pixel"]}
                if self.pause.wait(0.1) or self.stop.is_set():
                    break
            with self.lock:
                self.apply_metrics(json.loads(row["metrics"]), row["level"])
                self.cached_display_cursor += 1
                self.version += 1
        if self.cached_display_cursor == len(cached):
            self.rebuild_cached = False
        (directory / "provenance.json").write_text(json.dumps({**specification, "cache_id": key,
            "verified_utc": utc(), "note": "Validated public catalogue queries cached for resumption."}, indent=2))
        return directory

    def apply_metrics(self, metric, level):
        p = metric["pixels"]
        if p:
            self.counts[p] += metric["counts"]
            self.colour_counts[p] += metric["colour_counts"]
            self.colour_sums[p] += metric["colour_sums"]
        self.total_sources += metric["sources"]
        self.mapped += metric["mapped"]
        self.completed += 1
        self.completed_fraction += 1 / (12 * 4 ** level)

    def tasks(self):
        with self.db() as db:
            states = {(r["level"], r["pixel"]): r["status"] for r in db.execute(
                "SELECT level,pixel,status FROM tiles WHERE profile=?", (self.key,))}
        def expand(level, pixel):
            state = states.get((level, pixel))
            if state == "split":
                for child in range(4):
                    yield from expand(level + 1, pixel * 4 + child)
            elif state != "complete":
                yield level, pixel
        order = self.config["order"]
        for pixel in np.random.default_rng(20261123).permutation(12 * 4 ** order):
            yield from expand(order, int(pixel))

    def scan(self):
        while not self.stop.is_set() and not self.pause.is_set():
            started = time.monotonic()
            self.scan_once()
            with self.lock:
                if self.phase != "waiting":
                    return
            delay = max(0, ARCHIVE_POLL_SECONDS - (time.monotonic() - started))
            if self.pause.wait(delay) or self.stop.is_set():
                break
        with self.lock:
            self.phase, self.active = "paused", None
            self.message = "Scan paused. Resume will check the archive."

    def scan_once(self):
        client = None
        try:
            client = TapClient(self.config["profile"])
            client.cancelled = lambda: self.pause.is_set() or self.stop.is_set()
            try:
                client.connect()
            except CatalogueError:
                raise ArchiveUnavailable("Waiting for the archive") from None
            directory = self.load_cache(client)
            with self.lock:
                self.phase = "running"
                self.message = "One catalogue query at a time."
            todo = deque(self.tasks())
            while todo and not self.stop.is_set() and not self.pause.is_set():
                level, pixel = todo.popleft()
                query = tile_query(client.profile["table"], level, pixel, self.config["magnitude"])
                raw = directory / "raw" / f"{level}_{pixel}.vot"
                with self.lock:
                    self.active = {"order": level, "pixel": pixel}
                with self.db() as db:
                    db.execute("INSERT OR REPLACE INTO tiles(profile,level,pixel,status,adql,started,raw_file) VALUES (?,?,?,?,?,?,?)",
                        (self.key, level, pixel, "running", query, utc(), str(raw.relative_to(self.data))))
                error = None
                for attempt in range(3):
                    event_recorded = False
                    try:
                        started = time.monotonic()
                        table, overflow = client.query(query, raw)
                        with self.lock:
                            self.events.append({"time": time.time(), "rows": len(table), "ok": True})
                            event_recorded = True
                        if overflow or len(table) > MAX_ROWS:
                            if level >= 10:
                                raise CatalogueError("Tile remains too dense; result is not marked complete.")
                            with self.db() as db:
                                db.execute("UPDATE tiles SET status='split',completed=?,rows=? WHERE profile=? AND level=? AND pixel=?",
                                           (utc(), len(table), self.key, level, pixel))
                            for child in reversed(range(4)):
                                todo.appendleft((level + 1, pixel * 4 + child))
                            break
                        metric = accumulate(table, level, pixel, self.config["magnitude"])
                        checksum = hashlib.sha256(raw.read_bytes()).hexdigest()
                        with self.db() as db:
                            db.execute("UPDATE tiles SET status='complete',completed=?,sha256=?,rows=?,metrics=?,error=NULL WHERE profile=? AND level=? AND pixel=?",
                                (utc(), checksum, len(table), json.dumps(metric), self.key, level, pixel))
                        with self.lock:
                            self.apply_metrics(metric, level)
                            self.version += 1
                            self.message = f"Last tile: {len(table):,} sources in {time.monotonic() - started:.2f} s."
                        break
                    except (JobPending, SubmissionUncertain, ArchiveUnavailable):
                        raise
                    except Exception as exc:


                        error = str(exc) if isinstance(exc, CatalogueError) else f"Catalogue request failed ({type(exc).__name__})."
                        with self.lock:
                            if not event_recorded:
                                self.events.append({"time": time.time(), "rows": None, "ok": False})
                            self.message = error + f" Retry {attempt + 1}/3."
                        if attempt == 2 or self.pause.is_set() or self.stop.wait(2 ** (attempt + 1)):
                            with self.db() as db:
                                db.execute("UPDATE tiles SET status='failed',error=? WHERE profile=? AND level=? AND pixel=?",
                                           (error, self.key, level, pixel))
                            raise CatalogueError(error)
                if self.pause.is_set():
                    break
            with self.lock:
                self.active = None
                self.phase = "complete" if not todo and self.completed_fraction >= 1 - 1e-10 else "paused"
                self.message = "All partitions validated; map complete." if self.phase == "complete" else "Paused. Resume reuses validated results."
        except ArchiveUnavailable:
            with self.lock:
                self.phase, self.active, self.message = "waiting", None, "Waiting for the archive"
        except JobPending as exc:
            with self.lock:
                paused = self.pause.is_set() or self.stop.is_set()
                self.phase, self.active = "paused" if paused else "waiting", None
                self.message = str(exc) if paused else "Waiting for the archive"
        except Exception as exc:
            with self.lock:
                self.phase = "error"
                self.message = str(exc) if isinstance(exc, CatalogueError) else f"Scan stopped ({type(exc).__name__}); validated tiles are retained."
                self.active = None
        finally:
            if client is not None:
                client.close()

    def local_monitor(self):
        end = math.floor(time.time() * 2) / 2
        start = end - 120
        bins = [{"end_ms": round((start + (i + 1) * 0.5) * 1000), "count": 0,
                 "rows_returned": 0, "queries_with_rows": 0, "queries_missing_rows": 0} for i in range(240)]
        for event in self.events:
            if start <= event["time"] < end:
                row = bins[min(239, int((event["time"] - start) * 2))]
                row["count"] += 1
                if event["rows"] is not None:
                    row["rows_returned"] += event["rows"]
                    row["queries_with_rows"] += 1
                else:
                    row["queries_missing_rows"] += 1
        if self.phase == "waiting" and not any(row["count"] for row in bins):
            return {"available": False, "rows": [], "scope": "build",
                    "message": "Waiting for the archive", "empty_message": "Waiting for the archive"}
        message = "This build’s TAP responses"
        return {"available": True, "message": message,
                "rows": bins, "scope": "build", "fetched_at_utc": utc()}

    def flush_statistics(self):
        with self.lock:
            generation = self.archive.clear()
            self.events.clear()
            self.archive_wake.set()
        return {"ok": True, "stats_generation": generation,
                "message": "Statistics cache cleared. Fetching fresh measurements; saved map retained."}

    def monitor_archive(self):
        client = None
        monitor = None
        monitor_generation = None
        while not self.stop.is_set():
            started = time.monotonic()
            with self.lock:
                schema = self.archive.next_schema("gaiadr4")
                generation = self.archive.generation
            try:
                if client is None:
                    client = StatisticsClient("https://esdcstats.esac.esa.int/kibana/s/map")
                    client.guest_login()
                    monitor = None
                if monitor is None or monitor_generation != generation:
                    monitor = ArchiveMonitor(client)
                    monitor_generation = generation
                data = monitor.snapshot(schema)
                with self.lock:
                    self.archive.publish(data, generation)
            except Exception as exc:
                detail = str(exc) if isinstance(exc, MonitorError) else "Statistics request failed."
                with self.lock:
                    self.archive.failure(schema, detail, generation)
                if client is not None:
                    client.close(); client = None
            with self.lock:
                if generation != self.archive.generation:
                    continue
            delay = max(0, ARCHIVE_POLL_SECONDS - (time.monotonic() - started))
            self.archive_wake.wait(delay)
            self.archive_wake.clear()
        if client is not None:
            client.close()

    def state(self, scope):
        with self.lock:
            requested = PROFILES[self.config["profile"]]
            matches = self.profile and all(self.profile.get(k) == requested[k] for k in ("tap", "table"))
            previous_map = bool(self.total_sources and self.profile and not matches)
            if scope == "build":
                monitor = self.local_monitor()
            else:
                schema = {"release": "gaiadr4", "dr3": "gaiadr3"}.get(scope)
                monitor = self.archive.request(schema)
                if scope == "compare":
                    monitor["compare"] = True
            return {"now_ms": round(time.time() * 1000), "stats_generation": self.archive.generation,
                    "archive_poll_seconds": ARCHIVE_POLL_SECONDS,
                    "phase": ("switching" if self.switching else "restarting") if self.restarting else self.phase,
                    "message": (("Finishing the current request before switching catalogue…" if self.switching
                                 else "Finishing the current request before restarting the map…") if self.restarting else self.message),
                    "config": self.config, "profile": self.profile, "cache_id": self.key,
                    "requested_catalogue": requested["label"], "previous_map": previous_map,
                    "map_version": self.version, "sources": self.total_sources, "mapped": self.mapped,
                    "completed_queries": self.completed, "completed_fraction": min(1, self.completed_fraction),
                    "active_tile": self.active, "map_nside": MAP_NSIDE, "monitor": monitor,
                    "peak_count": int(self.counts.max()), "colour_sources": int(self.colour_counts.sum())}

    def colors(self):
        with self.lock:
            mean = np.divide(self.colour_sums, self.colour_counts,
                             out=np.full(len(self.counts), np.nan), where=self.colour_counts > 0)
            rgb = rgb_map(self.counts, mean, max(1, int(self.counts.max())), contrast=3)
            rgba = np.column_stack((np.round(rgb * 255).astype(np.uint8),
                                    np.where(self.counts > 0, 255, 0).astype(np.uint8)))
            return rgba.tobytes()

    def close(self):
        self.stop.set(); self.pause.set()
        self.archive_wake.set()
        if self.worker is not None:
            self.worker.join(timeout=40)
        self.archive_thread.join(timeout=12)
        self.process_lock.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "GaiaLiveSky/1.0"

    def log_message(self, *_):
        pass

    def send(self, content, kind="application/json", status=200):
        if not isinstance(content, bytes):
            content = json.dumps(content, allow_nan=False).encode()
        compress = len(content) > 2000 and "gzip" in self.headers.get("Accept-Encoding", "")
        if compress:
            content = gzip.compress(content, compresslevel=2)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if compress:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.headers.get("Host") not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}:
            return self.send({"error": "Use the local server address."}, status=403)
        parsed = urlsplit(self.path)
        if parsed.path == "/api/state":
            scope = parse_qs(parsed.query).get("scope", ["release"])[0]
            return self.send(self.server.app.state(scope))
        if parsed.path == "/api/map-lookup":
            return self.send(self.server.app.lookup, "application/octet-stream")
        if parsed.path == "/api/map-colors":
            return self.send(self.server.app.colors(), "application/octet-stream")
        if parsed.path == "/api/provenance":
            return self.send(self.server.app.specification or {})
        allowed = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css", "/gaia-logo.png": "gaia-logo.png"}
        if parsed.path not in allowed:
            return self.send({"error": "Not found"}, status=404)
        file = HERE / "static" / allowed[parsed.path]
        kind = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".png": "image/png"}[file.suffix]
        self.send(file.read_bytes(), kind)

    def do_POST(self):
        expected = {f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}"}
        if (self.headers.get("Host") not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
                or self.headers.get("Origin") not in expected
                or not self.headers.get("Content-Type", "").startswith("application/json")):
            return self.send({"error": "Use the local page to control the scan."}, status=403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4096:
                raise ValueError("Invalid request size")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Expected JSON object")
            if self.path == "/api/stats/flush":
                return self.send(self.server.app.flush_statistics())
            if self.path == "/api/start":
                return self.send(self.server.app.start(body))
            if self.path == "/api/switch":
                return self.send(self.server.app.switch(body))
            if self.path == "/api/restart":
                return self.send(self.server.app.restart(body))
            if self.path == "/api/pause":
                return self.send(self.server.app.pause_scan())
            self.send({"error": "Not found"}, status=404)
        except (ValueError, TypeError, KeyError):
            self.send({"error": "Invalid scan settings."}, status=400)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8876)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".cache" / "gaia-live-sky")
    parser.add_argument("--catalogue", choices=sorted(PROFILES), default="public")
    args = parser.parse_args()
    app = Application(args.data_dir)
    app.config["profile"] = args.catalogue
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
        server.daemon_threads = True
        server.app = app
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Gaia live galaxy: {url}", flush=True)
        print("One catalogue worker. Press Ctrl+C to stop.", flush=True)
        if not args.no_open:
            webbrowser.open(url)
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    finally:
        app.close()


if __name__ == "__main__":
    main()
