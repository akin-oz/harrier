"""A resume in Turkish prints only translations the candidate approved (spec 170).

Every database is built under `tmp_path` from the committed synthetic
examples. The PDF render is faked except in the one test that reads a PDF's
text, which skips where Chromium or pdftotext is not installed.
"""

# Turkish text: the dotless i is meant.
# ruff: noqa: RUF001
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import auth
from fastapi.testclient import TestClient
from resume_support import REPO_ROOT, example_documents, store_documents

import harrier.resume.tailor as tailor_module
import harrier.resume.translate as translate_module
import harrier_cli.main as main_module
from harrier.connection import Connection
from harrier.db import connect
from harrier.llm import LLMClientError
from harrier.profile.store import get_document, put_document
from harrier.resume.content import load_bundle
from harrier.resume.framing import put_turkish_resume
from harrier.resume.htmlrender import render_html
from harrier.resume.markdown import UnverifiedClaimError
from harrier.resume.turkish import (
    TURKISH_KIND,
    TURKISH_NAME,
    MissingTranslationError,
    TurkishDocument,
    TurkishWording,
    profile_source,
    required_texts,
)
from harrier.resume.wording import Language
from harrier.screening.descriptions import save_description_cache
from harrier.tracker import add_job, get_job
from harrier.tracks import Scope, add_track, default_scope, resolve_scope
from harrier_api.app import create_app
from harrier_cli.main import main

