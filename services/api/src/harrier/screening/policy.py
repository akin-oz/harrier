"""What the screening rules were when a decision was made (spec 031).

A rejection used to be permanent and anonymous. The seen state recorded that
a posting had been looked at and nothing about the rules that looked at it,
so after a rule was corrected there was no way to ask which rejections the
correction would change. Every screening fix was retroactively worthless.

The policy version is that missing fact. It is a digest of everything a
decision depends on: the candidate configuration that reaches the gates and
the scorer, and the rule tables compiled into this module. Change a weight, a
keyword list, or the cutoff, and the version changes; rename a variable or
reword a comment, and it does not.

Deliberately not a hand-maintained number. A version the author has to
remember to bump is a version that is wrong exactly when it matters, which is
after the change nobody thought was significant.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from typing import Any, cast

from harrier.screening import rules
from harrier.screening.rules import CandidateConfig, scoring_config

# Entries written before spec 031 carry no version. They read as unknown
# rather than as current, which makes them eligible for the first
# reconsideration instead of invisible to it.
UNKNOWN_POLICY = "unknown"

VERSION_LENGTH = 12

# The configuration paths that change a decision, section by section.
#
# Nested, because the configuration is. The first version of this listed flat
# top-level names that the real file has never contained, so the filter
# dropped every one and the digest reduced to `scoring` plus the compiled
# tables: a change to the title keywords or the preferred countries did not
# move the version, and no stale rejection became reconsiderable. The test
# passed because it inserted a flat key a real configuration does not have
# (review finding on PR #33).
#
# Listed rather than hashing the whole file, so editing a comment or a
# display-only field does not invalidate every stored decision and force a
# needless re-screen. Every path here is asserted to exist against the
# example configuration by
# tests/test_seen_policy.py::test_every_deciding_path_exists_in_the_real_configuration,
# which is what turns this list from a guess into a claim.
DECIDING_PATHS: dict[str, tuple[str, ...]] = {
    "targets": ("titles", "title_keywords_include", "title_keywords_exclude"),
    # `years_experience` decides the learned score's `years_gap` (spec 077).
    "candidate": ("preferred_regions", "preferred_countries", "years_experience"),
    "preferences": ("domains_preferred", "domains_secondary"),
}

# Read directly by score_job rather than through scoring_config, so it needs
# naming separately or a change to the domain bonus moves no version.
DOMAIN_BONUS_KEY = "domain_bonus"


def _config_fingerprint(candidate_cfg: CandidateConfig) -> dict[str, Any]:
    deciding: dict[str, Any] = {}
    for section, keys in DECIDING_PATHS.items():
        raw = candidate_cfg.get(section)
        values: dict[str, Any] = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
        deciding[section] = {key: values.get(key) for key in keys if key in values}
    scoring = dict(scoring_config(candidate_cfg))
    raw_scoring = candidate_cfg.get("scoring")
    if isinstance(raw_scoring, dict):
        scoring[DOMAIN_BONUS_KEY] = cast("dict[str, Any]", raw_scoring).get(DOMAIN_BONUS_KEY)
    deciding["scoring"] = scoring
    return deciding


def rule_fingerprint() -> dict[str, Any]:
    """The tables compiled into the module rather than read from config.

    These are the ones a code change moves, and they decide as much as the
    configuration does: spec 032 corrects two of them.
    """
    # Read through the module rather than bound at import, so the digest
    # reflects the tables as they are when a decision is made. Binding them
    # at import made this untestable and would have hidden a table swapped in
    # at runtime.
    return {
        "excluded_title_hints": sorted(rules.EXCLUDED_TITLE_HINTS),
        "remote_negative_hints": sorted(rules.REMOTE_NEGATIVE_HINTS),
        "region_negative_hints": sorted(rules.REGION_NEGATIVE_HINTS),
        "remote_positive_patterns": list(rules.REMOTE_POSITIVE_PATTERNS),
        "preferred_region_patterns": list(rules.PREFERRED_REGION_PATTERNS),
        "skill_signals": dict(sorted(rules.SKILL_SIGNALS.items())),
        # score_job reads this to award the domain bonus, and that bonus moves
        # a job across the cutoff, so a change to it changes decisions
        # (review finding on PR #33).
        "domain_keywords": {
            key: sorted(value) for key, value in sorted(rules.DOMAIN_KEYWORDS.items())
        },
        "preferred_signal_weights": dict(sorted(rules.PREFERRED_SIGNAL_WEIGHTS.items())),
        # A blocker moves a posting below every eligible one, and the
        # ambiguous set decides when a location overrides US scope, so all
        # three rank as much as any weight does (spec 078).
        "us_scope_patterns": list(rules.US_SCOPE_PATTERNS),
        "employment_blocker_patterns": list(rules.EMPLOYMENT_BLOCKER_PATTERNS),
        # The same holds for a US-only benefit, and for the reach phrases
        # that excuse one (spec 088).
        "us_payroll_patterns": list(rules.US_PAYROLL_PATTERNS),
        "us_payroll_reach_patterns": list(rules.US_PAYROLL_REACH_PATTERNS),
        "ambiguous_region_patterns": sorted(rules.AMBIGUOUS_REGION_PATTERNS),
        # The learned score reads these as `frontend_share` (spec 077). A
        # model scores what the extractor gives it, so a changed table must
        # move the version just as a changed model does.
        "frontend_terms": list(rules.FRONTEND_TERMS),
        "backend_terms": list(rules.BACKEND_TERMS),
        # The score cutoff used to be fingerprinted here. It is gone (spec
        # 033): it decided nothing on the ATS path and decided the wrong
        # thing on the LinkedIn one, so there is no longer a threshold whose
        # movement could change a decision.
        # The scoring numbers themselves, which the cutoff's presence used
        # to stand in for. Changing a bonus changes every stored score's
        # comparability, and that is exactly what a version is for.
        "default_scoring": {
            key: value
            for key, value in sorted(rules.DEFAULT_SCORING.items())
            if not isinstance(value, dict)
        },
    }


def policy_version(candidate_cfg: CandidateConfig, *, model: str | None = None) -> str:
    """A short stable digest of everything a screening decision depends on.

    Stable across runs and machines: the payload is sorted and serialized
    deterministically, so two installations with the same configuration agree
    and a stored decision can be compared with a fresh one.

    The learned score is part of it (spec 077): `model` is the identity of
    the model that scored, or "none" when the rules did. Left out, it is the
    active model's identity, so activating, retraining or removing a model
    moves the version of everything decided afterwards.
    """
    if model is None:
        # Imported here: the scoring package reads this module's version.
        from harrier.scoring.model import active_model_identity

        model = active_model_identity()
    payload = {
        "config": _config_fingerprint(candidate_cfg),
        "rules": rule_fingerprint(),
        "model": model,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:VERSION_LENGTH]


def academic_policy_version(fingerprint: dict[str, Any]) -> str:
    """The version an academic decision carries (spec 097).

    A digest of the search entry's deciding fields, the source fields they
    read, the deadline rule and the matcher's rules, as
    `harrier.academic.search.policy_fingerprint` lists them. The model is
    `none`, passed explicitly: no industry configuration, no industry rule
    table and no learned model enters it, so editing those reopens no
    academic decision, and editing the search reopens no industry one.
    """
    payload = {"academic": fingerprint, "model": "none"}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:VERSION_LENGTH]


def shared_policy_version(industry: str, focused: str) -> str:
    """The version a shared discovery run records on a seen decision (spec
    139): both screens judged the posting, so a change to either track's
    policy makes the decision stale and `reconsider` can reopen it. Without a
    configured focused track the industry version is recorded unchanged."""
    payload = {"industry": industry, "focused": focused}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:VERSION_LENGTH]


def office_cities_policy_version(base: str, office_cities: Collection[str]) -> str:
    """The version a discovery run records when it keeps office postings in
    chosen cities (spec 171).

    With no city it is `base` unchanged, so no stored decision moves. The
    cities are folded, sorted and made unique, so only a change in which
    cities match changes it. A digest, so no city can be read from it.
    """
    if not office_cities:
        return base
    from harrier.screening.rules import fold_city

    payload = {"base": base, "office_cities": sorted({fold_city(city) for city in office_cities})}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:VERSION_LENGTH]


def confirmed_only_policy_version(base: str, confirmed_only: bool) -> str:
    """The version a discovery run records when it may keep only postings
    confirmed for Türkiye (spec 169).

    Off, it is `base` unchanged, so no stored decision moves. On, it is a
    digest of `base` and the eligibility tables, because with the gate on
    those tables decide too. Turning the setting on or off, or changing a
    table while it is on, makes the decision stale and `reconsider` can
    reopen it. The score's own version stays `policy_version`.
    """
    if not confirmed_only:
        return base
    # Imported here: the eligibility module reads the tracker package, which
    # this module sits below.
    from harrier.screening.eligibility import eligibility_version

    payload = {"base": base, "turkiye_confirmed_only": eligibility_version()}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:VERSION_LENGTH]
