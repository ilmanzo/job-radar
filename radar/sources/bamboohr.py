"""BambooHR careers source (public JSON endpoints).

BambooHR-hosted career sites expose open positions as JSON:

* listing: ``https://<company>.bamboohr.com/careers/list``
* detail:  ``https://<company>.bamboohr.com/careers/<id>/detail``

The listing carries title, department, employment type and location; the detail
adds the full HTML description and posting date. Target config: ``ats: bamboohr``
and ``board: <company>`` or a full host. Optional ``max_details`` (default 60)
caps detail requests. Listing failures raise FetchError so stored jobs are not
deactivated; a failed detail only loses that posting's description.
"""

import math
import sys
import time
from typing import Any, Dict, List
from urllib.parse import quote, urlparse

from radar.http import FetchError, http_get_json
from radar.models import CompanyTarget, RawJob
from radar.sources._feed import BROWSER_HEADERS, strip_html
from radar.sources.base import BaseSource, parse_job_date

HEADERS = {**BROWSER_HEADERS, "Accept": "application/json"}


def bamboohr_host(board: str) -> str:
    """Host of a board given as ``acme``, ``acme.bamboohr.com`` or a full URL (any case)."""
    board = str(board or "").strip()
    try:
        host = (urlparse(board if "//" in board else f"//{board}").hostname or "").strip()
    except ValueError:
        host = ""
    if not host:
        raise FetchError(f"bamboohr: invalid board {board!r}")
    return host if "." in host else f"{host}.bamboohr.com"


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _location(item: Dict[str, Any]) -> str:
    ats = _as_dict(item.get("atsLocation"))
    loc = _as_dict(item.get("location"))
    parts = [
        ats.get("city") or loc.get("city"),
        ats.get("state") or loc.get("state"),
        ats.get("country") or loc.get("addressCountry"),
    ]
    places = list(dict.fromkeys(p.strip() for p in parts if isinstance(p, str) and p.strip()))
    place = ", ".join(places)
    if item.get("isRemote") and "remote" not in place.lower():
        return f"{place} (Remote)" if place else "Remote"
    return place


def _job_id(item: Any) -> str:
    """Posting id as text: a non-empty string or an integer (0 is valid), else ""."""
    value = item.get("id") if isinstance(item, dict) else None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value).strip()


def _valid_items(listing: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Unique listing entries that are objects with an id and a non-empty string title."""
    items, seen = [], set()
    for item in listing.get("result") or []:
        jid = _job_id(item)
        title = item.get("jobOpeningName") if jid else None
        if jid and jid not in seen and isinstance(title, str) and title.strip():
            seen.add(jid)
            items.append(item)
    return items


def _max_details(target: CompanyTarget) -> int:
    """``max_details`` extra: null or missing is 60; invalid or negative values warn and use 60."""
    raw = (target.extra or {}).get("max_details")
    if raw is None:
        return 60
    number = float("nan") if isinstance(raw, bool) else None
    if number is None:
        try:
            number = float(raw)
        except (TypeError, ValueError):
            number = float("nan")
    if not math.isfinite(number) or number < 0:
        print(f"[-] Warning: {target.id}: invalid max_details {raw!r}; using 60", file=sys.stderr)
        return 60
    return int(number)


def parse_bamboohr_jobs(listing: Dict[str, Any], details: Dict[str, Dict[str, Any]],
                        target: CompanyTarget, host: str) -> List[RawJob]:
    """Convert a validated listing and any successfully fetched details to RawJobs."""
    jobs: List[RawJob] = []
    for item in _valid_items(listing):
        jid = _job_id(item)
        title = item["jobOpeningName"].strip()
        detail = _as_dict(_as_dict(_as_dict(details.get(jid)).get("result")).get("jobOpening"))
        meta = " / ".join(v for v in (item.get("departmentLabel"), item.get("employmentStatusLabel"))
                          if isinstance(v, str) and v.strip())
        raw_description = detail.get("description")
        description = strip_html(raw_description) if isinstance(raw_description, str) else ""
        content = "\n".join(v for v in (meta, description) if v)
        jobs.append(
            RawJob(
                id=f"bamboohr_{target.id}_{jid}",
                company_id=target.id,
                title=title,
                location=_location(item),
                url=f"https://{host}/careers/{quote(jid, safe='')}",
                content=content,
                posted_date=parse_job_date(detail.get("datePosted")),
            )
        )
    return jobs


class BambooHRSource(BaseSource):
    ats_name = "bamboohr"
    delay = 0.2

    def fetch(self, target: CompanyTarget) -> List[RawJob]:
        host = bamboohr_host(target.board or target.id)
        max_details = _max_details(target)

        listing = http_get_json(f"https://{host}/careers/list", headers=HEADERS, retry_429=True)
        if not isinstance(listing, dict) or not isinstance(listing.get("result"), list):
            raise FetchError(f"{host}: unexpected BambooHR listing response (no result list)")

        details: Dict[str, Dict[str, Any]] = {}
        # Untitled or id-less entries are skipped first so they cannot use up the detail budget.
        for item in _valid_items(listing)[:max_details]:
            jid = _job_id(item)
            try:
                detail = http_get_json(f"https://{host}/careers/{quote(jid, safe='')}/detail",
                                       headers=HEADERS, retry_429=True)
            except FetchError as e:
                print(f"[-] BambooHR detail failed ({host}/{jid}): {e}", file=sys.stderr)
            else:
                if isinstance(detail, dict):
                    details[jid] = detail
            if self.delay:
                time.sleep(self.delay)
        return parse_bamboohr_jobs(listing, details, target, host)
