"""Tests for the profile-driven B2B / contractor policy in ContractStage."""

import contextlib
import io
import unittest
from unittest.mock import patch

from radar.models import CompanyTarget, Job, PipelineContext, RawJob
from radar.pipeline.contract import ContractStage, get_contract_policy


def _run(title, content="", profile=None, **target_kwargs):
    target = CompanyTarget(id="t", name="T", tier="scaleup", eor_supported=False, **target_kwargs)
    raw = RawJob(id="1", company_id="t", title=title, location="Remote", url="", content=content)
    job = Job(id="1", company_id="t", title=title, location="Remote", url="")
    with patch("radar.pipeline.contract.load_profile", return_value={} if profile is None else profile):
        return ContractStage().process(raw, job, PipelineContext(target=target))


class TestB2BDetection(unittest.TestCase):
    def test_market_and_audience_mentions_are_kept(self):
        for title, content in [
            ("Senior Product Manager", "5+ years of experience in a B2B SaaS product"),
            ("Senior Product Manager B2B (VPN)", "Grow B2B conversion"),
            ("Ubuntu Software Engineer", "from students, hobbyists and freelancers to engineers"),
            ("Executive Communications Lead", "Coordinate with agencies and freelance writers"),
            ("Product Manager - AI Inference", "Experience working on B2B products involving complex APIs"),
            ("Demand Generation Specialist", "5+ years of hands-on B2B demand generation"),
            ("Senior Product Designer", "design experience working on B2B/enterprise software products"),
        ]:
            res = _run(title, content)
            self.assertTrue(res.should_continue, title)
            self.assertEqual(res.score_delta, 15, title)  # scaleup tier only

    def test_negated_mentions_are_kept(self):
        res = _run("Senior SRE", "Permanent salaried full-time employee role (Not a contract or freelance position).")
        self.assertTrue(res.should_continue)

    def test_contract_terms_are_dropped(self):
        for title, content in [
            ("Staff Engineer (Freelance / B2B)", "Work with our team"),
            ("Open Source Marketing Specialist - Contractor", ""),
            ("Account Executive", "Contract type: Initial independent contractor engagement."),
            ("Backend Developer", "We offer a B2B contract or UoP"),
            ("Embedded Engineer", "Long-term cooperation on a B2B basis"),
            ("Field Engineer", "Employment type: freelance"),
            ("Designer", "This is a freelance position for 6 months"),
            ("Engineer [Contract]", ""),
            ("Consultant", "Invoice us with your VAT number"),
            ("Consultant", "Italian partita IVA required"),
            ("Developer", "Paid as a 1099 contractor or corp-to-corp"),
        ]:
            self.assertFalse(_run(title, content).should_continue, title)

    def test_still_dropped_as_before(self):
        for text in ("independent contractor", "contractor only", "c2c"):
            self.assertFalse(_run("Developer", f"Engagement: {text}").should_continue, text)


class TestContractPolicy(unittest.TestCase):
    def setUp(self):
        from radar.pipeline import contract
        contract._WARNED.clear()

    def test_defaults_drop_b2b(self):
        policy = get_contract_policy({})
        self.assertFalse(policy["accept_b2b"])
        self.assertEqual(policy["b2b_bonus"], 0)
        self.assertFalse(_run("Release Manager (Freelance)").should_continue)

    def test_accept_keeps_b2b_with_bonus_and_tag(self):
        prof = {"contract": {"b2b": "accept", "b2b_bonus": 15}}
        res = _run("Release Manager (Freelance)", profile=prof)
        self.assertTrue(res.should_continue)
        self.assertIn("contract:b2b", res.tags)
        self.assertEqual(res.score_delta, 15 + 15)  # b2b bonus + scaleup tier

    def test_accept_does_not_touch_employee_postings(self):
        prof = {"contract": {"b2b": "accept", "b2b_bonus": 15}}
        res = _run("Release Manager", "Permanent full-time role", profile=prof)
        self.assertTrue(res.should_continue)
        self.assertNotIn("contract:b2b", res.tags)
        self.assertEqual(res.score_delta, 15)

    def test_extra_patterns(self):
        prof = {"contract": {"b2b_patterns": [r"\bsole\s+trader\b"]}}
        self.assertFalse(_run("Consultant", "Invoice us as a sole trader", profile=prof).should_continue)
        prof["contract"]["b2b"] = "accept"
        res = _run("Consultant", "Invoice us as a sole trader", profile=prof)
        self.assertIn("contract:b2b", res.tags)

    def test_extra_patterns_respect_negation(self):
        prof = {"contract": {"b2b": "accept", "b2b_patterns": [r"\bsole\s+trader\b"]}}
        res = _run("Consultant", "This is not a sole trader engagement.", profile=prof)
        self.assertTrue(res.should_continue)
        self.assertNotIn("contract:b2b", res.tags)

    def test_accept_mode_case_and_whitespace_are_normalized(self):
        for mode in ("ACCEPT", " Accept ", "accept"):
            self.assertTrue(get_contract_policy({"contract": {"b2b": mode}})["accept_b2b"], mode)

    def test_invalid_mode_falls_back_to_drop_with_warning(self):
        for bad in ("accepted", "yes", True, 1, ["accept"]):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_contract_policy({"contract": {"b2b": bad}})
            self.assertFalse(policy["accept_b2b"], bad)
            self.assertIn("contract.b2b", err.getvalue(), bad)

    def test_invalid_bonus_falls_back_to_zero_with_warning(self):
        for bad in (True, "10 pts", 2.5, float("inf"), float("nan"), [5], {}):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_contract_policy({"contract": {"b2b": "accept", "b2b_bonus": bad}})
            self.assertEqual(policy["b2b_bonus"], 0, bad)
            self.assertIn("b2b_bonus", err.getvalue(), bad)

    def test_integer_strings_and_floats_for_bonus_are_accepted(self):
        for value, expected in (("15", 15), (15.0, 15), (-5, -5)):
            self.assertEqual(get_contract_policy({"contract": {"b2b_bonus": value}})["b2b_bonus"], expected)

    def test_invalid_patterns_warn_and_are_ignored(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            policy = get_contract_policy({"contract": {"b2b_patterns": [123, None, "(unclosed", r"\bok\b"]}})
        self.assertEqual([p.pattern for p in policy["b2b_patterns"]], [r"\bok\b"])
        self.assertIn("b2b_patterns", err.getvalue())

    def test_patterns_matching_empty_text_are_skipped(self):
        for bad in ("", "  ", ".*", "^", "x?", "(?:)"):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_contract_policy({"contract": {"b2b_patterns": [bad, r"\bok\b"]}})
            self.assertEqual([p.pattern for p in policy["b2b_patterns"]], [r"\bok\b"], repr(bad))
            self.assertIn("empty text", err.getvalue(), repr(bad))
        prof = {"contract": {"b2b_patterns": [".*"]}}
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(_run("Release Manager", "Permanent role", profile=prof).should_continue)

    def test_non_list_patterns_and_non_mapping_sections_are_ignored(self):
        for bad in (123, r"\bok\b", {"pattern": "ok"}):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_contract_policy({"contract": {"b2b_patterns": bad}})
            self.assertEqual(policy["b2b_patterns"], [])
            self.assertIn("b2b_patterns", err.getvalue(), bad)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            policy = get_contract_policy({"contract": "accept"})
        self.assertFalse(policy["accept_b2b"])
        self.assertIn("contract", err.getvalue())

    def test_missing_contract_section_is_quiet(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            policy = get_contract_policy({})
        self.assertEqual(policy["b2b_bonus"], 0)
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
