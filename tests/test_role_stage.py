"""RoleSeniorityStage must follow the profile's target_roles."""

import contextlib
import io
import os
import unittest
from unittest.mock import patch

import yaml

from radar.models import CompanyTarget, Job, PipelineContext, RawJob
from radar.pipeline.role import RoleSeniorityStage, get_target_roles, match_target_role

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

if __name__ == "__main__":
    unittest.main()
