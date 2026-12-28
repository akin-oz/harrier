---
spec: 170
title: A resume can be generated in Turkish from translations the candidate approved
status: accepted
approved: yes
milestone: M9
depends: [013, 034, 047, 059, 071, 098, 101, 144, 149]
---

# Spec 170: A resume can be generated in Turkish from translations the candidate approved

## Problem

The resume is English only. The section headings, the month names, "Present"
and the `lang` attribute are fixed in the code and the templates, and every
bullet comes from an English pool. A posting written in Turkish gets an
English CV.

Translating at generation time would break an invariant. Every printed line
must be found in the truth sources (`resolve_bullets` in
`services/api/src/harrier/resume/markdown.py`), and a fresh translation never
is. A model could also change a claim while translating it, and nothing would
notice.

So the translation has to be text the candidate has read and stored, tied to
the English line it stands for.

## Scope

- `services/api/src/harrier/resume/`: a language on the tailoring run, the
  translation document, and the Turkish labels.
- `services/api/src/harrier/profile/store.py` and
  `services/api/src/harrier/resume/framing.py`: the document kind and its
  check.
- `services/api/src/harrier_cli/main.py`: `tailor --language`,
  `profile put resume_turkish`, `profile translate-resume`.
- `services/api/src/harrier_api/`: a `language` field on the resume request
  and on each listed artifact. The contract is regenerated.
- `services/api/src/harrier/artifacts.py` and
  `services/api/src/harrier/artifactimport.py`: the Turkish files are listed,
  served and imported beside the English ones.
- `services/api/src/harrier/accountstore.py` and `docs/deploy.md`:
  `profile translate-resume` works with `--owner`, so a hosted account can
  draft its document too.
- `apps/web/src/pages/apply/ApplyPage.tsx`: a language choice.
- `apps/web/src/features/apply/ArtifactList.tsx`: the language beside each
  resume.
- `templates/resume-template.html` and `templates/resume-template-focused.html`:
  headings and `lang` become placeholders.
- Tests beside each, with synthetic content.

## Behavior

### Choosing the language

`harrier tailor --job-id N --language tr` and the "Language" choice on the
Apply page's resume operation generate the Turkish resume. The choices are
English and Turkish. English is the default, and an English run's Markdown
and HTML do not change.

The language is never guessed from the posting. The academic kind refuses
`tr`: its CV has its own rules (spec 101).

### The translation document

A shared profile document of kind `resume_turkish` holds a list of pairs,
`en` and `tr`, and an optional list `forbidden_phrases` in Turkish. It is
stored in the profile documents table. No migration is needed.

`en` is the exact English text the resume uses: a pool bullet, a role title,
an employment type, a degree, the identity or headline, the location, the
entity line, a certification, or the title a full-stack posting gets. The
profile paragraph is one pair, whose
`en` is the framing's lead, experience statement and summary, and whose `tr`
may use `{years}` and `{skills}`. The `en` holds the same two placeholders
where the code fills the lead's skills and the year count in, so one pair
serves every posting. Skills, technologies, companies and schools are printed
as they are, unless a pair exists for them.

A pair counts only while its `en` equals the current English text. Editing an
English line therefore makes its translation stale, and it must be approved
again.

### Drafting translations

`harrier profile translate-resume --out PATH` writes a draft document: the
stored pairs that are still current, and a model translation of every text
that has none, each marked `"draft": true`. It stores nothing.

The document is shared, so the command covers every industry and focused
track and refuses `--track`. An archived track keeps its current pairs and
drafts nothing new. A track whose resume content does not load is named and
left out. The command refuses an `--out` that already exists, so it cannot
replace a file the candidate is correcting.

The candidate reads the file, corrects it, and removes the marks.
`harrier profile put resume_turkish --file PATH` refuses a document that still
has a draft mark, and names how many. Storing the document is the
candidate's approval.

### Generating

The plan, the bullet selection and the truth check run on the English content
exactly as now. Each selected English line is verified first, and then
printed as its approved translation.

- Headings, month names, "Present" and the experience label come from a fixed
  Turkish table in the code.
- A selected text with no current translation refuses the run. The message
  gives the count and the command that drafts the missing ones. No English
  line is printed in its place.
- The existing checks also run on the Turkish text: no dash as punctuation,
  no forbidden phrase from either list, no year count above the record
  ("yıl"), every role period present, no empty section.
