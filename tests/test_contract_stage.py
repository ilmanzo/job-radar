"""Tests for B2B / contractor detection in ContractStage."""

import unittest

from radar.models import CompanyTarget, Job, PipelineContext, RawJob
from radar.pipeline.contract import ContractStage


def _run(title, content=""):
    target = CompanyTarget(id="t", name="T", tier="scaleup", eor_supported=False)
    raw = RawJob(id="1", company_id="t", title=title, location="Remote", url="", content=content)
    job = Job(id="1", company_id="t", title=title, location="Remote", url="")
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


if __name__ == "__main__":
    unittest.main()
