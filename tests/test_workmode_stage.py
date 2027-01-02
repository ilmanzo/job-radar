"""Tests for the profile-driven work mode (remote / hybrid / on-site) stage."""

import contextlib
import io
import unittest
from unittest.mock import patch

from radar.models import CompanyTarget, Job, PipelineContext, RawJob
from radar.pipeline.workmode import WorkModeStage, detect_work_mode, get_work_mode_policy

PROFILE = {"work_mode": {"remote_bonus": 30, "hybrid_bonus": 20, "onsite_penalty": -35, "unknown_penalty": -15}}

REGION = {
    "work_mode": dict(
        PROFILE["work_mode"],
        non_remote_locations=["Uusimaa", "Helsinki", "Espoo", "Vantaa", "Järvenpää"],
    )
}


def _mode(location="", title="Manager", content=""):
    return detect_work_mode(location, title, content, get_work_mode_policy(PROFILE))


def _run(profile, location="", title="Manager", content="", target=None):
    raw = RawJob(id="1", company_id="t", title=title, location=location, url="", content=content)
    job = Job(id="1", company_id="t", title=title, location=location, url="")
    target = target or CompanyTarget(id="t", name="T")
    with patch("radar.pipeline.workmode.load_profile", return_value=profile):
        return WorkModeStage().process(raw, job, PipelineContext(target=target))


class TestDetectWorkMode(unittest.TestCase):
    def test_location_labels(self):
        self.assertEqual(_mode("Remote - Europe"), "remote")
        self.assertEqual(_mode("Home based - EMEA"), "remote")
        self.assertEqual(_mode("Berlin (Hybrid)"), "hybrid")
        self.assertEqual(_mode("Berlin, Germany (On-site)"), "onsite")

    def test_location_wins_over_content(self):
        self.assertEqual(_mode("Remote", content="Our office in Berlin has on-site events"), "remote")

    def test_finnish_content(self):
        self.assertEqual(_mode("Tampere", content="Tehtävä tehdään etätyönä."), "remote")
        self.assertEqual(_mode("Tampere", content="Tarjoamme etätyömahdollisuuden."), "hybrid")
        self.assertEqual(_mode("Tampere", content="Mahdollisuus osittaiseen etätyöhön."), "hybrid")
        self.assertEqual(_mode("Tampere", content="Työ on lähityötä koululla."), "onsite")
        self.assertEqual(_mode("Tampere", content="Etätyö ei ole mahdollista."), "unknown")

    def test_english_content(self):
        self.assertEqual(_mode("Berlin", content="This is a fully remote role."), "remote")
        self.assertEqual(_mode("Berlin", content="We work in a hybrid model, 2 days in office."), "hybrid")
        self.assertEqual(_mode("Berlin", content="Remote work possible but weekly on-site meetings."), "hybrid")
        self.assertEqual(_mode("Berlin", content="This position is not remote."), "onsite")
        self.assertEqual(_mode("Berlin", content="Experience with remote sensing data."), "unknown")
        self.assertEqual(_mode("Berlin", content="Teach mathematics in our school."), "unknown")


