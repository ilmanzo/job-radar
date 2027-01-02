"""Work mode stage: remote / hybrid / on-site preference from the candidate profile.

Profile format (the stage does nothing without a ``work_mode`` section)::

    work_mode:
      remote_bonus: 30       # fully remote / home based
      hybrid_bonus: 20       # partly remote, "etätyömahdollisuus"
      onsite_penalty: -35    # explicitly on-site / in-office
      unknown_penalty: -15   # no work-mode signal at all (usually on-site in practice)
      drop_onsite: false     # true removes explicitly on-site postings
      remote_patterns: []    # extra regexes, added to the built-in ones
      hybrid_patterns: []
      onsite_patterns: []
      onsite_title_patterns: []  # titles that imply on-site work (e.g. school teacher)
      ignore_patterns: []    # boilerplate removed before detection ("supports remote
                             # work where possible" in every municipal ad)
      non_remote_locations: []   # non-remote postings must be in one of these places
                                 # (cities or regions, e.g. Uusimaa, Helsinki)
      non_remote_unknown_location: keep  # "Finland"-only location without a city:
                                 # keep or drop

The location field is checked first (ATS feeds often say "Remote" or "Hybrid"
there), then the title and description. In the description a hybrid signal
wins over a remote one ("possibility for remote work" usually means some
office days), and remote plus on-site mentions count as hybrid. Negated
mentions ("not remote", "etätyö ei ole mahdollista") are ignored. The result
is tagged ``mode:remote|hybrid|onsite|unknown``. Postings without a
description (e.g. Workday listings) get no unknown penalty: there is nothing
to judge.

Invalid profile values (non-whole-number scores, non-boolean ``drop_onsite``,
patterns that are not valid regexes or that match empty text, unknown
``non_remote_unknown_location`` values) warn once on stderr and fall back to
the defaults, so a typo never silently changes the scoring.

A target can also set ``non_remote_locations`` / ``non_remote_unknown_location``
in the targets file. Those override the profile's region rule for that target
only and work without a profile ``work_mode`` section (all score bonuses and
penalties are then zero).
"""

import re
import sys
import math
from typing import Any, Dict, List, Optional, Pattern

from radar.config import load_profile
from radar.models import Job, PipelineContext, RawJob
from radar.pipeline.base import PipelineStage, StageResult

REMOTE_RE = (
    r"\b(?:fully[\s-]remote|remote[\s-]first|100\s*%\s*remote"
    r"|remote(?![\s-]+(?:sensing|control|access|monitoring|desktop|management|devices?))"
    r"|work(?:ing)?\s+from\s+(?:home|anywhere)|home[\s-]based|wfh"
    r"|etätyö\w*|etänä|täysin\s+etä\w*|etäpaik\w*|etätehtäv\w*)\b"
)
HYBRID_RE = (
    r"\b(?:hybrid\w*|hybridi\w*|remote[\s-]friendly|partly\s+remote|partially\s+remote"
    r"|flexible\s+(?:working\s+)?(?:location|arrangements?|work(?:ing)?\s+model)"
    r"|etätyömahdollisuu\w*|mahdollisuus\s+(?:osittaise\w*\s+|osittain\s+)?etätyö\w*"
    r"|osittai\w*\s+etä\w*|etäpäiv\w*|monipaikka\w*|joustava\w*\s+työskentelypaik\w*)\b"
)
ONSITE_RE = (
    r"\b(?:on[\s-]?site|in[\s-]office|office[\s-]based|in[\s-]person|not\s+remote|no\s+remote"
    r"|lähityö\w*|paikan\s+päällä|läsnäolo\w*|työ\s+tehdään\s+(?:pääosin\s+)?(?:toimistolla|koululla|paikan\s+päällä))\b"
)
NEG_BEFORE = re.compile(r"\b(?:not|no|non|never|without|ei|eikä)\b[^.;:!?]{0,20}$", re.IGNORECASE)
NEG_AFTER = re.compile(r"^\W*(?:\w+\W+){0,2}?(?:ei\b|is\s+not\b|isn't\b|not\s+(?:possible|available)\b)", re.IGNORECASE)
_WARNED = set()


