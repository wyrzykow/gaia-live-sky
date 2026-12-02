"""Fresh live builds: finish saved jobs before removing the selected cache."""
import json
import re
import shutil
import time

import requests

from .catalogue import CatalogueError, PROFILES
from .tap_jobs import archive_url, save_record


def stop_saved_jobs(directory, tap, login=None):
    with requests.Session() as session:
        signed_in = False
        try:
            if login is not None:
                login.sign_in(session, tap)
                signed_in = True
            for path in directory.glob("raw/*.job.json"):
                record = json.loads(path.read_text())
                if record.get("tap") != tap:
                    raise CatalogueError("Saved job belongs to another archive; cache retained.")
                if record.get("submission_pending") and not record.get("job_url"):
                    raise CatalogueError("A saved submission has an unknown outcome. Inspect its job record before restarting.")
                if not record.get("job_url") or record.get("phase") in {"COMPLETED", "ERROR", "ABORTED"}:
                    continue
                url = archive_url(tap, record["job_url"], job=True)
                try:
                    response = session.get(url + "/phase", timeout=(5, 10))
                    if response.status_code in {404, 410}:
                        continue
                    response.raise_for_status()
                    phase = response.text.strip().upper()
                    if phase not in {"COMPLETED", "ERROR", "ABORTED"}:
                        response = session.post(url + "/phase", data={"PHASE": "ABORT"}, timeout=(5, 10), allow_redirects=False)
                        response.raise_for_status()
                        deadline = time.monotonic() + 30
                        while time.monotonic() < deadline:
                            response = session.get(url + "/phase", timeout=(5, 10))
                            response.raise_for_status()
                            phase = response.text.strip().upper()
                            if phase in {"COMPLETED", "ERROR", "ABORTED"}:
                                break
                            time.sleep(1)
                        else:
                            raise CatalogueError("Archive job has not stopped; cache retained. Retry Restart map later.")
                    record["phase"] = phase
                    save_record(path, record)
                except requests.RequestException:
                    raise CatalogueError("Could not confirm the previous job stopped; cache retained. Retry Restart map later.") from None
        finally:
            if signed_in:
                login.sign_out(session, tap)



def reset_live_cache(app, config):
    if config["profile"] not in PROFILES:
        return
    requested = PROFILES[config["profile"]]
    with app.db() as db:
        profiles = list(db.execute("SELECT id,specification FROM profiles"))
    keys = []
    for row in profiles:
        spec = json.loads(row["specification"])
        if (all(spec.get(key) == requested[key] for key in ("tap", "table"))
                and spec.get("magnitude_limit") == config["magnitude"]
                and spec.get("query_order") == config["order"]):
            key = row["id"]
            if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{20}", key):
                raise CatalogueError("Invalid cache directory; inspect the inventory.")
            keys.append(key)
    for key in keys:
        stop_saved_jobs(app.data / key, requested["tap"], app.login if requested["tap"] == "https://gea.esac.esa.int/tap-server/tap" else None)
    for key in keys:
        directory = app.data / key
        if directory.exists():
            shutil.rmtree(directory)
    with app.db() as db:
        for key in keys:
            db.execute("DELETE FROM tiles WHERE profile=?", (key,))
            db.execute("DELETE FROM profiles WHERE id=?", (key,))
