"""Tests for the --unnotified view of `top`/`review` and the backlog count in `stats`."""

import contextlib
import io
import os
import tempfile
import types
import unittest
from unittest.mock import patch

from radar.cli import cmd_review, cmd_stats, cmd_top
from radar.db import get_active_jobs, get_db


def _insert(conn, jid, score, notified=None, active=1):
    conn.execute(
        "INSERT INTO jobs (id, company_id, title, location, score, notified_at, active) "
        "VALUES (?, 'acme', ?, 'Finland', ?, ?, ?)",
        (jid, f"Role {jid}", score, notified, active),
    )


class TestUnnotifiedView(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = get_db(self.tmp.name)
        _insert(self.conn, "sent", 150, notified="2026-11-02 10:00:00")
        _insert(self.conn, "pending", 120)
        _insert(self.conn, "inactive", 130, active=0)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp.name)

    def _run(self, func, **kwargs):
        args = types.SimpleNamespace(**kwargs)
        out = io.StringIO()
        with patch("radar.cli.get_db", return_value=self.conn), contextlib.redirect_stdout(out):
            func(args)
        return out.getvalue()

    def _top(self, unnotified):
        return self._run(
            cmd_top, min_score=0, home_only=False, by_salary=False, by_profile=False, unnotified=unnotified,
            has_salary=False, min_salary=0, min_match=0, company=None, limit=10,
        )

    def test_default_query_lists_everything_active(self):
        rows = get_active_jobs(self.conn)
        self.assertEqual({r["id"] for r in rows}, {"sent", "pending"})

    def test_unnotified_only_returns_active_jobs_never_sent(self):
        rows = get_active_jobs(self.conn, unnotified=True)
        self.assertEqual([r["id"] for r in rows], ["pending"])

    def test_top_unnotified_prints_backlog_only(self):
        text = self._top(unnotified=True)
        self.assertIn("Telegram backlog", text)
        self.assertIn("Role pending", text)
        self.assertNotIn("Role sent", text)

    def test_top_without_flag_is_unchanged(self):
        text = self._top(unnotified=False)
        self.assertNotIn("Telegram backlog", text)
        self.assertIn("Role sent", text)
        self.assertIn("Role pending", text)

    def test_review_unnotified(self):
        text = self._run(cmd_review, min_score=0, unnotified=True, limit=10)
        self.assertIn("Telegram backlog", text)
        self.assertIn("Role pending", text)
        self.assertNotIn("Role sent", text)

    def test_stats_reports_backlog(self):
        with patch.dict(os.environ, {"CANDIDATE_COUNTRY": "Finland"}):
            text = self._run(cmd_stats)
        self.assertIn("Not yet notified: 1", text)


if __name__ == "__main__":
    unittest.main()
