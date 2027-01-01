"""Tests for the BambooHR source (public careers JSON)."""

import contextlib
import io
import unittest
from unittest.mock import patch

from radar.http import FetchError
from radar.models import CompanyTarget
from radar.sources import get_source
from radar.sources.bamboohr import bamboohr_host, parse_bamboohr_jobs

LISTING = {
    "meta": {"totalCount": 3},
    "result": [
        {
            "id": "49",
            "jobOpeningName": "Learning Designer",
            "departmentLabel": "Product",
            "employmentStatusLabel": "Full-Time",
            "atsLocation": {"country": "Finland", "state": None, "city": "Helsinki"},
            "isRemote": None,
        },
        {
            "id": "56",
            "jobOpeningName": "Learning Experience Designer",
            "departmentLabel": "Experience Design",
            "employmentStatusLabel": "Full-Time",
            "atsLocation": {"country": "United Kingdom", "state": None, "city": None},
            "isRemote": None,
        },
        {
            "id": "57",
            "jobOpeningName": "Community Manager",
            "atsLocation": {},
            "isRemote": True,
        },
        {"id": "", "jobOpeningName": "Broken"},
    ],
}

DETAIL = {
    "result": {
        "jobOpening": {
            "jobOpeningName": "Learning Designer",
            "datePosted": "2026-09-16",
            "description": "<p>Design <strong>distance learning</strong> courses.</p>",
        }
    }
}


