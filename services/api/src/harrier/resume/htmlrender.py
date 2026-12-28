"""HTML render from the repo templates (spec 013 port).

templates/resume-template.html (industry), resume-template-academic.html
(academic, spec 101) and the shared .css hold placeholders only; every
value is escaped, and an unresolved placeholder fails the render.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import cast

from harrier.paths import repo_root
from harrier.resume.content import ResumeBundle
from harrier.resume.heading import RoleHeadingError, split_role_heading
from harrier.resume.markdown import normalize_visible_url_text
from harrier.resume.wording import ENGLISH, Wording
from harrier.tracks import AI_CV_SECTION, rules_for

# Anchored to the repository, not the working directory: a hosted run starts
# in its owner's run directory (spec 106), where `templates/` does not exist.
TEMPLATE_DIR = repo_root() / "templates"
CSS_TEMPLATE = "resume-template.css"


def _read_template(template_dir: Path, name: str) -> str:
    return (template_dir / name).read_text(encoding="utf-8")


def _extract_section(lines: list[str], header: str) -> list[str]:
    try:
        start = lines.index(header) + 1
    except ValueError:
        return []
    end = len(lines)
    for index in range(start, len(lines)):
        if lines[index].startswith("## "):
            end = index
            break
    return [line for line in lines[start:end] if line.strip()]


def _render_list_items(items: list[str]) -> str:
    return "\n".join(f"<li>{html.escape(item)}</li>" for item in items)


def _parse_experience(lines: list[str]) -> list[dict[str, object]]:
    roles: list[dict[str, object]] = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("### "):
            index += 1
            continue
        company_title = lines[index][4:]
        period = lines[index + 1] if index + 1 < len(lines) else ""
        bullets: list[str] = []
        index += 2
        while index < len(lines) and lines[index].startswith("- "):
            bullets.append(lines[index][2:])
            index += 1
        try:
            company, title = split_role_heading(company_title)
        except RoleHeadingError:
            # Only a markdown `build_markdown` did not write gets here. The
            # position is named and the line is not: it is an employer's name.
            raise ValueError(f"role heading {len(roles) + 1} has no title separator") from None
        roles.append({"company": company, "title": title, "period": period, "bullets": bullets})
    return roles


def _parse_education(lines: list[str]) -> list[tuple[str, str]]:
    """(degree, school) pairs from `### degree` headings, each followed by
    one school line (spec 059). A heading with no school line renders the
    degree alone rather than borrowing the next heading."""
    entries: list[tuple[str, str]] = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("### "):
            index += 1
            continue
        degree = lines[index][4:]
        school = ""
        if index + 1 < len(lines) and not lines[index + 1].startswith("### "):
            school = lines[index + 1]
            index += 1
        entries.append((degree, school))
        index += 1
    return entries


def _render_education_html(entries: list[tuple[str, str]]) -> str:
    blocks: list[str] = []
    for degree, school in entries:
        blocks.append(
            "\n".join(
                [
                    '<div class="education-item">',
                    f"  <span>{html.escape(degree)}</span>",
                    f"  <span>{html.escape(school)}</span>",
                    "</div>",
                ]
            )
        )
    return "\n".join(blocks)


def _render_experience_html(entries: list[dict[str, object]]) -> str:
    articles: list[str] = []
    for entry in entries:
        bullets = entry["bullets"]
        bullet_items = cast("list[object]", bullets) if isinstance(bullets, list) else []
        bullets_html = _render_list_items([str(item) for item in bullet_items])
        articles.append(
            "\n".join(
                [
                    '<article class="experience-item">',
                    '  <div class="experience-head">',
                    "    <div>",
                    f'      <h3 class="role-title">{html.escape(str(entry["title"]))}</h3>',
                    f'      <p class="company">{html.escape(str(entry["company"]))}</p>',
                    "    </div>",
                    f'    <p class="period">{html.escape(str(entry["period"]))}</p>',
                    "  </div>",
                    f"  <ul>{bullets_html}</ul>",
                    "</article>",
                ]
            )
        )
    return "\n".join(articles)


def _contact_html(bundle: ResumeBundle) -> str:
    """A header with links (spec 140): email, LinkedIn, GitHub and each of
    the facts' links, separated by bullets. An absent one leaves no
    separator."""
    links: list[tuple[str, str]] = [
        (f"mailto:{bundle.email}", bundle.email),
        (bundle.linkedin, normalize_visible_url_text(bundle.linkedin)),
    ]
    if bundle.github:
        links.append((bundle.github, normalize_visible_url_text(bundle.github)))
    links.extend((url, normalize_visible_url_text(url)) for _, url in bundle.links)
    anchors = [
        f'<a href="{html.escape(href)}">{html.escape(label)}</a>' for href, label in links if label
    ]
    return '\n          <span class="sep">&bull;</span>\n          '.join(anchors)


def _entity_html(bundle: ResumeBundle, wording: Wording) -> str:
    if not bundle.entity_line:
        return ""
    return f'<p class="header__entity">{html.escape(wording.line(bundle.entity_line))}</p>'


def _ai_section_html(lines: list[str], wording: Wording) -> str:
    """The AI-assisted section, or nothing when the markdown has none."""
    section = _extract_section(lines, wording.heading(AI_CV_SECTION))
    bullets = [line[2:] for line in section if line.startswith("- ")]
    if not bullets:
        return ""
    return "\n".join(
        [
            '<section class="section">',
            f'  <h2 class="section-label">{html.escape(wording.labels[AI_CV_SECTION])}</h2>',
            f'  <ul class="compact-list">{_render_list_items(bullets)}</ul>',
            "</section>",
        ]
    )


def _label_key(heading: str) -> str:
    """The template placeholder of a section's label: `## EXPERIENCE` is
    `label_experience` (spec 170)."""
    return "label_" + re.sub(r"[^a-z]+", "_", heading.removeprefix("## ").lower())


def render_html(
    markdown: str,
    bundle: ResumeBundle,
    template_dir: Path | None = None,
    *,
    kind: str,
    wording: Wording = ENGLISH,
) -> str:
    """The CV's HTML. Sections are read from the markdown by heading, and
    the template the kind names places them, so the PDF has the kind's
    section order too (spec 101). `wording` is the one the markdown was
    built with (spec 170)."""
    directory = template_dir if template_dir is not None else TEMPLATE_DIR
    template = _read_template(directory, rules_for(kind).cv_template)
    css = _read_template(directory, CSS_TEMPLATE)
    template = re.sub(r'<link rel="preconnect"[^>]+>\s*', "", template)
    template = re.sub(
        r'<link href="https://fonts.googleapis.com/[^"]+" rel="stylesheet">\s*', "", template
    )
    template = template.replace(
        '<link rel="stylesheet" href="./resume-template.css" />',
        f"<style>\n{css}\n</style>",
    )

    lines = markdown.splitlines()

    def section(heading: str) -> list[str]:
        return _extract_section(lines, wording.heading(heading))

    profile = " ".join(section("## PROFILE"))
    achievements = [
        line[2:] for line in section("## SELECTED ACHIEVEMENTS") if line.startswith("- ")
    ]
    certifications = section("## CERTIFICATIONS")
    education = _parse_education(section("## EDUCATION"))
    technical_skills = " ".join(section("## TECHNICAL SKILLS"))
    visible_role_title = lines[1].strip() if len(lines) > 1 else ""

    # The markdown holds the header line joined, so the location is printed
    # again here; only a template that shows it asks for it.
    shows_location = "{{location}}" in template
    replacements = {
        "lang": wording.language,
        "document": wording.document,
        **{_label_key(heading): label for heading, label in wording.labels.items()},
        "name": bundle.name,
        "headline": visible_role_title,
        "location": wording.line(bundle.location) if shows_location else "",
        "linkedin_url": bundle.linkedin,
        "linkedin_label": normalize_visible_url_text(bundle.linkedin),
        "email": bundle.email,
        "phone": bundle.phone,
        "profile": profile,
        "technical_skills": technical_skills,
    }
    for key, value in replacements.items():
        template = template.replace(f"{{{{{key}}}}}", html.escape(str(value)))
    template = template.replace("{{selected_achievements_html}}", _render_list_items(achievements))
    experience = _parse_experience(section("## EXPERIENCE"))
    template = template.replace("{{experience_html}}", _render_experience_html(experience))
    template = template.replace("{{certifications_html}}", _render_list_items(certifications))
    template = template.replace("{{education_html}}", _render_education_html(education))
    # Spec 140's placeholders, which only the focused template carries.
    template = template.replace("{{contact_html}}", _contact_html(bundle))
    template = template.replace("{{entity_line_html}}", _entity_html(bundle, wording))
    template = template.replace("{{ai_section_html}}", _ai_section_html(lines, wording))
    unresolved = sorted(set(re.findall(r"{{([a-zA-Z0-9_]+)}}", template)))
    if unresolved:
        raise ValueError(f"unresolved resume template placeholders: {', '.join(unresolved)}")
    return template
