"""Contract type & company tier scoring stage."""

import math
import re
import sys
from typing import Any, Dict, List, Optional, Pattern

from radar.config import get_location_config, load_profile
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

_WARNED = set()


def _warn_once(what: str, value: str, problem: str) -> None:
    if (what, value) not in _WARNED:
        _WARNED.add((what, value))
        print(f"[-] Warning: ignoring profile entry '{what}' {value}: {problem}", file=sys.stderr)


def _whole_number(value: Any) -> Optional[int]:
    """An integer, or None for booleans, fractions, NaN/inf and non-numeric text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value):
        return int(value)
    return None


def get_contract_policy(prof: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read the profile ``contract`` section.

    ``b2b``: ``drop`` (default) removes B2B/freelance/contractor postings;
    ``accept`` keeps them, adds ``b2b_bonus`` (default 0) and tags them
    ``contract:b2b``. ``b2b_patterns`` lists extra regexes that mark a
    posting as B2B (e.g. local terms for sole traders or business ids).
    Invalid values warn once and fall back to the default (drop, 0, skipped).
    """
    if prof is None:
        prof = load_profile()
    if not isinstance(prof, dict):
        prof = {}
    section = prof.get("contract")
    if section is None:
        section = {}
    elif not isinstance(section, dict):
        _warn_once("contract", repr(section)[:60], "must be a mapping; using defaults")
        section = {}

    raw_mode = section.get("b2b")
    if raw_mode is None:
        mode = "drop"
    else:
        mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else None
        if mode not in ("drop", "accept"):
            _warn_once("contract.b2b", repr(raw_mode)[:60], "must be 'drop' or 'accept'; using drop")
            mode = "drop"

    bonus = 0
    raw_bonus = section.get("b2b_bonus")
    if raw_bonus is not None:
        parsed = _whole_number(raw_bonus)
        if parsed is None:
            _warn_once("contract.b2b_bonus", repr(raw_bonus)[:60], "must be a whole number; using 0")
        else:
            bonus = parsed

    patterns: List[Pattern] = []
    raw_patterns = section.get("b2b_patterns")
    if raw_patterns is not None and not isinstance(raw_patterns, list):
        _warn_once("contract.b2b_patterns", repr(raw_patterns)[:60], "must be a list; ignored")
        raw_patterns = []
    for raw in raw_patterns or []:
        if not isinstance(raw, str):
            _warn_once("contract.b2b_patterns", repr(raw)[:60], "entries must be regex strings; skipped")
            continue
        try:
            compiled = re.compile(raw, re.IGNORECASE)
        except re.error as e:
            _warn_once("contract.b2b_patterns", repr(raw)[:60], f"invalid regex: {e}")
            continue
        if not raw.strip() or compiled.search(""):
            # Would match every posting and drop (or tag) the whole board.
            _warn_once("contract.b2b_patterns", repr(raw)[:60], "blank or matches empty text; skipped")
            continue
        patterns.append(compiled)
    return {"accept_b2b": mode == "accept", "b2b_bonus": bonus, "b2b_patterns": patterns}


def _affirmative_match(pattern: Pattern, text: str) -> bool:
    """True if ``pattern`` matches somewhere not negated ("not a contract or freelance position")."""
    for m in pattern.finditer(text):
        if not NEGATION_RE.search(text[max(0, m.start() - 40):m.start()]):
            return True
    return False


def is_b2b_posting(title: str, content: str, policy: Optional[Dict[str, Any]] = None) -> bool:
    if policy is None:
        policy = get_contract_policy()
    if B2B_TITLE_RE.search(title or ""):
        return True
    text = f"{title or ''} {content or ''}"
    return any(_affirmative_match(p, text) for p in [B2B_RE] + policy["b2b_patterns"])


class ContractStage(PipelineStage):
    """Filters (or, per profile, accepts) B2B roles and computes tier + legal entity bonuses."""

    @property
    def name(self) -> str:
        return "contract_stage"

    def process(self, raw_job: RawJob, job: Job, context: PipelineContext) -> StageResult:
        company = context.target

        score_delta = 0
        tags = []

        # Contract check: B2B / freelance postings are dropped unless the profile accepts them
        policy = get_contract_policy()
        if is_b2b_posting(raw_job.title, raw_job.content or "", policy):
            if not policy["accept_b2b"]:
                return StageResult(should_continue=False)
            score_delta += policy["b2b_bonus"]
            tags.append("contract:b2b")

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
