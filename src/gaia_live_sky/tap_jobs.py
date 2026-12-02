"""Sequential UWS jobs, saved before polling so interrupted reads can resume."""
from datetime import datetime, timezone
import hashlib
import json
import re
import time
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

import requests

from .catalogue import CatalogueError, ArchiveUnavailable, ArchiveBusy, check_rate_limit, MAX_ROWS, parse_votable


class JobPending(CatalogueError):
    pass


class SubmissionUncertain(CatalogueError):
    pass


def save_record(path, record):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
    temporary.replace(path)


def archive_url(tap, value, job=False):
    url = urljoin(tap + "/async/", value)
    base, target = urlsplit(tap), urlsplit(url)
    prefix = base.path.rstrip("/") + "/async/"
    if (target.scheme != "https" or target.netloc != base.netloc
            or not target.path.startswith(prefix) or target.username or target.password
            or target.fragment or (job and (not target.path[len(prefix):].strip("/")
                                           or "/" in target.path[len(prefix):].strip("/") or target.query))):
        raise CatalogueError("Archive returned an unexpected job or result URL.")
    return url.rstrip("/")


def fetch_job(session, tap, query, raw_path, cancelled=lambda: False, max_wait=600, max_rows=MAX_ROWS):
    if cancelled():
        raise JobPending("Catalogue read paused before submission. Resume continues the scan.")
    record_path = raw_path.with_suffix(".job.json")
    digest = hashlib.sha256(query.encode()).hexdigest()
    record = json.loads(record_path.read_text(encoding="utf-8")) if record_path.exists() else {}
    if record and (record.get("tap") != tap or record.get("query_sha256") != digest):
        raise CatalogueError("Saved TAP job belongs to a different query or archive.")
    if record.get("submission_pending") and not record.get("job_url"):
        raise SubmissionUncertain("A previous submission has an unknown outcome. Inspect its saved .job.json record before retrying.")
    if not record.get("job_url") or record.get("phase") in {"ERROR", "ABORTED"}:
        history = record.get("previous_jobs", [])
        if record.get("job_url"):
            history = [*history, {"job_url": record["job_url"], "phase": record["phase"]}]
        record = {"tap": tap, "query": query, "query_sha256": digest,
                  "submitted_utc": datetime.now(timezone.utc).isoformat(),
                  "submission_pending": True, "previous_jobs": history}
        save_record(record_path, record)
        try:
            response = session.post(tap + "/async", data={"REQUEST": "doQuery", "LANG": "ADQL",
                "FORMAT": "votable", "QUERY": query, "MAXREC": max_rows + 1, "PHASE": "RUN"},
                timeout=(5, 15), allow_redirects=False)
        except requests.RequestException:
            raise SubmissionUncertain("TAP submission timed out; its saved record must be checked before another submission.") from None
        if response.status_code >= 400:
            if response.status_code >= 500:
                raise SubmissionUncertain("TAP submission returned a server error; inspect its saved record before retrying.")
            record["submission_pending"] = False
            record["submission_http_status"] = response.status_code
            save_record(record_path, record)
            check_rate_limit(response)
            if response.status_code in {401, 403, 404}:
                raise ArchiveUnavailable("Waiting for the archive")
            raise CatalogueError(f"TAP job submission returned HTTP {response.status_code}.")
        if response.status_code not in {302, 303} or not response.headers.get("Location"):
            raise SubmissionUncertain("TAP submission returned no job location; inspect its saved record before retrying.")
        record.update(job_url=archive_url(tap, response.headers["Location"], job=True), submission_pending=False)
        save_record(record_path, record)
    job_url = archive_url(tap, record["job_url"], job=True)
    deadline = time.monotonic() + max_wait
    while True:
        if cancelled() or time.monotonic() >= deadline:
            raise JobPending("Catalogue read paused. Resume will poll the saved TAP job before submitting another.")
        try:
            response = session.get(job_url + "/phase", timeout=(5, 10))
            check_rate_limit(response)
            response.raise_for_status()
        except requests.RequestException:
            raise JobPending("TAP job status is temporarily unavailable. Resume will check the saved job.") from None
        phase = response.text.strip().upper()
        record["phase"] = phase
        save_record(record_path, record)
        if phase == "COMPLETED":
            break
        if phase in {"ERROR", "ABORTED"}:
            raise CatalogueError(f"TAP job ended in {phase}; its job URL is saved with the query.")
        if phase not in {"PENDING", "QUEUED", "EXECUTING", "HELD", "SUSPENDED"}:
            raise JobPending("Unexpected TAP job status. Inspect the saved job before resuming.")
        if phase == "PENDING":
            try:
                response = session.post(job_url + "/phase", data={"PHASE": "RUN"}, timeout=(5, 10), allow_redirects=False)
                check_rate_limit(response)
            except requests.RequestException:
                pass
        time.sleep(1)
    try:
        response = session.get(job_url + "/results", timeout=(5, 10))
        check_rate_limit(response)
        response.raise_for_status()
        results = ET.fromstring(response.content)
        nodes = [node for node in results.iter() if node.tag.rsplit("}", 1)[-1] == "result"]
        preferred = next((node for node in nodes if node.get("id") == "votable"), None)
        if preferred is None:
            preferred = next((node for node in nodes if node.get("id") == "result"), None)
        if preferred is None and len(nodes) == 1:
            preferred = nodes[0]
        link = (preferred.get("{http://www.w3.org/1999/xlink}href") or preferred.get("href")) if preferred is not None else None
        if not link:
            raise CatalogueError("TAP job did not return an unambiguous catalogue result.")
        result_url = archive_url(tap, urljoin(job_url + "/results/", link))
        result_id = preferred.get("id", "")
        if re.fullmatch(r"[A-Za-z0-9_.-]+", result_id) and result_url == job_url + "/results/results/" + result_id:
            result_url = job_url + "/results/" + result_id
        if not result_url.startswith(job_url + "/results/"):
            raise CatalogueError("Archive result link belongs to a different job.")
        record["result_url"] = result_url
        response = session.get(result_url, timeout=(5, 60))
        check_rate_limit(response)
        response.raise_for_status()
        payload = response.content
    except (requests.RequestException, ET.ParseError):
        raise JobPending("TAP result download was interrupted. Resume will reuse the completed job.") from None
    table, overflow = parse_votable(payload)
    temporary = raw_path.with_suffix(".vot.tmp")
    temporary.write_bytes(payload)
    temporary.replace(raw_path)
    record["downloaded_utc"] = datetime.now(timezone.utc).isoformat()
    save_record(record_path, record)
    return table, overflow
