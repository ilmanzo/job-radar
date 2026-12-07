"""Personio job pages, read from the public XML feed.

Target fields: board (Personio subdomain or full customer host), language
(optional feed language), skip_sections (optional string or list of description
section name prefixes to leave out, case-insensitive).
"""

import sys
import xml.etree.ElementTree as ET
from typing import List
from urllib.parse import urlencode

from radar.http import FetchError, http_get_text
from radar.models import CompanyTarget, RawJob
from radar.sources._feed import parse_xml, strip_html
from radar.sources.base import BaseSource, parse_job_date

_WARNED_EMPTY_PERSONIO = set()


def personio_host(board: str) -> str:
    """Return the Personio host for a subdomain, full host or URL."""
    board = (board or "").strip().rstrip("/")
    for scheme in ("https://", "http://"):
        if board.startswith(scheme):
            board = board[len(scheme):]
    board = board.split("/", 1)[0]
    return board if "." in board else f"{board}.jobs.personio.de"


def _text(elem: ET.Element, name: str) -> str:
    return (elem.findtext(name) or "").strip()


def _offices(pos: ET.Element) -> List[str]:
    offices = [_text(pos, "office")]
    offices += [(o.text or "").strip() for o in pos.findall("additionalOffices/office")]
    return list(dict.fromkeys(o for o in offices if o))


def parse_personio(root: ET.Element, target: CompanyTarget) -> List[RawJob]:
    """Parse a Personio ``workzag-jobs`` XML element."""
    extra = target.extra or {}
    host = personio_host(target.board or target.id)
    raw_skip = extra.get("skip_sections") or []
    if isinstance(raw_skip, str):
        raw_skip = [raw_skip]
    skip = [str(s).strip().lower() for s in raw_skip if str(s).strip()]
    jobs = []
    for pos in root.iter("position"):
        jid = _text(pos, "id")
        title = _text(pos, "name")
        if not jid or not title:
            continue
        offices = _offices(pos)
        parts = []
        meta = " / ".join(v for v in (_text(pos, k) for k in ("department", "seniority", "schedule")) if v)
        if meta:
            parts.append(meta)
        employment = _text(pos, "employmentType")
        if employment:
            parts.append(f"Employment type: {employment}")
        for desc in pos.iter("jobDescription"):
            name = _text(desc, "name")
            lower = name.lower()
            if any(lower.startswith(prefix) for prefix in skip):
                continue
            body = strip_html(desc.findtext("value") or "")
            if body:
                parts.append(f"{name}: {body}" if name else body)
        keywords = _text(pos, "keywords")
        if keywords:
            parts.append(f"Keywords: {keywords}")
        jobs.append(RawJob(
            id=f"personio_{target.id}_{jid}",
            company_id=target.id,
            title=title,
            location="; ".join(offices),
            url=f"https://{host}/job/{jid}",
            content="\n".join(parts),
            posted_date=parse_job_date(_text(pos, "createdAt")),
        ))
    return jobs


class PersonioSource(BaseSource):
    ats_name = "personio"

    def fetch(self, target: CompanyTarget) -> List[RawJob]:
        extra = target.extra or {}
        host = personio_host(target.board or target.id)
        language = str(extra.get("language") or "").strip()
        url = f"https://{host}/xml"
        if language:
            url = f"{url}?{urlencode({'language': language})}"
        root = parse_xml(http_get_text(url), url)
        if root.tag != "workzag-jobs":
            raise FetchError(f"{url}: not a Personio feed")
        jobs = parse_personio(root, target)
        has_descriptions = any(
            (desc.findtext("value") or "").strip()
            for desc in root.iter("jobDescription")
        )
        if jobs and not has_descriptions:
            key = (host, language)
            if key not in _WARNED_EMPTY_PERSONIO:
                _WARNED_EMPTY_PERSONIO.add(key)
                print(
                    f"[-] Warning: Personio feed {host} returned no job descriptions; "
                    f"check that language={language or 'default'} is published by the company",
                    file=sys.stderr,
                )
        return jobs
