"""RoleSeniorityStage and TitleFilterStage must follow the profile's target_roles."""

import contextlib
import io
import os
import unittest
from unittest.mock import patch

import yaml

from radar.models import CompanyTarget, Job, PipelineContext, RawJob
from radar.pipeline.role import RoleSeniorityStage, get_target_roles, match_target_role
from radar.pipeline.title import TitleFilterStage

PO_PROFILE = {
    "skill_matrix": [{"pattern": r"\bproduct owner\b", "name": "PO"}],
    "target_roles": [
        {
            "name": "product_owner",
            "pattern": r"\bproduct\s+owner\b",
            "weight": 40,
            "lead_bonus": 15,
            "senior_bonus": 10,
            "tags": [{"pattern": r"\bsecurity\b", "tag": "domain:security"}],
        },
        {"name": "program_manager", "pattern": r"\bprogram\s+manager\b", "weight": 30},
        {"name": "people_manager", "pattern": r"\bengineering\s+manager\b", "weight": -15},
        {"name": "broken", "pattern": r"([oops"},
    ],
}


def load_example_profile():
    """The committed example profile with its commented target_roles block enabled."""
    path = os.path.join(os.path.dirname(__file__), "..", "data", "profile.example.yaml")
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("# target_roles:"))
    block = []
    for line in lines[start:]:
        if not line.startswith("#") or line.startswith("# Skill matrix"):
            break
        block.append(line[2:] if line.startswith("# ") else line[1:])
    return yaml.safe_load("\n".join(block))


def use_profile(prof):
    return patch("radar.pipeline.role.load_profile", return_value=prof)


def run(stage, title, content=""):
    raw = RawJob(id="1", company_id="t", title=title, location="Remote", url="", content=content)
    job = Job(id="1", company_id="t", title=title, location="Remote", url="")
    return stage.process(raw, job, PipelineContext(target=CompanyTarget(id="t", name="T")))


class TestRoleStageDefaults(unittest.TestCase):
    def test_default_systems_role_without_target_roles(self):
        with use_profile({}):
            res = run(RoleSeniorityStage(), "Staff Platform Engineer")
        self.assertIn("role:systems_platform", res.tags)
        self.assertIn("domain:devops_platform_sre", res.tags)
        self.assertIn("seniority:staff_principal_lead", res.tags)
        self.assertEqual(res.score_delta, 50)

    def test_default_swe_role(self):
        with use_profile({}):
            res = run(RoleSeniorityStage(), "Senior Software Engineer")
        self.assertIn("role:swe", res.tags)
        self.assertEqual(res.score_delta, 15)


