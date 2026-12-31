"""Tests for the DB-only `notify` command."""

import contextlib
import io
import os
import tempfile
import types
import unittest
from unittest.mock import patch

from radar.cli import cmd_notify
from radar.db import get_db

TG = {"bot_token": "t", "chat_id": 1, "min_score": 100, "min_salary": None}


def _insert(conn, jid, score, notified=None, tags="tech:linux", pad=""):
    conn.execute(
        "INSERT INTO jobs (id, company_id, title, location, score, tags, profile_match_pct, "
        "notified_at, active) VALUES (?, 'acme', ?, 'Finland', ?, ?, 50, ?, 1)",
        (jid, f"Role {jid}{pad}", score, tags, notified),
    )


class TestNotifyCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.conn = get_db(self.tmp.name)

    def tearDown(self):
        self.conn.close()
        os.unlink(self.tmp.name)

    def _notify(self, cfg=TG, send=None, notify_min_score=None, dry_run=False):
        out, err = io.StringIO(), io.StringIO()
        with patch("radar.cli.get_db", return_value=self.conn), \
                patch("radar.cli.get_telegram_config", return_value=cfg), \
                patch("radar.sinks.telegram_sink.get_telegram_config", return_value=cfg), \
                patch("radar.sinks.telegram_sink.send_telegram_message", **(send or {"return_value": True})) as mock_send, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cmd_notify(types.SimpleNamespace(notify_min_score=notify_min_score, dry_run=dry_run))
        return mock_send, out.getvalue(), err.getvalue()

    def _notified(self):
        return {r[0] for r in self.conn.execute("SELECT id FROM jobs WHERE notified_at IS NOT NULL")}

    def test_sends_pending_jobs_and_marks_them(self):
        _insert(self.conn, "eligible", 150)
        _insert(self.conn, "sent", 150, notified="2026-11-02 10:00:00")
        _insert(self.conn, "low", 80)
        _insert(self.conn, "foreign", 150, tags="tech:linux;loc:foreign_restriction(-40)")
        self.conn.commit()
        mock_send, _, _ = self._notify()
        self.assertEqual(mock_send.call_count, 1)
        text = mock_send.call_args[0][0]
        self.assertIn("Role eligible", text)
        for other in ("Role low", "Role foreign", "Role sent"):
            self.assertNotIn(other, text)
        self.assertEqual(self._notified(), {"eligible", "sent"})
        mock_send, out, _ = self._notify()          # nothing left to send
        self.assertFalse(mock_send.called)
        self.assertIn("No pending Telegram alerts", out)

    def test_failed_message_stays_pending_for_the_next_run(self):
        for i in range(12):
            _insert(self.conn, f"j{i}", 150 + i, pad=" " + "x" * 450)   # too long for one message
        self.conn.commit()
        mock_send, _, _ = self._notify(send={"side_effect": [True, False]})
        self.assertEqual(mock_send.call_count, 2)
        first = mock_send.call_args_list[0][0][0]
        sent = {f"j{i}" for i in range(12) if f"Role j{i} " in first}
        self.assertTrue(sent and len(sent) < 12)
        self.assertIn("Role j11 ", first)   # best score leads
        self.assertEqual(self._notified(), sent)
        mock_send, _, _ = self._notify()    # the rest goes out on the next run
        self.assertEqual(mock_send.call_count, 1)
        self.assertEqual(len(self._notified()), 12)

    def test_dry_run_sends_and_marks_nothing(self):
        _insert(self.conn, "eligible", 150)
        self.conn.commit()
        mock_send, out, _ = self._notify(dry_run=True)
        self.assertFalse(mock_send.called)
        self.assertIn("1 job(s) would be sent", out)
        self.assertIn("Role eligible", out)
        self.assertEqual(self._notified(), set())

    def test_notify_min_score_overrides_the_threshold(self):
        _insert(self.conn, "low", 80)
        self.conn.commit()
        mock_send, out, _ = self._notify()
        self.assertFalse(mock_send.called)
        mock_send, _, _ = self._notify(notify_min_score=50)
        self.assertIn("Role low", mock_send.call_args[0][0])
        self.assertEqual(self._notified(), {"low"})

    def test_not_configured_sends_nothing(self):
        _insert(self.conn, "eligible", 150)
        self.conn.commit()
        mock_send, _, err = self._notify(cfg={**TG, "bot_token": None})
        self.assertFalse(mock_send.called)
        self.assertIn("not configured", err)

    def test_no_threshold_sends_nothing(self):
        _insert(self.conn, "eligible", 150)
        self.conn.commit()
        mock_send, _, err = self._notify(cfg={**TG, "min_score": None})
        self.assertFalse(mock_send.called)
        self.assertIn("no notify score threshold", err)
        mock_send, _, _ = self._notify(cfg={**TG, "min_score": None}, notify_min_score=100)
        self.assertTrue(mock_send.called)


if __name__ == "__main__":
    unittest.main()