FOCUSED_FRAMING = REPO_ROOT / "config" / "resume-framing.focused.example.json"
POSTING = "We build product interfaces in React and TypeScript."
PROFILE_TR = (
    "{skills} ile ürün arayüzleri geliştiren mühendis, {years} deneyim. "
    "Çığır açan işler, İstanbul ve Şişli."
)


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Connection:
    monkeypatch.setenv("HARRIER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("HARRIER_DEMO", raising=False)
    conn = connect()
    facts, framing = example_documents()
    store_documents(conn, facts, framing)
    focused = cast("dict[str, Any]", json.loads(FOCUSED_FRAMING.read_text(encoding="utf-8")))
    add_track(conn, "bounded", "focused", "Bounded roles")
    put_document(
        conn,
        "resume_framing",
        "focused.json",
        "json",
        json.dumps(focused),
        track_id=resolve_scope(conn, "bounded").track.id,
    )
    bullets = [*framing["bullet_pool"].values(), *focused["bullet_pool"].values()]
    put_document(conn, "resume_truth", "truth.md", "markdown", "\n".join(bullets))
    return conn


def pairs_for(conn: Connection, *scopes: Scope) -> dict[str, str]:
    """An approved translation of every line the scopes' resumes may print."""
    pairs: dict[str, str] = {}
    for scope in scopes:
        bundle = load_bundle(conn, scope)
        for text in required_texts(bundle, scope.track.kind):
            pairs.setdefault(text, f"Onaylı satır {len(pairs) + 1}")
        pairs[profile_source(bundle)] = PROFILE_TR
    return pairs


def store_pairs(conn: Connection, pairs: dict[str, str], phrases: tuple[str, ...] = ()) -> None:
    document = {
        "pairs": [{"en": english, "tr": turkish} for english, turkish in pairs.items()],
        "forbidden_phrases": list(phrases),
    }
    outcome = put_turkish_resume(conn, json.dumps(document, ensure_ascii=False))
    assert outcome.exit_code == 0, outcome.lines


def fake_render(html_text: str, pdf_path: Path) -> None:
    pdf_path.write_bytes(b"%PDF-1.4 " + html_text.encode("utf-8"))


def a_job(conn: Connection, scope: Scope, title: str = "Frontend Developer") -> int:
    url = f"https://jobs.example.com/{scope.track.slug}"
    save_description_cache(url, POSTING)
    return add_job(
        conn,
        {
            "company": "Example Studio",
            "title": title,
            "url": url,
            "source": "manual",
            "status": "shortlisted",
        },
        scope=scope,
    )


def tailor(
    conn: Connection, scope: Scope, job_id: int, language: str = "tr"
) -> tailor_module.TailorResult:
    return tailor_module.run_tailor(
        conn,
        scope,
        job_id,
        no_ai=True,
        language="tr" if language == "tr" else "en",
        render=fake_render,
        validate=lambda pdf_path, html_text: [],
    )


# --- English is what it was --------------------------------------------------


def test_an_english_resume_is_unchanged(db: Connection) -> None:
    """The HTML of a fixed markdown, for both kinds, hashed from main before
    this spec. The industry markdown's own hash is pinned by
    test_industry_tailor_is_unchanged_by_kind_prompts."""
    sections = "\n".join(
        [
            "# Deniz Örnek",
            "Senior Frontend Engineer",
            "Exampleland | deniz@example.com | linkedin.com/in/deniz-ornek",
            "",
            "## PROFILE",
            "A profile line.",
            "",
            "## SELECTED ACHIEVEMENTS",
            "- One achievement.",
            "",
            "## EXPERIENCE",
            "",
            "### Acme Talent, Senior Frontend Engineer (Freelance)",
            "Oct 2023 to Mar 2025",
            "- One bullet.",
            "",
            "## AI-ASSISTED ENGINEERING",
            "- One AI line.",
            "",
            "## EDUCATION",
            "### BSc, Example",
            "Example University",
            "",
            "## CERTIFICATIONS",
            "A certificate",
            "",
            "## TECHNICAL SKILLS",
            "React, TypeScript",
        ]
    )
    hashes = {}
    for kind, scope in (("industry", default_scope(db)), ("focused", resolve_scope(db, "bounded"))):
        html = render_html(sections, load_bundle(db, scope), kind=kind)
        hashes[kind] = hashlib.sha256(html.encode("utf-8")).hexdigest()
    assert hashes == ENGLISH_HTML_SHA256


ENGLISH_HTML_SHA256 = {
    "industry": "f5041784a19d996587e31c38ee2262ed4b61c4dae1bd054b65b8a3b5da2a5b41",
    "focused": "c70471f88b6a294be07e5c38bc9154178d7ef451414622fb060bc558c506a4ff",
}


# --- Turkish prints approved text --------------------------------------------


@pytest.mark.parametrize("slug", ["job", "bounded"])
def test_a_turkish_resume_prints_approved_text(db: Connection, slug: str) -> None:
    scope = resolve_scope(db, slug)
    pairs = pairs_for(db, scope)
    # A skill has a translation only when the candidate stored one.
    pairs["React"] = "React kütüphanesi"
    store_pairs(db, pairs)
    job_id = a_job(db, scope)
    result = tailor(db, scope, job_id)

    markdown = result.markdown_path.read_text(encoding="utf-8")
    html = result.pdf_path.read_bytes().decode("utf-8")
    assert '<html lang="tr">' in html
    assert ", Özgeçmiş</title>" in html
    for heading in ("PROFİL", "ÖNE ÇIKAN BAŞARILAR", "DENEYİM", "EĞİTİM", "SERTİFİKALAR"):
        assert f"## {heading}\n" in markdown
    for label in ("Profil", "Öne Çıkan Başarılar", "Deneyim", "Teknik Beceriler"):
        assert f'<h2 class="section-label">{label}</h2>' in html
    # r1 of the example facts: 2023-10-01 to 2025-03-31.
    assert "\nEki 2023 / Mar 2025\n" in markdown
    assert "Oct 2023" not in markdown
    assert "React kütüphanesi" in markdown
    assert "TypeScript" in markdown
    assert "{years}" not in markdown and "{skills}" not in markdown
    assert "+ yıl deneyim" in markdown

    bundle = load_bundle(db, scope)
    printed = [line[2:] for line in markdown.splitlines() if line.startswith("- ")]
    assert printed
    assert set(printed) <= {pairs[text] for text in bundle.bullet_pool.values()}
    for english in required_texts(bundle, scope.track.kind):
        assert english not in markdown
        assert english not in html
    assert get_job(db, scope, job_id)["status"] == "tailored_cv_requested"


def test_an_ongoing_role_reads_halen(db: Connection) -> None:
    facts, framing = example_documents()
    facts["roles"][0]["period"] = {"start": "2023-10-01", "end": ""}
    store_documents(db, facts, framing)
    role = load_bundle(db, default_scope(db)).roles[0]
    assert TurkishWording(TurkishDocument()).period(role) == "Eki 2023 / Halen"


def test_a_translation_does_not_verify_its_source(db: Connection) -> None:
    """The truth check reads the English line, with its translation stored
    and even written into the truth document."""
    scope = default_scope(db)
    pairs = pairs_for(db, scope)
    store_pairs(db, pairs)
    put_document(db, "resume_truth", "truth.md", "markdown", "\n".join(pairs.values()))
    job_id = a_job(db, scope)
    with pytest.raises(UnverifiedClaimError):
        tailor(db, scope, job_id)
    assert get_job(db, scope, job_id)["status"] == "shortlisted"


@pytest.mark.parametrize("case", ["no document", "missing", "stale", "stored draft"])
def test_a_missing_or_stale_translation_refuses(db: Connection, case: str) -> None:
    scope = default_scope(db)
    pairs = pairs_for(db, scope)
    bundle = load_bundle(db, scope)
    # Printed on every industry resume, whatever is selected.
    location = bundle.location
    expected = 1
    if case == "missing":
        del pairs[location]
        store_pairs(db, pairs)
    elif case == "stale":
        store_pairs(db, pairs)
        facts, framing = example_documents()
        facts["candidate"]["location"] = f"{location}, moved"
        store_documents(db, facts, framing)
    elif case == "stored draft":
        # Past the write path, as an import could leave it: a draft is not
        # an approved translation.
        entries: list[dict[str, object]] = [
            {"en": english, "tr": turkish} for english, turkish in pairs.items()
        ]
        for entry in entries:
            if entry["en"] == location:
                entry["draft"] = True
        put_document(db, TURKISH_KIND, TURKISH_NAME, "json", json.dumps({"pairs": entries}))
    else:
        expected = 0
    job_id = a_job(db, scope)
    with pytest.raises(MissingTranslationError) as refused:
        tailor(db, scope, job_id)
    if expected:
        assert refused.value.count == expected
    else:
        assert refused.value.count > 1
    assert "harrier profile translate-resume --out PATH" in str(refused.value)
    assert location not in str(refused.value)
    assert get_job(db, scope, job_id)["status"] == "shortlisted"
    paths = tailor_module.resume_paths_for(
        bundle.name, "Example Studio", "Frontend Developer", language="tr"
    )
    assert not any(path.exists() for path in paths.values())


# --- the checks read the printed text ----------------------------------------


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("Ekibi kurdum ve ISPARTA ofisini yönettim.", "forbidden phrases"),
        ("40 yıllık deneyimle ürün geliştirdim.", "states 40 years"),
        ("Onlarca yıl ürün geliştirdim.", "in decades"),
        ("{years} boyunca ürün geliştirdim.", "unfilled"),
    ],
)
def test_the_checks_read_the_turkish_text(db: Connection, line: str, message: str) -> None:
    scope = default_scope(db)
    pairs = pairs_for(db, scope)
    for text in load_bundle(db, scope).bullet_pool.values():
        pairs[text] = line
    store_pairs(db, pairs, phrases=("ısparta ofisini",))
    job_id = a_job(db, scope)
    with pytest.raises(ValueError, match=message):
        tailor(db, scope, job_id)
    assert get_job(db, scope, job_id)["status"] == "shortlisted"


