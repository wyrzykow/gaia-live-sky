"""Sequential paired HEALPix reads with per-tile validation and cache entries."""
from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib
import json
import re
import time

import numpy as np

from .catalogue import CatalogueError, ArchiveUnavailable, MAX_ROWS, tile_query, tile_bounds
from .tap_jobs import JobPending, SubmissionUncertain


def plan_batches(tasks, size, inventory, data):
    pending = dict.fromkeys(tasks)
    unbatched = {(row["level"], row["pixel"]) for row in inventory if row["status"] == "unbatched"}
    saved = defaultdict(list)
    for row in inventory:
        tile = row["level"], row["pixel"]
        if row["status"] == "running" and tile in pending and row["raw_file"]:
            saved[row["raw_file"]].append(tile)
    forced = {}
    for filename, tiles in saved.items():
        record_path = (data / filename).with_suffix(".job.json")
        if not record_path.exists():
            continue
        record = json.loads(record_path.read_text())
        if record.get("phase") in {"ERROR", "ABORTED"}:
            continue
        if record.get("job_url") or record.get("submission_pending"):
            group = tuple(sorted(tiles))
            name = re.fullmatch(r"(\d+)_(\d+)(?:-(\d+))?\.vot", filename.rsplit("/", 1)[-1])
            if not name:
                raise CatalogueError("Saved TAP job has an unknown tile filename.")
            order, first, last = int(name[1]), int(name[2]), int(name[3] or name[2])
            if last - first not in (0, 1) or group != tuple((order, hp) for hp in range(first, last + 1)):
                raise CatalogueError("Saved TAP job tile membership is incomplete; inspect its record.")
            if len(group) > 2 or (len(group) == 2 and (group[0][0] != group[1][0] or group[0][1] % 2 or group[1][1] != group[0][1] + 1)):
                raise CatalogueError("Saved TAP job has inconsistent tile membership.")
            forced.update(dict.fromkeys(group, group))
    for tile in list(pending):
        if tile not in pending:
            continue
        if tile in forced:
            group = forced[tile]
        else:
            partner = tile[0], tile[1] ^ 1
            paired = size == 2 and partner in pending and partner not in forced and tile not in unbatched and partner not in unbatched
            group = tuple(sorted((tile, partner))) if paired else (tile,)
        for member in group:
            pending.pop(member)
        yield group


def run_tiles(app, client, directory, accumulate):
    with app.db() as db:
        inventory = list(db.execute("SELECT level,pixel,status,raw_file FROM tiles WHERE profile=?", (app.key,)))
    todo = deque(plan_batches(app.tasks(), app.config.get("hps_per_query", 1), inventory, app.data))
    utc = lambda: datetime.now(timezone.utc).isoformat()
    while todo and not app.stop.is_set() and not app.pause.is_set():
        group = todo.popleft()
        level, pixel = group[0]
        count = len(group)
        query = tile_query(client.profile["table"], level, pixel, app.config["magnitude"], count)
        filename = f"{level}_{pixel}" + (f"-{group[-1][1]}" if count == 2 else "") + ".vot"
        raw = directory / "raw" / filename
        with app.lock:
            app.active = {"order": level, "pixel": pixel, "hp_count": count}
        with app.db() as db:
            for order, hp in group:
                db.execute("INSERT OR REPLACE INTO tiles(profile,level,pixel,status,adql,started,raw_file) VALUES (?,?,?,?,?,?,?)",
                           (app.key, order, hp, "running", query, utc(), str(raw.relative_to(app.data))))
        for attempt in range(3):
            event_recorded = False
            try:
                started = time.monotonic()
                if count == 2:
                    table, overflow = client.query(query, raw, max_rows=MAX_ROWS * 2)
                else:
                    table, overflow = client.query(query, raw)
                with app.lock:
                    app.events.append({"time": time.time(), "rows": len(table), "ok": True})
                    event_recorded = True
                if overflow or len(table) > MAX_ROWS * count:
                    if count == 2:
                        with app.db() as db:
                            for order, hp in group:
                                db.execute("UPDATE tiles SET status='unbatched',completed=?,rows=NULL WHERE profile=? AND level=? AND pixel=?",
                                           (utc(), app.key, order, hp))
                        todo.extendleft(reversed([(tile,) for tile in group]))
                    else:
                        if level >= 10:
                            raise CatalogueError("Tile remains too dense; result is not marked complete.")
                        with app.db() as db:
                            db.execute("UPDATE tiles SET status='split',completed=?,rows=? WHERE profile=? AND level=? AND pixel=?",
                                       (utc(), len(table), app.key, level, pixel))
                        children = [(level + 1, pixel * 4 + i) for i in range(4)]
                        todo.extendleft(reversed(list(plan_batches(children, app.config.get("hps_per_query", 1), [], app.data))))
                    break
                results = []
                if count == 1:
                    results.append((level, pixel, table, accumulate(table, level, pixel, app.config["magnitude"])))
                else:
                    ids = np.asarray(table["source_id"])
                    if ids.dtype.kind not in "iu":
                        raise CatalogueError("Source IDs must be exact integers.")
                    selected = 0
                    for order, hp in group:
                        low, high = tile_bounds(order, hp)
                        subset = table[(ids >= low) & (ids < high)]
                        selected += len(subset)
                        results.append((order, hp, subset, accumulate(subset, order, hp, app.config["magnitude"])))
                    if selected != len(table):
                        raise CatalogueError("Source IDs fall outside the requested pair.")
                checksum = hashlib.sha256(raw.read_bytes()).hexdigest()
                for order, hp, subset, metric in results:
                    if len(subset) > MAX_ROWS and order >= 10:
                        raise CatalogueError("Tile remains too dense; result is not marked complete.")
                with app.db() as db:
                    for order, hp, subset, metric in results:
                        status = "split" if len(subset) > MAX_ROWS else "complete"
                        db.execute("UPDATE tiles SET status=?,completed=?,sha256=?,rows=?,metrics=?,error=NULL WHERE profile=? AND level=? AND pixel=?",
                                   (status, utc(), checksum, len(subset), json.dumps(metric) if status == "complete" else None, app.key, order, hp))
                with app.lock:
                    for order, hp, subset, metric in results:
                        if len(subset) <= MAX_ROWS:
                            app.apply_metrics(metric, order)
                        else:
                            children = [(order + 1, hp * 4 + i) for i in range(4)]
                            todo.extendleft(reversed(list(plan_batches(children, app.config.get("hps_per_query", 1), [], app.data))))
                    app.version += 1
                    app.message = f"Last query: {len(table):,} rows across {count} HP in {time.monotonic() - started:.2f} s."
                break
            except (JobPending, SubmissionUncertain, ArchiveUnavailable):
                raise
            except Exception as exc:
                error = str(exc) if isinstance(exc, CatalogueError) else f"Catalogue request failed ({type(exc).__name__})."
                with app.lock:
                    if not event_recorded:
                        app.events.append({"time": time.time(), "rows": None, "ok": False})
                    app.message = error + f" Retry {attempt + 1}/3."
                if attempt == 2 or app.pause.is_set() or app.stop.wait(2 ** (attempt + 1)):
                    with app.db() as db:
                        for order, hp in group:
                            db.execute("UPDATE tiles SET status='failed',error=? WHERE profile=? AND level=? AND pixel=?", (error, app.key, order, hp))
                    raise CatalogueError(error)
    with app.lock:
        app.active = None
        app.phase = "complete" if not todo and app.completed_fraction >= 1 - 1e-10 else "paused"
        app.message = "All partitions validated; map complete." if app.phase == "complete" else "Paused. Resume reuses validated results."
