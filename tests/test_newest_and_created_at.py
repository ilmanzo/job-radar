"""Tests for created_at (first discovery) and the --by-newest/--since queries."""

import contextlib
import io
import os
import sqlite3
import types
import tempfile
import unittest
from unittest.mock import patch

from radar.cli import cmd_top
from radar.db import get_active_jobs, get_db, upsert_job
from radar.models import Job

OLD_SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, company_id TEXT, title TEXT, location TEXT,
    is_home_direct INTEGER, is_emea_remote INTEGER, score INTEGER, url TEXT,
    tags TEXT, salary_min INTEGER DEFAULT 0, salary_max INTEGER DEFAULT 0,
    salary_currency TEXT DEFAULT '', salary_display TEXT DEFAULT '',
    salary_norm_max INTEGER DEFAULT 0, profile_match_pct INTEGER DEFAULT 0,
    matched_skills TEXT DEFAULT '', pitch_bullets TEXT DEFAULT '',
    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    active INTEGER DEFAULT 1, notified_at TIMESTAMP DEFAULT NULL,
    status TEXT DEFAULT 'new'
)
"""


def _insert(conn, jid, score, created, first_seen=None):
    conn.execute(
        "INSERT INTO jobs (id, company_id, title, location, score, first_seen, created_at, "
        "active) VALUES (?, 'c', ?, 'Finland', ?, ?, ?, 1)",
        (jid, jid, score, first_seen, created),
    )


class TestCreatedAtAndNewest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = get_db(self.tmp.name)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp.name)

    def test_new_inserts_get_created_at_and_keep_it_on_upsert(self):
        job = Job(id="j1", company_id="c", title="Role", location="Finland", url="", first_seen="2026-01-02 03:04:05")
        upsert_job(self.conn, job)
        row = self.conn.execute("SELECT created_at FROM jobs WHERE id='j1'").fetchone()
        self.assertTrue(row["created_at"])
        created = row["created_at"]
        job.title = "Role updated"
        upsert_job(self.conn, job)
        row = self.conn.execute("SELECT created_at, title FROM jobs WHERE id='j1'").fetchone()
        self.assertEqual(row["created_at"], created)
        self.assertEqual(row["title"], "Role updated")

    def test_by_newest_orders_by_created_at_then_score(self):
        _insert(self.conn, "a", 120, "2026-11-01 10:00:00")
        _insert(self.conn, "b", 90, "2026-11-03 10:00:00")
        _insert(self.conn, "c", 150, "2026-11-03 09:00:00")
        self.conn.commit()
        rows = get_active_jobs(self.conn, by_newest=True)
        self.assertEqual([r["id"] for r in rows], ["b", "c", "a"])

    def test_since_filters_on_created_at(self):
        _insert(self.conn, "old", 100, "2026-11-01 10:00:00")
        _insert(self.conn, "new", 100, "2026-11-12 10:00:00")
        _insert(self.conn, "mid", 100, "2026-11-05 10:00:00")
        self.conn.commit()
        rows = get_active_jobs(self.conn, since="2026-11-05", by_newest=True)
        self.assertEqual([r["id"] for r in rows], ["new", "mid"])

    def test_created_at_is_discovery_not_posting_date(self):
        # first_seen holds the posting date when the feed has one; created_at is when we stored it.
        job = Job(id="old-post", company_id="c", title="Role", location="Finland", url="", first_seen="2026-01-02 03:04:05")
        upsert_job(self.conn, job)
        row = self.conn.execute("SELECT first_seen, created_at FROM jobs WHERE id='old-post'").fetchone()
        self.assertEqual(row["first_seen"], "2026-01-02 03:04:05")
        self.assertGreater(row["created_at"], "2026-01-02 03:04:05")

    def test_top_by_newest_shows_added_column(self):
        _insert(self.conn, "a", 120, "2026-11-01 10:00:00")
        _insert(self.conn, "b", 90, "2026-11-03 10:00:00")
        self.conn.commit()
        args = types.SimpleNamespace(
            min_score=0, home_only=False, by_salary=False, by_profile=False, unnotified=False, by_newest=True, since=None,
            has_salary=False, min_salary=0, min_match=0, company=None, limit=10,
        )
        out = io.StringIO()
        with patch("radar.cli.get_db", return_value=self.conn), contextlib.redirect_stdout(out):
            cmd_top(args)
        text = out.getvalue()
        self.assertIn("ADDED", text)
        self.assertLess(text.index("2026-11-03"), text.index("2026-11-01"))

    def test_migration_adds_and_backfills_created_at(self):
        self.conn.close()
        path = self.tmp.name
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE jobs")
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO jobs (id, company_id, title, location, score, first_seen, last_seen, active) "
            "VALUES ('old', 'c', 'Old role', 'Finland', 80, '2026-10-01 08:00:00', '2026-11-01 08:00:00', 1)"
        )
        conn.commit()
        conn.close()
        conn = get_db(path)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
        self.assertIn("created_at", cols)
        row = conn.execute("SELECT created_at FROM jobs WHERE id='old'").fetchone()
        self.assertEqual(row["created_at"], "2026-10-01 08:00:00")
        self.conn = conn


if __name__ == "__main__":
    unittest.main()