def test_the_english_never_claim_list_reads_the_turkish_text(db: Connection) -> None:
    facts, framing = example_documents()
    facts["forbidden_phrases"] = [*facts.get("forbidden_phrases", []), "Kubernetes guru"]
    store_documents(db, facts, framing)
    scope = default_scope(db)
    pairs = pairs_for(db, scope)
    for text in load_bundle(db, scope).bullet_pool.values():
        pairs[text] = "Ekipte kubernetes GURU oldum."
    store_pairs(db, pairs)
    with pytest.raises(ValueError, match="forbidden phrases"):
        tailor(db, scope, a_job(db, scope))


@pytest.mark.parametrize(
    ("text", "counts"),
    [
        ("12+ yıllık deneyim", [12]),
        ("15 YILI aşkın", [15]),
        ("9 sene", [9]),
        ("2024 yılında başladı", []),
        ("%30 yıllık artış", []),
        ("5 yıldızlı uygulama", []),
        ("1,5 yıllık proje", [1]),
        ("1.5 yıl", [1]),
        ("40,5 yıllık deneyim", [40]),
        ("20 years", [20]),
    ],
)
def test_turkish_year_counts(text: str, counts: list[int]) -> None:
    assert TurkishWording(TurkishDocument()).year_counts(text) == counts


