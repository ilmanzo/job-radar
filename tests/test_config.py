"""Tests for decoupled configuration loaders, environment variable resolution, and bugfixes."""

import os
import unittest
from unittest.mock import patch

from radar.config import (
    find_tech_matches,
    get_candidate_info,
    get_location_config,
    get_obsidian_vault_path,
    get_salary_expectations,
    get_telegram_config,
    load_dotenv_if_present,
    load_profile,
    load_tech_stack,
)
from radar.db import get_db
from radar.models import CompanyTarget, Job, PipelineContext, RawJob
from radar.pipeline.contract import ContractStage
from radar.pipeline.freshness import FreshnessStage
from radar.pipeline.location import LocationStage
from radar.pipeline.profile import evaluate_profile
from radar.pipeline.role import RoleSeniorityStage
from radar.pipeline.salary import SalaryStage
from radar.pipeline.title import TitleFilterStage


class TestConfigAndEnvironment(unittest.TestCase):
    def test_telegram_creds_no_hardcoded_chat_id(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("radar.config.load_settings", return_value={}):
                cfg = get_telegram_config()
                self.assertIsNone(cfg.get("chat_id"))

    def test_telegram_creds_from_env(self):
        env_vars = {
            "TELEGRAM_BOT_TOKEN": "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
            "TELEGRAM_CHAT_ID": "987654321",
            "JOB_RADAR_NOTIFY_MIN_SCORE": "90",
            "JOB_RADAR_NOTIFY_MIN_SALARY": "140000",
        }
        with patch.dict(os.environ, env_vars, clear=True):
            cfg = get_telegram_config()
            self.assertEqual(cfg["bot_token"], "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11")
            self.assertEqual(cfg["chat_id"], 987654321)
            self.assertEqual(cfg["min_score"], 90)
            self.assertEqual(cfg["min_salary"], 140000)

    def test_obsidian_vault_path_env_override(self):
        custom_path = "/tmp/my_custom_vault"
        with patch.dict(os.environ, {"OBSIDIAN_VAULT_PATH": custom_path}, clear=True):
            resolved = get_obsidian_vault_path()
            self.assertEqual(resolved, custom_path)

    def test_candidate_info_defaults(self):
        cand = get_candidate_info()
        self.assertIn("name", cand)
        self.assertIn("headline", cand)
        self.assertIn("location", cand)
        self.assertTrue(cand["name"])

    def test_salary_expectations_tiers(self):
        tiers = get_salary_expectations()
        self.assertIn("high", tiers)
        self.assertIn("mid", tiers)
        self.assertIn("low", tiers)
        self.assertGreater(tiers["high"], tiers["low"])

    def test_salary_stage_thresholds(self):
        stage = SalaryStage()
        ctx = PipelineContext(target=CompanyTarget(id="test", name="Test"))

        # Job matching baseline 85k exactly -> should receive positive bonus (+15), not penalty
        raw_85 = RawJob(id="1", company_id="test", title="Dev", location="Remote", url="", content="€85,000 - €95,000")
        job_85 = Job(id="1", company_id="test", title="Dev", location="Remote", url="")
        res_85 = stage.process(raw_85, job_85, ctx)
        self.assertEqual(res_85.score_delta, 15)

        # Job below 85k baseline (e.g. 70k) -> should receive penalty (-10)
        raw_70 = RawJob(id="2", company_id="test", title="Dev", location="Remote", url="", content="€60,000 - €70,000")
        job_70 = Job(id="2", company_id="test", title="Dev", location="Remote", url="")
        res_70 = stage.process(raw_70, job_70, ctx)
        self.assertEqual(res_70.score_delta, -10)

    @patch("radar.pipeline.contract.load_profile", return_value={})
    def test_contract_stage_drops_b2b(self, _mock_profile):
        stage = ContractStage()
        target = CompanyTarget(id="test", name="Test", tier="scaleup")
        ctx = PipelineContext(target=target)

        # Standard role passes
        raw_perm = RawJob(id="p1", company_id="test", title="Staff Engineer", location="Remote", url="", content="Full-time permanent role")
        job_perm = Job(id="p1", company_id="test", title="Staff Engineer", location="Remote", url="")
        res_perm = stage.process(raw_perm, job_perm, ctx)
        self.assertTrue(res_perm.should_continue)

        # B2B in title dropped
        raw_b2b_title = RawJob(id="b1", company_id="test", title="Staff Engineer (Freelance / B2B)", location="Remote", url="", content="Work with our team")
        job_b2b_title = Job(id="b1", company_id="test", title="Staff Engineer (Freelance / B2B)", location="Remote", url="")
        res_b2b_title = stage.process(raw_b2b_title, job_b2b_title, ctx)
        self.assertFalse(res_b2b_title.should_continue)

        # B2B / Partita IVA in content dropped
        raw_b2b_content = RawJob(id="b2", company_id="test", title="Staff Engineer", location="Remote", url="", content="Requires Partita IVA or independent contractor agreement")
        job_b2b_content = Job(id="b2", company_id="test", title="Staff Engineer", location="Remote", url="")
        res_b2b_content = stage.process(raw_b2b_content, job_b2b_content, ctx)
        self.assertFalse(res_b2b_content.should_continue)

    def test_evaluate_profile_pitch_bullets_generic(self):
        res = evaluate_profile("eBPF Kernel Engineer", "Working on Linux kernel tracing and uprobes.")
        self.assertGreater(res.match_pct, 0)
        self.assertTrue(len(res.pitch_bullets) > 0)
        for b in res.pitch_bullets:
            self.assertIsInstance(b, str)

    def test_evaluate_profile_python_and_cloud(self):
        res = evaluate_profile("Cloud Platform Engineer", "Developing distributed cloud infrastructure with Python and AWS.")
        self.assertGreater(res.match_pct, 0)
        matched_str = " ".join(res.matched_skills)
        self.assertIn("Python", matched_str)
        self.assertIn("Cloud", matched_str)

    def test_location_config_from_env(self):
        env_vars = {
            "CANDIDATE_COUNTRY": "Germany",
            "CANDIDATE_ALLOWED_COUNTRIES": "Austria, Switzerland",
        }
        with patch.dict(os.environ, env_vars, clear=True):
            loc_cfg = get_location_config()
            self.assertEqual(loc_cfg["home_country"], "Germany")
            self.assertEqual(loc_cfg["allowed_countries"], ["Austria", "Switzerland"])

    def test_location_stage_with_custom_country(self):
        env_vars = {
            "CANDIDATE_COUNTRY": "Germany",
            "CANDIDATE_ALLOWED_COUNTRIES": "Austria",
            "CANDIDATE_REMOTE_ONLY": "false",
        }
        with patch.dict(os.environ, env_vars, clear=True):
            stage = LocationStage()
            target = CompanyTarget(id="testcomp", name="Test Comp")
            ctx = PipelineContext(target=target)

            raw_de = RawJob(id="1", company_id="testcomp", title="Systems Engineer", location="Berlin, Germany", url="")
            job_de = Job(id="1", company_id="testcomp", title="Systems Engineer", location="Berlin, Germany", url="")
            res_de = stage.process(raw_de, job_de, ctx)
            self.assertTrue(res_de.should_continue)
            self.assertEqual(res_de.score_delta, 25)
            self.assertIn("loc:home_country", res_de.tags)
            self.assertTrue(job_de.is_home_direct)

            raw_uk = RawJob(id="2", company_id="testcomp", title="Systems Engineer (Remote, UK only)", location="London, UK", url="")
            job_uk = Job(id="2", company_id="testcomp", title="Systems Engineer (Remote, UK only)", location="London, UK", url="")
            res_uk = stage.process(raw_uk, job_uk, ctx)
            self.assertTrue(res_uk.should_continue)
            self.assertEqual(res_uk.score_delta, -40)
            self.assertIn("loc:foreign_restriction(-40)", res_uk.tags)

    def test_location_no_false_positive_on_common_words(self):
        stage = LocationStage()
        target = CompanyTarget(id="testcomp", name="Test Comp")
        ctx = PipelineContext(target=target)

        # "status", "focus", "bonus" contain "us" as substring, but must NOT trigger US foreign lock
        raw = RawJob(
            id="status1",
            company_id="testcomp",
            title="Status Monitoring Platform Engineer (EMEA Remote)",
            location="Remote, Europe",
            url="",
        )
        job = Job(id="status1", company_id="testcomp", title=raw.title, location=raw.location, url="")
        res = stage.process(raw, job, ctx)
        self.assertTrue(res.should_continue)
        self.assertNotIn("loc:foreign_restriction(-40)", res.tags)
        self.assertNotIn("loc:foreign_restriction(-40)", res.tags)
        self.assertEqual(res.score_delta, 10)  # emea_remote bonus

    def test_location_eu_and_bare_remote_are_emea_remote(self):
        target = CompanyTarget(id="testcomp", name="Test Comp")
        ctx = PipelineContext(target=target)
        with patch.dict(os.environ, {"CANDIDATE_COUNTRY": "Germany", "CANDIDATE_REMOTE_ONLY": "false"}, clear=True):
            for loc in ("Remote (EU)", "Remote - EU", "European Union", "Fully Remote", "Remote"):
                raw = RawJob(id="e", company_id="testcomp", title="Platform Engineer", location=loc, url="")
                res = LocationStage().process(raw, Job(id="e", company_id="testcomp", title=raw.title, location=loc, url=""), ctx)
                self.assertTrue(res.should_continue, loc)
                self.assertIn("loc:emea_remote", res.tags, loc)

    def test_location_eu_regex_not_substring(self):
        target = CompanyTarget(id="testcomp", name="Test Comp")
        with patch.dict(os.environ, {"CANDIDATE_COUNTRY": "Germany", "CANDIDATE_REMOTE_ONLY": "false"}, clear=True):
            raw = RawJob(id="e", company_id="testcomp", title="Platform Engineer", location="Remote - Peru", url="")
            res = LocationStage().process(raw, Job(id="e", company_id="testcomp", title=raw.title, location=raw.location, url=""), PipelineContext(target=target))
            self.assertFalse(res.should_continue)

    def test_location_stage_remote_only_filters(self):
        stage = LocationStage()
        target = CompanyTarget(id="testcomp", name="Test Comp")
        ctx = PipelineContext(target=target)

        env_strict_remote = {
            "CANDIDATE_COUNTRY": "Italy",
            "CANDIDATE_ALLOWED_COUNTRIES": "Italy",
            "CANDIDATE_REMOTE_ONLY": "true",
            "CANDIDATE_CITY": "",
        }
        with patch.dict(os.environ, env_strict_remote, clear=True):
            # Remote Italy passes
            raw_rem = RawJob(id="r1", company_id="testcomp", title="Systems Dev", location="Remote, Italy", url="")
            job_rem = Job(id="r1", company_id="testcomp", title="Systems Dev", location="Remote, Italy", url="")
            res_rem = stage.process(raw_rem, job_rem, ctx)
            self.assertTrue(res_rem.should_continue)

            # Flexible Italy passes
            raw_flex = RawJob(id="r2", company_id="testcomp", title="Systems Dev", location="Flexible - Italy", url="")
            job_flex = Job(id="r2", company_id="testcomp", title="Systems Dev", location="Flexible - Italy", url="")
            res_flex = stage.process(raw_flex, job_flex, ctx)
            self.assertTrue(res_flex.should_continue)

            # On-site / City-bound in Milan (different city, no remote keyword) dropped
            raw_milan = RawJob(id="r3", company_id="testcomp", title="Data Center Tech", location="IT, Milan, Italy", url="")
            job_milan = Job(id="r3", company_id="testcomp", title="Data Center Tech", location="IT, Milan, Italy", url="")
            res_milan = stage.process(raw_milan, job_milan, ctx)
            self.assertFalse(res_milan.should_continue)

            # Hybrid in Rome dropped
            raw_rome_hybrid = RawJob(id="r4", company_id="testcomp", title="Engineer (Hybrid)", location="Rome, Italy", url="")
            job_rome_hybrid = Job(id="r4", company_id="testcomp", title="Engineer (Hybrid)", location="Rome, Italy", url="")
            res_rome_hybrid = stage.process(raw_rome_hybrid, job_rome_hybrid, ctx)
            self.assertFalse(res_rome_hybrid.should_continue)

        # With specific city allowed:
        env_city_remote = {
            "CANDIDATE_COUNTRY": "Italy",
            "CANDIDATE_ALLOWED_COUNTRIES": "Italy",
            "CANDIDATE_REMOTE_ONLY": "true",
            "CANDIDATE_CITY": "Milan",
        }
        with patch.dict(os.environ, env_city_remote, clear=True):
            # Milan hybrid is accepted because it matches candidate home city
            raw_milan_hyb = RawJob(id="r5", company_id="testcomp", title="Dev (Hybrid)", location="Milan, Italy", url="")
            job_milan_hyb = Job(id="r5", company_id="testcomp", title="Dev (Hybrid)", location="Milan, Italy", url="")
            res_milan_hyb = stage.process(raw_milan_hyb, job_milan_hyb, ctx)
            self.assertTrue(res_milan_hyb.should_continue)

            # Rome hybrid is dropped because it's a different city
            raw_rome_hyb = RawJob(id="r6", company_id="testcomp", title="Dev (Hybrid)", location="Rome, Italy", url="")
            job_rome_hyb = Job(id="r6", company_id="testcomp", title="Dev (Hybrid)", location="Rome, Italy", url="")
            res_rome_hyb = stage.process(raw_rome_hyb, job_rome_hyb, ctx)
            self.assertFalse(res_rome_hyb.should_continue)

    def test_freshness_unparseable_date_is_neutral(self):
        stage = FreshnessStage()
        raw = RawJob(id="f1", company_id="testcomp", title="Systems Engineer", location="Remote", url="", posted_date="invalid-date")
        job = Job(id="f1", company_id="testcomp", title=raw.title, location=raw.location, url="")
        ctx = PipelineContext(target=CompanyTarget(id="testcomp", name="Test Comp"), first_seen=None)
        res = stage.process(raw, job, ctx)
        self.assertTrue(res.should_continue)
        self.assertEqual(res.score_delta, 0)
        self.assertNotIn("age:fresh(<7d)", res.tags)

    def test_db_schema_indexes_exist(self):
        conn = get_db(":memory:")
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        index_names = {r["name"] for r in rows}
        self.assertIn("idx_jobs_active_score", index_names)
        self.assertIn("idx_jobs_company", index_names)
        self.assertIn("idx_jobs_salary", index_names)

    def test_tech_stack_loading_and_matching(self):
        tech_list = load_tech_stack()
        self.assertGreater(len(tech_list), 10)
        matches = find_tech_matches("We build cloud platform systems in C, Python, and Rust.")
        self.assertEqual(matches, ["c", "cloud", "python", "rust"])

    def test_role_seniority_stage_tech_tagging(self):
        stage = RoleSeniorityStage()
        target = CompanyTarget(id="testcomp", name="Test Comp")
        ctx = PipelineContext(target=target)

        raw = RawJob(
            id="t1",
            company_id="testcomp",
            title="Systems Engineer",
            location="Remote",
            url="",
            content="Working on cloud automation with Python, Rust, and low-level C internals.",
        )
        job = Job(id="t1", company_id="testcomp", title=raw.title, location=raw.location, url="")
        res = stage.process(raw, job, ctx)
        self.assertTrue(res.should_continue)
        self.assertIn("tech:c,cloud,python,rust", res.tags)
        # 30 (systems) + 20 (4 tech matches * 5) = 50
        self.assertEqual(res.score_delta, 50)

    def test_ambiguous_tech_needs_tech_context(self):
        for text in ("We go the extra mile. Plan C.", "Let's go to market", "Go for it", "Vitamin C is good"):
            self.assertEqual(find_tech_matches(text), [], text)
        for text, want in (
            ("Skills: Go, Rust", "go"), ("Senior Go developer", "go"), ("services in Go", "go"),
            ("Golang services", "go"), ("C/C++ firmware", "c"), ("written in C", "c"),
        ):
            self.assertIn(want, find_tech_matches(text), text)

    def test_tech_stack_word_boundaries(self):
        matches = find_tech_matches("Monitoring system status and focus with cargo economic tools.")
        self.assertNotIn("c", matches)
        self.assertNotIn("go", matches)

    def test_title_filter_stage_tech_stack_pass(self):
        stage = TitleFilterStage()
        target = CompanyTarget(id="testcomp", name="Test Comp")
        ctx = PipelineContext(target=target)

        raw = RawJob(
            id="tf1",
            company_id="testcomp",
            title="Core Platform Specialist",
            location="Remote",
            url="",
            content="Heavy use of eBPF and Linux kernel tracing.",
        )
        job = Job(id="tf1", company_id="testcomp", title=raw.title, location=raw.location, url="")
        res = stage.process(raw, job, ctx)
        self.assertTrue(res.should_continue)


if __name__ == "__main__":
    unittest.main()


class TestBadConfigFiles(unittest.TestCase):
    def test_broken_yaml_raises_config_error_naming_file(self):
        import tempfile
        from radar.config import ConfigError, _read_yaml_cached

        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("candidate:\n\t bad: [unclosed\n")
        cache = {"mtime": None, "data": None}
        with self.assertRaises(ConfigError) as cm:
            _read_yaml_cached(f.name, cache, "profile", {})
        self.assertIn(f.name, str(cm.exception))

    def test_missing_configured_file_raises(self):
        from radar.config import ConfigError, _read_yaml_cached

        with self.assertRaises(ConfigError):
            _read_yaml_cached("/nonexistent/profile.yaml", {"mtime": None, "data": None}, "profile", {})

    def test_unset_path_and_empty_file_use_default(self):
        import tempfile
        from radar.config import _read_yaml_cached

        self.assertEqual(_read_yaml_cached(None, {"mtime": None, "data": None}, "x", {}), {})
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            pass
        self.assertEqual(_read_yaml_cached(f.name, {"mtime": None, "data": None}, "x", {"d": 1}), {"d": 1})

    def test_broken_targets_raises_config_error(self):
        import tempfile
        from unittest.mock import patch
        import radar.config as cfg

        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("companies:\n  - [broken yaml\n")
        with patch.object(cfg, "TARGETS_FILE", f.name), self.assertRaises(cfg.ConfigError) as cm:
            cfg.load_targets()
        self.assertIn("targets", str(cm.exception))
        self.assertIn(f.name, str(cm.exception))

    def test_broken_countries_raises_config_error(self):
        import tempfile
        from unittest.mock import patch
        import radar.config as cfg

        cfg.load_countries.cache_clear()
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("countries:\n  italy:\n  - [broken\n")
        try:
            with patch.object(cfg, "COUNTRIES_FILE", f.name), self.assertRaises(cfg.ConfigError) as cm:
                cfg.load_countries()
            self.assertIn("countries", str(cm.exception))
            self.assertIn(f.name, str(cm.exception))
        finally:
            cfg.load_countries.cache_clear()

    def test_broken_legacy_telegram_json_raises_config_error(self):
        import tempfile
        from unittest.mock import patch
        import radar.config as cfg

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write("{invalid json")
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CONFIG_JSON": f.name}):
            with self.assertRaises(cfg.ConfigError) as cm:
                cfg.get_telegram_config()
            self.assertIn(f.name, str(cm.exception))


class TestDecideLocation(unittest.TestCase):
    def facts(self, **kw):
        from radar.pipeline.location import LocationFacts

        base = dict(direct_home=False, direct_allowed=False, remote=False, geo_remote=False, hybrid_or_onsite=False,
                    matches_home_city=False, has_different_city=False, non_eu=False, global_or_emea=False,
                    foreign_countries=frozenset())
        return LocationFacts(**{**base, **kw})

    def test_verdicts(self):
        from radar.pipeline.location import decide_location as d

        self.assertEqual(d(self.facts(direct_home=True, direct_allowed=True), False), "home")
        self.assertEqual(d(self.facts(direct_allowed=True), False), "allowed")
        self.assertEqual(d(self.facts(remote=True, foreign_countries=frozenset({"poland"})), False), "foreign")
        self.assertEqual(d(self.facts(remote=True, geo_remote=True), False), "emea")
        foreign_ok = dict(foreign_countries=frozenset({"poland"}), foreign_onsite_ok=True)
        self.assertEqual(d(self.facts(hybrid_or_onsite=True, **foreign_ok), False), "foreign_onsite")
        self.assertEqual(d(self.facts(remote=True, geo_remote=True, **foreign_ok), False), "foreign_onsite")
        self.assertIsNone(d(self.facts(hybrid_or_onsite=True, **foreign_ok), True))  # remote_only still drops on-site
        self.assertIsNone(d(self.facts(remote=True), False))  # remote keyword, no region/country
        self.assertIsNone(d(self.facts(), False))
        self.assertIsNone(d(self.facts(direct_home=True, hybrid_or_onsite=True), True))  # remote_only: hybrid elsewhere
        self.assertEqual(d(self.facts(direct_home=True, hybrid_or_onsite=True, matches_home_city=True), True), "home")
        self.assertIsNone(d(self.facts(remote=True, geo_remote=True, non_eu=True), False))
        self.assertEqual(d(self.facts(remote=True, geo_remote=True, non_eu=True, global_or_emea=True), False), "emea")


class TestFragileConfigPatterns(unittest.TestCase):
    def test_invalid_skill_pattern_names_the_skill(self):
        from radar.config import ConfigError
        from radar.pipeline.profile import get_active_skill_matrix

        prof = {"skill_matrix": [{"name": "Broken", "pattern": "(unclosed", "weight": 10}]}
        with patch("radar.pipeline.profile.load_profile", return_value=prof):
            with self.assertRaises(ConfigError) as cm:
                get_active_skill_matrix()
        self.assertIn("Broken", str(cm.exception))

    def test_tech_pattern_with_inline_flag_does_not_break_other_patterns(self):
        import radar.config as cfg

        items = [{"name": "a", "pattern": "(?i)alpha"}, {"name": "b", "pattern": r"\bbeta\b"}]
        parsed = [{"name": i["name"], "pattern": i["pattern"]} for i in items]
        with patch.dict(cfg._TECH_STACK_CACHE, {"mtime": cfg._mtime(cfg.TECH_STACK_FILE), "data": parsed, "compiled": None}):
            self.assertEqual(cfg.find_tech_matches("Alpha and beta"), ["a", "b"])
