"""The words a resume is printed in (spec 170).

`build_markdown` and `render_html` write every fixed word and every
candidate line through a `Wording`. `ENGLISH` returns each line as it is, so
an English resume is what it always was. `harrier.resume.turkish` prints the
candidate's approved translation of the same line.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

from harrier.resume.content import ResumeBundle, ResumeRole, forbidden_hits, year_counts
from harrier.resume.facts import role_period_label
from harrier.resume.plan import ContentPlan
from harrier.tracks import AI_CV_SECTION

Language = Literal["en", "tr"]
LANGUAGES: tuple[Language, ...] = ("en", "tr")


class Wording:
    """English: every line and heading as the code and the bundle hold it."""

    language: Language = "en"
    # What the PDF's title calls the document.
    document: str = "Resume"
    # Each section's label in the HTML, by its English markdown heading.
    labels: Mapping[str, str] = {
        "## PROFILE": "Profile",
        "## SELECTED ACHIEVEMENTS": "Selected Achievements",
        "## EXPERIENCE": "Experience",
        "## EDUCATION": "Education",
        "## CERTIFICATIONS": "Certifications",
        "## TECHNICAL SKILLS": "Technical Skills",
        AI_CV_SECTION: "AI-Assisted Engineering",
    }

    def heading(self, heading: str) -> str:
        """The markdown heading printed for this English one."""
        return heading

    def line(self, text: str) -> str:
        """A line of the candidate's prose as printed."""
        return text

    def name(self, text: str) -> str:
        """A skill, a company or a school as printed."""
        return text

    def title(self, plan: ContentPlan, bundle: ResumeBundle) -> str:
        return plan.title

    def profile(self, plan: ContentPlan, bundle: ResumeBundle) -> str:
        return plan.profile

    def period(self, role: ResumeRole) -> str:
        return role_period_label(role)

    def require_complete(self) -> None:
        """Raise when a line asked for could not be printed."""

    # --- what the final checks read ---

    def forbidden_hits(self, bundle: ResumeBundle, text: str) -> list[str]:
        return forbidden_hits(bundle.forbidden_phrases, text)

    def year_counts(self, text: str) -> list[int]:
        return year_counts(text)

    def counts_decades(self, text: str) -> bool:
        return re.search(r"\bdecades?\b", text, re.IGNORECASE) is not None

    def errors(self, markdown: str, plan: ContentPlan, bundle: ResumeBundle) -> list[str]:
        """The checks only this language has."""
        experience_text = bundle.experience_statement.rstrip(".") or plan.experience_label
        if experience_text.lower() not in markdown.lower():
            return ["rendered resume is missing the calculated experience length"]
        return []


ENGLISH = Wording()