class TestWorkModeStage(unittest.TestCase):
    def test_no_section_is_neutral(self):
        res = _run({}, "Remote")
        self.assertTrue(res.should_continue)
        self.assertEqual(res.score_delta, 0)
        self.assertEqual(res.tags, [])

    def test_scores_and_tags(self):
        self.assertEqual((_run(PROFILE, "Remote").score_delta, _run(PROFILE, "Remote").tags), (30, ["mode:remote"]))
        self.assertEqual(_run(PROFILE, "Lisbon (Hybrid)").score_delta, 20)
        self.assertEqual(_run(PROFILE, "Lisbon", content="Work is on-site.").score_delta, -35)
        long_text = "You will plan releases and work with partners. " * 10
        self.assertEqual(_run(PROFILE, "Lisbon", content=long_text).tags, ["mode:unknown"])
        self.assertEqual(_run(PROFILE, "Lisbon", content=long_text).score_delta, -15)
        # no description at all: nothing to judge, no penalty
        self.assertEqual(_run(PROFILE, "Lisbon").tags, ["mode:unknown"])
        self.assertEqual(_run(PROFILE, "Lisbon").score_delta, 0)

    def test_onsite_title_and_ignore_patterns(self):
        prof = {"work_mode": dict(PROFILE["work_mode"],
                                  onsite_title_patterns=[r"\bstore\s+manager\b"],
                                  remote_patterns=[r"\bvirtual\s+assistant\b"],
                                  ignore_patterns=[r"supports\s+remote\s+work\s+wherever[^.]*"])}
        policy = get_work_mode_policy(prof)
        boiler = "The group supports remote work wherever the role allows."
        self.assertEqual(detect_work_mode("Madrid", "Store Manager", "Remote work. " + boiler, policy), "onsite")
        self.assertEqual(detect_work_mode("Madrid", "Virtual Assistant", "", policy), "remote")
        self.assertEqual(detect_work_mode("Madrid", "Program Manager", boiler, policy), "unknown")
        self.assertEqual(detect_work_mode("Madrid", "Program Manager", boiler + " Fully remote.", policy), "remote")

    def test_non_remote_city_filter(self):
        long_text = "You will plan releases and work with partners. " * 10
        # hybrid / on-site / unknown outside the preferred region are dropped
        self.assertFalse(_run(REGION, "Tampere, Finland", content="Hybrid model.").should_continue)
        self.assertFalse(_run(REGION, "Kuopio, Finland", content="Work is on-site.").should_continue)
        self.assertFalse(_run(REGION, "Tampere, Finland", content=long_text).should_continue)
        # ...but the same posting in the capital region is kept and tagged
        res = _run(REGION, "Helsinki, Finland", content="Hybrid model.")
        self.assertTrue(res.should_continue)
        self.assertIn("region:preferred", res.tags)
        self.assertTrue(_run(REGION, "Järvenpää, Finland", content="On-site role.").should_continue)
        self.assertTrue(_run(REGION, "Espoo, Uusimaa", content="On-site role.").should_continue)
        # fully remote is always fine, wherever it is based
        remote = _run(REGION, "Tampere, Finland", content="This role is fully remote.")
        self.assertTrue(remote.should_continue)
        self.assertNotIn("region:preferred", remote.tags)

    def test_non_remote_unknown_location_policy(self):
        long_text = "You will plan releases and work with partners. " * 10
        kept = _run(REGION, "Finland", content=long_text)
        self.assertTrue(kept.should_continue)
        self.assertIn("region:unknown", kept.tags)
        prof = {"work_mode": dict(REGION["work_mode"], non_remote_unknown_location="drop")}
        self.assertFalse(_run(prof, "Finland", content=long_text).should_continue)

    def test_short_content_still_region_filtered(self):
        # Workday listings often have no description; no unknown penalty, but
        # the region rule still has to apply.
        self.assertFalse(_run(REGION, "Tampere, Finland").should_continue)
        res = _run(REGION, "Helsinki, Finland")
        self.assertTrue(res.should_continue)
        self.assertEqual(res.score_delta, 0)
        self.assertIn("region:preferred", res.tags)

    def test_target_level_non_remote_locations_without_profile(self):
        target = CompanyTarget(
            id="kuntarekry",
            name="Kuntarekry",
            extra={"non_remote_locations": ["Uusimaa", "Helsinki", "Espoo", "Vantaa"]},
        )
        long_text = "You will plan releases and work with partners. " * 10
        # Neutral profile, but this target still drops non-remote roles outside
        # the capital region and keeps remote roles anywhere.
        self.assertFalse(_run({}, "Tampere, Finland", content="Hybrid model.", target=target).should_continue)
        self.assertFalse(_run({}, "Tampere, Finland", content=long_text, target=target).should_continue)
        kept = _run({}, "Helsinki, Finland", content="Hybrid model.", target=target)
        self.assertTrue(kept.should_continue)
        self.assertEqual(kept.score_delta, 0)
        self.assertIn("region:preferred", kept.tags)
        self.assertTrue(_run({}, "Tampere, Finland", content="Fully remote.", target=target).should_continue)
        # Other targets without the override are unaffected.
        self.assertTrue(_run({}, "Tampere, Finland", content="Hybrid model.").should_continue)

    def test_drop_onsite_and_extra_patterns(self):
        prof = {"work_mode": {"drop_onsite": True, "onsite_patterns": [r"\bkoululla\b"], "remote_patterns": ["(bad"]}}
        self.assertFalse(_run(prof, "Oslo", content="Työ tehdään koululla.").should_continue)
        self.assertTrue(_run(prof, "Oslo", content="Etätyö").should_continue)


