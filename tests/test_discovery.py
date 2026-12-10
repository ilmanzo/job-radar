"""Tests for Himalayas and ATS board discovery."""

import io
import os
import tempfile
import unittest
from unittest.mock import patch

from radar.discovery import (
    add_target_definition,
    candidate_slugs,
    format_discovery_digest_telegram,
    probe_ats,
    probe_company_cli,
    query_himalayas,
    resolve_digest_country,
    resolve_digest_queries,
    run_discovery_digest,
    write_discovery_digest_obsidian,
)
from radar.db import (
    get_all_discoveries,
    get_db,
    get_unalerted_discoveries,
    mark_discoveries_alerted,
    record_discovery,
)
from radar.http import FetchError


class TestDiscovery(unittest.TestCase):
    def test_candidate_slugs(self):
        slugs = candidate_slugs("collabora")
        self.assertIn("collabora", slugs)

        multi = candidate_slugs("arista-networks", "Arista Networks")
        self.assertIn("arista-networks", multi)
        self.assertIn("aristanetworks", multi)
        self.assertIn("arista", multi)

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_greenhouse(self, mock_get):
        mock_get.return_value = {"jobs": [{"id": 1}, {"id": 2}]}
        res = probe_ats("gitlab")
        self.assertEqual(res, ("greenhouse", "gitlab", 2))

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_lever(self, mock_get):
        def side_effect(url, **kwargs):
            if "greenhouse.io" in url:
                raise FetchError("404", status=404)
            if "api.lever.co" in url:
                return [{"id": "post-1"}]
            raise FetchError("404", status=404)

        mock_get.side_effect = side_effect
        res = probe_ats("collabora")
        self.assertEqual(res, ("lever", "collabora", 1))

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_ashby(self, mock_get):
        def side_effect(url, **kwargs):
            if "ashbyhq.com" in url:
                return {"data": {"jobBoard": {"jobPostings": [{"id": "1"}, {"id": "2"}, {"id": "3"}]}}}
            raise FetchError("404", status=404)

        mock_get.side_effect = side_effect
        res = probe_ats("clickhouse")
        self.assertEqual(res, ("ashby", "clickhouse", 3))

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_smartrecruiters(self, mock_get):
        def side_effect(url, **kwargs):
            if "smartrecruiters.com" in url:
                return {"totalFound": 12, "content": [{"id": "x"}]}
            raise FetchError("404", status=404)

        mock_get.side_effect = side_effect
        res = probe_ats("aristanetworks")
        self.assertEqual(res, ("smartrecruiters", "aristanetworks", 12))

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_workable(self, mock_get):
        def side_effect(url, **kwargs):
            if "workable.com" in url:
                return {"jobs": [{"id": "w1"}]}
            raise FetchError("404", status=404)

        mock_get.side_effect = side_effect
        res = probe_ats("tuxcare")
        self.assertEqual(res, ("workable", "tuxcare", 1))

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_recruitee(self, mock_get):
        def side_effect(url, **kwargs):
            if "recruitee.com" in url:
                return {"offers": [{"id": "r1"}]}
            raise FetchError("404", status=404)

        mock_get.side_effect = side_effect
        res = probe_ats("tether")
        self.assertEqual(res, ("recruitee", "tether", 1))

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_not_found(self, mock_get):
        mock_get.side_effect = FetchError("404", status=404)
        res = probe_ats("unknown-corp")
        self.assertIsNone(res)

    @patch("radar.discovery.http_get_json")
    def test_query_himalayas_empty(self, mock_get):
        mock_get.return_value = {"totalCount": 0, "jobs": []}
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            query_himalayas("nonexistent_role")
        out = buf.getvalue()
        self.assertIn("No jobs found", out)

    @patch("radar.discovery.probe_ats")
    @patch("radar.discovery.http_get_json")
    def test_query_himalayas_browse_and_probe(self, mock_get, mock_probe):
        mock_get.return_value = {
            "totalCount": 1,
            "jobs": [
                {
                    "title": "Senior Rust Engineer",
                    "companyName": "Bitwarden",
                    "companySlug": "bitwarden",
                    "locationRestrictions": ["United States"],
                }
            ],
        }
        mock_probe.return_value = ("greenhouse", "bitwarden", 35)

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            query_himalayas("rust", limit=10)
        out = buf.getvalue()

        self.assertIn("Bitwarden", out)
        self.assertIn("greenhouse:bitwarden", out)
        self.assertIn("Senior Rust Engineer", out)
        self.assertIn("Quick add:", out)

    @patch("radar.discovery.add_target_definition")
    @patch("radar.discovery.probe_ats")
    @patch("radar.discovery.http_get_json")
    def test_query_himalayas_add_slug(self, mock_get, mock_probe, mock_add):
        mock_get.return_value = {
            "totalCount": 1,
            "jobs": [
                {
                    "title": "Rust Developer",
                    "companyName": "Bitwarden",
                    "companySlug": "bitwarden",
                    "locationRestrictions": ["Remote"],
                }
            ],
        }
        mock_probe.return_value = ("greenhouse", "bitwarden", 35)

        query_himalayas("rust", add_slug="bitwarden")
        mock_add.assert_called_once()
        target = mock_add.call_args[0][0]
        self.assertEqual(target["id"], "bitwarden")
        self.assertEqual(target["ats"], "greenhouse")
        self.assertEqual(target["board"], "bitwarden")

    @patch("radar.discovery.add_target_definition")
    @patch("radar.discovery.probe_ats")
    def test_probe_company_cli(self, mock_probe, mock_add):
        mock_probe.return_value = ("lever", "collabora", 2)

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            probe_company_cli("collabora", add=True)
        out = buf.getvalue()

        self.assertIn("lever", out)
        self.assertIn("collabora", out)
        mock_add.assert_called_once()
        target = mock_add.call_args[0][0]
        self.assertEqual(target["id"], "collabora")
        self.assertEqual(target["ats"], "lever")

    def test_add_target_definition(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            targets_file = os.path.join(tmpdir, "targets.local.yaml")
            with patch("radar.discovery.TARGETS_WRITE_FILE", targets_file), patch(
                "radar.discovery.TARGETS_FILE", targets_file
            ):
                target = {
                    "id": "mockco",
                    "name": "MockCo",
                    "tier": "scaleup",
                    "category": "Testing",
                    "ats": "greenhouse",
                    "board": "mockco",
                    "entity_in_home_country": False,
                    "eor_supported": True,
                    "notes": "Test target",
                }
                added = add_target_definition(target)
                self.assertTrue(added)
                self.assertTrue(os.path.exists(targets_file))

                # Adding again should report duplicate and return False
                added_again = add_target_definition(target)
                self.assertFalse(added_again)

    def test_resolve_digest_queries(self):
        queries = resolve_digest_queries()
        self.assertIsInstance(queries, list)
        self.assertTrue(len(queries) > 0)

    def test_resolve_digest_country(self):
        with patch.dict(os.environ, {"CANDIDATE_COUNTRY": "Italy"}):
            self.assertEqual(resolve_digest_country(), "Italy")

    def test_format_discovery_digest_telegram(self):
        items = [
            {
                "id": "collabora",
                "name": "Collabora",
                "ats": "lever",
                "board": "collabora",
                "openings": 2,
                "sample_role": "Kernel Consultant",
                "query": "kernel",
            }
        ]
        msg = format_discovery_digest_telegram(items)
        self.assertIn("Collabora", msg)
        self.assertIn("lever:collabora", msg)
        self.assertIn("Kernel Consultant", msg)
        self.assertIn("--add collabora", msg)

    def test_write_discovery_digest_obsidian(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("radar.discovery.get_obsidian_vault_path", return_value=tmpdir):
                items = [
                    {
                        "id": "bitwarden",
                        "name": "Bitwarden",
                        "ats": "greenhouse",
                        "board": "bitwarden",
                        "openings": 35,
                        "sample_role": "Rust Engineer",
                        "query": "rust",
                    }
                ]
                filepath = write_discovery_digest_obsidian(items)
                self.assertIsNotNone(filepath)
                self.assertTrue(os.path.exists(filepath))
                with open(filepath, "r", encoding="utf-8") as f:
                    content = f.read()
                self.assertIn("Bitwarden", content)
                self.assertIn("greenhouse", content)

    def test_db_discovery_tracking(self):
        with tempfile.NamedTemporaryFile() as tmp:
            conn = get_db(tmp.name)
            record_discovery(
                conn,
                company_id="acme",
                name="Acme Corp",
                ats="greenhouse",
                board="acme",
                openings=5,
                sample_role="SRE",
                query="sre",
            )
            unalerted = get_unalerted_discoveries(conn)
            self.assertEqual(len(unalerted), 1)
            self.assertEqual(unalerted[0]["id"], "acme")

            mark_discoveries_alerted(conn, ["acme"])
            self.assertEqual(len(get_unalerted_discoveries(conn)), 0)
            all_disc = get_all_discoveries(conn)
            self.assertEqual(len(all_disc), 1)
            self.assertIsNotNone(all_disc[0]["digest_sent_at"])

    @patch("radar.discovery.http_get_json")
    @patch("radar.discovery.probe_ats")
    def test_run_discovery_digest_flow(self, mock_probe, mock_get):
        with tempfile.NamedTemporaryFile() as tmp:
            conn = get_db(tmp.name)
            mock_get.return_value = {
                "totalCount": 1,
                "jobs": [
                    {
                        "companySlug": "newco",
                        "companyName": "NewCo",
                        "title": "Systems Engineer",
                    }
                ],
            }
            mock_probe.return_value = ("ashby", "newco", 4)

            buf = io.StringIO()
            with patch("radar.db.get_db", return_value=conn), patch(
                "radar.discovery.load_tracked_ids", return_value=set()
            ), patch("sys.stdout", buf):
                run_discovery_digest(queries=["systems"], notify=False, obsidian=False)

            out = buf.getvalue()
            self.assertIn("NewCo", out)
            self.assertIn("ashby:newco", out)

            # Second run without force should report no new untracked boards
            buf2 = io.StringIO()
            with patch("radar.db.get_db", return_value=conn), patch(
                "radar.discovery.load_tracked_ids", return_value=set()
            ), patch("sys.stdout", buf2):
                run_discovery_digest(queries=["systems"], notify=False, obsidian=False)

            out2 = buf2.getvalue()
            self.assertIn("No new untracked ATS boards found", out2)

    def test_candidate_slugs_edge_cases(self):
        self.assertEqual(candidate_slugs(""), [])
        self.assertEqual(candidate_slugs("a"), [])
        self.assertEqual(candidate_slugs("   "), [])
        slugs = candidate_slugs("  AcMe-Tech!  ", "AcMe Tech Inc.")
        self.assertIn("acme-tech", slugs)
        self.assertIn("acmetech", slugs)

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_zero_openings_returns_none(self, mock_get):
        mock_get.return_value = {"jobs": []}
        self.assertIsNone(probe_ats("inactive-corp"))

    @patch("radar.discovery.http_get_json")
    def test_probe_ats_malformed_payloads_resilient(self, mock_get):
        for bad_payload in [
            {"data": None},
            {"data": {"jobBoard": None}},
            {"error": "Unauthorized"},
            {},
            [],
        ]:
            mock_get.return_value = bad_payload
            self.assertIsNone(probe_ats("broken-corp"))

    @patch("radar.discovery.fetch_himalayas_jobs")
    def test_query_himalayas_add_slug_not_in_results(self, mock_fetch):
        mock_fetch.return_value = (1, [{"companySlug": "othercorp", "companyName": "Other"}])
        with self.assertRaises(SystemExit) as ctx:
            query_himalayas("rust", add_slug="nonexistent")
        self.assertIn("not found in current search results", str(ctx.exception))

    @patch("radar.discovery.probe_ats", return_value=None)
    @patch("radar.discovery.fetch_himalayas_jobs")
    def test_query_himalayas_add_slug_ats_not_detected(self, mock_fetch, mock_probe):
        mock_fetch.return_value = (1, [{"companySlug": "mycorp", "companyName": "MyCorp", "jobs": [{}]}])
        with self.assertRaises(SystemExit) as ctx:
            query_himalayas("rust", add_slug="mycorp")
        self.assertIn("Could not auto-detect ATS board", str(ctx.exception))

    def test_write_discovery_digest_obsidian_no_vault(self):
        with patch("radar.discovery.get_obsidian_vault_path", return_value=None):
            self.assertIsNone(write_discovery_digest_obsidian([{"id": "x"}]))

    def test_resolve_digest_queries_empty_profile_fallback(self):
        with patch("radar.discovery.load_profile", return_value={}):
            queries = resolve_digest_queries()
            self.assertEqual(queries, ["linux", "kubernetes", "sre", "platform"])

    @patch("radar.discovery.probe_ats")
    @patch("radar.discovery.fetch_himalayas_jobs")
    def test_run_discovery_digest_fetch_error_resilience(self, mock_fetch, mock_probe):
        with tempfile.NamedTemporaryFile() as tmp:
            conn = get_db(tmp.name)
            mock_fetch.side_effect = [
                FetchError("Network down", status=503),
                (1, [{"companySlug": "livecorp", "companyName": "LiveCorp", "title": "SRE"}]),
            ]
            mock_probe.return_value = ("greenhouse", "livecorp", 10)

            buf = io.StringIO()
            with patch("radar.db.get_db", return_value=conn), patch(
                "radar.discovery.load_tracked_ids", return_value=set()
            ), patch("sys.stdout", buf):
                run_discovery_digest(queries=["bad_query", "good_query"], notify=False, obsidian=False)

            out = buf.getvalue()
            self.assertIn("LiveCorp", out)
            self.assertIn("greenhouse:livecorp", out)


