"""Tests for the Workday source: pagination and posting dates."""

import datetime
import unittest
from unittest.mock import patch

from radar.models import CompanyTarget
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
        self.assertEqual(parse_posted("Posted 30+ Days Ago", now), "2026-10-13 12:00:00")
        self.assertEqual(parse_posted("2026-10-01"), "2026-10-01 00:00:00")
        self.assertIsNone(parse_posted("nonsense"))
        self.assertIsNone(parse_posted(None))


if __name__ == "__main__":
    unittest.main()