- The PDF gate and its page limits are unchanged.

### Files

A Turkish run's file names end in `--tr` before the extension. An English name
never holds two hyphens together, so the two languages of one job sit side by
side and neither replaces another resume. The Apply page lists both and names
the language. A file with no language choice, such as a cover letter, has a
null `language`. The tracker status moves as it does for an English run.

## Failure modes

- **No translation document.** The run refuses and names the draft command.
- **A stale translation.** The run refuses and counts it as missing.
- **The model fails while drafting.** The command exits with an error and
  writes no file.
- **A Turkish line is longer than its English one** and the PDF passes its
  page limit. The PDF gate refuses, as it does today.

## Acceptance criteria

- [x] An English run's Markdown and HTML are identical to before, for the
      industry and focused kinds
      (`services/api/tests/test_turkish_resume.py::test_an_english_resume_is_unchanged`).
- [x] A Turkish run prints Turkish headings, months and approved bullets, and
      `lang="tr"`
      (`services/api/tests/test_turkish_resume.py::test_a_turkish_resume_prints_approved_text`).
- [x] An English line absent from the truth sources refuses the Turkish run
      too
      (`services/api/tests/test_turkish_resume.py::test_a_translation_does_not_verify_its_source`).
- [x] A missing or stale pair refuses the run, prints no English line and
      leaves the tracker row unchanged
      (`services/api/tests/test_turkish_resume.py::test_a_missing_or_stale_translation_refuses`).
- [x] A document with a draft mark is not stored
      (`services/api/tests/test_turkish_resume.py::test_a_draft_translation_is_not_stored`).
- [x] The draft command keeps current pairs, marks new ones and stores nothing
      (`services/api/tests/test_turkish_resume.py::test_the_draft_command_stores_nothing`).
- [x] A dash, a forbidden phrase and an inflated "yıl" count are each refused
      (`services/api/tests/test_turkish_resume.py::test_the_checks_read_the_turkish_text`).
- [x] Both languages of one job are listed and served
      (`services/api/tests/test_turkish_resume.py::test_both_languages_are_served`).
- [x] The letters ç, ğ, ı, İ, ö, ş and ü survive into the PDF's text
      (`services/api/tests/test_turkish_resume.py::test_turkish_letters_reach_the_pdf`).
- [x] The academic kind refuses `tr`
      (`services/api/tests/test_turkish_resume.py::test_an_academic_resume_refuses_turkish`).
- [x] The Apply page sends the chosen language (`apps/web/src/pages/apply/ApplyPage.test.tsx`,
      "the resume run sends the chosen language").

## Proof / origin

The truth check is spec 034's. The document split is spec 098's. The rule that
AI selects and orders but never invents claims is the "Verified content only"
product invariant, which this spec keeps: a model drafts a translation, and
only the candidate's stored text is printed.

## Limitations

- The check proves that a translation belongs to a verified English line. It
  cannot prove that the translation says the same thing. That is the
  candidate's reading.
- Matching still reads English. A posting in Turkish gives weak evidence
  matching, so the selected bullets may not fit it well.

- CI has no Chromium and no `pdftotext`, so the test that reads the letters
  back out of a PDF skips there. It runs only on a machine that has both.
- With `AI_PROVIDER=claude-cli`, the CLI runs in the current directory and
  loads its project hooks. In a checkout of this repository a hook can
  replace the answer; the command then fails and writes no file, and running
  it again is safe.

## Amendment (2026-12-28): found while building

The scope gained the artifact listing, the artifact import, the `--owner`
command list and the web artifact list, since "both languages are listed and
served" and a hosted account's own document need them. The document's
placeholders, the full-stack title, the schools, and the draft command's
handling of tracks and existing files were unstated and are now in
"Behavior".

The file ending is `--tr`, not the `-tr` first approved: with one hyphen, an
English resume for a role ending in "TR" shared its name with the Turkish
resume for the role without it, and each replaced the other
(`services/api/tests/test_turkish_resume.py::test_a_role_ending_in_tr_keeps_its_own_files`).

## Out of scope

- Reading Turkish postings: section headers, requirements and keywords.
- Turkish cover letters, answers and outreach.
- Any language other than Turkish and English.
- Fields common on Turkish CVs, such as a photo, birth date or military
  service.
