"""Shared helpers for feed-based source plugins (RSS/XML/HTML job feeds)."""

import email.utils
import html
import re
import sys
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

from radar.http import FetchError
from radar.models import CompanyTarget, RawJob
from radar.sources.base import parse_job_date

# Some career sites answer bot user agents with an empty page or a block.
BROWSER_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}


def strip_html(text: Optional[str]) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text or "", flags=re.S | re.I)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def rfc822_date(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        return email.utils.parsedate_to_datetime(value).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return parse_job_date(value)


def parse_xml(text: str, url: str) -> ET.Element:
    try:
        # Parse the decoded str: re-encoding to UTF-8 would clash with a non-UTF-8 XML declaration.
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise FetchError(f"{url}: invalid XML: {e}") from e


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
_WARNED_DESCRIPTION_NS = set()


def _namespace(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""


def _rss_description(item: ET.Element, allowed_namespaces: set) -> str:
    """Collect full and plain descriptions, plus opted-in namespaced descriptions."""
    encoded = [el for el in item.iter() if el.tag == f"{{{CONTENT_NS}}}encoded"]
    namespaced = []
    for el in item.iter():
        if _local(el.tag) != "description" or not el.tag.startswith("{"):
            continue
        namespace = _namespace(el.tag)
        if namespace in allowed_namespaces:
            namespaced.append(el)
        elif (el.text or "").strip() and namespace not in _WARNED_DESCRIPTION_NS:
            _WARNED_DESCRIPTION_NS.add(namespace)
            print(
                f"[-] Warning: ignoring namespaced description in {namespace}; "
                "add it to description_namespaces to include it",
                file=sys.stderr,
            )
    plain = [el for el in item.iter() if el.tag == "description"]
    parts: List[str] = []
    for el in encoded + namespaced + plain:
        text = strip_html(el.text or "")
        if text and not any(text in part for part in parts):
            parts.append(text)
    return "\n".join(parts)


def parse_rss(root: ET.Element, target: CompanyTarget, prefix: str, default_location: str = "") -> List[RawJob]:
    """RSS 2.0 items.

    Understands Teamtailor ``tt:city`` / ``tt:country`` locations, generic
    ``location`` elements and a ``startdate`` fallback. Namespaced
    ``*:description`` fields are read only for namespaces listed in the
    target's ``description_namespaces``; ``content:encoded`` is always read.
    """
    raw_namespaces = (target.extra or {}).get("description_namespaces") or []
    if isinstance(raw_namespaces, str):
        raw_namespaces = [raw_namespaces]
    allowed_namespaces = {str(ns).strip() for ns in raw_namespaces if str(ns).strip()}

    jobs = []
    for item in root.iter("item"):
        fields: Dict[str, str] = {}
        cities, countries = [], []
        extras = []
        for el in item.iter():
            name, text = _local(el.tag), (el.text or "").strip()
            if name == "city" and text:
                cities.append(text)
            elif name == "country" and text:
                countries.append(text)
            elif el.tag in ("employment_type", "department") and text:
                extras.append(text)
            elif text and name not in fields:
                fields[name] = text
        title = fields.get("title", "")
        link = fields.get("link", "")
        if not title or not link:
            continue
        ident = fields.get("guid") or link
        extras = list(dict.fromkeys(extras))
        places = [f"{c}, {countries[i]}" if i < len(countries) else c for i, c in enumerate(dict.fromkeys(cities))]
        location = "; ".join(places) or fields.get("location", "") or (countries[0] if countries else "") or default_location
        remote = fields.get("remoteStatus")
        if remote and remote.lower() not in ("none", "false"):
            location = f"{location} ({remote})" if location else remote
        content = _rss_description(item, allowed_namespaces)
        if extras:
            prefix_text = " / ".join(extras)
            content = f"{prefix_text}\n{content}" if content else prefix_text
        jobs.append(RawJob(
            id=f"{prefix}_{target.id}_{re.sub(r'[^A-Za-z0-9]+', '', ident)[-40:]}",
            company_id=target.id,
            title=title,
            location=location,
            url=link,
            content=content,
            posted_date=rfc822_date(fields.get("pubDate") or fields.get("startdate")),
        ))
    return jobs
