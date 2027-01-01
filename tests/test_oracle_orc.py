"""Tests for rich Oracle Recruiting Cloud postings and fetch controls."""

import unittest
from unittest.mock import patch

from radar.models import CompanyTarget
from radar.sources.oracle_orc import OracleOrcSource, parse_oracle_orc


def _target(**extra):
    values = {"url": "https://orc.example", "site_url": "https://jobs.example/site"}
    values.update(extra)
    return CompanyTarget(id="acme", name="Acme", ats="oracle_orc", board="CX_1", extra=values)


class TestOracleRichFields(unittest.TestCase):
    def test_additional_locations_and_descriptions(self):
        data = {"items": [{"requisitionList": [{
            "Id": "42",
            "Title": "Platform Engineer",
            "PostedDate": "2026-12-30",
            "PrimaryLocation": "Helsinki, Finland",
            "workLocation": [{"TownOrCity": "Espoo", "Country": "Finland"}],
            "secondaryLocations": [{"Name": "Berlin, Germany"}],
            "otherWorkLocations": [{"LocationName": "Stockholm, Sweden"}],
            "WorkplaceType": "Hybrid",
            "JobFamily": "Information Technology",
            "JobFunction": "Engineering",
            "Organization": "Platforms",
            "ShortDescriptionStr": "<p>Build <strong>Linux</strong> platforms.</p>",
            "ExternalResponsibilitiesStr": "<p>Own reliability.</p>",
            "ExternalQualificationsStr": "<p>Kernel experience.</p>",
        }]}]}
        job = parse_oracle_orc(data, "https://jobs.example/site", _target())[0]
        self.assertEqual(job.location, "Helsinki, Finland (Hybrid)")
        self.assertIn("Other locations: Espoo, Finland; Berlin, Germany; Stockholm, Sweden", job.content)
        self.assertIn("JobFamily: Information Technology", job.content)
        self.assertIn("JobFunction: Engineering", job.content)
        self.assertIn("Organization: Platforms", job.content)
        self.assertIn("Build Linux platforms.", job.content)
        self.assertIn("Own reliability.", job.content)
        self.assertIn("Kernel experience.", job.content)
        self.assertEqual(job.posted_date, "2026-12-30 00:00:00")

    def test_location_deduplicates_primary_and_work_location(self):
        data = {"items": [{"requisitionList": [{
            "Id": "43", "Title": "Engineer", "PrimaryLocation": "Berlin, Germany",
            "workLocation": [{"TownOrCity": "Berlin", "Country": "Germany"}],
        }]}]}
        job = parse_oracle_orc(data, "https://jobs.example", _target())[0]
        self.assertEqual(job.location, "Berlin, Germany")
        self.assertNotIn("Other locations", job.content)

    def test_secondary_location_does_not_change_location_verdict(self):
        from radar.models import Job, PipelineContext, RawJob
        from radar.pipeline.location import LocationStage

        data = {"items": [{"requisitionList": [{
            "Id": "44", "Title": "Engineer", "PrimaryLocation": "Amsterdam, Netherlands",
            "secondaryLocations": [{"Name": "Austin, United States"}],
        }]}]}
        parsed = parse_oracle_orc(data, "https://jobs.example", _target())[0]
        self.assertEqual(parsed.location, "Amsterdam, Netherlands")
        cfg = {"home_country": "Germany", "allowed_countries": ["Germany"], "remote_only": False, "city": ""}
        target = _target(allow_foreign_onsite=True)
        raw = RawJob(id=parsed.id, company_id="acme", title=parsed.title, location=parsed.location, url="")
        job = Job(id=parsed.id, company_id="acme", title=parsed.title, location=parsed.location, url="")
        with patch("radar.pipeline.location.get_location_config", return_value=cfg):
            result = LocationStage().process(raw, job, PipelineContext(target=target))
        self.assertTrue(result.should_continue)

    def test_malformed_shapes_are_skipped_by_parser(self):
        target = _target()
        for data in (None, [], {"items": None}, {"items": [None]}, {"items": [{"requisitionList": None}]},
                     {"items": [{"requisitionList": [None, "x", 3]}]}):
            self.assertEqual(parse_oracle_orc(data, "https://jobs.example", target), [], data)


