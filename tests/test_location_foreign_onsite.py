"""Tests for the per-target allow_foreign_onsite location override."""

import contextlib
import io
import unittest
from unittest.mock import patch

from radar.models import CompanyTarget, Job, PipelineContext, RawJob
from radar.pipeline.contract import ContractStage
from radar.pipeline.location import LocationStage

LOC_CFG = {"home_country": "Germany", "allowed_countries": ["Germany"], "remote_only": False, "city": ""}


def _run(location, title="Principal Engineer", extra=None, content="", target_id="t"):
    target = CompanyTarget(id=target_id, name="T", ats="personio", extra=dict(extra or {}))
    raw = RawJob(id="1", company_id="t", title=title, location=location, url="", content=content)
    job = Job(id="1", company_id="t", title=title, location=location, url="")
    with patch("radar.pipeline.location.get_location_config", return_value=LOC_CFG):
        return LocationStage().process(raw, job, PipelineContext(target=target))


class TestForeignOnsite(unittest.TestCase):
    def test_foreign_onsite_is_dropped_without_flag(self):
        self.assertFalse(_run("Amsterdam").should_continue)
        self.assertFalse(_run("Amsterdam (hybrid)").should_continue)
        self.assertFalse(_run("Paris, France", "Product Manager").should_continue)

    def test_flag_keeps_foreign_onsite_with_penalty(self):
        for location in ("Amsterdam", "Amsterdam (hybrid)", "Paris, France", "Hauptstraat 7, 1012 Amsterdam, Netherlands"):
            res = _run(location, extra={"allow_foreign_onsite": True})
            self.assertTrue(res.should_continue, location)
            self.assertEqual(res.score_delta, -40, location)
            self.assertIn("loc:foreign_onsite(-40)", res.tags, location)

    def test_flag_still_drops_non_eu(self):
        self.assertFalse(_run("Toronto, Canada", extra={"allow_foreign_onsite": True}).should_continue)
        self.assertFalse(_run("Austin, United States", extra={"allow_foreign_onsite": True}).should_continue)

    def test_custom_foreign_penalty(self):
        res = _run("Amsterdam", extra={"allow_foreign_onsite": True, "foreign_onsite_penalty": 0})
        self.assertTrue(res.should_continue)
        self.assertEqual(res.score_delta, 0)
        self.assertIn("loc:foreign_onsite(0)", res.tags)

    def test_flag_does_not_change_home_scoring(self):
        res = _run("Berlin, Germany", extra={"allow_foreign_onsite": True})
        self.assertTrue(res.should_continue)
        self.assertEqual(res.score_delta, 25)
        self.assertIn("loc:home_country", res.tags)

    def test_remote_foreign_keeps_existing_behaviour_without_flag(self):
        res = _run("Remote (Netherlands)")
        self.assertTrue(res.should_continue)
        self.assertEqual(res.score_delta, -40)
        self.assertIn("loc:foreign_restriction(-40)", res.tags)

    def test_remote_foreign_allowed_uses_foreign_penalty(self):
        res = _run("Remote (Netherlands)", extra={"allow_foreign_onsite": True})
        self.assertTrue(res.should_continue)
        self.assertEqual(res.score_delta, -40)
        self.assertIn("loc:foreign_onsite(-40)", res.tags)
        res = _run("Remote (Netherlands)", extra={"allow_foreign_onsite": True, "foreign_onsite_penalty": 0})
        self.assertEqual(res.score_delta, 0)
        self.assertIn("loc:foreign_onsite(0)", res.tags)

    def test_invalid_penalty_warns_once_and_uses_default(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            first = _run("Amsterdam", extra={"allow_foreign_onsite": True, "foreign_onsite_penalty": "high"}, target_id="bad")
            second = _run("Amsterdam", extra={"allow_foreign_onsite": True, "foreign_onsite_penalty": "high"}, target_id="bad")
        self.assertEqual(first.score_delta, -40)
        self.assertEqual(second.score_delta, -40)
        self.assertEqual(err.getvalue().count("foreign_onsite_penalty 'high' is not an integer"), 1)


class TestForeignOnsiteContractBonus(unittest.TestCase):
    """Opted-in foreign roles must not get the home-entity / EOR bonus (as with foreign_restriction)."""

    def _contract_tags(self, location, extra):
        target = CompanyTarget(id="t", name="T", ats="personio", tier="scaleup",
                               entity_in_home_country=True, eor_supported=True, extra=extra)
        raw = RawJob(id="1", company_id="t", title="Engineer", location=location, url="")
        job = Job(id="1", company_id="t", title="Engineer", location=location, url="")
        context = PipelineContext(target=target)
        with patch("radar.pipeline.location.get_location_config", return_value=LOC_CFG), \
                patch("radar.pipeline.contract.get_location_config", return_value=LOC_CFG):
            job.tags = list(LocationStage().process(raw, job, context).tags)
            return ContractStage().process(raw, job, context)

    def test_foreign_onsite_gets_no_entity_or_eor_bonus(self):
        for location in ("Amsterdam", "Remote (Netherlands)"):
            res = self._contract_tags(location, {"allow_foreign_onsite": True})
            self.assertEqual(res.score_delta, 15, location)  # scaleup tier only
            self.assertEqual(res.tags, ["tier:scaleup"], location)

    def test_home_role_keeps_the_entity_bonus(self):
        res = self._contract_tags("Berlin, Germany", {"allow_foreign_onsite": True})
        self.assertEqual(res.score_delta, 50)
        self.assertIn("legal:home_entity", res.tags)


if __name__ == "__main__":
    unittest.main()