class TestRoleStageProfile(unittest.TestCase):
    def test_profile_role_with_seniority_and_domain(self):
        with use_profile(PO_PROFILE):
            res = run(RoleSeniorityStage(), "Senior Product Owner, Security")
        self.assertEqual(res.tags, ["role:product_owner", "domain:security", "seniority:senior"])
        self.assertEqual(res.score_delta, 50)

    def test_systems_title_gets_no_bonus_for_po_profile(self):
        with use_profile(PO_PROFILE):
            res = run(RoleSeniorityStage(), "Staff Systems Engineer")
        self.assertFalse([t for t in res.tags if t.startswith(("role:", "seniority:"))])
        self.assertEqual(res.score_delta, 0)

    def test_best_weight_wins(self):
        role = match_target_role("Product Owner / Program Manager", PO_PROFILE)
        self.assertEqual(role.name, "product_owner")

    def test_negative_role_without_seniority_bonus(self):
        with use_profile(PO_PROFILE):
            res = run(RoleSeniorityStage(), "Senior Engineering Manager")
        self.assertEqual(res.tags, ["role_demoted:people_manager"])
        self.assertEqual(res.score_delta, -15)

    def test_negative_role_takes_precedence_over_positive_match(self):
        profile = load_example_profile()
        with use_profile(profile):
            res = run(RoleSeniorityStage(), "Senior DevOps Engineering Manager")
        self.assertEqual(res.score_delta, -10)
        self.assertIn("role_demoted:engineering_manager", res.tags)
        self.assertFalse([t for t in res.tags if t.startswith(("role:", "seniority:"))])
        role = match_target_role("Senior DevOps Engineering Manager", profile)
        self.assertEqual(role.name, "engineering_manager")

    def test_demoting_role_never_produces_role_tag(self):
        # Telegram and desktop sinks treat any "role:" tag as alert relevance.
        with use_profile(PO_PROFILE):
            res = run(RoleSeniorityStage(), "Engineering Manager")
        self.assertFalse([t for t in res.tags if t.startswith("role:")])

    def test_empty_target_roles_disables_role_scoring(self):
        with use_profile({"target_roles": []}):
            res = run(RoleSeniorityStage(), "Staff Platform Engineer")
        self.assertFalse([t for t in res.tags if t.startswith(("role", "seniority:"))])
        self.assertEqual(res.score_delta, 0)

    def test_invalid_entries_never_fall_back_to_defaults(self):
        broken = {"target_roles": [{"name": "typo", "pattern": r"([oops"}]}
        with use_profile(broken), contextlib.redirect_stderr(io.StringIO()) as err:
            res = run(RoleSeniorityStage(), "Staff Platform Engineer")
        self.assertEqual(res.score_delta, 0)
        self.assertFalse([t for t in res.tags if t.startswith("role")])
        self.assertIn("typo", err.getvalue())

    def test_target_roles_that_is_not_a_list_scores_nothing(self):
        with use_profile({"target_roles": "product owner"}), contextlib.redirect_stderr(io.StringIO()):
            res = run(RoleSeniorityStage(), "Staff Platform Engineer")
        self.assertEqual(res.score_delta, 0)

    def test_non_mapping_seniority_falls_back_to_defaults(self):
        for bad in ("senior", ["senior"], 5):
            prof = dict(PO_PROFILE, seniority=bad)
            with use_profile(prof), contextlib.redirect_stderr(io.StringIO()):
                res = run(RoleSeniorityStage(), "Senior Product Owner")
            self.assertIn("seniority:senior", res.tags, bad)

    def _roles(self, *entries):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            roles = get_target_roles({"target_roles": list(entries)})
        return roles, err.getvalue()

    def test_tags_that_are_not_a_list_are_ignored_with_warning(self):
        for bad in (123, {"pattern": r"\bx\b", "tag": "domain:x"}, "domain:x"):
            roles, err = self._roles({"name": "r", "pattern": "engineer", "weight": 5, "tags": bad})
            self.assertEqual(len(roles), 1, bad)
            self.assertEqual(roles[0].tags, [], bad)
            self.assertIn("r.tags", err, bad)

    def test_malformed_tag_entries_are_skipped_with_warning(self):
        roles, err = self._roles({"name": "r2", "pattern": "engineer", "weight": 5, "tags": [
            None, {"pattern": r"\bx\b"}, {"pattern": 5, "tag": "t"}, {"pattern": r"\bok\b", "tag": "domain:ok"}]})
        self.assertEqual([tag for _, tag in roles[0].tags], ["domain:ok"])
        self.assertIn("r2.tags", err)

    def test_bad_weight_skips_the_entry_instead_of_flipping_it(self):
        for bad in (True, False, "-10 pts", "abc", 2.5, [5], {"a": 1}):
            roles, err = self._roles({"name": "demote", "pattern": "manager", "weight": bad})
            self.assertEqual(roles, [], bad)
            self.assertIn("demote.weight", err, bad)

    def test_numbers_accept_ints_integral_floats_and_numeric_strings(self):
        roles, err = self._roles({"name": "ok", "pattern": "a", "weight": "-10", "lead_bonus": 5.0, "senior_bonus": None})
        self.assertEqual((roles[0].weight, roles[0].lead_bonus, roles[0].senior_bonus), (-10, 5, 10))
        self.assertEqual(err, "")

    def test_missing_weight_uses_documented_default(self):
        roles, _ = self._roles({"name": "d", "pattern": "a"})
        self.assertEqual((roles[0].weight, roles[0].lead_bonus, roles[0].senior_bonus), (20, 20, 10))

    def test_bad_bonus_uses_default_with_warning(self):
        roles, err = self._roles({"name": "b", "pattern": "a", "weight": 5, "lead_bonus": True, "senior_bonus": "many"})
        self.assertEqual((roles[0].lead_bonus, roles[0].senior_bonus), (20, 10))
        self.assertIn("b.lead_bonus", err)
        self.assertIn("b.senior_bonus", err)

    def test_invalid_entries_warn_once_each(self):
        roles, err = self._roles(None, "text", {"name": "only-name"}, {"pattern": "only-pattern"},
                                 {"name": "nonstr", "pattern": 5}, {"name": "ok", "pattern": "a", "weight": 1})
        self.assertEqual([r.name for r in roles], ["ok"])
        for expected in ("target_roles[0]", "target_roles[1]", "target_roles[2]", "target_roles[3]", "nonstr.pattern"):
            self.assertIn(expected, err)

    def test_non_string_seniority_patterns_fall_back_to_defaults(self):
        prof = dict(PO_PROFILE, seniority={"lead_pattern": ["chief"], "senior_pattern": 7})
        with use_profile(prof), contextlib.redirect_stderr(io.StringIO()) as err:
            res = run(RoleSeniorityStage(), "Senior Product Owner")
        self.assertIn("seniority:senior", res.tags)
        self.assertIn("seniority.lead_pattern", err.getvalue())

    def test_custom_seniority_patterns(self):
        prof = dict(PO_PROFILE, seniority={"lead_pattern": r"\bchief\b"})
        with use_profile(prof):
            res = run(RoleSeniorityStage(), "Chief Product Owner")
        self.assertIn("seniority:staff_principal_lead", res.tags)
        self.assertEqual(res.score_delta, 55)