def _warn_once(what: str, value: Any, problem: str) -> None:
    key = (what, repr(value))
    if key not in _WARNED:
        _WARNED.add(key)
        print(f"[-] Warning: ignoring profile entry '{what}' {value!r}: {problem}", file=sys.stderr)


def _whole_number(value: Any, default: int, what: str) -> int:
    """An integer from the profile; booleans, fractions, NaN/inf and text warn and use default."""
    if value is None:
        return default
    if isinstance(value, bool):
        number = None
    elif isinstance(value, int):
        number = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value):
        number = int(value)
    else:
        number = None
    if number is None:
        _warn_once(what, value, f"must be a whole number; using {default}")
        return default
    return number


def _compile(builtin: str, extra: Any, label: str) -> List[Pattern]:
    patterns = [re.compile(builtin, re.IGNORECASE)]
    if extra is None:
        return patterns
    if not isinstance(extra, list):
        _warn_once(f"work_mode.{label}_patterns", extra, "must be a list; ignored")
        return patterns
    for raw in extra:
        if not isinstance(raw, str):
            _warn_once(f"work_mode.{label}_patterns", raw, "entries must be regex strings; skipped")
            continue
        try:
            compiled = re.compile(raw, re.IGNORECASE)
        except re.error as e:
            _warn_once(f"work_mode.{label}_patterns", raw, f"invalid regex: {e}")
            continue
        if not raw.strip() or compiled.search(""):
            # Would match every posting (or, for ignore_patterns, mangle the text).
            _warn_once(f"work_mode.{label}_patterns", raw, "blank or matches empty text; skipped")
            continue
        patterns.append(compiled)
    return patterns


def get_work_mode_policy(
    prof: Optional[Dict[str, Any]] = None,
    target=None,
) -> Optional[Dict[str, Any]]:
    if prof is None:
        prof = load_profile()
    if not isinstance(prof, dict):
        prof = {}
    extra = (target.extra or {}) if target is not None else {}
    target_locations = extra.get("non_remote_locations")
    target_unknown = extra.get("non_remote_unknown_location")
    raw_section = prof.get("work_mode")
    if raw_section is not None and not isinstance(raw_section, dict):
        _warn_once("work_mode", raw_section, "must be a mapping; ignored")
        raw_section = None
    if raw_section is None and target_locations is None:
        return None
    section = raw_section if isinstance(raw_section, dict) else {}
    if target_locations is not None:
        locations = target_locations
    else:
        locations = section.get("non_remote_locations")
    raw_drop_onsite = section.get("drop_onsite")
    drop_onsite = False
    if raw_drop_onsite is not None:
        if isinstance(raw_drop_onsite, bool):
            drop_onsite = raw_drop_onsite
        else:
            _warn_once("work_mode.drop_onsite", raw_drop_onsite, "must be true or false; using false")
    raw_unknown = target_unknown if target_unknown is not None else section.get("non_remote_unknown_location", "keep")
    unknown = raw_unknown.strip().lower() if isinstance(raw_unknown, str) else None
    if unknown not in ("keep", "drop"):
        _warn_once("work_mode.non_remote_unknown_location", raw_unknown, "must be 'keep' or 'drop'; using keep")
        unknown = "keep"
    return {
        "remote_bonus": _whole_number(section.get("remote_bonus"), 0, "work_mode.remote_bonus"),
        "hybrid_bonus": _whole_number(section.get("hybrid_bonus"), 0, "work_mode.hybrid_bonus"),
        "onsite_penalty": _whole_number(section.get("onsite_penalty"), 0, "work_mode.onsite_penalty"),
        "unknown_penalty": _whole_number(section.get("unknown_penalty"), 0, "work_mode.unknown_penalty"),
        "drop_onsite": drop_onsite,
        "remote": _compile(REMOTE_RE, section.get("remote_patterns"), "remote"),
        "hybrid": _compile(HYBRID_RE, section.get("hybrid_patterns"), "hybrid"),
        "onsite": _compile(ONSITE_RE, section.get("onsite_patterns"), "onsite"),
        "onsite_title": _compile(r"(?!x)x", section.get("onsite_title_patterns"), "onsite_title"),
        "ignore": _compile(r"(?!x)x", section.get("ignore_patterns"), "ignore"),
        "non_remote_locations": compile_locations(locations),
        "non_remote_unknown_location": unknown,
    }


