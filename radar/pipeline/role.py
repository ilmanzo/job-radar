"""Role relevance, seniority & tech stack scoring stage.

Which job titles count as a good role fit comes from the candidate profile::

    target_roles:
      - name: product_owner             # -> tag "role:product_owner"
        pattern: '\\bproduct\\s+owner\\b'  # regex matched against the job title
        weight: 35                      # score bonus for the role (default 20)
        lead_bonus: 15                  # optional (default 20), staff/principal/lead/head of/director
        senior_bonus: 10                # optional (default 10), senior/sr.
        tags:                           # optional extra tags for sub-domains
          - pattern: '\\bsecurity\\b'
            tag: "domain:security"
      - name: license_compliance
        pattern: '\\bopen\\s+source\\s+counsel\\b'
        weight: 30
        override_title_exclude: true    # optional, keep titles the built-in
                                        # exclusion list would drop (legal, counsel,
                                        # commercial, partner, ...)
      - name: generic_sales
        pattern: '\\bsales\\s+manager\\b'
        weight: 6
        override_title_exclude: true
        require_content: 'education|school|public\\s+sector'  # optional: the title
                                        # only counts when the posting text also
                                        # matches (keeps domain-relevant sales roles)
      - name: people_manager            # negative weights demote unwanted roles
        pattern: '\\bengineering\\s+manager\\b'
        weight: -15

    seniority:                          # optional, override seniority detection
      lead_pattern: '\\b(staff|principal|lead|head\\s+of|director)\\b'
      senior_pattern: '\\b(senior|sr\\.?)\\b'

Among the matching roles the highest weight wins, except that a matching
negative-weight role always takes precedence (the most negative one), so a
demoting entry cannot be outvoted by a positive match on the same title.
Seniority bonuses and the ``role:`` tag only apply to roles with a positive
weight; a demoting role is tagged ``role_demoted:<name>`` so it can never make
a job eligible for alerts. Without ``target_roles`` the built-in
systems/platform-oriented defaults below are used; an explicit empty list
means no role scoring.
"""

import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from radar.config import find_tech_matches, load_profile
from radar.models import Job, PipelineContext, RawJob
from radar.pipeline.base import PipelineStage, StageResult
from radar.pipeline.title import DEVOPS_PLATFORM_SRE_RE, SYSTEMS_TITLE_RE

DEFAULT_LEAD_PATTERN = r"\b(staff|principal|lead|senior\s+staff|distinguished|head\s+of|director|architect)\b"
DEFAULT_SENIOR_PATTERN = r"\b(senior|sr\.?)\b"

# Backwards compatible defaults (systems/platform engineering candidate).
DEFAULT_TARGET_ROLES: List[Dict] = [
    {
        "name": "systems_platform",
        "pattern": SYSTEMS_TITLE_RE.pattern,
        "weight": 30,
        "lead_bonus": 20,
        "senior_bonus": 10,
        "tags": [{"pattern": DEVOPS_PLATFORM_SRE_RE.pattern, "tag": "domain:devops_platform_sre"}],
    },
    {
        "name": "swe",
        "pattern": r"\b(software engineer|senior engineer|staff engineer|principal engineer)\b",
        "weight": 10,
        "lead_bonus": 15,
        "senior_bonus": 5,
    },
]


class TargetRole:
    __slots__ = ("name", "regex", "weight", "lead_bonus", "senior_bonus", "tags",
                 "override_title_exclude", "require_content")

    def __init__(self, name, regex, weight, lead_bonus, senior_bonus, tags,
                 override_title_exclude=False, require_content=None):
        self.name = name
        self.regex = regex
        self.weight = weight
        self.lead_bonus = lead_bonus
        self.senior_bonus = senior_bonus
        self.tags = tags
        self.override_title_exclude = override_title_exclude
        self.require_content = require_content

    def matches_content(self, content: str) -> bool:
        return self.require_content is None or bool(self.require_content.search(content or ""))


_WARNED_PATTERNS = set()


