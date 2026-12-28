"""Screening policy: title rules, remote/EMEA enforcement, scoring (spec 007).

Faithful port of the old repo's scripts/job_sources.py policy layer. The
comments on the hint sets are load-bearing history: they record false
positives that were fought and fixed; do not "clean them up".
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Any, cast

from harrier.screening.normalized import NormalizedJob, normalize

# The candidate config is user-authored JSON (profile store or the committed
# example); access is funneled through the typed helpers at the bottom.
CandidateConfig = dict[str, Any]

EXCLUDED_TITLE_HINTS: frozenset[str] = frozenset(
    {
        "manager",
        "head of",
        "director",
        "recruiter",
        "designer",
        "sales",
        "support",
        "mobile",
        "android",
        "ios",
        "react native",
        "qa",
        "sdet",
        "data engineer",
        "data scientist",
        "devops",
        "sre",
        "security engineer",
        "machine learning",
        "ml engineer",
    }
)

REMOTE_NEGATIVE_HINTS: frozenset[str] = frozenset(
    {
        "hybrid",
        "on-site",
        "onsite",
        "in office",
        "in-office",
        "office required",
        "must be in office",
        "relocation",
        "must be based",
        # "office" removed: matches "Remote (Home Office)", a valid remote location
        # "flex" removed: matches "flex remote" / "flexible remote", valid remote signals
    }
)

REGION_NEGATIVE_HINTS: frozenset[str] = frozenset(
    {
        "united states",
        "usa",
        "us only",
        "canada",
        "north america",
        "americas",
        "new york",
        "san francisco",
        "boston",
        "austin",
    }
)
# NOTE: EU work permit / EU residency / EU citizenship phrases are intentionally
# NOT in any hard-rejection list. The candidate can contract through an EU legal
# entity, so these requirements are satisfiable via B2B, never blockers. See
# PREFERRED_SIGNAL_WEIGHTS: those phrases are POSITIVE signals.
#
# Naming the class here rather than trusting the negative lists not to contain
# it. "must be based" sits in REMOTE_NEGATIVE_HINTS and was matched against the
# location field, so `Remote (must be based in the EU)` was rejected as hybrid:
# the exact phrasing an EU-permit posting uses, and the one the invariant
# singles out (spec 032). These are stripped from a location before any
# negative hint sees it, so a hint added later cannot reintroduce the defect.
EU_PERMIT_PATTERNS: tuple[str, ...] = (
    r"must be (?:based|located|resident)\s+(?:in|within)\s+(?:the\s+)?(?:eu|eea|europe)\b",
    r"must reside\s+(?:in|within)\s+(?:the\s+)?(?:eu|eea|europe)\b",
    r"(?:eu|eea|european)\s+(?:work\s+)?(?:permit|visa|citizenship|residency)",
    r"right to work\s+(?:in|within)\s+(?:the\s+)?(?:eu|eea|europe)\b",
    r"(?:eu|eea)[- ]based\s+(?:contractor|entity|company)",
    r"eu residents only",
)

# Matched against a single location segment. A bare `us` is safe here because
# word boundaries stop it inside Siracusa and Jerusalem, both of which the
# unanchored version rejected as non-EMEA.
NON_EMEA_LOCATION_PATTERNS: tuple[str, ...] = (
    r"\bus\b",
    r"\bu\.s\.?\b",
    r"\busa\b",
    r"\bunited states\b",
    r"\bcanada\b",
    r"\bnorth america\b",
    r"\bamericas\b",
    r"\blatam\b",
    r"\bapac\b",
    r"\bnew york\b",
    r"\bsan francisco\b",
    r"\bboston\b",
    r"\baustin\b",
    r"\bseattle\b",
    r"\btoronto\b",
)

# Where one location field holds several *alternative* places. Ashby joins with
# " | ". Deliberately not "-", which appears inside on-site and remote-first,
# and deliberately not ",": a comma qualifies a location rather than offering
# an alternative, so splitting on it evaluated "On-site" and "Madrid"
# separately and each passed on its own.
LOCATION_SEPARATORS = r"\s*(?:\||;|/| or )\s*"

REMOTE_POSITIVE_PATTERNS: tuple[str, ...] = (
    r"\bremote\b",
    r"\bdistributed\b",
    r"\bwork from home\b",
)

PREFERRED_REGION_PATTERNS: tuple[str, ...] = (
    r"\beurope\b",
    r"\bemea\b",
    r"\beu\b",
    r"\bcet\b",
    r"\bcest\b",
    r"europe time zones?",
    r"worldwide.*3 hours cet",
    r"\bworldwide\b",
    r"\bglobal\b",
    r"\banywhere\b",
    r"\bremote[- ]first\b",
    r"\bgmt\b",
    r"\butc\b",
    r"\bturkey\b",
    r"\btürkiye\b",
    r"\bmiddle east\b",
)

# The members of PREFERRED_REGION_PATTERNS that do not name a region. They
# match "anywhere in the US" and "remote-first, US only" as readily as a
# European posting, so they cannot vouch for a location being in scope
# (spec 078). `\banywhere\b` is the pattern behind the posting that scored 151.
AMBIGUOUS_REGION_PATTERNS: frozenset[str] = frozenset(
    {
        r"\bworldwide\b",
        r"\bglobal\b",
        r"\banywhere\b",
        r"\bremote[- ]first\b",
        r"\butc\b",
        # An offset from it names a band, not a region: "GMT-5" is the US
        # east coast (spec 078 amendment).
        r"\bgmt\b",
    }
)

# Blockers: phrases that make a posting impossible for this candidate rather
# than merely less attractive (spec 078). They lower a rank and never reject;
# the gates above are the only filter. Matched after the EU-permit phrases are
# stripped, so "must be based in the EU" can never read as one.
#
# A bare `us` is only trusted inside a phrase that cannot be ordinary English:
# "join us only if" and "contact us based on" are sentences, "us-only" and
# "anywhere in the us" are not.
US_SCOPE_PATTERNS: tuple[str, ...] = (
    r"\banywhere in the (?:us|u\.s\.?|usa|united states)\b",
    r"\bus-only\b",
    r"\b(?:u\.s\.|usa|united states)[- ]only\b",
    r"\bmust (?:reside|live|be located|be based) in the (?:us|u\.s\.?|usa|united states)\b",
    r"\b(?:us|u\.s\.) time ?zones? only\b",
    r"\b(?:authorized|eligible) to work in the (?:us|u\.s\.?|usa|united states)\b",
)

# US payroll and immigration terms. "opt" and "f1" appear only with the word
# that makes them a visa class, so "opt in" and Formula 1 are not.
#
# Deliberately absent, after checking the tables against real decisions
# before merge (spec 078 amendment): "no visa sponsorship" and its variants,
# which European employers write as often as American ones and which do not
# bind a candidate contracting through an EU entity; and "US-based" or
# "based in the US", which describe where a company's team sits as often as
# where a role must be. A US-only role that says either is caught by the
# US scope phrases above.
EMPLOYMENT_BLOCKER_PATTERNS: tuple[str, ...] = (
    r"\bw-?2\b",
    r"\bat[- ]will employment\b",
    r"\bemployment at[- ]will\b",
    r"\bstudent visas?\b",
    r"\bf-?1 (?:visa|students?)\b",
    r"\b(?:stem )?(?:opt|cpt)(?:/(?:opt|cpt))? (?:students?|candidates?|visa|eligible)\b",
    r"\b(?:us|u\.s\.) citizens? only\b",
    r"\bmust be an? (?:us|u\.s\.) citizen\b",
    r"\b(?:us|u\.s\.) citizens? or (?:green card|permanent resident)",
    r"\bgreen card holders? only\b",
    r"\bsecurity clearance (?:is )?required\b",
    r"\brequires? (?:an? )?(?:active )?security clearance\b",
    r"\b(?:active|current) (?:secret|top secret|ts/sci) clearance\b",
)

# US retirement and tax-advantaged accounts: benefits that exist only on US
# payroll, so a posting offering one with no alternative pays through a
# payroll the candidate cannot join (spec 088). Medical, dental, vision and
# disability cover are absent because European employers offer them too.
# The leading guard keeps "1401k" and "2,401k" out; salaries are rule 3, in
# `_is_money`.
US_PAYROLL_PATTERNS: tuple[str, ...] = (
    r"(?<![\w.,])401\s?\(?k\)?(?!\w)",
    r"(?<![\w.,])403\s?\(?b\)?(?!\w)",
    r"\bhealth savings accounts?\b",
)

# Where a person may work, said so that a US benefit beside it is one
# region's (spec 088, rule 4). Bare "worldwide", "global" and "around the
# world" are absent: they describe customers and offices as often as hiring.
US_PAYROLL_REACH_PATTERNS: tuple[str, ...] = (
    r"\bwork from anywhere\b(?! in the (?:us|u\.s\.?|usa|united states)\b)",
    r"\banywhere in the world\b",
    r"\b(?:from|in) any country\b(?! in the (?:us|u\.s\.?|usa|united states)\b)",
    r"\bglobally distributed\b",
)

SKILL_SIGNALS: dict[str, int] = {
    "typescript": 7,
    "vue": 7,
    "nuxt": 6,
    "react": 7,
    "next.js": 5,
    "frontend": 5,
    "front end": 5,
    "fullstack": 4,
    "full stack": 4,
    "product engineer": 6,
    "node": 4,
}

# Which side of the stack a posting leans to, for the learned score's
# `frontend_share` (spec 077). Counted, not weighted: the backend side has no
# weights to borrow, and inventing some would be the hand tuning the learned
# score exists to replace. TypeScript, Node and full stack name both sides
# and count for neither. Angular is in neither: it is frontend, but
# `SKILL_SIGNALS` does not name it, so it would pull the share towards a
# stack the skill table does not reward.
FRONTEND_TERMS: tuple[str, ...] = (
    "frontend",
    "front end",
    "front-end",
    "react",
    "vue",
    "nuxt",
    "next.js",
    "svelte",
    "css",
)
BACKEND_TERMS: tuple[str, ...] = (
    "backend",
    "back end",
    "back-end",
    "java",
    "spring",
    "kotlin",
    "golang",
    ".net",
    "c#",
    "python",
    "django",
    "ruby",
    "rails",
    "php",
    "scala",
    "microservices",
)

PREFERRED_SIGNAL_WEIGHTS: dict[str, int] = {
    "ownership": 4,
    "testing": 4,
    "ci/cd": 4,
    "architectural influence": 4,
    "strong engineering culture": 3,
    "observability": 4,
    "performance": 4,
    # EU contractor signals: an EU legal entity makes these an exact fit.
    "eu work permit": 5,
    "right to work in eu": 5,
    "eu-based contractor": 5,
    "eu entity": 5,
    "based in eu": 4,
}

DEFAULT_SCORING: dict[str, object] = {
    "base_score": 30,
    "exact_title_bonus": 20,
    "include_keyword_bonus": 6,
    "include_keyword_bonus_cap": 18,
    "remote_bonus": 10,
    "preferred_region_bonus": 8,
    "skill_signals": SKILL_SIGNALS,
    "preferred_signal_weights": PREFERRED_SIGNAL_WEIGHTS,
}

DOMAIN_KEYWORDS: dict[str, list[str]] = {
    "devtools": [
        "developer tools",
        "devtools",
        "dev tools",
        "developer platform",
        "developer experience",
        "dx",
    ],
    "productivity": ["productivity", "collaboration", "project management", "workflow"],
    "fintech": ["fintech", "financial", "payments", "banking", "trading"],
    "ai platform": [
        "ai platform",
        "machine learning platform",
        "ml platform",
        "artificial intelligence",
    ],
    "clean energy": ["clean energy", "renewable", "sustainability", "carbon", "climate"],
    "health tech": ["healthtech", "health tech", "healthcare", "medical", "biotech"],
}

# There is no score cutoff. The gates are the filter and the score only ranks
# (spec 033), and the reason is arithmetic rather than taste.
#
# Anything that reaches scoring has already passed `title_allowed`, so it
# matched at least one include keyword, and passed `remote_region_allowed`,
# which requires the same REMOTE_POSITIVE_PATTERNS over the same text that
# the remote bonus rewards. So base 30 plus the smallest include bonus plus
# the remote bonus is unavoidable, and for an ATS posting the region gate
# forces the region bonus too. The floor is 59 against a cutoff of 55: it
# could not reject.
#
# Except on one path, and that was worse. A LinkedIn result skips only the
# preferred-region text requirement, because those searches are region-scoped
# at query level, so it never earns the region bonus and its floor is 51.
# Since spec 053 the LinkedIn path shares the remote-text requirement with
# every other path (the query-level remote filter no longer exists), so the
# remote bonus is forced there too and the floors differ by exactly the
# region bonus. Historically the only postings the cutoff ever rejected were
# LinkedIn ones, and it rejected them for the mechanism that makes them
# valid. A filter that fires on one source as a side effect of that source
# being correct is worse than no filter.
#
# `tests/test_scoring.py::test_the_arithmetic_floor_is_derived_from_the_rules`
# derives both floors from the configuration rather than restating them, so a
# weight change that moves them fails rather than quietly re-tuning this note.
SCORE_FLOOR_NOTE = "the gates filter; the score ranks. See the derivation in rules.py (spec 033)."


def text_matches_any_pattern(text: str, patterns: tuple[str, ...]) -> bool:
    return any(re.search(pattern, text) for pattern in patterns)


def _cfg_dict(cfg: CandidateConfig, key: str) -> dict[str, Any]:
    raw = cfg.get(key)
    return cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}


def _str_list(container: dict[str, Any], key: str) -> list[str]:
    raw = container.get(key)
    if not isinstance(raw, list):
        return []
    return [str(item) for item in cast("list[object]", raw)]


def title_allowed(title: str, candidate_cfg: CandidateConfig) -> bool:
    title_norm = normalize(title)
    # Word-matched, not substring: "ios" and "qa" matched inside ordinary
    # words and rejected titles that were never mobile or QA roles (spec 032).
    if any(contains_word(title_norm, token) for token in EXCLUDED_TITLE_HINTS):
        return False
    targets = _cfg_dict(candidate_cfg, "targets")
    exact_titles = [normalize(item) for item in _str_list(targets, "titles")]
    include = [normalize(item) for item in _str_list(targets, "title_keywords_include")]
    exclude = [normalize(item) for item in _str_list(targets, "title_keywords_exclude")]
    if any(contains_word(title_norm, token) for token in exclude):
        return False
    if any(exact == title_norm for exact in exact_titles):
        return True
    return sum(1 for token in include if token and contains_word(title_norm, token)) >= 1


def is_target_title_variant(title: str, exact_titles: list[str]) -> bool:
    if title in exact_titles:
        return True
    for exact_title in exact_titles:
        if not title.startswith(exact_title):
            continue
        suffix = title[len(exact_title) :].strip(" -()")
        if suffix and text_matches_any_pattern(
            suffix, REMOTE_POSITIVE_PATTERNS + PREFERRED_REGION_PATTERNS
        ):
            return True
    return False


def contains_word(text: str, token: str) -> bool:
    """Word-boundary containment, never bare substring.

    The unanchored version matched `usa` inside Siracusa and Jerusalem and
    rejected both as non-EMEA. Every keyword list goes through here now.
    """
    return re.search(rf"(?<!\w){re.escape(token)}(?!\w)", text) is not None


def strip_eu_permit_phrases(text: str) -> str:
    """Remove the EU-permit phrase class before any negative hint sees it."""
    cleaned = text
    for pattern in EU_PERMIT_PATTERNS:
        cleaned = re.sub(pattern, " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def split_locations(location: str) -> list[str]:
    """One location field, one entry per alternative place it names.

    Providers join several locations into one string, and matching the whole
    field meant a single out-of-scope office rejected the entire posting.
    """
    parts = [part.strip() for part in re.split(LOCATION_SEPARATORS, location)]
    return [part for part in parts if part] or ([location.strip()] if location.strip() else [])


def location_is_remote(segment: str) -> bool:
    cleaned = strip_eu_permit_phrases(segment)
    return not any(contains_word(cleaned, token) for token in REMOTE_NEGATIVE_HINTS)


def location_is_in_region(segment: str) -> bool:
    cleaned = strip_eu_permit_phrases(segment)
    return not text_matches_any_pattern(cleaned, NON_EMEA_LOCATION_PATTERNS)


# The gate order, and the field each rule may read. Stated here because the
# defect this spec fixes was a rule reading a field its own comment said it
# must not. Asserted by
# tests/test_screening_location.py::test_the_gate_order_is_what_the_module_declares.
GATE_ORDER: tuple[tuple[str, str], ...] = (
    ("not remote", "location"),
    ("region looks non-EMEA", "location and title"),
    ("remote signal missing", "title, location and description"),
    ("preferred region missing", "title, location and description"),
)


# The reason a posting passes this gate because of its city (spec 171). The
# pipeline reads it back: such a posting needs no remote declaration.
OFFICE_CITY_REASON = "office in a chosen city"


def fold_city(text: str) -> str:
    """A place name for matching: case, accents, the Turkish dotless i and
    repeated spaces ignored, so either spelling of a city reads alike."""
    return re.sub(r"\s+", " ", fold_text(text).replace("\u0131", "i")).strip()


def location_names_city(segment: str, office_cities: Collection[str]) -> bool:
    folded = fold_city(segment)
    return any(contains_word(folded, fold_city(city)) for city in office_cities)


def remote_region_allowed(
    job: NormalizedJob,
    candidate_cfg: CandidateConfig,
    office_cities: Collection[str] = (),
) -> tuple[bool, str]:
    """`office_cities` are the cities whose hybrid and on-site postings are
    kept (spec 171). Only the location field is asked for one."""
    title = normalize(job["title"])
    location = normalize(job["location"])
    description = normalize(job["description"])
    combined = f"{title} {location} {description}".strip()

    # DELIBERATE: negative hints check the location field only, never the
    # description. Descriptions routinely contain the words in comparisons
    # ("unlike hybrid roles, we are fully remote"). Pinned by
    # test_hybrid_wording_in_description_does_not_reject and
    # test_must_be_based_in_eu_description_stays_accepted.
    #
    # Evaluated per location, and a posting qualifies when any one of its
    # locations does. Permit phrases are stripped first, so the phrasing the
    # invariant calls a positive signal cannot read as a hybrid marker.
    segments = split_locations(location)
    if segments:
        office_segments = [
            segment for segment in segments if location_names_city(segment, office_cities)
        ]
        remote_segments = [segment for segment in segments if location_is_remote(segment)]
        if not remote_segments and not office_segments:
            return False, "location says hybrid/on-site"
        if not any(location_is_in_region(s) for s in [*remote_segments, *office_segments]):
            return False, "region looks non-EMEA"
        in_office_city = any(location_is_in_region(segment) for segment in office_segments)
    else:
        in_office_city = False

    # The title carries the unambiguous names only. A bare "us" is not among
    # them: it is a word that appears in ordinary titles, and the location
    # check above already covers the real shapes.
    if any(contains_word(title, token) for token in REGION_NEGATIVE_HINTS):
        return False, "region looks non-EMEA"

    if in_office_city:
        return True, OFFICE_CITY_REASON

    # An explicit signal from the source outranks text matching. Only one
    # source's signal used to be consulted, so a posting from a board that
    # publishes nothing but remote roles was rejected for a missing remote
    # signal (spec 032).
    signal = job["remote_signal"]
    if signal and signal != "unknown":
        if signal == "linkedin_search":
            # The searches are still region-scoped at query level (geoId is a
            # live URL filter), so the preferred-region text requirement stays
            # waived: requiring it would re-reject EMEA postings whose text
            # names only a city (specs 032, 033). The remote guarantee is
            # gone: LinkedIn's AI search retired f_WT and the actor converts
            # it to keywords, so remote must be evidenced by the posting
            # itself. A declared workplace type arrives in the location field
            # via normalize_apify_job (spec 053).
            if text_matches_any_pattern(combined, REMOTE_POSITIVE_PATTERNS):
                return True, "linkedin region-scoped search with remote evidence"
            return False, "remote signal missing"
        return True, f"source declares {signal}"

    if not text_matches_any_pattern(combined, REMOTE_POSITIVE_PATTERNS):
        return False, "remote signal missing"

    candidate = _cfg_dict(candidate_cfg, "candidate")
    preferred_regions = [normalize(item) for item in _str_list(candidate, "preferred_regions")]
    preferred_countries = [normalize(item) for item in _str_list(candidate, "preferred_countries")]
    allowed_tokens = [token for token in preferred_regions + preferred_countries if token]
    has_preferred_region_signal = any(
        contains_word(combined, token) for token in allowed_tokens
    ) or text_matches_any_pattern(combined, PREFERRED_REGION_PATTERNS)
    if allowed_tokens and not has_preferred_region_signal:
        return False, "preferred region missing"

    return True, "remote-only Europe/EMEA signal present"


def scoring_config(candidate_cfg: CandidateConfig) -> dict[str, Any]:
    raw = _cfg_dict(candidate_cfg, "scoring")

    def _int(key: str) -> int:
        return int(raw.get(key, DEFAULT_SCORING[key]))

    config: dict[str, Any] = {
        "base_score": _int("base_score"),
        "exact_title_bonus": _int("exact_title_bonus"),
        "include_keyword_bonus": _int("include_keyword_bonus"),
        "include_keyword_bonus_cap": _int("include_keyword_bonus_cap"),
        "remote_bonus": _int("remote_bonus"),
        "preferred_region_bonus": _int("preferred_region_bonus"),
        "skill_signals": dict(SKILL_SIGNALS),
        "preferred_signal_weights": dict(PREFERRED_SIGNAL_WEIGHTS),
    }
    skill_signals = raw.get("skill_signals")
    if isinstance(skill_signals, dict):
        signals = cast("dict[str, Any]", skill_signals)
        cast("dict[str, int]", config["skill_signals"]).update(
            {str(key): int(value) for key, value in signals.items()}
        )
    preferred = raw.get("preferred_signal_weights")
    if isinstance(preferred, dict):
        weights = cast("dict[str, Any]", preferred)
        cast("dict[str, int]", config["preferred_signal_weights"]).update(
            {str(key): int(value) for key, value in weights.items()}
        )
    return config


def score_job(job: NormalizedJob, candidate_cfg: CandidateConfig) -> tuple[int, list[str]]:
    title = normalize(job["title"])
    text = normalize(f"{job['title']} {job['description']}")
    scoring_text = normalize(f"{job['title']} {job['location']} {job['description']}")
    targets = _cfg_dict(candidate_cfg, "targets")
    exact_titles = [normalize(item) for item in _str_list(targets, "titles")]
    scoring = scoring_config(candidate_cfg)
    score = int(scoring["base_score"])
    reasons: list[str] = []

    if is_target_title_variant(title, exact_titles):
        score += int(scoring["exact_title_bonus"])
        reasons.append("exact target title")

    include_tokens = [normalize(item) for item in _str_list(targets, "title_keywords_include")]
    matched_include = [token for token in include_tokens if token and token in text]
    if matched_include:
        score += min(
            int(scoring["include_keyword_bonus_cap"]),
            len(matched_include) * int(scoring["include_keyword_bonus"]),
        )
        reasons.append("title/stack keywords=" + ",".join(matched_include[:4]))

    for token, weight in cast("dict[str, int]", scoring["skill_signals"]).items():
        if token in text:
            score += weight

    for token, weight in cast("dict[str, int]", scoring["preferred_signal_weights"]).items():
        if token in text:
            score += weight

    if text_matches_any_pattern(scoring_text, REMOTE_POSITIVE_PATTERNS):
        score += int(scoring["remote_bonus"])
        reasons.append("explicit remote signal")
    if text_matches_any_pattern(scoring_text, PREFERRED_REGION_PATTERNS):
        score += int(scoring["preferred_region_bonus"])
        reasons.append("preferred region signal")

    # Domain preference bonus: highest single match wins, no stacking.
    primary_bonus, secondary_bonus = _domain_bonuses(candidate_cfg)
    prefs = _cfg_dict(candidate_cfg, "preferences")
    primary_domains = [normalize(d) for d in _str_list(prefs, "domains_preferred")]
    secondary_domains = [normalize(d) for d in _str_list(prefs, "domains_secondary")]
    domain_text = normalize(f"{job['company']} {job['title']} {job['description']}")
    best_domain_bonus = 0
    matched_domain = ""
    for domain in primary_domains:
        for keyword in DOMAIN_KEYWORDS.get(domain, []):
            if keyword in domain_text:
                best_domain_bonus = primary_bonus
                matched_domain = domain
                break
        if best_domain_bonus:
            break
    if not best_domain_bonus:
        for domain in secondary_domains:
            for keyword in DOMAIN_KEYWORDS.get(domain, []):
                if keyword in domain_text:
                    best_domain_bonus = secondary_bonus
                    matched_domain = domain
                    break
            if best_domain_bonus:
                break
    if best_domain_bonus:
        score += best_domain_bonus
        reasons.append(f"domain={matched_domain}")

    # No saturation cap. It was `min(score, 120)`, and a strong realistic
    # posting reaches 120 exactly: developer tools, remote across Europe,
    # TypeScript, React, testing, CI/CD, observability, EU contractor. A
    # strictly better one scored the same, so the cap destroyed ordering at
    # the top of the ranking, which is the only place the ranking is read.
    #
    # It had a purpose while a cutoff existed, as a bound on how far a good
    # posting could sit above the threshold. There is no threshold now (spec
    # 033) and the score is purely ordinal, so a bound on it buys nothing and
    # costs the distinction between the best two rows.
    # Proved by `tests/test_scoring.py::test_two_strong_postings_are_not_tied_by_a_cap`.

    # A posting the candidate cannot take ranks below every posting they can
    # (spec 078). Once, however many blockers fire: it is already below
    # everything eligible, and ordering among impossible postings has no value.
    found = blockers(job)
    if found:
        score -= blocker_penalty(candidate_cfg)
        reasons.extend(f'blocker={kind} "{phrase}"' for kind, phrase in found)
    return score, reasons


def _domain_bonuses(candidate_cfg: CandidateConfig) -> tuple[int, int]:
    domain_cfg = _cfg_dict(candidate_cfg, "scoring").get("domain_bonus", {})
    domain_cfg = cast("dict[str, Any]", domain_cfg) if isinstance(domain_cfg, dict) else {}
    return int(domain_cfg.get("primary", 5)), int(domain_cfg.get("secondary", 3))


def _explicit_region_patterns() -> tuple[str, ...]:
    return tuple(p for p in PREFERRED_REGION_PATTERNS if p not in AMBIGUOUS_REGION_PATTERNS)


def location_names_explicit_emea(location: str) -> bool:
    """Whether a location field names a region in scope, not merely a
    reach ("worldwide", "anywhere") that a US-only posting can also claim.

    Read as written. An EU-permit phrase names the region it permits, so
    "Remote (must be based in the EU)" is in scope; stripping those phrases
    first, as the blocker text is stripped, read it as no region at all
    (spec 078 amendment)."""
    return text_matches_any_pattern(normalize(location), _explicit_region_patterns())


# What joins places offered as alternatives: "the US or the EU", "US/EU",
# "the US, or Europe", "the U.S. or in Europe". The optional full stop is the
# one a pattern leaves behind when it stops before "U.S.".
_JOIN = r"\.?\s*(?:,\s*(?:or|and)\b|,|/|\bor\b|\band\b)\s*(?:in\s+)?(?:the\s+)?"
# Another place in the same list, "the US, Canada, or Europe": a word or two.
_PLACE = r"[a-z][a-z.\-]*(?:\s+[a-z][a-z.\-]*)?"
# An offer of alternatives ends its clause. A region word that opens the
# next clause instead ("the US, EU candidates are not eligible") offers
# nothing (spec 078 amendment).
_CLAUSE_END = r"\s*(?:$|[.,;:!?)\n]|time\s*zones?\b|timezones?\b|hours\b)"


def _offers_emea(rest: str) -> bool:
    """Whether the text after a US phrase offers an explicit EMEA region as
    an alternative to it: joined to it, perhaps among other places, with the
    list ending the clause."""
    places = rf"(?:{_JOIN}{_PLACE}){{0,3}}?"
    return any(
        re.match(rf"{places}{_JOIN}(?:{region}){places}{_CLAUSE_END}", rest)
        for region in _explicit_region_patterns()
    )


def _us_scope_phrase(text: str) -> str | None:
    """The first US-scope phrase that restricts the posting to the US.

    A US phrase offered with an explicit EMEA alternative ("must be based in
    the US or the EU") is a posting open to Europe, and flooring it buried a
    job the candidate can take (spec 078 amendment). An ambiguous
    or non-EMEA alternative ("or anywhere", "or Canada") is no such offer,
    and neither is a region word that starts the next clause.
    """
    for pattern in US_SCOPE_PATTERNS:
        for found in re.finditer(pattern, text):
            if _offers_emea(text[found.end() :]):
                continue
            return found.group(0)
    return None


# Where one benefit's list item ends: a line break, a bullet, a semicolon, or
# a full stop that ends a sentence. Split before lowercasing, so "U.S.
# employees" stays one item and "Paid leave. Equity" is two.
_LIST_ITEM_END = r"[\r\n;•·]|\.\s+(?=[A-Z0-9])"
# A US word that labels a benefit as one region's. Capitals only for the bare
# form: "us" in lower case is the pronoun ("with us matching 4%").
_US_QUALIFIER = r"(?<![\w.])(?:US|USA|U\.S\.?)(?!\w)|(?i:\bunited states\b|\bamerican\b)"
# Rule 3: a currency directly before the number, or a range joining it to
# another amount, makes it a salary.
_MONEY_BEFORE = r"(?:[$€£]|\b(?:usd|eur|gbp))\s*$|\d\s*k?\s*(?:-|\u2013|to|and)\s*[$€£]?\s*$"
_MONEY_AFTER = r"^\s*(?:-|\u2013|to|and)\s*[$€£]?\s*\d"


def _is_money(item: str, start: int, end: int) -> bool:
    return bool(
        re.search(_MONEY_BEFORE, item[:start], re.IGNORECASE) or re.match(_MONEY_AFTER, item[end:])
    )


def _us_payroll_phrase(job: NormalizedJob) -> str | None:
    """The first US-only benefit the posting offers (spec 088).

    Read one list item at a time, because a US word in the benefit's own item
    says it is one region's benefit ("401k (US employees)") while one in
    another item says nothing about it. A description that says the role can
    be worked from anywhere is a US company that also hires abroad, whatever
    its benefit list says.
    """
    raw = "\n".join((job["title"], job["location"], job["description"]))
    if text_matches_any_pattern(normalize(raw), US_PAYROLL_REACH_PATTERNS):
        return None
    for item in re.split(_LIST_ITEM_END, raw):
        if re.search(_US_QUALIFIER, item):
            continue
        text = strip_eu_permit_phrases(normalize(item))
        for pattern in US_PAYROLL_PATTERNS:
            for found in re.finditer(pattern, text):
                if not _is_money(text, found.start(), found.end()):
                    return found.group(0)
    return None


def _first_match(text: str, patterns: tuple[str, ...]) -> str | None:
    for pattern in patterns:
        found = re.search(pattern, text)
        if found:
            return found.group(0)
    return None


def blockers(job: NormalizedJob) -> list[tuple[str, str]]:
    """Each blocker class that fires, with the phrase that fired it (spec 078).

    Read from title, location and description: the description is the only
    place these phrases appear. US scope gives way to a location that names
    an EMEA region explicitly, because "Remote, Europe" with "we also hire
    anywhere in the US" is a posting the candidate can take. Employment terms
    have no such override: W-2 and at-will are US payroll whatever the
    location says. A US-only benefit has it, because a benefit list describes
    the company's payroll, not the role's (spec 088).
    """
    text = strip_eu_permit_phrases(
        normalize(f"{job['title']} {job['location']} {job['description']}")
    )
    found: list[tuple[str, str]] = []
    us_scope = _us_scope_phrase(text)
    if us_scope and not location_names_explicit_emea(job["location"]):
        found.append(("us_scope", us_scope))
    employment = _first_match(text, EMPLOYMENT_BLOCKER_PATTERNS)
    if employment:
        found.append(("employment", employment))
    us_payroll = _us_payroll_phrase(job)
    if us_payroll and not location_names_explicit_emea(job["location"]):
        found.append(("us_payroll", us_payroll))
    return found


def score_bounds(candidate_cfg: CandidateConfig) -> tuple[int, int]:
    """The least and the most an unblocked posting can score (spec 078).

    The least is the base plus every negative contribution a configuration
    allows; no bonus is assumed earned. The remote bonus used to be: a gate
    demands remote text on most paths, but a remote-only board passes with
    none, and such a posting scored below the bound, so a near-maximal blocked
    posting outranked it (spec 078 amendment). The most is every
    positive contribution at once.
    """
    scoring = scoring_config(candidate_cfg)
    weights = [
        *cast("dict[str, int]", scoring["skill_signals"]).values(),
        *cast("dict[str, int]", scoring["preferred_signal_weights"]).values(),
    ]
    primary, secondary = _domain_bonuses(candidate_cfg)
    targets = _cfg_dict(candidate_cfg, "targets")
    keyword_count = len(_str_list(targets, "title_keywords_include"))
    # Every include keyword matched, held to the cap as `score_job` holds it.
    include = min(
        int(scoring["include_keyword_bonus_cap"]),
        keyword_count * int(scoring["include_keyword_bonus"]),
    )
    contributions = [
        int(scoring["exact_title_bonus"]),
        include,
        int(scoring["remote_bonus"]),
        int(scoring["preferred_region_bonus"]),
        *weights,
    ]
    low = (
        int(scoring["base_score"])
        + sum(value for value in contributions if value < 0)
        + min(primary, secondary, 0)
    )
    high = (
        int(scoring["base_score"])
        + sum(value for value in contributions if value > 0)
        + max(primary, secondary, 0)
    )
    return low, high


def blocker_penalty(candidate_cfg: CandidateConfig) -> int:
    """The smallest penalty that puts any blocked posting below every
    unblocked one. Derived, never configured: a number someone can set is a
    number someone will tune until one case looks right (spec 078)."""
    low, high = score_bounds(candidate_cfg)
    return high - low + 1


# --- the academic term matcher (spec 097) ------------------------------------
#
# Its own function, not `title_allowed`. That one applies the compiled
# industry hints before reading any list, rejects every title when its include
# list is empty, and matches whole words of text `normalize` has only
# lowercased. On an academic track each of those loses postings the source
# found correctly, and a loss recorded in seen state is permanent. This reads
# no candidate configuration and no industry table.


class AcademicTerm:
    """One term: its text, and whether it matches the start of any word."""

    __slots__ = ("pattern", "prefix", "text")

    def __init__(self, text: str, *, prefix: bool = False) -> None:
        self.text = text
        self.prefix = prefix
        words = re.findall(r"\w+", fold_text(text))
        if not words:
            raise ValueError(f"term {text!r} has no word to match")
        # Words of a phrase match with any run of spaces, hyphens or slashes
        # between them. A whole-word term needs a boundary at both ends; a
        # prefix term only at its start, so a stem reaches compound words.
        body = r"[\s\-/]+".join(re.escape(word) for word in words)
        tail = "" if prefix else r"(?!\w)"
        self.pattern = re.compile(rf"(?<!\w){body}{tail}")

    def __repr__(self) -> str:
        return f"AcademicTerm({self.text!r}, prefix={self.prefix})"

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, AcademicTerm)
            and self.text == other.text
            and self.prefix == other.prefix
        )

    def __hash__(self) -> int:
        return hash((self.text, self.prefix))


# The matcher's rules, in a form the academic policy version digests: a
# change to how text is folded or matched changes decisions (spec 097).
ACADEMIC_MATCHER_RULES = (
    "nfkc",
    "casefold",
    "strip-combining-accents",
    "drop-periods-between-letters",
    "whole-word-or-prefix",
    "phrase-separators:space,hyphen,slash",
)


def fold_text(text: str) -> str:
    """Unicode NFKC, case-folded, combining accents stripped, and periods
    between letters removed, so "A.B.C." and "abc" read the same."""
    import unicodedata

    composed = unicodedata.normalize("NFKC", text or "").casefold()
    decomposed = unicodedata.normalize("NFD", composed)
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"(?<=\w)\.(?=\w)", "", unicodedata.normalize("NFC", stripped))


def academic_match(terms: list[AcademicTerm], text: str) -> AcademicTerm | None:
    """The first term found in the text, or None. An empty list matches
    nothing and therefore, used as a gate, rejects nothing."""
    folded = fold_text(text)
    for term in terms:
        if term.pattern.search(folded):
            return term
    return None
