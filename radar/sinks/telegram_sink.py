"""Telegram bot notification sink plugin."""

import html
import json
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

from radar.config import get_telegram_config
from radar.models import Job
from radar.sinks.base import BaseSink


def get_telegram_creds() -> Tuple[Optional[str], Optional[int]]:
    """Retrieve Telegram bot token and chat ID from configuration or environment."""
    cfg = get_telegram_config()
    return cfg.get("bot_token"), cfg.get("chat_id")


def send_telegram_message(text: str, token: Optional[str] = None, chat_id: Optional[int] = None) -> bool:
    """Send HTML message via Telegram Bot API."""
    cfg_token, cfg_chat = get_telegram_creds()
    token = token or cfg_token
    chat_id = chat_id or cfg_chat

    if not token or not chat_id:
        print("[-] Telegram notification skipped: No bot token or chat ID found in environment or config.", file=sys.stderr)
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("ok", False)
    except urllib.error.HTTPError as e:
        # Telegram puts the useful reason in the JSON body (e.g. "chat not found",
        # "not enough rights to send text messages to the chat").
        description = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
            try:
                description = str(json.loads(body).get("description") or "")
            except ValueError:
                description = body.strip()
        except Exception:
            pass
        detail = f"HTTP {e.code}"
        if description:
            detail += f": {description}"
        print(f"[-] Error sending Telegram message: {detail}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"[-] Error sending Telegram message: {e}", file=sys.stderr)
        return False


MAX_MESSAGE_VISIBLE_CHARS = 3900
_TAG_RE = re.compile(r"<[^>]+>")


def _visible_length(text: str) -> int:
    """Approximate Telegram's message length count after HTML entity parsing."""
    return len(html.unescape(_TAG_RE.sub("", text)))


def _format_job_block(j: Job) -> str:
    comp = html.escape(j.company_id.capitalize())
    title = html.escape(j.title)
    loc = html.escape(j.location)
    url = html.escape(j.url, quote=True)
    sal = html.escape(j.salary.display or "")
    lines = [
        f"⚡ <b>[{j.score} pts | {j.profile.match_pct}% match] {comp}</b>",
        f'  <a href="{url}">{title}</a>',
    ]
    meta_line = f"  📍 {loc}"
    if sal and sal != "None":
        meta_line += f" | 💰 <b>{sal}</b>"
    lines.append(meta_line)
    return "\n".join(lines)


def format_jobs_html(jobs: List[Job], header: Optional[str] = None) -> str:
    """Format job list into clean Telegram HTML message (one message, no splitting)."""
    count = len(jobs)
    if header:
        header_text = f"<b>{html.escape(header)}</b>"
    else:
        header_text = f"🎯 <b>Job Radar: {count} New Top Matches</b>"

    parts = [header_text, *(_format_job_block(j) for j in jobs)]
    return "\n\n".join(parts).strip()


def split_messages(jobs: List[Job]) -> List[List[Job]]:
    """Split ranked jobs into messages that fit Telegram's visible-text limit.

    Keeps the daily list in one message until the limit is reached. A single job
    longer than the limit becomes a message of its own rather than being dropped.
    """
    chunks: List[List[Job]] = []
    current: List[Job] = []
    used = 0  # visible characters of the blocks in `current`, without header and separators
    for job in jobs:
        size = _visible_length(_format_job_block(job))
        header = _visible_length(f"🎯 <b>Job Radar: {len(current) + 1} New Top Matches</b>")
        if current and header + used + size + 2 * (len(current) + 1) > MAX_MESSAGE_VISIBLE_CHARS:
            chunks.append(current)
            current, used = [], 0
        current.append(job)
        used += size
    if current:
        chunks.append(current)
    return chunks


def send_jobs(jobs: List[Job], token: Optional[str] = None, chat_id: Optional[int] = None) -> List[Job]:
    """Send jobs best-score-first, split only by Telegram's length limit.

    Returns the jobs whose message was delivered.
    """
    ranked = sorted(jobs, key=lambda j: j.score, reverse=True)
    sent: List[Job] = []
    for chunk in split_messages(ranked):
        if not send_telegram_message(format_jobs_html(chunk), token=token, chat_id=chat_id):
            break
        sent.extend(chunk)
    return sent


def telegram_eligible(job: Job, min_score: int, min_salary: Optional[int]) -> bool:
    """Whether TelegramSink would alert for this job at these thresholds.

    Shared with the CLI backlog view: foreign-restricted jobs, jobs without
    technical/profile relevance and jobs under the score threshold (unless
    their salary reaches min_salary) are skipped by the sink.
    """
    # Drop jobs locked to foreign EU countries that don't hire in the configured country
    if any("loc:foreign_restriction" in t for t in job.tags):
        return False

    # Drop jobs without technical or profile qualification
    # (prevents company tier/entity bonuses + freshness from triggering alerts on non-technical roles)
    has_tech_relevance = (
        bool(job.profile and job.profile.match_pct > 0)
        or any(t.startswith(("role:", "tech:", "semantic:")) for t in job.tags)
    )
    if not has_tech_relevance:
        return False

    if job.score >= min_score:
        return True
    return bool(min_salary is not None and job.salary.norm_max_eur and job.salary.norm_max_eur >= min_salary)


class TelegramSink(BaseSink):
    name = "telegram"

    def export(self, jobs: List[Job], context: Dict[str, Any]):
        if not jobs:
            return

        tg_cfg = get_telegram_config()
        min_score = context.get("min_score")
        if min_score is None:
            min_score = tg_cfg["min_score"]
        if min_score is None:
            print("[-] Telegram: no score threshold (--notify-min-score or JOB_RADAR_NOTIFY_MIN_SCORE); skipping.", file=sys.stderr)
            return

        min_salary = tg_cfg["min_salary"]
        force = context.get("force_notify", False)
        conn = context.get("db_conn")

        eligible_jobs = []
        for j in jobs:
            if not telegram_eligible(j, min_score, min_salary):
                continue
            if force:
                eligible_jobs.append(j)
            elif conn:
                row = conn.execute("SELECT notified_at FROM jobs WHERE id = ?", (j.id,)).fetchone()
                if row and row["notified_at"] is None:
                    eligible_jobs.append(j)
            else:
                eligible_jobs.append(j)

        if not eligible_jobs:
            return

        sent = send_jobs(eligible_jobs)
        if sent:
            print(f"[+] Dispatched Telegram alert for {len(sent)}/{len(eligible_jobs)} roles.")
            if conn:
                from radar.db import mark_notified
                mark_notified(conn, [j.id for j in sent])