def _warn_once(name: str, value: str, problem: str) -> None:
    if (name, value) not in _WARNED_PATTERNS:
        _WARNED_PATTERNS.add((name, value))
        print(f"Warning: ignoring profile entry '{name}' {value}: {problem}", file=sys.stderr)


def _is_valid_regex(pattern: str, name: str) -> bool:
    """Check a profile regex; warn once per invalid pattern instead of once per job."""
    try:
        re.compile(pattern)
        return True
    except re.error as e:
        _warn_once(name, repr(pattern), f"invalid regex: {e}")
        return False


def _whole_number(value: Any, default: int, what: str) -> Optional[int]:
    """An integer from the profile: ``default`` when absent, ``None`` (after a warning) when invalid.

    Booleans, fractions and text such as "-10 pts" are invalid, so a typo can never
    silently turn a demotion into a bonus.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        number = None
    elif isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value):
        number = int(value)
    else:
        number = None
    if number is None:
        _warn_once(what, repr(value), "must be a whole number")
    return number


def _parse_roles(items) -> List[TargetRole]:
    roles = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict) or not item.get("pattern") or not item.get("name"):
            _warn_once(f"target_roles[{index}]", repr(item)[:60], "needs a name and a pattern; skipped")
            continue
        name = str(item["name"])
        if not isinstance(item["pattern"], str):
            _warn_once(f"{name}.pattern", repr(item["pattern"]), "must be a regex string; skipped")
            continue
        pattern = item["pattern"]
        if not _is_valid_regex(pattern, name):
            continue
        weight = _whole_number(item.get("weight"), 20, f"{name}.weight")
        lead_bonus = _whole_number(item.get("lead_bonus"), 20, f"{name}.lead_bonus")
        senior_bonus = _whole_number(item.get("senior_bonus"), 10, f"{name}.senior_bonus")
        if weight is None:
            # A mistyped weight could flip a demotion into a bonus: skip the whole entry.
            continue
        extra = []
        raw_tags = item.get("tags")
        if raw_tags is not None and not isinstance(raw_tags, list):
            _warn_once(f"{name}.tags", repr(raw_tags)[:60], "must be a list; ignored")
            raw_tags = []
        for sub in raw_tags or []:
            if not (isinstance(sub, dict) and isinstance(sub.get("pattern"), str) and isinstance(sub.get("tag"), str)
                    and sub["pattern"] and sub["tag"]):
                _warn_once(f"{name}.tags", repr(sub)[:60], "needs a pattern and a tag string; skipped")
            elif _is_valid_regex(sub["pattern"], sub["tag"]):
                extra.append((re.compile(sub["pattern"], re.IGNORECASE), sub["tag"]))
        require_content = None
        raw_require = item.get("require_content")
        if raw_require is not None:
            # Fail closed: a broken gate must not leave the role matching every posting.
            if not isinstance(raw_require, str) or not raw_require.strip():
                _warn_once(f"{name}.require_content", repr(raw_require)[:60], "must be a non-empty regex string; role skipped")
                continue
            if not _is_valid_regex(raw_require, f"{name}.require_content"):
                continue
            require_content = re.compile(raw_require, re.IGNORECASE)
        override = item.get("override_title_exclude", False)
        if not isinstance(override, bool):
            _warn_once(f"{name}.override_title_exclude", repr(override), "must be true or false; treated as false")
            override = False
        roles.append(TargetRole(
            name=name,
            regex=re.compile(pattern, re.IGNORECASE),
            weight=weight,
            lead_bonus=20 if lead_bonus is None else lead_bonus,
            senior_bonus=10 if senior_bonus is None else senior_bonus,
            tags=extra,
            override_title_exclude=override,
            require_content=require_content,
        ))
    return roles


def get_target_roles(prof: Optional[dict] = None) -> List[TargetRole]:
    """Target roles from the profile; the built-in defaults only when ``target_roles`` is absent.

    An explicitly configured list is never replaced by the defaults, even if it
    is empty or all of its entries are invalid (those are skipped with a warning).
    """
    if prof is None:
        prof = load_profile()
    configured = prof.get("target_roles")
    if configured is None:
        return _parse_roles(DEFAULT_TARGET_ROLES)
    if not isinstance(configured, list):
        _warn_once("target_roles", repr(configured), "must be a list")
        return []
    return _parse_roles(configured)


def get_seniority_patterns(prof: Optional[dict] = None) -> Tuple[re.Pattern, re.Pattern]:
    if prof is None:
        prof = load_profile()
    cfg = prof.get("seniority") or {}
    if not isinstance(cfg, dict):
        _warn_once("seniority", repr(cfg), "must be a mapping")
        cfg = {}
    patterns = []
    for key, default in (("lead_pattern", DEFAULT_LEAD_PATTERN), ("senior_pattern", DEFAULT_SENIOR_PATTERN)):
        value = cfg.get(key)
        if value is not None and not isinstance(value, str):
            _warn_once(f"seniority.{key}", repr(value)[:60], "must be a regex string; using the default")
            value = None
        value = value or default
        patterns.append(value if _is_valid_regex(value, f"seniority.{key}") else default)
    lead, senior = patterns
    return re.compile(lead, re.IGNORECASE), re.compile(senior, re.IGNORECASE)


def match_target_role(title: str, prof: Optional[dict] = None, content: Optional[str] = None) -> Optional[TargetRole]:
    """Matching target role for a title, or None.

    A matching negative-weight role wins (the most negative one); otherwise the
    highest-weight role does. When ``content`` is given, roles whose
    ``require_content`` does not match are ignored so a gated high-weight role
    cannot mask a lower one.
    """
    matched = [
        r for r in get_target_roles(prof)
        if r.regex.search(title or "") and (content is None or r.matches_content(content))
    ]
    if not matched:
        return None
    demoting = [r for r in matched if r.weight < 0]
    if demoting:
        return min(demoting, key=lambda r: r.weight)
    return max(matched, key=lambda r: r.weight)


def overrides_title_exclusion(title: str, prof: Optional[dict] = None, content: Optional[str] = None) -> bool:
    """True if a positive-weight target role opted in to bypass the built-in title exclusions.

    When the role has ``require_content``, the posting text must match it too.
    A matching negative-weight role takes precedence and blocks the bypass.
    """
    matched = [
        r for r in get_target_roles(prof)
        if r.regex.search(title or "") and (content is None or r.matches_content(content))
    ]
    if any(r.weight < 0 for r in matched):
        return False
    return any(r.override_title_exclude and r.weight > 0 for r in matched)


class RoleSeniorityStage(PipelineStage):
    """Evaluates role alignment against the profile's target roles, seniority tier, and tech stack."""

    @property
    def name(self) -> str:
        return "role_seniority"

    def process(self, raw_job: RawJob, job: Job, context: PipelineContext) -> StageResult:
        title = raw_job.title or ""
        content = raw_job.content or ""
        score_delta = 0
        tags = []

        prof = load_profile()
        role = match_target_role(title, prof, content)
        if role:
            score_delta += role.weight
            if role.weight > 0:
                tags.append(f"role:{role.name}")
            elif role.weight < 0:
                tags.append(f"role_demoted:{role.name}")
            tags.extend(tag for rx, tag in role.tags if rx.search(title))
            if role.weight > 0:
                lead_re, senior_re = get_seniority_patterns(prof)
                if lead_re.search(title):
                    score_delta += role.lead_bonus
                    tags.append("seniority:staff_principal_lead")
                elif senior_re.search(title):
                    score_delta += role.senior_bonus
                    tags.append("seniority:senior")

        # Tech stack matches
        unique_matches = find_tech_matches(f"{title} {content}")
        if unique_matches:
            score_delta += min(len(unique_matches) * 5, 25)
            tags.append(f"tech:{','.join(unique_matches[:4])}")

        return StageResult(should_continue=True, score_delta=score_delta, tags=tags)
