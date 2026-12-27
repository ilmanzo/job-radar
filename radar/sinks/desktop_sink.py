"""Desktop notification sink plugin."""

import shutil
import subprocess
from typing import Any, Dict, List

from radar.models import Job
from radar.sinks.base import BaseSink


class DesktopSink(BaseSink):
    name = "desktop"

    def export(self, jobs: List[Job], context: Dict[str, Any]):
        new_ids = context.get("new_job_ids")  # only announce roles first seen this sync
        eligible = [
            j for j in jobs
            if not any("loc:foreign_restriction" in t for t in j.tags)
            and (
                bool(j.profile and j.profile.match_pct > 0)
                or any(t.startswith(("role:", "tech:", "semantic:")) for t in j.tags)
            )
            and (new_ids is None or context.get("force_notify") or j.id in new_ids)
        ]
        notify_bin = shutil.which("notify-send")
        if not eligible or not notify_bin:
            return

        top = sorted(eligible, key=lambda x: x.score, reverse=True)[0]
        header = f"Job Radar: Top Match [{top.score}]"
        body = f"{top.company_id.capitalize()}: {top.title}"
        try:
            subprocess.run(
                [notify_bin, header, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except Exception:
            pass