def _hit(patterns: List[Pattern], text: str, check_negation: bool = True) -> bool:
    for pattern in patterns:
        for m in pattern.finditer(text or ""):
            if not check_negation:
                return True
            before = text[max(0, m.start() - 30):m.start()]
            after = text[m.end():m.end() + 30]
            if not NEG_BEFORE.search(before) and not NEG_AFTER.search(after):
                return True
    return False


def compile_locations(values) -> Optional[Pattern]:
    """Compile a word-bounded alternation from city/region names (Unicode safe)."""
    if values is None:
        return None
    if isinstance(values, str):
        values = [v for v in re.split(r"\s*,\s*", values) if v.strip()]
    elif not isinstance(values, list):
        _warn_once("work_mode.non_remote_locations", values, "must be a list or comma-separated string; ignored")
        return None
    terms = []
    for value in values:
        if not isinstance(value, str):
            _warn_once("work_mode.non_remote_locations", value, "entries must be place names; skipped")
            continue
        if value.strip():
            terms.append(value.strip())
    if not terms:
        return None
    alternation = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE)


_PARENTHETICAL_RE = re.compile(r"\([^)]*\)")
_LOCATION_NOISE = {"finland", "suomi", "remote", "hybrid", "etä", "etätyö", "on-site", "onsite"}


def location_is_ambiguous(location: str) -> bool:
    """True when the location carries no city (e.g. only "Finland" or empty)."""
    text = _PARENTHETICAL_RE.sub(" ", location or "")
    words = re.findall(r"[^\W\d_]+", text.lower())
    return not [w for w in words if w not in _LOCATION_NOISE]


def detect_work_mode(location: str, title: str, content: str, policy: Dict[str, Any]) -> str:
    # Explicit location / title labels first ("Remote - Europe", "Helsinki (Hybrid)").
    for field in (location, title):
        if _hit(policy["hybrid"], field):
            return "hybrid"
        if _hit(policy["remote"], field):
            return "remote"
        if _hit(policy["onsite"], field):
            return "onsite"
    if _hit(policy.get("onsite_title", []), title, check_negation=False):
        return "onsite"
    for pattern in policy.get("ignore", []):
        content = pattern.sub(" ", content or "")
    remote = _hit(policy["remote"], content)
    hybrid = _hit(policy["hybrid"], content)
    # On-site patterns already encode negation ("not remote"), so skip the check.
    onsite = _hit(policy["onsite"], content, check_negation=False)
    if hybrid or (remote and onsite):
        return "hybrid"
    if remote:
        return "remote"
    if onsite:
        return "onsite"
    return "unknown"


class WorkModeStage(PipelineStage):
    """Scores remote / hybrid / on-site postings per the profile ``work_mode`` section."""

    @property
    def name(self) -> str:
        return "work_mode_stage"

    def process(self, raw_job: RawJob, job: Job, context: PipelineContext) -> StageResult:
        policy = get_work_mode_policy(target=context.target)
        if not policy:
            return StageResult(should_continue=True)
        mode = detect_work_mode(raw_job.location or "", raw_job.title or "", raw_job.content or "", policy)
        if mode == "onsite" and policy["drop_onsite"]:
            return StageResult(should_continue=False)
        extra_tags: List[str] = []
        locations = policy.get("non_remote_locations")
        if locations is not None and mode != "remote":
            location = raw_job.location or ""
            if locations.search(location):
                extra_tags.append("region:preferred")
            elif location_is_ambiguous(location):
                if policy.get("non_remote_unknown_location") == "drop":
                    return StageResult(should_continue=False)
                extra_tags.append("region:unknown")
            else:
                # Not fully remote and not in the preferred region: not interesting.
                return StageResult(should_continue=False)

        if mode == "unknown" and len((raw_job.content or "").strip()) < 200:
            # No description to judge the arrangement (e.g. Workday listings):
            # do not penalise, but the region rule above still applies.
            return StageResult(should_continue=True, tags=[f"mode:{mode}"] + extra_tags)

        delta = {
            "remote": policy["remote_bonus"],
            "hybrid": policy["hybrid_bonus"],
            "onsite": policy["onsite_penalty"],
            "unknown": policy["unknown_penalty"],
        }[mode]
        return StageResult(should_continue=True, score_delta=delta, tags=[f"mode:{mode}"] + extra_tags)
