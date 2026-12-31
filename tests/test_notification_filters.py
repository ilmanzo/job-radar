"""Tests for sink notification suppression on foreign EU single-country remote roles."""

import contextlib
import io
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

from radar.models import Job, ProfileMatch, SalaryInfo
from radar.sinks.desktop_sink import DesktopSink
from radar.sinks.telegram_sink import TelegramSink
from telegram_notify import notify_new_jobs


def make_dummy_job(job_id: str, score: int, tags: list, title: str = "Senior Systems Engineer", location: str = "Remote, United Kingdom") -> Job:
    job = Job(
        id=job_id,
        company_id="gitlab",
        title=title,
        location=location,
        url=f"https://example.com/jobs/{job_id}",
        score=score,
        tags=tags,
    )
    job.salary = SalaryInfo()
    job.profile = ProfileMatch(match_pct=90, matched_skills=["Linux", "eBPF"])
    return job


class TestNotificationSinks(unittest.TestCase):
    @patch("radar.sinks.telegram_sink.send_telegram_message")
    def test_telegram_sink_filters_foreign_restriction(self, mock_send):
        mock_send.return_value = True
        sink = TelegramSink()

        job_uk = make_dummy_job("j1", 80, ["loc:foreign_restriction(-40)", "role:systems"], title="UK Only Role")
        job_it = make_dummy_job("j2", 80, ["loc:home_country", "role:systems"], title="Italy Remote Role")

        ctx = {"min_score": 70, "force_notify": True}
        sink.export([job_uk, job_it], ctx)

        self.assertTrue(mock_send.called)
        call_arg = mock_send.call_args[0][0]
        self.assertIn("Italy Remote Role", call_arg)
        self.assertNotIn("UK Only Role", call_arg)
        self.assertIn("Job Radar: 1 New Top Matches", call_arg)

    @patch("radar.sinks.telegram_sink.send_telegram_message")
    def test_telegram_short_list_is_one_message_without_skills(self, mock_send):
        mock_send.return_value = True
        jobs = [make_dummy_job(f"j{i}", 70 + i, ["loc:home_country"], title=f"Role {i}", location="Helsinki, Finland") for i in range(20)]
        TelegramSink().export(jobs, {"min_score": 70, "force_notify": True})

        self.assertEqual(mock_send.call_count, 1)
        text = mock_send.call_args[0][0]
        self.assertIn("Job Radar: 20 New Top Matches", text)
        for i in range(20):
            self.assertIn(f"Role {i}", text)
        self.assertNotIn("Linux", text)   # matched skills are no longer shown
        self.assertNotIn("<code>", text)

    @patch("radar.sinks.telegram_sink.send_telegram_message")
    def test_telegram_sink_splits_by_length_and_marks_only_sent(self, mock_send):
        from radar.db import get_db, upsert_job

        conn = get_db(":memory:")
        jobs = [make_dummy_job(f"j{i}", 70 + i, ["loc:home_country"], title=f"Role {i} " + "x" * 120) for i in range(60)]
        for j in jobs:
            upsert_job(conn, j)
        mock_send.side_effect = [True, False]  # second message fails
        TelegramSink().export(jobs, {"min_score": 70, "db_conn": conn})

        self.assertEqual(mock_send.call_count, 2)
        first = mock_send.call_args_list[0][0][0]
        self.assertIn("Role 59", first)  # best score leads
        self.assertNotIn("Role 0 ", first)
        first_count = first.count('href="https://example.com/jobs/')
        self.assertTrue(0 < first_count < len(jobs))
        notified = {r[0] for r in conn.execute("SELECT id FROM jobs WHERE notified_at IS NOT NULL")}
        self.assertEqual(notified, {f"j{i}" for i in range(len(jobs) - first_count, len(jobs))})

    def test_split_messages_fits_limit_and_keeps_every_job(self):
        from radar.sinks.telegram_sink import MAX_MESSAGE_VISIBLE_CHARS, _visible_length, format_jobs_html, split_messages

        jobs = [make_dummy_job(f"j{i}", 100, ["loc:home_country"], title=f"Role {i} " + "y" * 100) for i in range(60)]
        chunks = split_messages(jobs)
        self.assertGreater(len(chunks), 1)
        self.assertEqual([j.id for c in chunks for j in c], [j.id for j in jobs])
        for c in chunks[:-1]:
            self.assertLessEqual(_visible_length(format_jobs_html(c)), MAX_MESSAGE_VISIBLE_CHARS)
            self.assertGreater(_visible_length(format_jobs_html(c + [chunks[chunks.index(c) + 1][0]])), MAX_MESSAGE_VISIBLE_CHARS)

    def test_oversized_job_still_gets_its_own_message(self):
        from radar.sinks.telegram_sink import split_messages

        big = make_dummy_job("big", 100, [], title="T" * 5000)
        small = make_dummy_job("small", 90, [], title="Small")
        chunks = split_messages([big, small])
        self.assertEqual([[j.id for j in c] for c in chunks], [["big"], ["small"]])

    def test_format_escapes_url(self):
        from radar.sinks.telegram_sink import format_jobs_html

        job = make_dummy_job("j1", 80, [])
        job.url = 'https://x.com/?a=1&b="2"'
        self.assertIn('href="https://x.com/?a=1&amp;b=&quot;2&quot;"', format_jobs_html([job]))

    @patch("radar.sinks.telegram_sink.send_telegram_message")
    def test_telegram_sink_skips_when_all_foreign_restriction(self, mock_send):
        mock_send.return_value = True
        sink = TelegramSink()

        job_uk = make_dummy_job("j1", 100, ["loc:foreign_restriction(-40)"])
        job_pl = make_dummy_job("j2", 100, ["loc:foreign_restriction(-40)"])

        ctx = {"min_score": 70, "force_notify": True}
        sink.export([job_uk, job_pl], ctx)

        self.assertFalse(mock_send.called)

    @patch("telegram_notify.send_telegram_message")
    def test_legacy_wrapper_filters_foreign_restriction(self, mock_send):
        job_uk = make_dummy_job("j1", 100, ["loc:foreign_restriction(-40)"])
        res = notify_new_jobs([job_uk])
        self.assertFalse(res)
        self.assertFalse(mock_send.called)

    @patch("radar.sinks.telegram_sink.urllib.request.urlopen")
    def test_telegram_http_error_body_is_logged(self, mock_open):
        err = HTTPError(
            "https://api.telegram.org/botX/sendMessage",
            400,
            "Bad Request",
            {},
            io.BytesIO(json.dumps({"ok": False, "description": "Bad Request: chat not found"}).encode()),
        )
        mock_open.side_effect = err
        from radar.sinks.telegram_sink import send_telegram_message
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            ok = send_telegram_message("<b>x</b>", token="t", chat_id=1)
        self.assertFalse(ok)
        self.assertIn("HTTP 400: Bad Request: chat not found", out.getvalue())

    @patch("subprocess.run")
    @patch("shutil.which", return_value="/usr/bin/notify-send")
    def test_desktop_sink_filters_foreign_restriction(self, mock_which, mock_run):
        sink = DesktopSink()
        job_uk = make_dummy_job("j1", 120, ["loc:foreign_restriction(-40)"])
        job_it = make_dummy_job("j2", 75, ["loc:home_country"])

        sink.export([job_uk, job_it], {})
        self.assertTrue(mock_run.called)
        args = mock_run.call_args[0][0]
        self.assertIn("[75]", args[1])
        self.assertNotIn("[120]", args[1])


    @patch("subprocess.run")
    @patch("shutil.which", return_value="/usr/bin/notify-send")
    def test_desktop_sink_only_announces_new_jobs(self, mock_which, mock_run):
        old = make_dummy_job("old", 120, ["loc:home_country"])
        new = make_dummy_job("new", 75, ["loc:home_country"])
        DesktopSink().export([old, new], {"new_job_ids": {"new"}})
        self.assertIn("[75]", mock_run.call_args[0][0][1])
        mock_run.reset_mock()
        DesktopSink().export([old], {"new_job_ids": set()})
        self.assertFalse(mock_run.called)
        DesktopSink().export([old], {"new_job_ids": set(), "force_notify": True})
        self.assertTrue(mock_run.called)

    @patch("radar.sinks.telegram_sink.send_telegram_message")
    def test_telegram_sink_filters_jobs_without_tech_or_profile_relevance(self, mock_send):
        sink = TelegramSink()
        # High score purely from tier, legal entity, freshness, but zero profile/role/tech match
        bogus_job = make_dummy_job("b1", 100, ["tier:big_tech", "legal:home_entity", "age:fresh(<7d)"], title="Wind Technician")
        bogus_job.profile = ProfileMatch(match_pct=0, matched_skills=[])

        ctx = {"min_score": 70, "force_notify": True}
        sink.export([bogus_job], ctx)
        self.assertFalse(mock_send.called)

        # Adding a tech or role tag or profile match qualifies it
        qualified_job = make_dummy_job("q1", 100, ["tier:big_tech", "legal:home_entity", "role:systems_platform"], title="Systems Engineer")
        qualified_job.profile = ProfileMatch(match_pct=0, matched_skills=[])
        mock_send.return_value = True
        sink.export([qualified_job], ctx)
        self.assertTrue(mock_send.called)

    @patch("subprocess.run")
    @patch("shutil.which", return_value="/usr/bin/notify-send")
    def test_desktop_sink_filters_jobs_without_tech_or_profile_relevance(self, mock_which, mock_run):
        sink = DesktopSink()
        bogus_job = make_dummy_job("b1", 100, ["tier:big_tech", "legal:home_entity"], title="Wind Technician")
        bogus_job.profile = ProfileMatch(match_pct=0, matched_skills=[])

        sink.export([bogus_job], {"force_notify": True})
        self.assertFalse(mock_run.called)


if __name__ == "__main__":
    unittest.main()
