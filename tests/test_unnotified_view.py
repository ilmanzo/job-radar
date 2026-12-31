"""Tests for the Telegram backlog view: only jobs the sink would actually send."""

import contextlib
import io
import os
import tempfile
import types
import unittest
from unittest.mock import patch

from radar.cli import cmd_review, cmd_stats, cmd_top
from radar.db import get_active_jobs, get_db

TG = {"bot_token": "t", "chat_id": 1, "min_score": 100, "min_salary": 50000}


def _insert(conn, jid, score, notified=None, tags="tech:linux", active=1, match=50, salary=0):
    conn.execute(
        "INSERT INTO jobs (id, company_id, title, location, score, tags, profile_match_pct, "
        "salary_norm_max, notified_at, active) VALUES (?, 'acme', ?, 'Finland', ?, ?, ?, ?, ?, ?)",
        (jid, f"Role {jid}", score, tags, match, salary, notified, active),
    )


class TestTelegramBacklog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = get_db(self.tmp.name)
        _insert(self.conn, "eligible", 150)
        _insert(self.conn, "sent", 150, notified="2026-11-02 10:00:00")
        _insert(self.conn, "low", 80)                                   # below the 100 threshold
        _insert(self.conn, "foreign", 150, tags="tech:linux;loc:foreign_restriction(-40)")
        _insert(self.conn, "nontech", 150, tags="legal:fi_entity", match=0)
        _insert(self.conn, "salary", 80, salary=60000)                  # below threshold, salary qualifies
        _insert(self.conn, "inactive", 150, active=0)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp.name)

    def _run(self, func, cfg=TG, **kwargs):
        out = io.StringIO()
        with patch("radar.cli.get_db", return_value=self.conn), \
                patch("radar.cli.get_telegram_config", return_value=cfg), \
                contextlib.redirect_stdout(out):
            func(types.SimpleNamespace(**kwargs))
        return out.getvalue()

    def _top(self, **kw):
        defaults = dict(min_score=0, home_only=False, by_salary=False, by_profile=False,
                        unnotified=True, has_salary=False, min_salary=0, min_match=0,
                        company=None, limit=25, by_newest=False, since=None)
        return self._run(cmd_top, **{**defaults, **kw})

    def test_backlog_is_what_the_sink_would_send(self):
        text = self._top()
        self.assertIn("Telegram backlog: 2 job(s) would be sent", text)
        self.assertIn("Role eligible", text)
        self.assertIn("Role salary", text)          # salary >= min_salary qualifies
        self.assertNotIn("Role sent", text)         # already notified
        self.assertNotIn("Role low", text)          # below the notify threshold
        self.assertNotIn("Role foreign", text)      # foreign-restricted
        self.assertNotIn("Role nontech", text)      # no tech relevance
        self.assertNotIn("Role inactive", text)

    def test_review_unnotified_uses_the_same_set(self):
        text = self._run(cmd_review, min_score=0, unnotified=True, by_newest=False, since=None, limit=10)
        self.assertIn("Telegram backlog: 2 job(s) would be sent", text)
        self.assertIn("Role eligible", text)
        self.assertNotIn("Role low", text)

    def test_stats_counts_the_backlog(self):
        text = self._run(cmd_stats)
        self.assertIn("Telegram backlog (would be sent): 2", text)

    def test_not_configured_shows_no_backlog(self):
        text = self._top(cfg={"bot_token": None, "chat_id": None, "min_score": 100, "min_salary": None})
        self.assertIn("not configured", text)
        self.assertNotIn("Role eligible", text)

    def test_no_threshold_shows_no_backlog(self):
        text = self._top(cfg={"bot_token": "t", "chat_id": 1, "min_score": None, "min_salary": None})
        self.assertIn("no notify score threshold", text)
        self.assertNotIn("Role eligible", text)

    def test_top_without_flag_is_unchanged(self):
        text = self._top(unnotified=False)
        self.assertNotIn("Telegram backlog", text)
        self.assertIn("Role sent", text)
        self.assertIn("Role low", text)

    def test_plain_unnotified_query_is_still_never_notified(self):
        # `notify` relies on this SQL filter; the CLI adds the sink rules on top.
        rows = get_active_jobs(self.conn, unnotified=True)
        self.assertEqual({r["id"] for r in rows}, {"eligible", "low", "foreign", "nontech", "salary"})


if __name__ == "__main__":
    unittest.main()