# --- storing -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("pair", "message"),
    [
        ({"en": "One.", "tr": "Bir.", "draft": True}, "1 pair(s) are still marked"),
        ({"en": "One.", "tr": "Bir \u2014 iki."}, "dash"),
        ({"en": "One.", "tr": "Bir.\nİki."}, "single line"),
        ({"en": "One.", "tr": "## Bir"}, "heading marker"),
        ({"en": "One.", "tr": " "}, "missing tr"),
        ({"en": "Two.", "tr": "İki."}, "repeats"),
        ({"en": "One.", "tr": "Bir.", "draft": "yes"}, "true or false"),
    ],
)
def test_a_draft_translation_is_not_stored(
    db: Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str], pair: object, message: str
) -> None:
    db.close()
    path = tmp_path / "tr.json"
    document = {"pairs": [{"en": "Two.", "tr": "İki."}, pair]}
    path.write_text(json.dumps(document), encoding="utf-8")
    assert main(["profile", "put", TURKISH_KIND, "--file", str(path)]) == 2
    captured = capsys.readouterr()
    assert message in captured.err
    assert "One." not in captured.err
    assert get_document(connect(), TURKISH_KIND, TURKISH_NAME) is None


def test_an_approved_document_is_stored_shared(db: Connection, tmp_path: Path) -> None:
    db.close()
    path = tmp_path / "tr.json"
    path.write_text('{"pairs": [{"en": "Two.", "tr": "İki."}]}', encoding="utf-8")
    command = ["profile", "put", TURKISH_KIND, "--file", str(path)]
    assert main(["--track", "bounded", *command]) == 2
    assert main(command) == 0
    stored = get_document(connect(), TURKISH_KIND, TURKISH_NAME)
    assert stored == path.read_text(encoding="utf-8")


# --- drafting ----------------------------------------------------------------


