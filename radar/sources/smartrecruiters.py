"""SmartRecruiters ATS source plugin."""

from typing import List
import urllib.parse

from radar.http import http_get_json
from radar.models import CompanyTarget, RawJob
from radar.sources.base import BaseSource, parse_job_date


class SmartRecruitersSource(BaseSource):
    ats_name = "smartrecruiters"

    def fetch(self, target: CompanyTarget) -> List[RawJob]:
        board_id = target.board or target.id
        base_url = f"https://api.smartrecruiters.com/v1/companies/{board_id}/postings"
        headers = {"Accept": "application/json"}
        jobs_by_id = {}
        limit = 100
        max_pages = 100  # safety stop (10k postings)

        raw_search = target.search_text or target.extra.get("search_text", "")
        if isinstance(raw_search, list):
            queries = [q.strip() for q in raw_search if q.strip()]
        elif " OR " in raw_search:
            queries = [q.strip() for q in raw_search.split(" OR ") if q.strip()]
        elif raw_search:
            queries = [raw_search.strip()]
        else:
            queries = [""]

        for q in queries:
            offset = 0
            query_param = f"&q={urllib.parse.quote(q)}" if q else ""
            for _ in range(max_pages):
                data = http_get_json(f"{base_url}?limit={limit}&offset={offset}{query_param}", headers=headers)
                postings = data.get("content", [])
                if not postings:
                    break
                for item in postings:
                    job_id = item.get("id", "")
                    raw_id = f"sr_{board_id}_{job_id}"
                    if raw_id in jobs_by_id:
                        continue

                    loc_obj = item.get("location") or {}
                    full_loc = loc_obj.get("fullLocation") or f"{loc_obj.get('city', '')}, {loc_obj.get('country', '')}"
                    if loc_obj.get("remote"):
                        full_loc = f"{full_loc} (Remote)"
                    comp_id = (item.get("company") or {}).get("identifier") or board_id

                    jobs_by_id[raw_id] = RawJob(
                        id=raw_id,
                        company_id=target.id,
                        title=item.get("name", ""),
                        location=full_loc,
                        url=f"https://jobs.smartrecruiters.com/{comp_id}/{job_id}",
                        content="",
                        posted_date=parse_job_date(item.get("releasedDate") or item.get("createdOn")),
                    )
                offset += limit
                if offset >= data.get("totalFound", 0):
                    break
        return list(jobs_by_id.values())