class TestBambooHR(unittest.TestCase):
    def test_registered(self):
        self.assertIsNotNone(get_source("bamboohr"))

    def test_host(self):
        self.assertEqual(bamboohr_host("example"), "example.bamboohr.com")
        self.assertEqual(bamboohr_host("acme.bamboohr.com"), "acme.bamboohr.com")
        self.assertEqual(bamboohr_host("https://acme.bamboohr.com/"), "acme.bamboohr.com")
        self.assertEqual(bamboohr_host("HTTPS://Acme.BambooHR.com/careers"), "acme.bamboohr.com")
        self.assertEqual(bamboohr_host(" Acme "), "acme.bamboohr.com")
        for bad in ("", "   ", "https://"):
            with self.assertRaises(FetchError):
                bamboohr_host(bad)

    def test_remote_is_kept_in_location(self):
        from radar.sources.bamboohr import _location
        self.assertEqual(_location({"atsLocation": {"city": "Munich", "country": "Germany"}, "isRemote": True}),
                         "Munich, Germany (Remote)")
        self.assertEqual(_location({"atsLocation": {"country": "Finland"}, "isRemote": True}), "Finland (Remote)")
        self.assertEqual(_location({"atsLocation": {"city": "Remote"}, "isRemote": True}), "Remote")
        self.assertEqual(_location({"isRemote": True}), "Remote")
        self.assertEqual(_location({"atsLocation": {"city": "Munich"}, "isRemote": False}), "Munich")

    def test_remote_location_survives_location_stage(self):
        from radar.models import Job, PipelineContext, RawJob
        from radar.pipeline.location import LocationStage
        cfg = {"home_country": "Germany", "allowed_countries": ["Germany"], "remote_only": True, "city": "Berlin"}
        target = CompanyTarget(id="ex", name="Example", ats="bamboohr")

        def run(location):
            raw = RawJob(id="1", company_id="ex", title="Community Manager", location=location, url="")
            job = Job(id="1", company_id="ex", title=raw.title, location=location, url="")
            with patch("radar.pipeline.location.get_location_config", return_value=cfg):
                return LocationStage().process(raw, job, PipelineContext(target=target))

        self.assertFalse(run("Munich, Germany").should_continue)
        self.assertTrue(run("Munich, Germany (Remote)").should_continue)
        foreign = run("Finland (Remote)")
        self.assertTrue(foreign.should_continue)
        self.assertIn("loc:foreign_restriction(-40)", foreign.tags)

    def test_parse(self):
        target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example", extra={})
        jobs = parse_bamboohr_jobs(LISTING, {"49": DETAIL}, target, "example.bamboohr.com")
        self.assertEqual([j.title for j in jobs],
                         ["Learning Designer", "Learning Experience Designer", "Community Manager"])
        first = jobs[0]
        self.assertEqual(first.id, "bamboohr_ex_49")
        self.assertEqual(first.url, "https://example.bamboohr.com/careers/49")
        self.assertEqual(first.location, "Helsinki, Finland")
        self.assertEqual(first.posted_date, "2026-09-16 00:00:00")
        self.assertIn("Product / Full-Time", first.content)
        self.assertIn("Design distance learning courses.", first.content)
        self.assertEqual(jobs[1].location, "United Kingdom")
        self.assertEqual(jobs[2].location, "Remote")
        self.assertIsNone(jobs[2].posted_date)

    def test_fetch_listing_and_details(self):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return DETAIL if url.endswith("/careers/49/detail") else LISTING

        target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example", extra={"max_details": 1})
        source = get_source("bamboohr")
        with patch("radar.sources.bamboohr.http_get_json", side_effect=lambda url, **kwargs: fake_get(url)), \
                patch.object(source, "delay", 0):
            jobs = source.fetch(target)
        self.assertEqual(calls, [
            "https://example.bamboohr.com/careers/list",
            "https://example.bamboohr.com/careers/49/detail",
        ])
        self.assertEqual(len(jobs), 3)
        self.assertEqual(jobs[0].posted_date, "2026-09-16 00:00:00")
        self.assertEqual(jobs[1].content, "Experience Design / Full-Time")

    def test_listing_error_raises(self):
        with patch("radar.sources.bamboohr.http_get_json", side_effect=FetchError("boom")):
            target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example")
            with self.assertRaises(FetchError):
                get_source("bamboohr").fetch(target)

    def test_unexpected_listing_raises(self):
        with patch("radar.sources.bamboohr.http_get_json", return_value={"html": "blocked"}):
            target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example")
            with self.assertRaises(FetchError):
                get_source("bamboohr").fetch(target)

    def test_detail_error_keeps_listing_job(self):
        def fake_get(url, **kwargs):
            if url.endswith("/careers/list"):
                return LISTING
            raise FetchError("detail boom")

        target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example", extra={"max_details": 1})
        source = get_source("bamboohr")
        with patch("radar.sources.bamboohr.http_get_json", side_effect=fake_get), patch.object(source, "delay", 0):
            jobs = source.fetch(target)
        self.assertEqual(len(jobs), 3)
        self.assertEqual(jobs[0].content, "Product / Full-Time")
        self.assertIsNone(jobs[0].posted_date)

    def test_non_dict_listing_raises(self):
        target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example")
        for bad in ([], None, "blocked"):
            with patch("radar.sources.bamboohr.http_get_json", return_value=bad):
                with self.assertRaises(FetchError):
                    get_source("bamboohr").fetch(target)

    def test_non_dict_items_and_bad_details_are_skipped(self):
        listing = {"result": [None, "x", 5, {"id": "1", "jobOpeningName": "SRE", "atsLocation": "bad"}]}
        target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example")
        source = get_source("bamboohr")
        for bad_detail in ([1], {"result": "oops"}, {"result": {"jobOpening": "x"}}, None):
            def fake_get(url, **kwargs):
                return listing if url.endswith("/careers/list") else bad_detail
            with patch("radar.sources.bamboohr.http_get_json", side_effect=fake_get), patch.object(source, "delay", 0):
                jobs = source.fetch(target)
            self.assertEqual([j.title for j in jobs], ["SRE"], bad_detail)
            self.assertIsNone(jobs[0].posted_date)

    def test_invalid_items_do_not_use_the_detail_budget(self):
        listing = {"result": [
            {"id": "1", "jobOpeningName": ""}, {"id": "", "jobOpeningName": "No id"}, None,
            {"id": "2", "jobOpeningName": "Valid A"}, {"id": "3", "jobOpeningName": "Valid B"}]}
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return listing if url.endswith("/careers/list") else DETAIL

        target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example", extra={"max_details": 1})
        source = get_source("bamboohr")
        with patch("radar.sources.bamboohr.http_get_json", side_effect=fake_get), patch.object(source, "delay", 0):
            jobs = source.fetch(target)
        self.assertEqual(calls, ["https://example.bamboohr.com/careers/list",
                                 "https://example.bamboohr.com/careers/2/detail"])
        self.assertEqual([j.title for j in jobs], ["Valid A", "Valid B"])

    def _fetch(self, listing, extra=None, detail=DETAIL):
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return listing if url.endswith("/careers/list") else detail

        target = CompanyTarget(id="ex", name="Example", ats="bamboohr", board="example", extra=extra or {})
        source = get_source("bamboohr")
        with patch("radar.sources.bamboohr.http_get_json", side_effect=fake_get), patch.object(source, "delay", 0), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            jobs = source.fetch(target)
        return jobs, calls, err.getvalue()

    def test_max_details_null_uses_default_quietly(self):
        listing = {"result": [{"id": str(i), "jobOpeningName": f"Job {i}"} for i in range(70)]}
        jobs, calls, err = self._fetch(listing, {"max_details": None})
        self.assertEqual(len(calls) - 1, 60)
        self.assertEqual(err, "")

    def test_invalid_max_details_warns_and_uses_default(self):
        listing = {"result": [{"id": str(i), "jobOpeningName": f"Job {i}"} for i in range(70)]}
        for bad in (True, False, float("inf"), float("nan"), "many", -1, [1]):
            jobs, calls, err = self._fetch(listing, {"max_details": bad})
            self.assertEqual(len(calls) - 1, 60, bad)
            self.assertIn("max_details", err, bad)

    def test_zero_max_details_fetches_no_details(self):
        listing = {"result": [{"id": "1", "jobOpeningName": "Job"}]}
        jobs, calls, err = self._fetch(listing, {"max_details": 0})
        self.assertEqual(calls, ["https://example.bamboohr.com/careers/list"])
        self.assertEqual(len(jobs), 1)

    def test_non_string_titles_and_odd_ids(self):
        listing = {"result": [
            {"id": "1", "jobOpeningName": 123}, {"id": "2", "jobOpeningName": "   "},
            {"id": True, "jobOpeningName": "Bool id"}, {"id": 1.5, "jobOpeningName": "Float id"},
            {"id": 0, "jobOpeningName": "Zero id"}, {"id": 7, "jobOpeningName": "Int id"},
            {"id": "7", "jobOpeningName": "Duplicate"}]}
        jobs, calls, _ = self._fetch(listing)
        self.assertEqual([(j.id, j.title) for j in jobs],
                         [("bamboohr_ex_0", "Zero id"), ("bamboohr_ex_7", "Int id")])

    def test_non_string_description_and_labels_are_ignored(self):
        listing = {"result": [{"id": "1", "jobOpeningName": "Job", "departmentLabel": ["x"],
                               "employmentStatusLabel": "Full-Time",
                               "atsLocation": {"city": ["x"], "country": "Finland"}}]}
        for bad in ([], 123, {"a": 1}, None):
            detail = {"result": {"jobOpening": {"description": bad, "datePosted": 5}}}
            jobs, _, _ = self._fetch(listing, detail=detail)
            self.assertEqual(jobs[0].content, "Full-Time", bad)
            self.assertEqual(jobs[0].location, "Finland", bad)

    def test_ids_are_quoted_in_urls(self):
        listing = {"result": [{"id": "a b/c", "jobOpeningName": "Job"}]}
        jobs, calls, _ = self._fetch(listing)
        self.assertEqual(calls[1], "https://example.bamboohr.com/careers/a%20b%2Fc/detail")
        self.assertEqual(jobs[0].url, "https://example.bamboohr.com/careers/a%20b%2Fc")
        self.assertEqual(jobs[0].id, "bamboohr_ex_a b/c")

    def test_non_string_board_raises_fetch_error_or_works(self):
        self.assertEqual(bamboohr_host(1234), "1234.bamboohr.com")


if __name__ == "__main__":
    unittest.main()
