"""The Turkish resume: approved translations and fixed labels (spec 170).

Nothing here translates. A line prints in Turkish only as the text the
candidate stored for exactly that English line, in the shared
`resume_turkish` document. The English line is verified against the truth
sources before this module sees it (`resolve_bullets`), so a translation
never verifies anything.
"""

from __future__ import annotations

# Turkish text: the dotless i is meant.
# ruff: noqa: RUF001, RUF002, RUF003
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import cast

from harrier.connection import Connection, by_code_point
from harrier.resume.content import (
    ResumeBundle,
    ResumeBundleError,
    ResumeRole,
    forbidden_hits,
    year_counts,
)
from harrier.resume.dashes import dash_marks, describe
from harrier.resume.facts import role_end_date, role_start_date
from harrier.resume.plan import (
    FULL_STACK_TITLE,
    ContentPlan,
    is_full_stack_supported,
    profile_lead,
    profile_skill_names,
)
from harrier.resume.wording import Language, Wording
from harrier.tracks import AI_CV_SECTION, rules_for

TURKISH_KIND = "resume_turkish"
TURKISH_NAME = "resume-turkish.json"

# The academic CV has its own rules (spec 101).
TURKISH_TRACK_KINDS = frozenset({"industry", "focused"})

DRAFT_COMMAND = "harrier profile translate-resume --out PATH"
STORE_COMMAND = f"harrier profile put {TURKISH_KIND} --file PATH"

# What the profile's pair may hold in place of the words the code fills in.
YEARS = "{years}"
SKILLS = "{skills}"

_MONTHS = ("Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara")
_ONGOING = "Halen"

# "10 yıl", "10+ yıllık", "10 yılı aşkın". A calendar year ("2024 yılında"),
# a percentage ("%30 yıllık") and stars ("5 yıldız") count no years. A decimal
# ("1,5 yıllık") is read whole and counts its full years.
_YEAR_COUNT = re.compile(
    r"(?<![\d%])(?<!\d[.,])(\d{1,3})(?:[.,]\d+)?\s*\+?\s*(?:y[ıiIİ]l(?!d[ıi]z)|sene)",
    re.IGNORECASE,
)
_DECADES = re.compile(r"\bonlarca\s+(?:y[ıiIİ]l|sene)", re.IGNORECASE)


def refuse_kind(kind: str) -> None:
    if kind not in TURKISH_TRACK_KINDS:
        raise ValueError(f"the {kind} CV has no Turkish version; it is written in English only")


# --- the document ---


@dataclass(frozen=True)
class TurkishDocument:
    """The stored pairs, English to Turkish, and the phrases never to print.
    `drafts` counts the pairs still marked as drafts; none is in `pairs`."""

    pairs: Mapping[str, str] = field(default_factory=dict[str, str])
    forbidden_phrases: tuple[str, ...] = ()
    drafts: int = 0


def parse_turkish(text: str) -> TurkishDocument:
    """The document, or a ResumeBundleError naming each problem by the
    pair's position, never by its text."""
    try:
        raw: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ResumeBundleError(f"{TURKISH_KIND} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ResumeBundleError(f"{TURKISH_KIND} is not a JSON object")
    data = cast("dict[str, object]", raw)
    errors: list[str] = []
    pairs: dict[str, str] = {}
    seen: set[str] = set()
    drafts = 0
    entries = data.get("pairs")
    if not isinstance(entries, list):
        errors.append("pairs must be a list of {en, tr} objects")
        entries = []
    for index, entry in enumerate(cast("list[object]", entries)):
        path = f"pairs[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{path} is not an object")
            continue
        pair = cast("dict[str, object]", entry)
        english = pair.get("en")
        turkish = pair.get("tr")
        draft = pair.get("draft", False)
        if not isinstance(draft, bool):
            errors.append(f"{path} draft must be true or false")
            continue
        if not isinstance(english, str) or not english.strip():
            errors.append(f"{path} missing en")
            continue
        if english in seen:
            errors.append(f"{path} repeats the en of an earlier pair")
            continue
        seen.add(english)
        if draft:
            drafts += 1
            continue
        if not isinstance(turkish, str) or not turkish.strip():
            errors.append(f"{path} missing tr")
            continue
        errors.extend(f"{path} tr {problem}" for problem in _line_problems(turkish))
        pairs[english] = turkish.strip()
    phrases = data.get("forbidden_phrases", [])
    if not isinstance(phrases, list) or not all(
        isinstance(phrase, str) for phrase in cast("list[object]", phrases)
    ):
        errors.append("forbidden_phrases must be a list of strings")
        phrases = []
    if errors:
        raise ResumeBundleError(f"invalid {TURKISH_KIND}: " + "; ".join(errors))
    return TurkishDocument(pairs, tuple(cast("list[str]", phrases)), drafts)


