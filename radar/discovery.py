"""Company discovery, CNCF landscape exploration, and remote ATS board probing."""

import datetime
import functools
import html
import os
import re
import sys
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
import yaml

from radar.config import (
    DATA_DIR,
    TARGETS_FILE,
    TARGETS_WRITE_FILE,
    get_obsidian_vault_path,
    load_profile,
)
from radar.http import FetchError, http_get_json

PEER_CATALOG_FILE = os.path.join(DATA_DIR, "peer_catalog.yaml")


@functools.lru_cache(maxsize=1)
def load_peer_catalog() -> list:
    """Curated peer companies from data/peer_catalog.yaml."""
    with open(PEER_CATALOG_FILE, "r", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("peers", [])


def load_tracked_ids() -> set:
    if not os.path.exists(TARGETS_FILE):
        return set()
    with open(TARGETS_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return {c["id"] for c in data.get("companies", [])}


def add_target_definition(target_dict: dict) -> bool:
    """Append a target definition to data/targets.local.yaml without touching committed templates."""
    target_id = target_dict["id"].lower()

    # Seed the personal list from the active one (e.g. the example) on first add.
    data = {}
    if os.path.exists(TARGETS_FILE):
        with open(TARGETS_FILE, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    existing_ids = {c["id"] for c in data.get("companies", [])}
    if target_id in existing_ids:
        print(f"[!] Company '{target_id}' already tracked in targets.yaml.")
        return False

    data.setdefault("companies", []).append(target_dict)
    with open(TARGETS_WRITE_FILE, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)

    print(f"[+] Added {target_dict['name']} ({target_dict['id']}) to {os.path.relpath(TARGETS_WRITE_FILE)}.")
    return True


def list_peers(category=None, tier=None, home_only=False):
    tracked = load_tracked_ids()
    print(f"\n{'ID':<15} | {'NAME':<20} | {'TIER':<16} | {'EOR':<5} | {'STATUS'}")
    print("-" * 80)
    for p in load_peer_catalog():
        if category and category.lower() not in p["category"].lower():
            continue
        if tier and tier.lower() != p["tier"].lower():
            continue
        if home_only and not p["eor_supported"]:
            continue

        status = "[TRACKED]" if p["id"] in tracked else "[AVAILABLE]"
        eor = "YES" if p["eor_supported"] else "NO"
        print(f"{p['id']:<15} | {p['name']:<20} | {p['tier']:<16} | {eor:<5} | {status}")


def add_peer(company_id: str):
    target_id = company_id.lower()
    match = next((p for p in load_peer_catalog() if p["id"].lower() == target_id), None)
    if not match:
        sys.exit(f"Company ID '{target_id}' not found in discovery catalog.")

    add_target_definition(match)


def query_cncf(query: str, limit: int = 20):
    print(f"[*] Fetching CNCF Landscape index for '{query}'...")
    url = "https://raw.githubusercontent.com/cncf/landscape/master/landscape.yml"
    req = urllib.request.Request(url, headers={"User-Agent": "JobRadar/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = yaml.safe_load(resp)
    except Exception as e:
        sys.exit(f"Error downloading CNCF landscape: {e}")

    q = query.lower()
    matches = []
    for cat in data.get("landscape", []):
        cat_name = cat.get("name", "")
        for sub in cat.get("subcategories", []):
            sub_name = sub.get("name", "")
            for item in sub.get("items", []):
                name = item.get("name", "").replace(" (member)", "")
                hp = item.get("homepage_url", "")
                if q in name.lower() or q in cat_name.lower() or q in sub_name.lower():
                    matches.append({
                        "name": name,
                        "category": f"{cat_name} / {sub_name}",
                        "url": hp,
                    })

    print(f"\nFound {len(matches)} CNCF entities matching '{query}':")
    for m in matches[:limit]:
        print(f"  - {m['name']:<25} | {m['category']:<40} | {m['url']}")


def candidate_slugs(slug: str, name: str = "") -> List[str]:
    """Generate candidate ATS board identifiers from company slug and name."""
    slugs = []

    def add(s: str):
        s = s.strip().lower()
        if s and s not in slugs and len(s) >= 2:
            slugs.append(s)

    clean_slug = re.sub(r"[^a-zA-Z0-9_-]+", "", slug.strip().lower())
    add(clean_slug)
    add(re.sub(r"[^a-zA-Z0-9]+", "", clean_slug))
    add(clean_slug.replace("-", ""))
    add(clean_slug.replace("-", "_"))

    if "-" in clean_slug:
        parts = clean_slug.split("-")
        add(parts[0])

    if name:
        clean_name = re.sub(r"[^a-zA-Z0-9]+", "", name).lower()
        add(clean_name)
        first_word = re.sub(r"[^a-zA-Z0-9]+", "", name.split()[0]).lower()
        add(first_word)

    return slugs


def _probe_greenhouse(slug: str) -> Optional[int]:
    try:
        data = http_get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=5)
        if isinstance(data, dict):
            jobs = data.get("jobs", [])
            return len(jobs) if isinstance(jobs, list) and len(jobs) > 0 else None
    except FetchError:
        pass
    return None


def _probe_lever(slug: str) -> Optional[int]:
    for host in ("api.lever.co", "api.eu.lever.co"):
        try:
            data = http_get_json(f"https://{host}/v0/postings/{slug}", timeout=5)
            if isinstance(data, list) and len(data) > 0:
                return len(data)
        except FetchError:
            pass
    return None


def _probe_ashby(slug: str) -> Optional[int]:
    try:
        query = """
        query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) {
          jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) {
            jobPostings { id }
          }
        }
        """
        data = http_get_json(
            "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams",
            json_body={
                "operationName": "ApiJobBoardWithTeams",
                "variables": {"organizationHostedJobsPageName": slug},
                "query": query,
            },
            timeout=5,
        )
        if isinstance(data, dict):
            postings = ((data.get("data") or {}).get("jobBoard") or {}).get("jobPostings", [])
            return len(postings) if isinstance(postings, list) and len(postings) > 0 else None
    except FetchError:
        pass
    return None


def _probe_smartrecruiters(slug: str) -> Optional[int]:
    try:
        data = http_get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", timeout=5)
        if isinstance(data, dict):
            content = data.get("content", [])
            count = data.get("totalFound", 0) or (len(content) if isinstance(content, list) else 0)
            return count if count > 0 else None
    except FetchError:
        pass
    return None


def _probe_workable(slug: str) -> Optional[int]:
    try:
        data = http_get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", timeout=5)
        if isinstance(data, dict):
            jobs = data.get("jobs", [])
            return len(jobs) if isinstance(jobs, list) and len(jobs) > 0 else None
    except FetchError:
        pass
    return None


def _probe_recruitee(slug: str) -> Optional[int]:
    try:
        data = http_get_json(f"https://{slug}.recruitee.com/api/offers/", timeout=5)
        if isinstance(data, dict):
            offers = data.get("offers", [])
            return len(offers) if isinstance(offers, list) and len(offers) > 0 else None
    except FetchError:
        pass
    return None


ATS_PROBERS = [
    ("greenhouse", _probe_greenhouse),
    ("lever", _probe_lever),
    ("ashby", _probe_ashby),
    ("smartrecruiters", _probe_smartrecruiters),
    ("workable", _probe_workable),
    ("recruitee", _probe_recruitee),
]


def probe_ats(slug_or_name: str, name: str = "") -> Optional[Tuple[str, str, int]]:
    """Probe major ATS platforms for active boards matching company slug/name.

    Supported engines: Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee.
    Returns (ats_name, board_id, active_openings_count) or None.
    """
    for s in candidate_slugs(slug_or_name, name):
        for ats_name, prober in ATS_PROBERS:
            count = prober(s)
            if count:
                return (ats_name, s, count)
    return None


def build_target_definition(
    company_id: str,
    name: str,
    ats: str,
    board: str,
    category: str = "Discovered",
    notes: str = "",
) -> Dict[str, Any]:
    """Construct a clean, valid CompanyTarget dictionary for targets.local.yaml."""
    return {
        "id": company_id.lower().strip(),
        "name": name.strip(),
        "tier": "scaleup",
        "category": category.strip(),
        "ats": ats.strip(),
        "board": board.strip(),
        "entity_in_home_country": False,
        "eor_supported": True,
        "notes": notes.strip(),
    }


def fetch_himalayas_jobs(
    query: str,
    country: Optional[str] = None,
    limit: int = 20,
) -> Tuple[int, List[Dict[str, Any]]]:
    """Query Himalayas remote jobs search endpoint; return (total_count, jobs_slice)."""
    params: Dict[str, Any] = {"q": query}
    if country:
        params["country"] = country

    url = f"https://himalayas.app/jobs/api/search?{urllib.parse.urlencode(params)}"
    data = http_get_json(url, timeout=15)
    total_count = data.get("totalCount", 0)
    raw_jobs = data.get("jobs", [])
    return total_count, raw_jobs[:limit]


def probe_company_cli(company: str, add: bool = False):
    """CLI handler for probing ATS engines for a single company."""
    print(f"[*] Probing ATS engines for '{company}'...")
    res = probe_ats(company)
    if not res:
        print(f"[-] No active board found on Greenhouse, Lever, Ashby, SmartRecruiters, Workable, or Recruitee for '{company}'.")
        return

    ats, board, count = res
    slug = company.lower().strip()
    name = company.capitalize()
    print("[+] Found active ATS board!")
    print(f"    Company:  {name}")
    print(f"    ATS:      {ats}")
    print(f"    Board ID: {board}")
    print(f"    Openings: {count}")

    target_def = build_target_definition(
        company_id=slug,
        name=name,
        ats=ats,
        board=board,
        category="Discovered",
        notes=f"Discovered via ATS probe ({ats}:{board})",
    )

    print("\nTarget YAML definition:")
    print("----------------------------------------")
    print(yaml.safe_dump([target_def], sort_keys=False, allow_unicode=True).strip())
    print("----------------------------------------")

    if add:
        add_target_definition(target_def)
    else:
        print(f"\nRun with '--add' to append directly to {os.path.relpath(TARGETS_WRITE_FILE)}.")


def query_himalayas(
    query: str,
    limit: int = 20,
    country: Optional[str] = None,
    probe: bool = True,
    add_slug: Optional[str] = None,
):
    """Search Himalayas remote jobs API and discover employer ATS boards."""
    print(f"[*] Querying Himalayas for '{query}'...")
    try:
        total_count, jobs_to_eval = fetch_himalayas_jobs(query, country=country, limit=limit)
    except FetchError as e:
        sys.exit(f"[-] Failed to fetch from Himalayas API: {e}")

    if not jobs_to_eval:
        print(f"[-] No jobs found on Himalayas matching '{query}'.")
        return

    # Deduplicate by company slug
    companies: Dict[str, Dict[str, Any]] = {}
    for j in jobs_to_eval:
        c_slug = j.get("companySlug") or ""
        if not c_slug:
            continue
        if c_slug not in companies:
            companies[c_slug] = {
                "slug": c_slug,
                "name": j.get("companyName", c_slug),
                "jobs": [],
                "locations": set(),
            }
        companies[c_slug]["jobs"].append(j)
        for loc in j.get("locationRestrictions", []):
            companies[c_slug]["locations"].add(loc)

    tracked_ids = load_tracked_ids()

    # If --add is specified, handle directly
    if add_slug:
        target_slug = add_slug.lower().strip()
        comp = companies.get(target_slug)
        if not comp:
            # Check if any company slug contains or matches target_slug
            comp = next((c for s, c in companies.items() if target_slug in s), None)

        if not comp:
            sys.exit(f"[-] Company '{add_slug}' not found in current search results.")

        comp_name = comp["name"]
        ats_res = probe_ats(comp["slug"], comp_name) if probe else None
        if not ats_res:
            sys.exit(
                f"[-] Could not auto-detect ATS board for '{comp_name}' ({comp['slug']}).\n"
                f"    Check {comp['jobs'][0].get('applicationLink', '')} and add manually."
            )

        ats, board, _ = ats_res
        sample_title = comp["jobs"][0].get("title", query)
        target_def = build_target_definition(
            company_id=comp["slug"],
            name=comp_name,
            ats=ats,
            board=board,
            category=query,
            notes=f"Discovered via Himalayas ({sample_title})",
        )
        add_target_definition(target_def)
        return

    print(f"\nFound {total_count} jobs on Himalayas ({len(companies)} companies evaluated):\n")
    print(f"{'COMPANY':<22} | {'ATS BOARD':<20} | {'OPENINGS':<8} | {'STATUS':<11} | {'SAMPLE ROLE'}")
    print("-" * 105)

    discovered_targets = []
    for c_slug, c_info in companies.items():
        name = c_info["name"][:22]
        is_tracked = c_slug in tracked_ids
        status = "[TRACKED]" if is_tracked else "[NEW]"

        ats_board = "-"
        openings_str = "-"
        sample_role = c_info["jobs"][0].get("title", "")[:35]
        locs = ", ".join(sorted(list(c_info["locations"]))[:2])
        if locs:
            sample_role = f"{sample_role} ({locs})"[:38]

        if probe and not is_tracked:
            res = probe_ats(c_slug, c_info["name"])
            if res:
                ats, board, count = res
                ats_board = f"{ats}:{board}"[:20]
                openings_str = str(count)
                discovered_targets.append(
                    build_target_definition(
                        company_id=c_slug,
                        name=c_info["name"],
                        ats=ats,
                        board=board,
                        category=query,
                        notes=f"Discovered via Himalayas ({c_info['jobs'][0].get('title', '')})",
                    )
                )

        print(f"{name:<22} | {ats_board:<20} | {openings_str:<8} | {status:<11} | {sample_role}")

    if discovered_targets:
        print("\n" + "=" * 80)
        print(f"Discovered {len(discovered_targets)} verified ATS boards ready to track:")
        print("=" * 80)
        for dt in discovered_targets:
            print(f"\n  - id: {dt['id']}")
            print(f"    name: \"{dt['name']}\"")
            print(f"    tier: {dt['tier']}")
            print(f"    category: \"{dt['category']}\"")
            print(f"    ats: {dt['ats']}")
            print(f"    board: {dt['board']}")
            print(f"    entity_in_home_country: {str(dt['entity_in_home_country']).lower()}")
            print(f"    eor_supported: {str(dt['eor_supported']).lower()}")
            print(f"    notes: \"{dt['notes']}\"")

        first_slug = discovered_targets[0]["id"]
        print(f"\nQuick add: uv run python3 radar.py discover himalayas \"{query}\" --add {first_slug}")


def resolve_digest_queries() -> List[str]:
    """Extract search keywords from candidate profile pillars or title weights."""
    profile = load_profile()
    queries: List[str] = []

    # 1. From deep_domain_expertise keywords
    for pillar in profile.get("deep_domain_expertise", []):
        for kw in pillar.get("keywords", [])[:2]:
            kw_clean = kw.strip().lower()
            if kw_clean and kw_clean not in queries:
                queries.append(kw_clean)
        if not pillar.get("keywords") and pillar.get("category"):
            cat = pillar["category"].split("&")[0].split("/")[0].strip().lower()
            if cat and cat not in queries:
                queries.append(cat)

    # 2. From scoring_weights.title_keywords
    title_kws = profile.get("scoring_weights", {}).get("title_keywords", {})
    sorted_kws = sorted(title_kws.items(), key=lambda x: x[1], reverse=True)
    for kw, _ in sorted_kws[:3]:
        kw_clean = kw.strip().lower()
        if kw_clean and kw_clean not in queries:
            queries.append(kw_clean)

    return queries[:5] if queries else ["linux", "kubernetes", "sre", "platform"]


def resolve_digest_country() -> Optional[str]:
    """Resolve candidate location for discovery filtering."""
    env_country = os.environ.get("CANDIDATE_COUNTRY")
    if env_country:
        return env_country.strip()
    profile = load_profile()
    candidate = profile.get("candidate", {})
    loc = candidate.get("location")
    return loc.strip() if loc else None


def format_discovery_digest_telegram(items: List[Dict[str, Any]]) -> str:
    """Format discovery digest into clean Telegram HTML message."""
    count = len(items)
    lines = [
        "🔭 <b>Job Radar: Weekly Discovery Digest</b>",
        f"Found <b>{count}</b> new untracked company boards hiring in your domain:\n",
    ]
    for it in items:
        name = html.escape(it["name"])
        ats = html.escape(it["ats"])
        board = html.escape(it["board"])
        openings = it.get("openings", 0)
        role = html.escape(it.get("sample_role", ""))
        query = html.escape(it.get("query", ""))
        cid = html.escape(it["id"])

        lines.append(f"• <b>{name}</b> (<code>{ats}:{board}</code> | <b>{openings}</b> openings)")
        if role:
            lines.append(f"  Role: <i>{role}</i>")
        lines.append(f"  Track: <code>python3 radar.py discover himalayas \"{query}\" --add {cid}</code>\n")

    return "\n".join(lines).strip()


def write_discovery_digest_obsidian(items: List[Dict[str, Any]]) -> Optional[str]:
    """Write discovery digest markdown note to Obsidian vault."""
    vault_path = get_obsidian_vault_path()
    if not vault_path:
        return None

    disc_dir = os.path.join(vault_path, "Discovered")
    os.makedirs(disc_dir, exist_ok=True)

    now = datetime.datetime.now()
    week_str = now.strftime("%Y-W%W")
    filepath = os.path.join(disc_dir, f"Discovery Digest {week_str}.md")

    lines = [
        "---",
        f'date: "{now.strftime("%Y-%m-%d")}"',
        'type: "discovery_digest"',
        f"new_companies: {len(items)}",
        "---",
        "",
        f"# Weekly Discovery Digest ({now.strftime('%Y-%m-%d')})",
        "",
        f"Discovered **{len(items)}** verified company ATS boards matching target profile keywords:",
        "",
        "| Company | ATS | Board ID | Openings | Sample Role | Track Command |",
        "|---|---|---|---|---|---|",
    ]

    for it in items:
        name = it["name"]
        ats = it["ats"]
        board = it["board"]
        openings = it.get("openings", 0)
        role = it.get("sample_role", "").replace("|", "-")
        cid = it["id"]
        q = it.get("query", "")
        cmd = f"`radar discover himalayas \"{q}\" --add {cid}`"
        lines.append(f"| **{name}** | {ats} | `{board}` | {openings} | {role} | {cmd} |")

    content = "\n".join(lines) + "\n"
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)

    return filepath


def run_discovery_digest(
    queries: Optional[List[str]] = None,
    limit: int = 15,
    country: Optional[str] = None,
    notify: bool = False,
    obsidian: bool = False,
    force: bool = False,
):
    """Run periodic discovery scan across domain keywords and report new employer ATS boards."""
    from radar.db import (
        get_all_discoveries,
        get_db,
        get_unalerted_discoveries,
        mark_discoveries_alerted,
        record_discovery,
    )
    from radar.sinks.telegram_sink import send_telegram_message

    conn = get_db()
    active_queries = queries or resolve_digest_queries()
    active_country = country if country is not None else resolve_digest_country()
    tracked_ids = load_tracked_ids()

    existing = {d["id"]: d for d in get_all_discoveries(conn)}

    print(f"[*] Running Discovery Digest across keywords: {', '.join(active_queries)}")
    if active_country:
        print(f"[*] Geographic filter: {active_country}")

    newly_probed = 0
    for q in active_queries:
        try:
            _, raw_jobs = fetch_himalayas_jobs(q, country=active_country, limit=limit)
        except FetchError as e:
            print(f"  ! {q}: fetch failed ({e}), skipping", file=sys.stderr)
            continue

        for j in raw_jobs:
            c_slug = (j.get("companySlug") or "").strip().lower()
            c_name = j.get("companyName", c_slug)
            if not c_slug or c_slug in tracked_ids:
                continue

            if not force and c_slug in existing and existing[c_slug].get("digest_sent_at"):
                continue

            res = probe_ats(c_slug, c_name)
            if res:
                ats, board, count = res
                sample_role = j.get("title", q)
                record_discovery(
                    conn,
                    company_id=c_slug,
                    name=c_name,
                    ats=ats,
                    board=board,
                    openings=count,
                    sample_role=sample_role,
                    query=q,
                )
                newly_probed += 1

    digest_items = get_all_discoveries(conn) if force else get_unalerted_discoveries(conn)
    digest_items = [d for d in digest_items if d["id"] not in tracked_ids]

    if not digest_items:
        print("\n[+] Discovery digest complete: No new untracked ATS boards found.")
        return

    print(f"\n[+] Discovery digest: Found {len(digest_items)} new unvetted company boards:\n")
    print(f"{'COMPANY':<22} | {'ATS BOARD':<20} | {'OPENINGS':<8} | {'SAMPLE ROLE'}")
    print("-" * 75)
    for it in digest_items:
        comp = it["name"][:22]
        board = f"{it['ats']}:{it['board']}"[:20]
        openings = str(it.get("openings", 0))
        role = it.get("sample_role", "")[:20]
        print(f"{comp:<22} | {board:<20} | {openings:<8} | {role}")

    if notify:
        tg_text = format_discovery_digest_telegram(digest_items)
        sent = send_telegram_message(tg_text)
        if sent:
            print("[+] Dispatched weekly discovery digest to Telegram.")
        else:
            print("[-] Failed to send Telegram digest notification.", file=sys.stderr)

    if obsidian:
        note_path = write_discovery_digest_obsidian(digest_items)
        if note_path:
            print(f"[+] Wrote discovery digest to Obsidian: {os.path.relpath(note_path)}")
        else:
            print("[-] Obsidian export skipped: vault path not configured.", file=sys.stderr)

    item_ids = [d["id"] for d in digest_items]
    mark_discoveries_alerted(conn, item_ids)