class TestOracleFetchControls(unittest.TestCase):
    def test_page_size_cap_keyword_sort_and_max_jobs(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            number = len(calls)
            start = 0 if number == 1 else 2
            reqs = [{
                "Id": str(i), "Title": f"Role {i}", "PostedDate": "2026-12-30",
                "secondaryLocations": [{"Name": "Berlin, Germany"}],
            } for i in range(start, min(start + 2, 4))]
            return {"items": [{"TotalJobsCount": 4, "requisitionList": reqs}]}

        target = _target(page_size=2, max_jobs=3, keyword="linux kernel", sort_by="POSTING_DATES_DESC")
        with patch("radar.sources.oracle_orc.http_get_json", side_effect=fake_get), \
                patch("radar.sources.oracle_orc.time.sleep"):
            jobs = OracleOrcSource().fetch(target)

        self.assertEqual(len(calls), 2)
        self.assertIn("limit=2,offset=0", calls[0])
        self.assertIn("limit=2,offset=2", calls[1])
        self.assertIn("keyword=linux%20kernel", calls[0])
        self.assertIn("sortBy=POSTING_DATES_DESC", calls[0])
        self.assertIn("requisitionList.secondaryLocations", calls[0])
        self.assertEqual([j.id for j in jobs], ["orc_acme_0", "orc_acme_1", "orc_acme_2"])

    def test_small_pages_keep_legacy_page_cap(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return {"items": [{"TotalJobsCount": 1000, "requisitionList": [
                {"Id": str(len(calls)), "Title": "Role", "PostedDate": "2026-12-30"}
            ]}]}

        with patch("radar.sources.oracle_orc.http_get_json", side_effect=fake_get), \
                patch("radar.sources.oracle_orc.time.sleep"):
            jobs = OracleOrcSource().fetch(_target(page_size=1, max_jobs=1000))
        self.assertEqual(len(calls), 40)
        self.assertEqual(len(jobs), 40)

    def _fetch_with(self, responses, **extra):
        with patch("radar.sources.oracle_orc.http_get_json", side_effect=responses) as mock_get, \
                patch("radar.sources.oracle_orc.time.sleep"):
            jobs = OracleOrcSource().fetch(_target(**extra))
        return jobs, mock_get

    @staticmethod
    def _page(start, count, total):
        return {"items": [{"TotalJobsCount": total, "requisitionList": [
            {"Id": str(i), "Title": f"Role {i}"} for i in range(start, start + count)]}]}

    def test_invalid_limits_raise_fetch_error(self):
        from radar.http import FetchError

        for key, bad in (("page_size", "many"), ("page_size", 0), ("page_size", -5), ("page_size", True),
                         ("page_size", 2.5), ("max_jobs", 0), ("max_jobs", -5), ("max_jobs", False)):
            with self.subTest(key=key, value=bad), self.assertRaises(FetchError):
                OracleOrcSource().fetch(_target(**{key: bad}))

    def test_null_limits_use_defaults(self):
        jobs, mock_get = self._fetch_with([self._page(0, 3, 3)], page_size=None, max_jobs=None)
        self.assertEqual(len(jobs), 3)
        self.assertIn("limit=25,offset=0", mock_get.call_args[0][0])

    def test_malformed_responses_raise_fetch_error(self):
        from radar.http import FetchError

        for bad in (None, [], {"items": None}, {"items": []}, {"items": [None]}, {"items": ["x"]},
                    {"items": [{"requisitionList": None}]}, {"items": [{}]}):
            with self.subTest(bad=bad), self.assertRaises(FetchError):
                self._fetch_with([bad])

    def test_non_dict_requisitions_are_skipped(self):
        data = {"items": [{"TotalJobsCount": 2, "requisitionList": [None, "x", {"Id": "1", "Title": "Role"}]}]}
        jobs, _ = self._fetch_with([data])
        self.assertEqual([j.id for j in jobs], ["orc_acme_1"])

    def test_non_integer_total_is_treated_as_unknown(self):
        first = self._page(0, 2, "many")
        jobs, mock_get = self._fetch_with([first, self._page(2, 1, "many")], page_size=2)
        self.assertEqual(len(jobs), 3)
        self.assertEqual(mock_get.call_count, 2)  # the short second page ends the crawl

    def test_server_ignoring_offset_stops_after_repeated_page(self):
        same = self._page(0, 2, 100)
        jobs, mock_get = self._fetch_with([same, same, same, same], page_size=2)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(mock_get.call_count, 2)

    def test_server_capping_the_page_size_is_followed_by_offset(self):
        pages = [self._page(0, 25, 60), self._page(25, 25, 60), self._page(50, 10, 60)]
        jobs, mock_get = self._fetch_with(pages, page_size=100)
        self.assertEqual(len(jobs), 60)
        self.assertEqual(mock_get.call_count, 3)
        self.assertIn("limit=100,offset=0", mock_get.call_args_list[0][0][0])
        self.assertIn("limit=100,offset=25", mock_get.call_args_list[1][0][0])
        self.assertIn("limit=100,offset=50", mock_get.call_args_list[2][0][0])

    def test_capped_pages_without_a_total_stop_at_the_first_short_page(self):
        jobs, mock_get = self._fetch_with([self._page(0, 25, 0), self._page(25, 25, 0)], page_size=100)
        self.assertEqual(len(jobs), 25)
        self.assertEqual(mock_get.call_count, 1)

    def test_location_lists_of_the_wrong_type_are_ignored(self):
        for key in ("workLocation", "secondaryLocations", "otherWorkLocations"):
            for bad in (123, "Berlin", {"Name": "Berlin"}, True):
                data = {"items": [{"requisitionList": [{
                    "Id": "1", "Title": "Engineer", "PrimaryLocation": "Helsinki, Finland", key: bad}]}]}
                job = parse_oracle_orc(data, "https://jobs.example", _target())[0]
                self.assertEqual(job.location, "Helsinki, Finland", (key, bad))

    def test_non_string_and_blank_titles_and_ids(self):
        data = {"items": [{"requisitionList": [
            {"Id": "1", "Title": 12345}, {"Id": "2", "Title": "   "}, {"Id": "3", "Title": None},
            {"Id": True, "Title": "Bool id"}, {"Id": {"a": 1}, "Title": "Dict id"}, {"Id": 0, "Title": "Zero"},
            {"Id": " 9 ", "Title": " Padded "}]}]}
        jobs = parse_oracle_orc(data, "https://jobs.example/", _target())
        self.assertEqual([(j.id, j.title) for j in jobs],
                         [("orc_acme_1", "12345"), ("orc_acme_0", "Zero"), ("orc_acme_9", "Padded")])
        self.assertEqual(jobs[2].url, "https://jobs.example/job/9")

    def test_null_site_url_and_non_string_url(self):
        jobs, mock_get = self._fetch_with([self._page(0, 1, 1)], site_url=None)
        self.assertEqual(jobs[0].url, "https://orc.example/job/0")
        from radar.http import FetchError
        for bad in (None, 5, ["x"], ""):
            with self.assertRaises(FetchError, msg=bad):
                OracleOrcSource().fetch(_target(url=bad))

    def test_boolean_or_infinite_total_is_unknown(self):
        for total in (True, float("inf"), float("nan"), -5):
            jobs, mock_get = self._fetch_with([self._page(0, 3, total), self._page(3, 3, total)], page_size=5)
            self.assertEqual(mock_get.call_count, 1, total)

    def test_missing_total_on_short_page_makes_no_extra_request(self):
        for total in (0, None):
            data = self._page(0, 3, total)
            jobs, mock_get = self._fetch_with([data, data], page_size=5)
            self.assertEqual(len(jobs), 3, total)
            self.assertEqual(mock_get.call_count, 1, total)


if __name__ == "__main__":
    unittest.main()