class TestWorkModePolicyValidation(unittest.TestCase):
    def setUp(self):
        from radar.pipeline import workmode
        workmode._WARNED.clear()

    def _warned(self, prof):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            policy = get_work_mode_policy(prof)
        return policy, err.getvalue()

    def test_missing_section_is_quiet(self):
        policy, err = self._warned({})
        self.assertIsNone(policy)
        self.assertEqual(err, "")

    def test_invalid_numbers_warn_and_default_to_zero(self):
        for bad in (True, "10 pts", 2.5, float("inf"), float("nan"), [5], {}):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_work_mode_policy({"work_mode": {"remote_bonus": bad}})
            self.assertEqual(policy["remote_bonus"], 0, bad)
            self.assertIn("remote_bonus", err.getvalue(), bad)

    def test_integer_strings_and_whole_floats_are_accepted(self):
        policy = get_work_mode_policy({"work_mode": {"remote_bonus": "30", "hybrid_bonus": 20.0, "onsite_penalty": -35}})
        self.assertEqual((policy["remote_bonus"], policy["hybrid_bonus"], policy["onsite_penalty"]), (30, 20, -35))

    def test_invalid_drop_onsite_warns_and_is_false(self):
        for bad in ("true", 1, [True], {}):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_work_mode_policy({"work_mode": {"drop_onsite": bad}})
            self.assertFalse(policy["drop_onsite"], bad)
            self.assertIn("drop_onsite", err.getvalue(), bad)

    def test_invalid_patterns_warn_and_are_ignored(self):
        for bad in (123, r"\bsolo\b", {"p": "x"}):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_work_mode_policy({"work_mode": {"remote_patterns": bad}})
            self.assertEqual(err.getvalue().count("remote_patterns"), 1, bad)
            self.assertFalse(any(p.pattern == "solo" for p in policy["remote"]))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            policy = get_work_mode_policy({"work_mode": {"remote_patterns": [123, None, ["x"], "(bad", r"\bvirtual\s+assistant\b"]}})
        self.assertEqual([p.pattern for p in policy["remote"][1:]], [r"\bvirtual\s+assistant\b"])
        self.assertIn("remote_patterns", err.getvalue())
        self.assertEqual(detect_work_mode("Madrid", "Virtual Assistant", "", policy), "remote")

    def test_patterns_matching_empty_text_are_skipped(self):
        for label in ("remote", "hybrid", "onsite", "onsite_title", "ignore"):
            for bad in ("", "  ", ".*", "^", "(?:)"):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    policy = get_work_mode_policy({"work_mode": {f"{label}_patterns": [bad]}})
                extra = policy[label][1:]  # everything after the built-in pattern
                self.assertEqual(extra, [], (label, bad))
                self.assertIn("empty text", err.getvalue(), (label, bad))
        prof = {"work_mode": {"remote_patterns": [".*"], "unknown_penalty": -15}}
        with contextlib.redirect_stderr(io.StringIO()):
            policy = get_work_mode_policy(prof)
        self.assertEqual(detect_work_mode("Oslo", "Manager", "Plain office job.", policy), "unknown")

    def test_unknown_policy_validation(self):
        for bad in ("DROP?", True, 1, ["drop"]):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                policy = get_work_mode_policy({"work_mode": {"non_remote_unknown_location": bad}})
            self.assertEqual(policy["non_remote_unknown_location"], "keep", bad)
            self.assertIn("non_remote_unknown_location", err.getvalue(), bad)
        policy = get_work_mode_policy({"work_mode": {"non_remote_unknown_location": " DROP "}})
        self.assertEqual(policy["non_remote_unknown_location"], "drop")

    def test_non_mapping_section_warns_and_is_ignored(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(get_work_mode_policy({"work_mode": "remote"}))
        self.assertIn("work_mode", err.getvalue())
        target = CompanyTarget(id="t", name="T", extra={"non_remote_locations": ["Helsinki"]})
        with contextlib.redirect_stderr(io.StringIO()):
            policy = get_work_mode_policy({"work_mode": 123}, target=target)
        self.assertIsNotNone(policy)
        self.assertEqual(policy["remote_bonus"], 0)
        self.assertIsNotNone(policy["non_remote_locations"])

    def test_locations_validation(self):
        policy = get_work_mode_policy({"work_mode": {"non_remote_locations": "Helsinki, Espoo"}})
        self.assertTrue(policy["non_remote_locations"].search("Espoo, Finland"))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            policy = get_work_mode_policy({"work_mode": {"non_remote_locations": [123, "Helsinki", None]}})
        self.assertTrue(policy["non_remote_locations"].search("Helsinki"))
        self.assertIn("non_remote_locations", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            policy = get_work_mode_policy({"work_mode": {"non_remote_locations": 42}})
        self.assertIsNone(policy["non_remote_locations"])
        self.assertIn("non_remote_locations", err.getvalue())


class TestWorkModeRegistration(unittest.TestCase):
    def test_stage_is_registered_in_the_default_pipeline(self):
        from radar.pipeline.engine import PipelineEngine
        stages = [type(stage).__name__ for stage in PipelineEngine().stages]
        self.assertIn("WorkModeStage", stages)
        self.assertLess(stages.index("ProfileMatchStage"), stages.index("WorkModeStage"))
        self.assertLess(stages.index("WorkModeStage"), stages.index("FreshnessStage"))


if __name__ == "__main__":
    unittest.main()