class TestContentFallback(unittest.TestCase):
    PROFILE = {
        "target_roles": [
            {
                "name": "lukio_principal",
                "pattern": r"\b(?:rehtori|rektor|principal)\b",
                "weight": 80,
                "require_content": r"\blukio\b",
            },
            {
                "name": "principal",
                "pattern": r"\b(?:rehtori|rektor|koulunjohtaja|oppilaitosjohtaja)\b",
                "weight": 55,
            },
        ],
    }

    def test_gated_role_falls_back_to_lower_role(self):
        role = match_target_role("Ammattikoulun rehtori", self.PROFILE, "Ammattikoulu etsii rehtoria.")
        self.assertEqual(role.name, "principal")

    def test_gated_role_wins_when_content_matches(self):
        role = match_target_role("Lukion rehtori", self.PROFILE, "Lukio etsii rehtoria.")
        self.assertEqual(role.name, "lukio_principal")

    def test_no_content_keeps_highest_weight_behavior(self):
        role = match_target_role("Ammattikoulun rehtori", self.PROFILE)
        self.assertEqual(role.name, "lukio_principal")

    def test_title_stage_uses_content_fallback(self):
        with use_profile(self.PROFILE):
            result = run(TitleFilterStage(), "Ammattikoulun rehtori", "Ammattikoulu etsii rehtoria.")
        self.assertTrue(result.should_continue)

    def test_role_stage_uses_content_fallback(self):
        with use_profile(self.PROFILE):
            res = run(RoleSeniorityStage(), "Ammattikoulun rehtori", "Ammattikoulu etsii rehtoria.")
        self.assertIn("role:principal", res.tags)


class TestTitleFilterTargetRoles(unittest.TestCase):
    def test_target_role_passes_without_tech_terms(self):
        with use_profile(PO_PROFILE):
            self.assertTrue(run(TitleFilterStage(), "Product Owner", "Own the backlog.").should_continue)

    def test_non_target_non_technical_role_dropped(self):
        with use_profile(PO_PROFILE):
            self.assertFalse(run(TitleFilterStage(), "Chief of Staff", "Support the CEO.").should_continue)

    def test_negative_role_not_rescued(self):
        prof = {"target_roles": [{"name": "x", "pattern": r"\bbarista\b", "weight": -10}]}
        with use_profile(prof):
            self.assertFalse(run(TitleFilterStage(), "Barista", "Coffee.").should_continue)


SALES_PROFILE = {
    "target_roles": [
        {
            "name": "generic_sales",
            "pattern": r"\b(?:key\s+account|sales)\s+manager\b|\bmyyntipäällikkö\b",
            "weight": 6,
            "override_title_exclude": True,
            "require_content": r"\beducation\b|\bschools?\b|\bopetus\b|\boppilait\w*",
        }
    ]
}