def test_the_draft_command_stores_nothing(
    db: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    industry, focused = default_scope(db), resolve_scope(db, "bounded")
    every = {
        text
        for scope in (industry, focused)
        for text in required_texts(load_bundle(db, scope), scope.track.kind)
    }
    location = load_bundle(db, industry).location
    store_pairs(db, {location: "Örnekistan", "React": "React", "No longer said.": "Eski."}, ("x",))
    before = get_document(db, TURKISH_KIND, TURKISH_NAME)
    db.close()
    asked: list[str] = []

    def generate(prompt: str, payload: str) -> str:
        lines = cast("dict[str, str]", json.loads(payload))
        asked.extend(lines.values())
        return json.dumps({number: f"Taslak {line}" for number, line in lines.items()})

    monkeypatch.setattr(translate_module, "BATCH", 5)
    monkeypatch.setattr(translate_module, "generate_text", generate)
    out = tmp_path / "draft.json"
    command = ["profile", "translate-resume", "--out", str(out)]
    assert main(command) == 0

    draft = json.loads(out.read_text(encoding="utf-8"))
    kept = {pair["en"]: pair["tr"] for pair in draft["pairs"] if "draft" not in pair}
    drafted = {pair["en"]: pair for pair in draft["pairs"] if "draft" in pair}
    # The stale pair is gone, and a name's pair is kept though none needs one.
    assert kept == {location: "Örnekistan", "React": "React"}
    assert set(drafted) == every - {location}
    assert all(pair["draft"] is True for pair in drafted.values())
    assert set(asked) == set(drafted)
    assert draft["forbidden_phrases"] == ["x"]
    assert get_document(connect(), TURKISH_KIND, TURKISH_NAME) == before

    # Drafts are refused as they are, and an earlier file is not replaced.
    assert main(["profile", "put", TURKISH_KIND, "--file", str(out)]) == 2
    assert f"{len(drafted)} pair(s)" in capsys.readouterr().err
    assert main(command) == 2
    assert json.loads(out.read_text(encoding="utf-8")) == draft


@pytest.mark.parametrize("answer", ["error", "no json", '{"1": "Yalnız biri"}'])
def test_a_failed_draft_writes_no_file(
    db: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    db.close()

    def generate(prompt: str, payload: str) -> str:
        if answer == "error":
            raise LLMClientError("the provider is unreachable")
        return answer

    monkeypatch.setattr(translate_module, "generate_text", generate)
    out = tmp_path / "draft.json"
    assert main(["profile", "translate-resume", "--out", str(out)]) == 1
    assert "profile translate-resume failed" in capsys.readouterr().err
    assert not out.exists()


# --- the files, and who may ask ----------------------------------------------


def test_both_languages_are_served(db: Connection) -> None:
    scope = default_scope(db)
    store_pairs(db, pairs_for(db, scope))
    job_id = a_job(db, scope)
    english = tailor(db, scope, job_id, "en")
    turkish = tailor(db, scope, job_id)
    assert english.pdf_path != turkish.pdf_path
    assert turkish.pdf_path.name == f"{english.pdf_path.stem}--tr.pdf"
    assert english.pdf_path.exists()

    client = TestClient(create_app())
    listed = client.get(f"/apply/{job_id}/artifacts", headers=auth()).json()
    rows = {row["kind"]: row for row in listed}
    for kind, language, result in (
        ("resume-pdf", "en", english),
        ("resume-pdf-tr", "tr", turkish),
    ):
        assert rows[kind]["exists"] is True
        assert rows[kind]["language"] == language
        served = client.get(f"/apply/{job_id}/artifacts/{kind}", headers=auth())
        assert served.content == result.pdf_path.read_bytes()
    assert rows["cover-letter-pdf"]["language"] is None


def test_a_role_ending_in_tr_keeps_its_own_files() -> None:
    names = ("Deniz Örnek", "Example Studio")
    english = tailor_module.resume_keys_for(*names, "Frontend Developer TR")
    turkish = tailor_module.resume_keys_for(*names, "Frontend Developer", language="tr")
    assert not set(english.values()) & set(turkish.values())


def test_an_import_knows_only_the_languages_a_kind_has(
    db: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    import harrier.artifactimport as import_module

    # An academic bundle is not what is tested; its name is all this reads.
    bundle = load_bundle(db, default_scope(db))
    monkeypatch.setattr(import_module, "load_bundle", lambda conn, scope: bundle)
    add_track(db, "phd", "academic", "PhD calls")
    a_job(db, resolve_scope(db, "phd"), "Research Fellow")
    a_job(db, default_scope(db))
    keys = import_module.account_names(db).keys

    def held(role: str, language: Language) -> bool:
        named = tailor_module.resume_keys_for(
            bundle.name, "Example Studio", role, language=language
        )
        return set(named.values()) <= keys

    assert held("Frontend Developer", "en") and held("Frontend Developer", "tr")
    assert held("Research Fellow", "en")
    assert not held("Research Fellow", "tr")


@pytest.mark.parametrize("owner", [None, "11111111-1111-4111-8111-111111111111"])
def test_the_next_command_keeps_the_account(
    db: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    owner: str | None,
) -> None:
    db.close()

    def generate(prompt: str, payload: str) -> str:
        return payload

    monkeypatch.setattr(translate_module, "generate_text", generate)
    monkeypatch.setattr(main_module, "_open_store", connect)
    monkeypatch.setattr(main_module, "_account_owner", owner)
    assert main(["profile", "translate-resume", "--out", str(tmp_path / "draft.json")]) == 0
    printed = capsys.readouterr().out
    chosen = "harrier --owner <user id> profile" if owner else "harrier profile"
    assert f"then run {chosen} put resume_turkish --file PATH" in printed
    assert owner is None or owner not in printed


def test_the_command_line_passes_the_language(
    db: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = a_job(db, default_scope(db))
    db.close()
    asked: list[object] = []

    def refuse(*_args: object, **kwargs: object) -> None:
        asked.append(kwargs["language"])
        raise ValueError("stopped here")

    monkeypatch.setattr(tailor_module, "run_tailor", refuse)
    assert main(["tailor", "--job-id", str(job_id)]) == 1
    assert main(["tailor", "--job-id", str(job_id), "--language", "tr"]) == 1
    assert asked == ["en", "tr"]


def test_an_academic_resume_refuses_turkish(db: Connection) -> None:
    from harrier.artifacts import artifacts_for_job

    add_track(db, "phd", "academic", "PhD calls")
    scope = resolve_scope(db, "phd")
    job_id = a_job(db, scope)
    with pytest.raises(ValueError, match="academic CV has no Turkish version"):
        tailor(db, scope, job_id)
    assert not any(item.language == "tr" for item in artifacts_for_job(db, scope, job_id))


def test_turkish_letters_reach_the_pdf(db: Connection, tmp_path: Path) -> None:
    """The real render. CI installs no Chromium, so there this skips."""
    sync_api = pytest.importorskip("playwright.sync_api")
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext is not installed")
    with sync_api.sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed")
    scope = default_scope(db)
    pairs = pairs_for(db, scope)
    # Words, not lone letters: pdftotext closes up letters set one by one.
    letters = "çığır İstanbul göğüs ŞÜPHE ÇÖĞÜR"
    for text in load_bundle(db, scope).bullet_pool.values():
        pairs[text] = letters
    store_pairs(db, pairs)
    result = tailor_module.run_tailor(
        db,
        scope,
        a_job(db, scope),
        no_ai=True,
        language="tr",
        validate=lambda pdf_path, html_text: [],
    )
    text = subprocess.run(
        ["pdftotext", "-enc", "UTF-8", str(result.pdf_path), "-"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert letters in text
