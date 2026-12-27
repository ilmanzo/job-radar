"""HTML scraper plugin for Heliont S.r.l. (heliont.tech / InRecruiting)."""

import re
from typing import List

from radar.http import FetchError
from radar.models import CompanyTarget, RawJob
from radar.scrapers.base import BaseHtmlScraper


class HeliontScraper(BaseHtmlScraper):
    """Scraper for Heliont S.r.l. careers portal powered by InRecruiting."""

    scraper_id = "heliont"
    name = "Heliont Careers"
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    default_url = (
        "https://universo.intervieweb.it/app.php?module=iframeAnnunci"
        "&lang=it&k=024e6de9a90cdc4f3111f610967b7eaf&d=heliont.tech"
        "&act1=23&defgroup=name&gnavenable=1&desc=1&annType=published&typeView=large"
    )

    def scrape(self, target: CompanyTarget) -> List[RawJob]:
        url = target.extra.get("url") or self.default_url
        jobs: List[RawJob] = []

        html_content = self.fetch_html(url, headers=self.headers)

        vacancies = html_content.split("vacancy__render")
        for v in vacancies[1:]:
            t_match = re.search(
                r"<a[^>]*href=[\"']([^\"']*IdAnnuncio=(\d+)[^\"']*)[\"'][^>]*>\s*<h3[^>]*>(.*?)</h3>",
                v,
                re.DOTALL,
            )
            if not t_match:
                continue

            link, annuncio_id, raw_title = t_match.groups()
            title = self.clean_text(raw_title)
            if not title:
                continue

            loc_match = re.search(
                r"title=[\"']Sede[\"'].*?<span class=[\"']sr-only[\"']>Sede </span>(.*?)</span>",
                v,
                re.DOTALL,
            )
            location = self.clean_text(loc_match.group(1)) if loc_match else "Italy (Remote / Hybrid)"

            desc_match = re.search(
                r"<div class=[\"']vacancy__description[^\"']*[\"']>(.*?)</div>",
                v,
                re.DOTALL,
            )
            desc_snippet = self.clean_text(desc_match.group(1)) if desc_match else ""

            direct_url = f"https://universo.intervieweb.it/jobs/heliont-{annuncio_id}/it/"
            job_id = f"heliont_{annuncio_id}"

            content = f"{title}\nSede: {location}\nHeliont S.r.l.\n\n{desc_snippet}"
            try:
                subpage_html = self.fetch_html(link, headers=self.headers, timeout=10)
                cleaned_body = self.clean_text(subpage_html)
                if cleaned_body:
                    content = f"{title}\nSede: {location}\nHeliont S.r.l.\n\n{cleaned_body[:4000]}"
            except FetchError:
                pass

            jobs.append(
                RawJob(
                    id=job_id,
                    company_id=target.id,
                    title=title,
                    location=location,
                    url=direct_url,
                    content=content,
                )
            )

        return jobs