def _line_problems(text: str) -> list[str]:
    """Why this text cannot be one line of the resume markdown (specs 062
    and 071), as the bundle's own strings are held."""
    problems: list[str] = []
    if text.splitlines() != [text]:
        problems.append("must be a single line")
    marks = dash_marks(text)
    if marks:
        problems.append(f"must not use a dash as punctuation ({describe(marks)})")
    if text.lstrip().startswith("#"):
        problems.append("must not start with a heading marker")
    return problems


def load_turkish(conn: Connection) -> TurkishDocument:
    """The shared document; an empty one when none is stored."""
    row = conn.execute(
        "SELECT content FROM profile_documents WHERE kind = ? AND track_id IS NULL "
        f"ORDER BY {by_code_point(conn, 'name')} LIMIT 1",
        (TURKISH_KIND,),
    ).fetchone()
    return parse_turkish(str(row[0])) if row is not None else TurkishDocument()


# --- the English lines a resume prints ---


def profile_source(bundle: ResumeBundle) -> str:
    """The English the profile's pair stands for: the lead, the experience
    statement and the summary, with `{skills}` and `{years}` where the code
    fills in the posting's skills and the counted years. Without them the
    text would change with every posting and every year."""
    lead = profile_lead(bundle, SKILLS, experience=YEARS)
    return " ".join(part for part in (lead, bundle.profile_summary) if part)


def required_texts(bundle: ResumeBundle, kind: str) -> list[str]:
    """Every English line a resume of this kind may print, once each. A line
    here with no pair is drafted; one that is selected refuses the run."""
    if bundle.headline:
        titles = [bundle.headline]
    else:
        titles = [bundle.primary_identity]
        if is_full_stack_supported(bundle):
            titles.append(FULL_STACK_TITLE)
    texts = [
        *titles,
        profile_source(bundle),
        bundle.entity_line if rules_for(kind).header_links else bundle.location,
        *(role.title for role in bundle.roles),
        *(role.employment_type for role in bundle.roles),
        *(entry.degree for entry in bundle.education),
        *bundle.certifications,
        *bundle.bullet_pool.values(),
    ]
    return list(dict.fromkeys(text for text in texts if text.strip()))


def optional_texts(bundle: ResumeBundle) -> set[str]:
    """Names printed as they are unless a pair exists for them."""
    return {
        *(role.organization for role in bundle.roles),
        *(entry.school for entry in bundle.education),
        *bundle.all_skills,
        *bundle.verified_skills,
        *bundle.positioning_technologies,
    }


# --- printing ---


class MissingTranslationError(ValueError):
    """Selected lines with no current translation. Counted, never quoted."""

    def __init__(self, count: int) -> None:
        self.count = count
        super().__init__(
            f"{count} line(s) of this resume have no approved Turkish translation; "
            f"draft them with {DRAFT_COMMAND}, correct the file, "
            f"then store it with {STORE_COMMAND} "
            "(for a hosted account, --owner <user id> before profile in both)"
        )


def _lowered(text: str) -> tuple[str, str]:
    """The text lowered by the default rule and by the Turkish one, where I
    is ı and İ is i."""
    return text.lower(), text.replace("İ", "i").replace("I", "ı").lower()


