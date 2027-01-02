"""Workday ATS source plugin."""

import datetime
import math
import re
import ssl
import sys
import time
import urllib.parse
from typing import Any, List, Optional

from radar.http import FetchError, http_get_json
from radar.models import CompanyTarget, RawJob
from radar.sources._feed import strip_html
from radar.sources.base import BaseSource, parse_job_date

MAX_POSTINGS = 2000
_POSTED_RE = re.compile(r"\bposted\s+(today|yesterday|(\d+)(\+)?\s+days?\s+ago)\b", re.IGNORECASE)


def parse_posted(text: Optional[str], now: Optional[datetime.datetime] = None) -> Optional[str]:
    """Parse Workday's ``postedOn`` label ("Posted Today", "Posted 5 Days Ago") or an ISO date.

    "Posted 30+ Days Ago" is only a lower bound: return None so the freshness
    stage falls back to the date the job was first stored, which keeps ageing
    instead of pinning the job at 30 days forever.
    """
    if not text:
        return None
    iso = parse_job_date(text)
    if iso:
        return iso
    match = _POSTED_RE.search(str(text))
    if not match:
        return None
    token = match.group(1).lower()
    days = {"today": 0, "yesterday": 1}.get(token)
    if days is None:
        if match.group(3):
            return None
        days = int(match.group(2))
    moment = now or datetime.datetime.now(datetime.timezone.utc)
    return (moment - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _as_number(value: Any, default: float) -> float:
    """A finite number from config, else ``default`` (booleans, NaN and inf are rejected)."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


class WorkdaySource(BaseSource):
    """Workday CXS listing, optionally with per-job descriptions.

    Target config: ``ats: workday`` with ``board`` (tenant), ``site`` and
    ``sub_domain``. Extras: ``search_text`` (string, list or ``A OR B``),
    ``max_jobs`` (postings fetched per query, rounded up to whole pages of 20;
    default and maximum 2000),
    ``fetch_details`` (default false), ``max_details`` (default 40) and
    ``detail_delay`` (default 0.2 s). With ``fetch_details`` the posting text
    and posting date (`startDate`) are fetched from the CXS job endpoint.
    """

    ats_name = "workday"
    delay = 0.2

    @staticmethod
    def _option(target: CompanyTarget, key: str, default: int, minimum: int) -> float:
        """Numeric extra; a value that is invalid or below ``minimum`` warns and uses ``default``."""
        raw = target.extra.get(key)
        if raw is None:
            return default
        value = _as_number(raw, math.nan)
        if math.isnan(value) or value < minimum:
            print(f"[-] Warning: {target.id}: invalid {key} {raw!r}; using {default}", file=sys.stderr)
            return default
        return value

    @staticmethod
    def _detail(url: str, headers: dict, ssl_ctx: ssl.SSLContext, posted: Optional[str]):
        """(content, posted date) from one posting; a failed detail request keeps the listing data."""
        try:
            data = http_get_json(url, headers=headers, context=ssl_ctx, retry_429=True)
        except FetchError as e:
            print(f"[-] Workday detail failed: {e}", file=sys.stderr)
            return "", posted
        info = data.get("jobPostingInfo") if isinstance(data, dict) else None
        if not isinstance(info, dict):
            print(f"[-] Workday detail has an unexpected shape: {url}", file=sys.stderr)
            return "", posted
        meta = str(info.get("timeType") or "").strip()
        raw_description = info.get("jobDescription")
        description = strip_html(raw_description) if isinstance(raw_description, str) else ""
        content = "\n".join(part for part in (meta, description) if part)
        # `posted` is a boolean in the CXS response; `startDate` holds the date.
        return content, parse_posted(info.get("startDate")) or parse_posted(info.get("postedOn")) or posted

    def fetch(self, target: CompanyTarget) -> List[RawJob]:
        tenant = target.board or target.id
        site = target.site or "jobs"
        sub_domain = target.sub_domain or "wd5"
        base_host = "myworkdayjobs.com"

        raw_search = target.search_text or target.extra.get("search_text", "")
        if isinstance(raw_search, list):
            queries = [q.strip() for q in raw_search if q.strip()]
        elif " OR " in raw_search:
            queries = [q.strip() for q in raw_search.split(" OR ") if q.strip()]
        elif raw_search:
            queries = [raw_search.strip()]
        else:
            queries = [""]

        cxs_base = f"https://{tenant}.{sub_domain}.{base_host}/wday/cxs/{tenant}/{site}"
        url = f"{cxs_base}/jobs"
        headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        }
        ssl_ctx = ssl.create_default_context()
        try:
            ssl_ctx.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20:DHE+AESGCM:DHE+CHACHA20")
        except Exception:
            pass

        fetch_details = bool(target.extra.get("fetch_details", False))
        max_details = int(self._option(target, "max_details", 40, minimum=0))
        detail_delay = max(0.0, _as_number(target.extra.get("detail_delay", self.delay), self.delay))
        details = 0

        jobs_by_id = {}
        limit = 20  # Workday rejects larger pages
        # Safety stop at 2000 postings per query; `max_jobs` lowers it for big boards.
        max_jobs = int(self._option(target, "max_jobs", MAX_POSTINGS, minimum=1))
        max_pages = max(1, -(-min(MAX_POSTINGS, max_jobs) // limit))  # whole pages, rounded up

        for q in queries:
            offset = 0
            total = 0
            for _ in range(max_pages):
                # A failure on any page raises: a partial board would deactivate the rest of its jobs.
                data = http_get_json(
                    url,
                    json_body={"appliedFacets": {}, "limit": limit, "offset": offset, "searchText": q},
                    headers=headers,
                    context=ssl_ctx,
                    retry_429=True,
                )
                if not isinstance(data, dict) or not isinstance(data.get("jobPostings", []), list):
                    raise FetchError(f"{url}: unexpected Workday response")
                postings = data.get("jobPostings", [])
                if not postings:
                    break
                for item in postings:
                    if not isinstance(item, dict):
                        continue
                    ext_path = item.get("externalPath", "")
                    title = item.get("title", "")
                    if not isinstance(title, str) or not isinstance(ext_path, str) or not title or not ext_path:
                        continue

                    loc = item.get("locationsText", "")
                    remote_type = item.get("remoteType", "")
                    path_loc = ext_path.split("/job/")[1].split("/")[0] if "/job/" in ext_path else ""
                    combined_loc = f"{loc} - {path_loc}" if path_loc and path_loc != loc else loc
                    full_loc = f"{combined_loc} ({remote_type})" if remote_type else combined_loc
                    job_id = ext_path.split("_")[-1] if "_" in ext_path else ext_path
                    raw_id = f"wd_{target.id}_{job_id}"

                    if raw_id not in jobs_by_id:
                        content, posted = "", parse_posted(item.get("postedOn"))
                        if fetch_details and details < max_details:
                            details += 1
                            content, posted = self._detail(
                                f"{cxs_base}{urllib.parse.quote(ext_path, safe='/')}", headers, ssl_ctx, posted)
                            if detail_delay:
                                time.sleep(detail_delay)
                        jobs_by_id[raw_id] = RawJob(
                            id=raw_id,
                            company_id=target.id,
                            title=title,
                            location=full_loc,
                            url=f"https://{tenant}.{sub_domain}.{base_host}/en-US/{site}{ext_path}",
                            content=content,
                            posted_date=posted,
                        )
                offset += limit
                reported = data.get("total", 0)
                # Workday may report the total on the first page only
                total = max(total, reported) if isinstance(reported, int) and not isinstance(reported, bool) else total
                if offset >= total:
                    break
        return list(jobs_by_id.values())
