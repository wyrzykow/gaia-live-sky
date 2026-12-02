import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from gaia_live_sky.tap_jobs import (JobPending, SubmissionUncertain, fetch_job,
                                    archive_url)
from gaia_live_sky.catalogue import CatalogueError


TAP = "https://example.org/tap"
JOB = TAP + "/async/job-1"
QUERY = "SELECT TOP 1 source_id FROM gaiadr3.gaia_source"
RESULTS = f'''<results xmlns:xlink="http://www.w3.org/1999/xlink">
  <result id="result" xlink:href="{JOB}/results/result"/></results>'''.encode()
PAYLOAD = b'''<VOTABLE version="1.3"><RESOURCE type="results">
  <INFO name="QUERY_STATUS" value="OK"/><TABLE><FIELD name="source_id" datatype="long"/>
  <DATA><TABLEDATA><TR><TD>9007199254740993</TD></TR></TABLEDATA></DATA></TABLE>
  </RESOURCE></VOTABLE>'''


class TapJobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.raw = Path(temp.name) / "tile.vot"
        self.record = self.raw.with_suffix(".job.json")
        self.session = Mock()
        self.session.post.return_value = Mock(status_code=303, headers={"Location": JOB})

    def completed_responses(self):
        return [Mock(text="COMPLETED"), Mock(content=RESULTS), Mock(content=PAYLOAD)]

    def test_job_saved_before_polling_and_exact_votable_cached(self):
        responses = iter([Mock(text="QUEUED"), Mock(text="EXECUTING"), *self.completed_responses()])
        def get(url, **kwargs):
            self.assertEqual(json.loads(self.record.read_text())["job_url"], JOB)
            return next(responses)
        self.session.get.side_effect = get
        with patch("gaia_live_sky.tap_jobs.time.sleep"):
            table, overflow = fetch_job(self.session, TAP, QUERY, self.raw)
        self.assertFalse(overflow)
        self.assertEqual(int(table["source_id"][0]), 9007199254740993)
        self.assertEqual(self.raw.read_bytes(), PAYLOAD)
        self.session.post.assert_called_once()
        saved = json.loads(self.record.read_text())
        self.assertEqual(saved["phase"], "COMPLETED")
        self.assertIn("downloaded_utc", saved)

    def test_pause_and_resume_poll_same_job_without_resubmitting(self):
        self.session.get.return_value = Mock(text="QUEUED")
        cancelled = Mock(side_effect=[False, False, True])
        with patch("gaia_live_sky.tap_jobs.time.sleep"), self.assertRaises(JobPending):
            fetch_job(self.session, TAP, QUERY, self.raw, cancelled)
        self.session.get.side_effect = self.completed_responses()
        fetch_job(self.session, TAP, QUERY, self.raw)
        self.session.post.assert_called_once()
        self.assertTrue(self.raw.exists())

    def test_archive_with_multiple_output_formats_selects_votable(self):
        formats = f'''<results xmlns:xlink="http://www.w3.org/1999/xlink">
          <result id="result" xlink:href="{JOB}/results/result"/>
          <result id="csv" xlink:href="{JOB}/results/csv"/>
          <result id="votable" xlink:href="{JOB}/results/votable"/>
          </results>'''.encode()
        self.session.get.side_effect = [Mock(text="COMPLETED"), Mock(content=formats), Mock(content=PAYLOAD)]
        fetch_job(self.session, TAP, QUERY, self.raw)
        self.assertEqual(self.session.get.call_args.args[0], JOB + "/results/votable")

    def test_unknown_submission_outcome_blocks_duplicate_post(self):
        self.session.post.side_effect = requests.Timeout()
        for _ in range(2):
            with self.assertRaises(SubmissionUncertain):
                fetch_job(self.session, TAP, QUERY, self.raw)
        self.session.post.assert_called_once()
        self.assertTrue(json.loads(self.record.read_text())["submission_pending"])

    def test_status_or_download_interruption_reuses_saved_job(self):
        self.session.get.side_effect = requests.Timeout()
        with self.assertRaises(JobPending):
            fetch_job(self.session, TAP, QUERY, self.raw)
        self.session.get.side_effect = [Mock(text="COMPLETED"), Mock(content=RESULTS), requests.Timeout()]
        with self.assertRaises(JobPending):
            fetch_job(self.session, TAP, QUERY, self.raw)
        self.session.get.side_effect = self.completed_responses()
        fetch_job(self.session, TAP, QUERY, self.raw)
        self.session.post.assert_called_once()

    def test_unrelated_jobs_and_insecure_locations_are_rejected(self):
        self.session.get.side_effect = self.completed_responses()
        fetch_job(self.session, TAP, QUERY, self.raw)
        with self.assertRaises(CatalogueError):
            fetch_job(self.session, TAP, QUERY + " WHERE source_id=1", self.raw)
        for location in ["http://example.org/tap/async/1", "https://other.org/tap/async/1",
                         TAP + "/async/", TAP + "/async/1/results"]:
            with self.subTest(location=location), self.assertRaises(CatalogueError):
                archive_url(TAP, location, job=True)

    def test_paired_query_requests_enough_rows_from_the_archive(self):
        self.session.get.side_effect = self.completed_responses()
        fetch_job(self.session, TAP, QUERY, self.raw, max_rows=40000)
        self.assertEqual(self.session.post.call_args.kwargs["data"]["MAXREC"], 40001)

    def test_queue_rejection_has_safe_retry_and_no_ambiguous_submission(self):
        from gaia_live_sky.catalogue import ArchiveBusy
        self.session.post.return_value = Mock(status_code=429, headers={"Retry-After": "12"}, text="anonymous queue (50)")
        with self.assertRaises(ArchiveBusy) as error:
            fetch_job(self.session, TAP, QUERY, self.raw)
        self.assertEqual(error.exception.retry_after, 12)
        record = json.loads(self.record.read_text())
        self.assertFalse(record["submission_pending"])
        self.assertNotIn("job_url", record)
        self.session.post.return_value = Mock(status_code=303, headers={"Location": JOB})
        self.session.get.side_effect = self.completed_responses()
        fetch_job(self.session, TAP, QUERY, self.raw)
        self.assertEqual(self.session.post.call_count, 2)

    def test_busy_phase_read_resumes_same_saved_job(self):
        from gaia_live_sky.catalogue import ArchiveBusy
        self.session.get.return_value = Mock(status_code=429, headers={"Retry-After": "5"}, text="queue full")
        with self.assertRaises(ArchiveBusy):
            fetch_job(self.session, TAP, QUERY, self.raw)
        self.session.get.side_effect = self.completed_responses()
        fetch_job(self.session, TAP, QUERY, self.raw)
        self.session.post.assert_called_once()

    def test_esa_duplicated_result_path_is_normalized_without_resubmitting(self):
        duplicated = f'<results><result id="result" href="{JOB}/results/results/result"/></results>'.encode()
        self.session.get.side_effect = [Mock(text="COMPLETED"), Mock(content=duplicated), Mock(content=PAYLOAD)]
        table, _ = fetch_job(self.session, TAP, QUERY, self.raw)
        self.assertEqual(len(table), 1)
        self.assertEqual(self.session.get.call_args.args[0], JOB + "/results/result")
        self.assertEqual(json.loads(self.record.read_text())["result_url"], JOB + "/results/result")
        self.session.post.assert_called_once()

    def test_result_link_to_another_job_is_rejected(self):
        from gaia_live_sky.catalogue import CatalogueError
        wrong = f'<results><result id="result" href="{TAP}/async/other-job/results/result"/></results>'.encode()
        self.session.get.side_effect = [Mock(text="COMPLETED"), Mock(content=wrong)]
        with self.assertRaises(CatalogueError):
            fetch_job(self.session, TAP, QUERY, self.raw)
        self.assertFalse(self.raw.exists())
