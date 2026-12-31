"""Contract type & company tier scoring stage."""

import re
from typing import Pattern

from radar.config import get_location_config
from radar.models import Job, PipelineContext, RawJob
from radar.pipeline.base import PipelineStage, StageResult

# B2B / contracting detection. "B2B" and "freelance" alone are far more often about
# the market ("B2B SaaS") or audience ("hobbyists and freelancers") than about the
# engagement, so the body pattern only matches contract terms; the title pattern
# also takes bare freelance / contractor and B2B in brackets ("(Freelance / B2B)").
B2B_RE = re.compile(
    r"\b(?:"
    r"b2b\s+(?:contract|agreement|cooperation|co-operation|basis|engagement|employment|form|model|terms|rate)"
    r"|b2b\s*(?:/|or|lub)\s*(?:uop|uod|employment\s+contract|permanent)"
    r"|(?:employment|contract)\s+type:?\s*(?:b2b|freelance|contractor|contract)\b"
    r"|contractor\s+only|independent\s+contractor|corp-to-corp|c2c|1099\s+contractor"
    r"|partita\s+iva|vat\s+number"
    r"|freelance\s+(?:contract|position|role|basis|engagement|assignment|opportunity|project|job)s?"
    r"|as\s+an?\s+(?:freelancer|independent\s+contractor)"
    r")\b",
    re.IGNORECASE,
)
B2B_TITLE_RE = re.compile(
    r"\b(?:freelance|freelancers?|contractor|b2b\s+contract)\b|[(\[/]\s*(?:b2b|contract)\s*[)\]/]",
    re.IGNORECASE,
)
NEGATION_RE = re.compile(r"\b(?:not|no|non|never|without)\b[^.;:!?]{0,25}$", re.IGNORECASE)


def _affirmative_match(pattern: Pattern, text: str) -> bool:
    """True if ``pattern`` matches somewhere not negated ("not a contract or freelance position")."""
    for m in pattern.finditer(text):
        if not NEGATION_RE.search(text[max(0, m.start() - 40):m.start()]):
            return True
    return False


def is_b2b_posting(title: str, content: str) -> bool:
    """Whether a posting offers a B2B / freelance / contractor engagement."""
    if B2B_TITLE_RE.search(title or ""):
        return True
    return _affirmative_match(B2B_RE, f"{title or ''} {content or ''}")


class ContractStage(PipelineStage):
    """Filters B2B roles and computes company tier + legal entity bonuses."""

    @property
    def name(self) -> str:
        return "contract_stage"

    def process(self, raw_job: RawJob, job: Job, context: PipelineContext) -> StageResult:
        company = context.target

        # Hard contract check (no B2B)
        if is_b2b_posting(raw_job.title, raw_job.content or ""):
            return StageResult(should_continue=False)

        score_delta = 0
        tags = []

        # Company tier
        tier = company.tier
        if tier == "big_tech":
            score_delta += 35
            tags.append("tier:big_tech")
        elif tier == "enterprise_infra":
            score_delta += 30
            tags.append("tier:enterprise_infra")
        elif tier == "scaleup":
            score_delta += 15
            tags.append("tier:scaleup")

        # Legal entity / EOR bonus (only awarded if role is direct home country or broad global remote)
        # Bypassed if single-country foreign restriction is present, or the role is a
        # foreign one that the target opted into (allow_foreign_onsite)
        loc_cfg = get_location_config()
        home_country = loc_cfg["home_country"]
        is_foreign_restricted = any(t.startswith(("loc:foreign_restriction", "loc:foreign_onsite")) for t in job.tags)

        if not is_foreign_restricted:
            if company.has_home_entity():
                score_delta += 35
                tags.append(f"legal:{home_country[:2].lower()}_entity")
                tags.append("legal:home_entity")
            elif company.eor_supported:
                score_delta += 25
                tags.append("legal:eor")

        return StageResult(should_continue=True, score_delta=score_delta, tags=tags)
