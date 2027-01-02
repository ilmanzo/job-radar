"""Oracle Recruiting Cloud candidate experience sites (recruitingCEJobRequisitions REST API).

Target fields: ``url`` (REST host), ``board`` (site number, e.g. CX_1),
``site_url`` (candidate site used for job links), and ``search_text`` (location
filter). Optional extras: ``keyword``, ``sort_by``, ``page_size`` (default 25,
maximum 100) and ``max_jobs`` (default 1000). ``page_size`` and ``max_jobs``
must be positive integers (null uses the default). ``location`` holds the
primary location only; other locations are listed in the content.
"""

import time
import urllib.parse
from typing import Any, List

from radar.http import FetchError, http_get_json
from radar.models import CompanyTarget, RawJob
from radar.sources._feed import strip_html
from radar.sources.base import BaseSource, parse_job_date

PAGE = 25
MAX_PAGES = 40
EXPAND = "requisitionList.secondaryLocations,requisitionList.workLocation,requisitionList.otherWorkLocations"


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _number(value: Any) -> int:
    """A count from the response; anything that is not a plain integer is treated as unknown (0)."""
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _places(req: dict) -> List[str]:
    """Distinct locations of a requisition: primary first, then work, secondary and other locations."""
    places: List[str] = []

    def add(value: Any) -> None:
        text = _text(value)
        if text and text.lower() not in {p.lower() for p in places}:
            places.append(text)

    add(req.get("PrimaryLocation"))
    for item in _as_list(req.get("workLocation")):
        if isinstance(item, dict):
            add(", ".join(p for p in (_text(item.get("TownOrCity")), _text(item.get("Country"))) if p))
    for item in _as_list(req.get("secondaryLocations")):
        if isinstance(item, dict):
            add(item.get("Name") or item.get("CountryCode"))
    for item in _as_list(req.get("otherWorkLocations")):
        if isinstance(item, dict):
            add(item.get("LocationName"))
    return places


def _location(req: dict) -> str:
    """Primary location plus workplace type, as before; other locations go to the content.

    Joining every location would let one foreign secondary location change the
    location stage's verdict for the whole posting.
    """
    places = _places(req)
    location = places[0] if places else ""
    workplace = _text(req.get("WorkplaceType"))
    if workplace and workplace.lower() not in location.lower():
        location = f"{location} ({workplace})" if location else workplace
    return location


def _content(req: dict) -> str:
    parts = []
    other_places = _places(req)[1:]
    if other_places:
        parts.append(f"Other locations: {'; '.join(other_places)}")
    for key in ("JobFamily", "JobFunction", "Organization"):
        value = _text(req.get(key))
        if value:
            parts.append(f"{key}: {value}")
    for key in ("ShortDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr"):
        value = strip_html(_text(req.get(key)))
        if value:
            parts.append(value)
    return "\n".join(parts)


def parse_oracle_orc(data: dict, site_url: str, target: CompanyTarget) -> List[RawJob]:
    jobs = []
    for item in (data.get("items") if isinstance(data, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        requisitions = item.get("requisitionList")
        for r in requisitions if isinstance(requisitions, list) else []:
            if not isinstance(r, dict):
                continue
            raw_id = r.get("Id")
            job_id = _text(raw_id) if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool) else ""
            title = _text(r.get("Title"))
            if not job_id or not title:
                continue
            jobs.append(RawJob(
                id=f"orc_{target.id}_{job_id}",
                company_id=target.id,
                title=title,
                location=_location(r),
                url=f"{site_url.rstrip('/')}/job/{job_id}",
                content=_content(r),
                posted_date=parse_job_date(r.get("PostedDate")),
            ))
    return jobs


def _int_option(target: CompanyTarget, key: str, default: int) -> int:
    """Positive integer option; missing or null uses the default, anything else invalid raises."""
    value = (target.extra or {}).get(key)
    if value is None:
        return default
    try:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError(value)
        number = int(value)
    except (TypeError, ValueError) as e:
        raise FetchError(f"{target.id}: {key} must be a positive integer, got {value!r}") from e
    if number <= 0:
        raise FetchError(f"{target.id}: {key} must be a positive integer, got {value!r}")
    return number


class OracleOrcSource(BaseSource):
    ats_name = "oracle_orc"

    def fetch(self, target: CompanyTarget) -> List[RawJob]:
        extra = target.extra or {}
        host = _text(extra.get("url")).rstrip("/")
        if not host.lower().startswith(("http://", "https://")) or not target.board:
            raise FetchError(f"{target.id}: ats oracle_orc needs an http(s) url and a board")
        site_url = _text(extra.get("site_url")) or host
        page_size = min(100, _int_option(target, "page_size", PAGE))
        max_jobs = _int_option(target, "max_jobs", PAGE * MAX_PAGES)

        loc = f",location={urllib.parse.quote(target.search_text)}" if target.search_text else ""
        keyword = _text(extra.get("keyword"))
        if keyword:
            keyword = f",keyword={urllib.parse.quote(keyword)}"
        sort_by = _text(extra.get("sort_by") or extra.get("sortBy"))
        if sort_by:
            sort_by = f",sortBy={urllib.parse.quote(sort_by)}"

        jobs, seen, offset = [], set(), 0
        # The cap keeps the legacy safety limit however small the pages are.
        for _ in range(MAX_PAGES):
            finder = f"findReqs;siteNumber={target.board},limit={page_size},offset={offset}{loc}{keyword}{sort_by}"
            url = (f"{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
                   f"&expand={EXPAND}&finder={finder}")
            data = http_get_json(url, headers={"Accept": "application/json"}, retry_429=True)
            items = data.get("items") if isinstance(data, dict) else None
            page = items[0] if isinstance(items, list) and items else None
            if not isinstance(page, dict) or not isinstance(page.get("requisitionList"), list):
                raise FetchError(f"{url}: unexpected Oracle Recruiting response")
            received = len(page["requisitionList"])
            added = 0
            for job in parse_oracle_orc(data, site_url, target):
                if job.id not in seen:
                    seen.add(job.id)
                    jobs.append(job)
                    added += 1
                    if len(jobs) >= max_jobs:
                        break
            # Advance by what the server returned: it may cap the page size below `limit`.
            offset += received
            total = _number(page.get("TotalJobsCount"))
            # Stop on an empty page, a page without new ids (server ignoring `offset`),
            # max_jobs, the reported total, or, if no total is reported, a short page.
            if (not received or not added or len(jobs) >= max_jobs
                    or (total and offset >= total) or (not total and received < page_size)):
                break
            time.sleep(0.5)
        return jobs