class TestRequireContent(unittest.TestCase):
    def test_gated_title_only_passes_with_matching_content(self):
        stage = TitleFilterStage()
        with use_profile(SALES_PROFILE):
            self.assertFalse(run(stage, "Key Account Manager", "Sell to data centres.").should_continue)
            self.assertTrue(run(stage, "Key Account Manager", "Sell to schools and education providers.").should_continue)
            # titles the built-in exclusion list knows (sales/account manager)
            self.assertFalse(run(stage, "Sales Manager", "").should_continue)
            # Finnish title bypasses the English exclusion list, but not the gate
            self.assertFalse(run(stage, "Myyntipäällikkö", "").should_continue)
            self.assertTrue(run(stage, "Myyntipäällikkö", "Myyt oppimisalustoja oppilaitoksille.").should_continue)

    def test_role_score_follows_require_content(self):
        stage = RoleSeniorityStage()
        with use_profile(SALES_PROFILE):
            res = run(stage, "Key Account Manager", "Sell to schools.")
            self.assertIn("role:generic_sales", res.tags)
            self.assertEqual(res.score_delta, 6)
            res = run(stage, "Key Account Manager", "Sell to data centres.")
            self.assertNotIn("role:generic_sales", res.tags)
            self.assertEqual(res.score_delta, 0)


class TestTitleExclusionOverride(unittest.TestCase):
    PROFILE = {
        "target_roles": [
            {
                "name": "license_compliance",
                "pattern": r"\bopen\s+source\s+(?:counsel|legal)\b|\bcommercial\s+licensing\b",
                "weight": 35,
                "override_title_exclude": True,
            },
            {"name": "product_manager", "pattern": r"\bproduct\s+manager\b", "weight": 40},
            {"name": "legal_demoted", "pattern": r"\b(?:employment|legal)\s+counsel\b", "weight": -10,
             "override_title_exclude": True},
        ],
    }

    def test_opted_in_role_bypasses_hard_exclusion(self):
        with use_profile(self.PROFILE):
            self.assertTrue(run(TitleFilterStage(), "Senior Open Source Counsel").should_continue)
            self.assertTrue(run(TitleFilterStage(), "Commercial Licensing Manager").should_continue)

    def test_other_excluded_titles_still_dropped(self):
        with use_profile(self.PROFILE):
            # product_manager matches but did not opt in -> "pricing" exclusion still applies
            self.assertFalse(run(TitleFilterStage(), "Product Manager, Pricing").should_continue)
            # negative-weight roles never bypass the exclusion
            self.assertFalse(run(TitleFilterStage(), "Employment Counsel").should_continue)
            self.assertFalse(run(TitleFilterStage(), "Legal Counsel").should_continue)

    def test_matching_negative_role_blocks_the_bypass(self):
        with use_profile(self.PROFILE):
            # also matches the demoting legal_demoted role, which takes precedence
            self.assertFalse(run(TitleFilterStage(), "Open Source Legal Counsel").should_continue)

    def test_without_profile_behaviour_unchanged(self):
        with use_profile({}):
            self.assertFalse(run(TitleFilterStage(), "Open Source Counsel").should_continue)


class TestRoleConfigValidation(unittest.TestCase):
    def _profile(self, **role):
        return {"target_roles": [dict({"name": "sales", "pattern": r"\bsales\s+manager\b", "weight": 6,
                                       "override_title_exclude": True}, **role)]}

    def test_invalid_require_content_skips_the_role(self):
        for bad in ("([oops", ["schools"], 5, "", "  ", 0, False, [], {}):
            with use_profile(self._profile(require_content=bad)), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertFalse(run(TitleFilterStage(), "Sales Manager", "Sell to schools.").should_continue, bad)
                res = run(RoleSeniorityStage(), "Sales Manager", "Sell to schools.")
            self.assertEqual(res.score_delta, 0, bad)
            self.assertIn("require_content", err.getvalue(), bad)

    def test_non_boolean_override_is_treated_as_false(self):
        for bad in ("false", "yes", 1):
            with use_profile(self._profile(override_title_exclude=bad)), contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(run(TitleFilterStage(), "Sales Manager", "").should_continue, bad)

    def test_boolean_override_still_bypasses_the_exclusion(self):
        with use_profile(self._profile()):
            self.assertTrue(run(TitleFilterStage(), "Sales Manager", "").should_continue)


if __name__ == "__main__":
    unittest.main()
