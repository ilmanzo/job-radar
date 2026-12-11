"""Tests for the Workday source: pagination and posting dates."""

import datetime
import unittest
from unittest.mock import patch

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
    def _fetch(self, pages):
        target = CompanyTarget(id="acme", name="Acme", ats="workday", board="acme")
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