class TurkishWording(Wording):
    """Prints approved translations and remembers the lines that have none."""

    language: Language = "tr"
    document = "Özgeçmiş"
    labels: Mapping[str, str] = {
        "## PROFILE": "Profil",
        "## SELECTED ACHIEVEMENTS": "Öne Çıkan Başarılar",
        "## EXPERIENCE": "Deneyim",
        "## EDUCATION": "Eğitim",
        "## CERTIFICATIONS": "Sertifikalar",
        "## TECHNICAL SKILLS": "Teknik Beceriler",
        AI_CV_SECTION: "Yapay Zeka Destekli Mühendislik",
    }
    _headings: Mapping[str, str] = {
        "## PROFILE": "## PROFİL",
        "## SELECTED ACHIEVEMENTS": "## ÖNE ÇIKAN BAŞARILAR",
        "## EXPERIENCE": "## DENEYİM",
        "## EDUCATION": "## EĞİTİM",
        "## CERTIFICATIONS": "## SERTİFİKALAR",
        "## TECHNICAL SKILLS": "## TEKNİK BECERİLER",
        AI_CV_SECTION: "## YAPAY ZEKA DESTEKLİ MÜHENDİSLİK",
    }

    def __init__(self, document: TurkishDocument) -> None:
        self._document = document
        self._missing: set[str] = set()

    def heading(self, heading: str) -> str:
        return self._headings[heading]

    def line(self, text: str) -> str:
        if not text.strip():
            return text
        translated = self._document.pairs.get(text)
        if translated is None:
            # Never printed: `require_complete` refuses the run.
            self._missing.add(text)
            return ""
        return translated

    def name(self, text: str) -> str:
        return self._document.pairs.get(text, text)

    def title(self, plan: ContentPlan, bundle: ResumeBundle) -> str:
        """The headline or identity translated, then the posting's highlighted
        technologies as `build_presentation_title` joined them."""
        if bundle.headline:
            return self.line(bundle.headline)
        # Longest first, so an identity that begins with the other is not cut.
        for base in sorted((bundle.primary_identity, FULL_STACK_TITLE), key=len, reverse=True):
            if plan.title == base:
                return self.line(base)
            if plan.title.startswith(f"{base}, "):
                names = plan.title.removeprefix(f"{base}, ").split(" & ")
                return f"{self.line(base)}, {' & '.join(self.name(name) for name in names)}"
        raise ValueError("the resume title holds neither the identity nor the headline")

    def profile(self, plan: ContentPlan, bundle: ResumeBundle) -> str:
        years = plan.experience_label.split("+", 1)[0]
        skills = [self.name(skill) for skill in profile_skill_names(bundle, plan.skills)]
        listed = skills[0] if len(skills) == 1 else f"{', '.join(skills[:-1])} ve {skills[-1]}"
        text = self.line(profile_source(bundle))
        return text.replace(YEARS, f"{years}+ yıl").replace(SKILLS, listed)

    def period(self, role: ResumeRole) -> str:
        start = role_start_date(role)
        end = role_end_date(role)
        ended = f"{_MONTHS[end.month - 1]} {end.year}" if end else _ONGOING
        # A slash: a dash would be punctuation (spec 071), and "to" is a
        # case ending in Turkish, which differs from month to month.
        return f"{_MONTHS[start.month - 1]} {start.year} / {ended}"

    def require_complete(self) -> None:
        if self._missing:
            raise MissingTranslationError(len(self._missing))

    # --- what the final checks read ---

    def forbidden_hits(self, bundle: ResumeBundle, text: str) -> list[str]:
        """From either list. Both ways of lowering are tried, because the
        text mixes Turkish with English names."""
        listed: Iterable[str] = (*bundle.forbidden_phrases, *self._document.forbidden_phrases)
        plain, turkish = _lowered(text)
        return [
            phrase
            for phrase in dict.fromkeys(listed)
            if forbidden_hits((phrase,), plain)
            or (phrase.strip() and _lowered(phrase.strip())[1] in turkish)
        ]

    def year_counts(self, text: str) -> list[int]:
        return [
            *year_counts(text),
            *(int(match.group(1)) for match in _YEAR_COUNT.finditer(text)),
        ]

    def counts_decades(self, text: str) -> bool:
        return super().counts_decades(text) or _DECADES.search(text) is not None

    def errors(self, markdown: str, plan: ContentPlan, bundle: ResumeBundle) -> list[str]:
        """The English check on the experience length is not asked: the
        sentence is the candidate's approved wording. A placeholder anywhere
        but in the profile is never filled in, so it refuses."""
        left = [mark for mark in (YEARS, SKILLS) if mark in markdown]
        return [f"rendered resume holds an unfilled {', '.join(left)}"] if left else []
