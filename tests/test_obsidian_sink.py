"""Obsidian sink: note name collisions and frontmatter quoting."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

import yaml

from radar.db import get_db, upsert_job
from radar.models import Job, ProfileMatch, SalaryInfo
from radar.sinks.obsidian_sink import ObsidianSink


def make_job(job_id, title, location):
    return Job(
        id=job_id, company_id="acme", title=title, location=location, url="https://x.test/?a=1&b=2",
        score=80, salary=SalaryInfo(), profile=ProfileMatch(),
    )


def frontmatter(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f.read().split("---\n")[1])


class TestObsidianSink(unittest.TestCase):
    def test_same_title_different_jobs_get_separate_stable_notes(self):
        berlin = make_job("a1", 'Staff "Platform" Engineer', "Berlin")
        lisbon = make_job("b2", 'Staff "Platform" Engineer', "Lisbon")
        with tempfile.TemporaryDirectory() as vault:
            ObsidianSink().export([berlin, lisbon], {"vault_path": vault})
            offers = os.path.join(vault, "jobs", "offers")
            files = sorted(os.listdir(offers))
            self.assertEqual(len(files), 2)
            by_loc = {frontmatter(os.path.join(offers, f))["location"]: f for f in files}
            self.assertEqual(set(by_loc), {"Berlin", "Lisbon"})
            self.assertEqual(frontmatter(os.path.join(offers, by_loc["Berlin"]))["title"], 'Staff "Platform" Engineer')

            # Re-export in reverse order: each job keeps its own note.
            ObsidianSink().export([lisbon, berlin], {"vault_path": vault})
            self.assertEqual(sorted(os.listdir(offers)), files)
            for loc, f in by_loc.items():
                self.assertEqual(frontmatter(os.path.join(offers, f))["location"], loc)

    def test_user_notes_survive_reexport(self):
        job = make_job("a1", "SRE", "Berlin")
        with tempfile.TemporaryDirectory() as vault:
            ObsidianSink().export([job], {"vault_path": vault})
            path = os.path.join(vault, "jobs", "offers", os.listdir(os.path.join(vault, "jobs", "offers"))[0])
            with open(path, encoding="utf-8") as f:
                text = f.read()
            with open(path, "w", encoding="utf-8") as f:
                f.write(text.split("## My Notes")[0] + "## My Notes\nmy secret note\n")
            ObsidianSink().export([job], {"vault_path": vault})
            with open(path, encoding="utf-8") as f:
                self.assertIn("my secret note", f.read())

    def test_stale_notes_are_archived_when_jobs_disappear(self):
        job = make_job("a1", "SRE", "Berlin")
        with tempfile.TemporaryDirectory() as vault:
            ObsidianSink().export([job], {"vault_path": vault})
            offers = os.path.join(vault, "jobs", "offers")
            note_file = os.path.join(offers, os.listdir(offers)[0])
            meta = frontmatter(note_file)
            self.assertEqual(meta["status"], "new")
            self.assertEqual(meta["active"], True)

            # Job disappears from snapshot: note should be archived
            ObsidianSink().export([], {"vault_path": vault})
            meta = frontmatter(note_file)
            self.assertEqual(meta["status"], "archived")
            self.assertEqual(meta["active"], False)
            self.assertIn("archived_date", meta)

    def test_applied_notes_become_closed_when_archived(self):
        job = make_job("a1", "SRE", "Berlin")
        with tempfile.TemporaryDirectory() as vault:
            ObsidianSink().export([job], {"vault_path": vault})
            offers = os.path.join(vault, "jobs", "offers")
            note_file = os.path.join(offers, os.listdir(offers)[0])
            with open(note_file, "r", encoding="utf-8") as f:
                content = f.read()
            with open(note_file, "w", encoding="utf-8") as f:
                f.write(content.replace('status: "new"', 'status: "applied"'))

            # Disappears: applied jobs should transition to closed
            ObsidianSink().export([], {"vault_path": vault})
            meta = frontmatter(note_file)
            self.assertEqual(meta["status"], "closed")
            self.assertEqual(meta["active"], False)
            self.assertIn("archived_date", meta)


class TestObsidianDiscoveryDates(unittest.TestCase):
    def _export(self, jobs, conn=None):
        vault = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, vault, ignore_errors=True)
        ctx = {"vault_path": vault}
        if conn is not None:
            ctx["db_conn"] = conn
        ObsidianSink().export(jobs, ctx)
        return vault

    def test_note_has_created_at_and_first_seen(self):
        conn = get_db(":memory:")
        job = make_job("a1", "Platform Engineer", "Berlin")
        job.first_seen = "2026-01-02 03:04:05"
        upsert_job(conn, job)
        vault = self._export([job], conn)
        offers = os.path.join(vault, "jobs", "offers")
        meta = frontmatter(os.path.join(offers, os.listdir(offers)[0]))
        self.assertEqual(meta["first_seen"], "2026-01-02 03:04:05")
        self.assertGreater(meta["created_at"], "2026-01-02 03:04:05")

    def test_dashboard_lists_newest_additions_by_created_at(self):
        conn = get_db(":memory:")
        old, new = make_job("a1", "Old Role", "Berlin"), make_job("b2", "New Role", "Berlin")
        for job in (old, new):
            upsert_job(conn, job)
        conn.execute("UPDATE jobs SET created_at = '2026-11-01 10:00:00' WHERE id = 'a1'")
        conn.execute("UPDATE jobs SET created_at = '2026-11-09 10:00:00' WHERE id = 'b2'")
        vault = self._export([old, new], conn)
        with open(os.path.join(vault, "jobs", "Job Radar Dashboard.md"), encoding="utf-8") as f:
            text = f.read()
        section = text[text.index("Newest Additions (Static Table)"):]
        self.assertLess(section.index("New Role"), section.index("Old Role"))
        self.assertIn("2026-11-09", section)

    def test_newest_table_links_to_sanitized_company_note_name(self):
        job = make_job("a1", "SRE", "Berlin")
        intel = {"acme": {"name": "Acme/Labs: A|B"}}
        with patch("radar.sinks.obsidian_sink.load_all_intel", return_value=intel):
            vault = self._export([job])
        with open(os.path.join(vault, "jobs", "Job Radar Dashboard.md"), encoding="utf-8") as f:
            text = f.read()
        section = text[text.index("Newest Additions (Static Table)"):]
        row = next(line for line in section.splitlines() if "SRE" in line)
        self.assertNotIn("Acme/Labs", row)
        self.assertNotIn("A|B", row)
        self.assertEqual(row.count("|"), 7)

    def test_null_created_at_is_not_written_as_none(self):
        conn = get_db(":memory:")
        job = make_job("a1", "SRE", "Berlin")
        job.first_seen = "2026-01-02 03:04:05"
        upsert_job(conn, job)
        conn.execute("UPDATE jobs SET created_at = NULL WHERE id = 'a1'")
        vault = self._export([job], conn)
        offers = os.path.join(vault, "jobs", "offers")
        meta = frontmatter(os.path.join(offers, os.listdir(offers)[0]))
        self.assertEqual(meta["created_at"], "")
        with open(os.path.join(vault, "jobs", "Job Radar Dashboard.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("None", text)
        self.assertIn("2026-01-02", text[text.index("Newest Additions (Static Table)"):])


if __name__ == "__main__":
    unittest.main()
