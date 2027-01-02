"""Tests for the Workday source: pagination and posting dates."""

import contextlib
import datetime
import io
import unittest
from unittest.mock import patch

from radar.http import FetchError
from radar.models import CompanyTarget, RawJob
from radar.sources.workday import WorkdaySource, parse_posted


def _page(offset, total, count, posted_on=None):
    postings = [
        {"title": f"Job {offset + i}", "locationsText": "Helsinki", "externalPath": f"/job/Helsinki/Job_{offset + i}",
         **({"postedOn": posted_on} if posted_on else {})}
        for i in range(count)
    ]
    return {"total": total, "jobPostings": postings}


class TestWorkdaySource(unittest.TestCase):
    def _fetch(self, pages, extra=None):
        target = CompanyTarget(id="acme", name="Acme", ats="workday", board="acme", extra=extra or {})
        with patch("radar.sources.workday.http_get_json", side_effect=pages) as mock_get:
            jobs = WorkdaySource().fetch(target)
        return jobs, mock_get

    def test_total_only_reported_on_first_page(self):
        # Workday returns the real total on page one and 0 on later pages.
        jobs, mock_get = self._fetch([_page(0, 50, 20), _page(20, 0, 20), _page(40, 0, 10)])
        self.assertEqual(len(jobs), 50)
        self.assertEqual(mock_get.call_count, 3)
        self.assertEqual(jobs[-1].id, "wd_acme_49")

    def test_listing_posted_on_becomes_posted_date(self):
        jobs, _ = self._fetch([_page(0, 1, 1, posted_on="Posted 2 Days Ago")])
        self.assertRegex(jobs[0].posted_date, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_listing_without_posted_on_has_no_date(self):
        jobs, _ = self._fetch([_page(0, 1, 1)])
        self.assertIsNone(jobs[0].posted_date)

    def test_max_jobs_caps_pages(self):
        pages = [_page(0, 500, 20), _page(20, 0, 20), _page(40, 0, 20)]
        jobs, mock_get = self._fetch(pages, extra={"max_jobs": 40})
        self.assertEqual(len(jobs), 40)
        self.assertEqual(mock_get.call_count, 2)

    def test_max_jobs_is_rounded_up_to_whole_pages(self):
        pages = [_page(0, 500, 20), _page(20, 0, 20), _page(40, 0, 20)]
        jobs, mock_get = self._fetch(pages, extra={"max_jobs": 30})
        self.assertEqual(len(jobs), 40)
        self.assertEqual(mock_get.call_count, 2)

    def test_invalid_numeric_options_use_defaults(self):
        for bad in ("nan", float("inf"), True, "x", None, 0, -5):
            pages = [_page(0, 25, 20), _page(20, 0, 5)]
            jobs, mock_get = self._fetch(pages, extra={"max_jobs": bad})
            self.assertEqual(len(jobs), 25, bad)
            self.assertEqual(mock_get.call_count, 2, bad)

    def _two_postings(self):
        return {"total": 2, "jobPostings": [
            {"title": "Learning Specialist", "locationsText": "Helsinki",
             "externalPath": "/job/Helsinki/Learning_Specialist_R1", "postedOn": "Posted Today"},
            {"title": "HR Specialist", "locationsText": "Tampere",
             "externalPath": "/job/Tampere/HR_Specialist_R2", "postedOn": "Posted Today"}]}

    def test_listing_posted_on_is_used_without_details(self):
        jobs, mock_get = self._fetch([self._two_postings()])
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(jobs[0].content, "")
        self.assertRegex(jobs[0].posted_date, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_fetch_details(self):
        detail = {"jobPostingInfo": {"jobDescription": "<p>Design <b>learning</b> experiences.</p>",
                                     "timeType": "Full time", "posted": True,
                                     "startDate": "2026-11-10"}}
        jobs, mock_get = self._fetch([self._two_postings(), detail, detail],
                                     extra={"fetch_details": True, "detail_delay": 0})
        self.assertEqual(mock_get.call_count, 3)
        self.assertTrue(mock_get.call_args_list[1][0][0].endswith("/wday/cxs/acme/jobs/job/Helsinki/Learning_Specialist_R1"))
        self.assertEqual(jobs[0].content, "Full time\nDesign learning experiences.")
        self.assertEqual(jobs[0].posted_date, "2026-11-10 00:00:00")

    def test_max_details_caps_detail_requests(self):
        detail = {"jobPostingInfo": {"jobDescription": "Text", "timeType": "Full time"}}
        jobs, mock_get = self._fetch([self._two_postings(), detail],
                                     extra={"fetch_details": True, "max_details": 1, "detail_delay": 0})
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(jobs[0].content, "Full time\nText")
        self.assertEqual(jobs[1].content, "")

    def test_failed_detail_keeps_listing_job(self):
        jobs, _ = self._fetch([self._two_postings(), FetchError("boom"), FetchError("boom")],
                              extra={"fetch_details": True, "detail_delay": 0})
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[0].content, "")
        self.assertIsNotNone(jobs[0].posted_date)

    def test_malformed_detail_shapes_keep_listing_job(self):
        for bad in (None, [], {"jobPostingInfo": []}, {"jobPostingInfo": None}):
            jobs, mock_get = self._fetch([self._two_postings(), bad, bad],
                                         extra={"fetch_details": True, "detail_delay": 0})
            self.assertEqual(len(jobs), 2, bad)
            self.assertEqual(jobs[0].content, "", bad)
            self.assertIsNotNone(jobs[0].posted_date, bad)

    def test_invalid_detail_options_do_not_crash(self):
        detail = {"jobPostingInfo": {"jobDescription": "Text", "timeType": "Full time"}}
        with patch("radar.sources.workday.time.sleep") as sleep:
            jobs, mock_get = self._fetch(
                [self._two_postings(), detail, detail],
                extra={"fetch_details": True, "detail_delay": -5, "max_details": "nan"})
        self.assertEqual(mock_get.call_count, 3)  # nan falls back to the default of 40
        sleep.assert_not_called()  # a negative delay is clamped to 0

    def test_zero_max_details_fetches_no_details(self):
        jobs, mock_get = self._fetch([self._two_postings()],
                                     extra={"fetch_details": True, "max_details": 0, "detail_delay": 0})
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(jobs[0].content, "")

    def test_negative_max_details_uses_default(self):
        detail = {"jobPostingInfo": {"jobDescription": "Text", "timeType": "Full time"}}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            jobs, mock_get = self._fetch([self._two_postings(), detail, detail],
                                         extra={"fetch_details": True, "max_details": -3, "detail_delay": 0})
        self.assertEqual(mock_get.call_count, 3)
        self.assertIn("max_details", err.getvalue())

    def test_detail_url_quotes_spaces_in_the_path(self):
        listing = {"total": 1, "jobPostings": [{"title": "SRE", "locationsText": "New York",
                                                "externalPath": "/job/New York/SRE_1"}]}
        detail = {"jobPostingInfo": {"jobDescription": "Text"}}
        jobs, mock_get = self._fetch([listing, detail], extra={"fetch_details": True, "detail_delay": 0})
        self.assertTrue(mock_get.call_args_list[1][0][0].endswith("/job/New%20York/SRE_1"))
        self.assertEqual(jobs[0].content, "Text")

    def test_non_string_description_keeps_the_job(self):
        for bad in ([], 123, {"a": 1}, None):
            detail = {"jobPostingInfo": {"jobDescription": bad, "timeType": "Full time"}}
            jobs, _ = self._fetch([self._two_postings(), detail, detail],
                                  extra={"fetch_details": True, "detail_delay": 0})
            self.assertEqual(len(jobs), 2, bad)
            self.assertEqual(jobs[0].content, "Full time", bad)

    def test_malformed_listing_raises_fetch_error(self):
        for bad in (None, [], {"jobPostings": None}, {"jobPostings": "x"}):
            with self.assertRaises(FetchError, msg=bad):
                self._fetch([bad])

    def test_non_dict_and_untitled_postings_are_skipped(self):
        listing = {"total": 4, "jobPostings": [
            None, "x", {"title": 5, "externalPath": "/job/A/B_1"},
            {"title": "Ok", "externalPath": "/job/A/Ok_2", "locationsText": "Helsinki"}]}
        jobs, _ = self._fetch([listing])
        self.assertEqual([j.title for j in jobs], ["Ok"])

    def test_non_integer_total_does_not_crash(self):
        first = dict(_page(0, 0, 20), total="many")
        jobs, mock_get = self._fetch([first, _page(20, 0, 0)])
        self.assertEqual(len(jobs), 20)

    def test_posted_on_parsing(self):
        now = datetime.datetime(2026, 11, 12, 12, 0, 0)
        self.assertEqual(parse_posted("Posted Today", now), "2026-11-12 12:00:00")
        self.assertEqual(parse_posted("Posted Yesterday", now), "2026-11-11 12:00:00")
        self.assertEqual(parse_posted("Posted 5 Days Ago", now), "2026-11-07 12:00:00")
        self.assertIsNone(parse_posted("Posted 30+ Days Ago", now))  # lower bound only: no exact date
        self.assertIsNone(parse_posted("Posted 100+ Days Ago", now))
        self.assertEqual(parse_posted("2026-10-01"), "2026-10-01 00:00:00")
        self.assertIsNone(parse_posted("nonsense"))
        self.assertIsNone(parse_posted(None))

    def test_parse_posted_uses_utc(self):
        before = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        got = parse_posted("Posted Today")
        after = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        self.assertIn(got, {before, after})  # UTC, not local time; tolerate a second rollover

    def test_thirty_plus_keeps_ageing_from_first_seen(self):
        # "Posted 30+ Days Ago" has no exact date: the freshness stage must use
        # the stored first_seen so the job keeps ageing and eventually goes stale.
        from radar.models import Job, PipelineContext
        from radar.pipeline.freshness import FreshnessStage

        job = Job(id="j", company_id="acme", title="Job 0", location="Helsinki", url="")
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=80)).strftime("%Y-%m-%d %H:%M:%S")
        for posted, expected in ((None, -30), (parse_posted("Posted 30+ Days Ago"), -30)):
            raw = RawJob(id="j", company_id="acme", title="Job 0", location="Helsinki", url="", posted_date=posted)
            ctx = PipelineContext(target=CompanyTarget(id="acme", name="Acme", ats="workday"), first_seen=old)
            res = FreshnessStage().process(raw, job, ctx)
            self.assertEqual(res.score_delta, expected)
            self.assertIn("age:stale(>75d)", res.tags)


if __name__ == "__main__":
    unittest.main()
