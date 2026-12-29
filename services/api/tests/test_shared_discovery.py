"""Discovery places each posting by the ownership it demands (spec 139).

Every database is built under `tmp_path`, the configuration is the committed
examples copied under their real names, and every company and posting is
synthetic (spec 060, ADR-008).
"""

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

import harrier.discovery as discovery_module
from harrier.connection import Connection
from harrier.db import connect
from harrier.discovery import DiscoveryOptions, run_discovery
from harrier.screening.config import load_candidate_config
from harrier.screening.normalized import NormalizedJob, make_normalized_job
from harrier.screening.policy import (
    confirmed_only_policy_version,
    office_cities_policy_version,
    policy_version,
)
from harrier.screening.seen import REJECTED, SeenDecision, load_seen, save_seen
from harrier.tracker import list_jobs
from harrier.tracker.store import (
    OtherVerdict,
    TrackerError,
    add_job,
    eligibility_of,
    other_verdicts,
)
from harrier.tracks import default_scope, resolve_scope
from harrier.userconfig import (
    COMPANY_HOLDS,
    DISCOVERY,
    OFFICE_CITIES,
    TURKIYE_CONFIRMED_ONLY,
    ConfigError,
    set_config,
)
from harrier_cli.main import main

FOCUSED = "bounded"
CONFIG = Path(__file__).resolve().parents[3] / "config"
EXAMPLE = CONFIG / "screening.focused.example.json"
REMOTE_EMEA = "Remote, Europe"
FIGMA = "Build interfaces from Figma designs with React and TypeScript."


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A data directory, and the committed example configs under their real
    names in an isolated working directory (as tests/test_discovery.py)."""
    monkeypatch.setenv("HARRIER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("HARRIER_DEMO", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    workspace = tmp_path / "workspace"
    (workspace / "config").mkdir(parents=True)
    for example in CONFIG.glob("*.example.*"):
        real = example.name.replace(".example.", ".", 1)
        (workspace / "config" / real).write_bytes(example.read_bytes())
    monkeypatch.chdir(workspace)
    return tmp_path


@pytest.fixture()
def shared(env: Path, capsys: pytest.CaptureFixture[str]) -> Iterator[Path]:
    """A configured focused track beside the industry track."""
    assert main(["tracks", "add", FOCUSED, "--kind", "focused", "--label", "Bounded"]) == 0
    assert main(["--track", FOCUSED, "profile", "put", "screening", "--file", str(EXAMPLE)]) == 0
    capsys.readouterr()
    yield env


def posting(company: str, title: str, description: str = FIGMA) -> NormalizedJob:
    slug = company.lower().replace(" ", "-")
    return make_normalized_job(
        source="remoteok",
        company=company,
        title=title,
        location=REMOTE_EMEA,
        url=f"https://jobs.example.com/{slug}",
        description=description,
        external_id=slug,
    )


def discover(monkeypatch: pytest.MonkeyPatch, jobs: list[NormalizedJob]) -> None:
    monkeypatch.setattr(discovery_module, "fetch_remoteok_jobs", lambda: list(jobs))
    conn = connect()
    try:
        run_discovery(
            conn,
            default_scope(conn),
            DiscoveryOptions(dry_run=False, notify=False, only_sources=frozenset({"remoteok"})),
        )
    finally:
        conn.close()


def rows(slug: str | None) -> dict[str, dict[str, str]]:
    conn = connect()
    try:
        scope = default_scope(conn) if slug is None else resolve_scope(conn, slug)
        return {job["company"]: job for job in list_jobs(conn, scope)}
    finally:
        conn.close()


def seen() -> dict[str, SeenDecision]:
    return load_seen("remoteok")


def verdict_count() -> int:
    conn = connect()
    try:
        row = conn.execute("SELECT count(*) FROM job_verdicts").fetchone()
        assert row is not None
        return int(row[0])
    finally:
        conn.close()


def printed(capsys: pytest.CaptureFixture[str], slug: str | None, verb: str = "next") -> str:
    capsys.readouterr()
    argv = [] if slug is None else ["--track", slug]
    assert main([*argv, verb]) == 0
    return capsys.readouterr().out


# --- without a focused track -------------------------------------------------


def test_discovery_without_a_focused_track_is_unchanged(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No focused track: no demand signal, no verdict, and the seen state
    records the industry policy version, as before spec 139."""
    discover(monkeypatch, [posting("Example Studio", "Junior Frontend Developer")])
    row = rows(None)["Example Studio"]
    assert not any(signal.startswith("demand=") for signal in row["signals"].split("|"))
    assert verdict_count() == 0
    conn: Connection = connect()
    try:
        industry = policy_version(load_candidate_config(conn))
    finally:
        conn.close()
    assert {entry.policy for entry in seen().values()} == {industry}


def test_an_archived_focused_track_is_no_focused_track(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["tracks", "archive", FOCUSED]) == 0
    discover(monkeypatch, [posting("Example Studio", "Junior Frontend Developer")])
    assert "Example Studio" in rows(None)
    assert verdict_count() == 0


# --- placement ---------------------------------------------------------------


def test_a_bounded_posting_goes_to_the_focused_track(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    discover(monkeypatch, [posting("Example Studio", "Junior Frontend Developer")])
    row = rows(FOCUSED)["Example Studio"]
    signals = row["signals"].split("|")
    assert signals[0] == "scorer=focused"
    assert "demand=bounded" in signals
    assert "Example Studio" not in rows(None)
    out = printed(capsys, FOCUSED, "review")
    assert "Example Studio" in out
    assert "also job: " in out
    assert "also job: rejected" not in out


def test_a_broad_posting_stays_in_industry(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    discover(monkeypatch, [posting("Big Co", "Staff Frontend Engineer")])
    row = rows(None)["Big Co"]
    assert "demand=broad" in row["signals"].split("|")
    out = printed(capsys, None)
    assert f"also {FOCUSED}: " in out


def test_a_senior_title_alone_is_not_broad(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    discover(monkeypatch, [posting("Senior Co", "Senior Frontend Engineer")])
    assert "demand=bounded" in rows(FOCUSED)["Senior Co"]["signals"].split("|")


def test_a_description_signal_makes_demand_broad(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owning = f"{FIGMA} You will take end-to-end ownership of the product."
    discover(monkeypatch, [posting("Owner Co", "Junior Frontend Developer", owning)])
    assert "demand=broad" in rows(None)["Owner Co"]["signals"].split("|")


def test_a_posting_only_the_focused_track_passes(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The industry title rule rejects "UI Developer"; the focused one does
    not. The row is the focused track's and names the industry rejection."""
    discover(monkeypatch, [posting("Pixel Co", "UI Developer")])
    assert "Pixel Co" in rows(FOCUSED)
    out = printed(capsys, FOCUSED)
    assert "also job: rejected (title)" in out


def test_a_posting_both_reject_has_no_row(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    discover(monkeypatch, [posting("Numbers Co", "Data Engineer")])
    assert "Numbers Co" not in rows(None)
    assert "Numbers Co" not in rows(FOCUSED)
    assert [entry.reason for entry in seen().values()] == ["title"]
    assert verdict_count() == 0


def test_discovery_without_focused_configuration_falls_back_to_industry(
    env: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert main(["tracks", "add", FOCUSED, "--kind", "focused", "--label", "Bounded"]) == 0
    with caplog.at_level(logging.WARNING, logger="harrier.discovery"):
        discover(
            monkeypatch,
            [
                posting("Example Studio", "Junior Frontend Developer"),
                posting("Big Co", "Staff Frontend Engineer"),
            ],
        )
    assert set(rows(None)) == {"Example Studio", "Big Co"}
    assert rows(FOCUSED) == {}
    warnings = [
        r.getMessage() for r in caplog.records if "no screening configuration" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert f"harrier --track {FOCUSED} profile put screening --file PATH" in warnings[0]


def test_a_moved_row_shows_no_verdict_for_its_own_track(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row moved into the track its verdict names keeps the verdict, and
    the line shows none: it is now in that track (specs 138, 139)."""
    discover(monkeypatch, [posting("Example Studio", "Junior Frontend Developer")])
    job_id = rows(FOCUSED)["Example Studio"]["id"]
    assert main(["--track", FOCUSED, "move", job_id, "--to", "job"]) == 0
    assert verdict_count() == 1
    assert "also " not in printed(capsys, None)


# --- the store -----------------------------------------------------------------


def test_a_verdict_for_the_rows_own_track_is_refused(env: Path) -> None:
    conn = connect()
    try:
        scope = default_scope(conn)
        with pytest.raises(TrackerError, match="did not go to"):
            add_job(
                conn,
                {"company": "Example Studio", "title": "Frontend Developer"},
                scope=scope,
                other_verdict=OtherVerdict(track_id=scope.track.id, verdict="pass"),
            )
        assert list_jobs(conn, scope) == []
        assert other_verdicts(conn, scope) == {}
    finally:
        conn.close()


# --- reconsider on either track (spec 139, amendment 1) --------------------------


def test_a_shared_run_records_the_shared_policy(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change to the focused document makes a shared run's rejections
    stale, so `reconsider` can reopen them."""
    discover(monkeypatch, [posting("Numbers Co", "Data Engineer")])
    conn = connect()
    try:
        industry = policy_version(load_candidate_config(conn))
    finally:
        conn.close()
    recorded = {entry.policy for entry in seen().values()}
    assert recorded and industry not in recorded


def test_reconsider_on_a_focused_track_reads_the_shared_state(
    shared: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    discover(monkeypatch, [posting("Numbers Co", "Data Engineer")])
    assert main(["--track", FOCUSED, "reconsider", "--source", "remoteok"]) == 0
    assert "nothing is eligible to clear" in capsys.readouterr().out
    # The focused document changes: the shared rejection is now stale.
    changed = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    changed["bonuses"][0]["points"] = 9
    edited = tmp_path / "screening.json"
    edited.write_text(json.dumps(changed), encoding="utf-8")
    assert main(["--track", FOCUSED, "profile", "put", "screening", "--file", str(edited)]) == 0
    capsys.readouterr()
    assert main(["--track", FOCUSED, "reconsider", "--source", "remoteok", "--apply"]) == 0
    assert "1 cleared" in capsys.readouterr().out
    assert seen() == {}


def test_reconsider_never_reopens_a_focused_rejection(
    shared: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """A posting the operator rejected on the focused track stays closed,
    whichever track runs `reconsider`."""
    discover(monkeypatch, [posting("Example Studio", "Junior Frontend Developer")])
    job_id = rows(FOCUSED)["Example Studio"]["id"]
    assert main(["--track", FOCUSED, "reject", job_id, "not", "a", "fit"]) == 0
    # Mark the seen entry rejected under an old policy, as a rule change would
    # leave it, so only the human rejection can protect it.
    stale = {
        key: replace(entry, verdict=REJECTED, policy="old-policy") for key, entry in seen().items()
    }
    save_seen("remoteok", stale)
    capsys.readouterr()
    for argv in (["reconsider"], ["--track", FOCUSED, "reconsider"]):
        assert main([*argv, "--source", "remoteok", "--apply"]) == 0
        assert "nothing is eligible to clear" in capsys.readouterr().out
    assert len(seen()) == 1


# --- only postings confirmed for Türkiye (spec 169) ------------------------------

SENIOR = "Senior Frontend Engineer"


def one_per_verdict() -> list[NormalizedJob]:
    """Four postings that pass every other gate, one per eligibility verdict."""
    named = posting("Named Co", SENIOR)
    named["location"] = "Türkiye (Remote)"
    return [
        named,
        posting("Permit Co", SENIOR, f"{FIGMA} EU work permit required."),
        posting("Silent Co", SENIOR),
        posting("Payroll Co", SENIOR, f"{FIGMA} This is a W-2 position."),
    ]


def keep_only_confirmed(value: bool = True) -> None:
    conn = connect()
    try:
        set_config(conn, DISCOVERY, {"apify_scheduled_count": 50, TURKIYE_CONFIRMED_ONLY: value})
    finally:
        conn.close()


def store_raw_discovery(value: object) -> None:
    """A row written around `set_config`, as a restored backup could be."""
    conn = connect()
    try:
        with conn.transaction():
            conn.execute(
                "INSERT INTO user_config (kind, value, updated_at) VALUES (?, ?, ?)",
                (DISCOVERY, json.dumps(value), "2026-01-01T00:00:00Z"),
            )
    finally:
        conn.close()


def last_summary(env: Path) -> dict[str, object]:
    path = env / "data" / "incoming" / "remoteok_latest.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("stored", [None, False])
def test_the_gate_is_off_by_default(
    env: Path, monkeypatch: pytest.MonkeyPatch, stored: bool | None
) -> None:
    if stored is not None:
        keep_only_confirmed(stored)
    discover(monkeypatch, one_per_verdict())
    added = rows(None)
    conn = connect()
    try:
        scope = default_scope(conn)
        views = {n: eligibility_of(conn, scope, int(row["id"])) for n, row in added.items()}
    finally:
        conn.close()
    assert {name: view.current.verdict for name, view in views.items() if view.current} == {
        "Named Co": "confirmed",
        "Permit Co": "possible",
        "Silent Co": "unknown",
        "Payroll Co": "excluded",
    }
    assert last_summary(env)["rejected_counts"] == {}
    conn = connect()
    try:
        industry = policy_version(load_candidate_config(conn))
    finally:
        conn.close()
    assert {entry.policy for entry in seen().values()} == {industry}


def test_only_confirmed_postings_are_added(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    keep_only_confirmed()
    discover(monkeypatch, one_per_verdict())
    assert set(rows(None)) == {"Named Co"}
    summary = last_summary(env)
    assert summary["rejected_counts"] == {"turkiye_not_confirmed": 3}
    assert summary["new_prospects"] == 1
    assert sorted(entry.reason for entry in seen().values()) == [
        "passed every gate",
        *["turkiye_not_confirmed"] * 3,
    ]


def test_an_eu_permit_posting_is_gated_only_when_on(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rejected with the setting on. Turning it off makes that decision
    stale, `reconsider` reopens it, and the next run adds the posting."""
    permit = posting("Permit Co", SENIOR, f"{FIGMA} EU work permit required.")
    keep_only_confirmed()
    discover(monkeypatch, [permit])
    assert rows(None) == {}
    assert main(["reconsider", "--source", "remoteok", "--apply"]) == 0
    assert "nothing is eligible to clear" in capsys.readouterr().out
    keep_only_confirmed(False)
    assert main(["reconsider", "--source", "remoteok", "--apply"]) == 0
    assert "1 cleared" in capsys.readouterr().out
    discover(monkeypatch, [permit])
    assert set(rows(None)) == {"Permit Co"}


def test_the_gate_covers_a_focused_placement(shared: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    named = posting("Named Studio", "Junior Frontend Developer")
    named["location"] = "Türkiye (Remote)"
    keep_only_confirmed()
    discover(monkeypatch, [named, posting("Silent Studio", "Junior Frontend Developer")])
    assert set(rows(FOCUSED)) == {"Named Studio"}
    assert rows(None) == {}


def test_reconsider_agrees_with_a_gated_shared_run(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The shared version and the setting are combined in one order by both,
    or every gate rejection would be reopened each time."""
    keep_only_confirmed()
    discover(monkeypatch, [posting("Silent Studio", "Junior Frontend Developer")])
    assert [entry.reason for entry in seen().values()] == ["turkiye_not_confirmed"]
    capsys.readouterr()
    assert main(["reconsider", "--source", "remoteok", "--apply"]) == 0
    assert "nothing is eligible to clear" in capsys.readouterr().out
    keep_only_confirmed(False)
    assert main(["reconsider", "--source", "remoteok", "--apply"]) == 0
    assert "1 cleared" in capsys.readouterr().out


def test_the_setting_moves_the_policy_version(monkeypatch: pytest.MonkeyPatch) -> None:
    from harrier.screening import eligibility

    assert confirmed_only_policy_version("base", False) == "base"
    on = confirmed_only_policy_version("base", True)
    assert on != "base"
    assert on != confirmed_only_policy_version("other", True)
    # With the gate on, the tables that give the verdict decide as well.
    monkeypatch.setattr(eligibility, "TR_NAMED", (r"\bturkiye\b",))
    assert confirmed_only_policy_version("base", True) != on
    assert confirmed_only_policy_version("base", False) == "base"


@pytest.mark.parametrize("bad", ["true", 1, None, []])
def test_a_non_boolean_setting_is_refused(
    env: Path, monkeypatch: pytest.MonkeyPatch, bad: object
) -> None:
    conn = connect()
    try:
        with pytest.raises(ConfigError, match=TURKIYE_CONFIRMED_ONLY):
            set_config(conn, DISCOVERY, {TURKIYE_CONFIRMED_ONLY: bad})
    finally:
        conn.close()
    store_raw_discovery({TURKIYE_CONFIRMED_ONLY: bad})
    fetched: list[str] = []

    def fetch() -> list[NormalizedJob]:
        fetched.append("remoteok")
        return []

    monkeypatch.setattr(discovery_module, "fetch_remoteok_jobs", fetch)
    conn = connect()
    try:
        with pytest.raises(ConfigError, match=TURKIYE_CONFIRMED_ONLY):
            run_discovery(
                conn,
                default_scope(conn),
                DiscoveryOptions(notify=False, only_sources=frozenset({"remoteok"})),
            )
    finally:
        conn.close()
    assert fetched == []


def test_a_non_boolean_setting_in_the_file_fails_the_run(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Path("config/discovery.json").write_text(
        json.dumps({TURKIYE_CONFIRMED_ONLY: "yes"}), encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=TURKIYE_CONFIRMED_ONLY):
        discover(monkeypatch, one_per_verdict())
    assert rows(None) == {}


def test_manual_adds_are_not_gated(env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    keep_only_confirmed()
    assert main(["add", "--company", "Silent Co", "--title", SENIOR]) == 0
    assert "Silent Co" in rows(None)


# --- office postings in chosen cities (spec 171) ---------------------------------


OFFICE_REJECTION = "location says hybrid/on-site"


def choose_cities(*cities: str, **others: object) -> None:
    conn = connect()
    try:
        set_config(conn, DISCOVERY, {OFFICE_CITIES: list(cities), **others})
    finally:
        conn.close()


def at(company: str, location: str, title: str = SENIOR, description: str = FIGMA) -> NormalizedJob:
    job = posting(company, title, description)
    job["location"] = location
    return job


def office_and_remote() -> list[NormalizedJob]:
    return [
        at("Hybrid Co", "Hybrid, Izmir, Türkiye"),
        at("Desk Co", "Izmir, Türkiye (On-site)"),
        at("Elsewhere Co", "Hybrid, Ankara, Türkiye"),
        at("Remote Co", REMOTE_EMEA),
    ]


@pytest.mark.parametrize("stored", [False, True])
def test_no_office_city_changes_nothing(
    env: Path, monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    if stored:
        choose_cities()
    discover(monkeypatch, office_and_remote())
    assert set(rows(None)) == {"Remote Co"}
    assert last_summary(env)["rejected_counts"] == {"location says hybrid/on-site": 3}
    conn = connect()
    try:
        industry = policy_version(load_candidate_config(conn))
    finally:
        conn.close()
    assert {entry.policy for entry in seen().values()} == {industry}


def test_office_postings_are_kept_only_in_a_chosen_city(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    choose_cities("Izmir")
    discover(monkeypatch, office_and_remote())
    assert set(rows(None)) == {"Hybrid Co", "Desk Co", "Remote Co"}
    assert last_summary(env)["rejected_counts"] == {"location says hybrid/on-site": 1}


def test_only_the_location_names_the_city(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    choose_cities("Izmir")
    discover(
        monkeypatch,
        [
            at("Title Co", "Hybrid, Ankara", f"{SENIOR}, Izmir"),
            at("Text Co", "Hybrid, Ankara", description=f"{FIGMA} Our head office is in Izmir."),
            at("Longer Co", "Hybrid, Izmirli"),
        ],
    )
    assert rows(None) == {}


@pytest.mark.parametrize(
    ("chosen", "location"),
    [
        ("İzmir", "Hybrid, IZMIR"),
        ("izmir", "Hybrid, İzmir, Türkiye"),
        ("Diyarbak\u0131r", "Hybrid, Diyarbakir"),
        ("Diyarbakir", "On-site, DİYARBAKIR"),
        ("  Yeni   Şehir ", "Hybrid, yeni sehir"),
    ],
)
def test_a_city_matches_in_either_spelling(
    env: Path, monkeypatch: pytest.MonkeyPatch, chosen: str, location: str
) -> None:
    choose_cities(chosen)
    discover(monkeypatch, [at("Spelled Co", location)])
    assert set(rows(None)) == {"Spelled Co"}


def test_the_other_gates_still_apply(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold, title, duplicate, region and the Türkiye setting each reject an
    office match, for their own reason."""
    choose_cities("Izmir", "Exampleton", "Athens", **{TURKIYE_CONFIRMED_ONLY: True})
    conn = connect()
    try:
        set_config(conn, COMPANY_HOLDS, ["Held Co"])
        add_job(
            conn,
            {"company": "Known Co", "title": SENIOR, "url": "https://jobs.example.com/known-co"},
            scope=default_scope(conn),
        )
    finally:
        conn.close()
    discover(
        monkeypatch,
        [
            at("Held Co", "Hybrid, Izmir"),
            at("Data Co", "Hybrid, Izmir", "Data Engineer"),
            at("Known Co", "Hybrid, Izmir"),
            at("Unknown City Co", "Hybrid, Exampleton"),
            at("Far Co", "Hybrid, Athens, United States"),
            at("Kept Co", "Hybrid, Izmir"),
        ],
    )
    assert set(rows(None)) == {"Known Co", "Kept Co"}
    assert last_summary(env)["rejected_counts"] == {
        "hold": 1,
        "title": 1,
        "tracker_duplicate": 1,
        "turkiye_not_confirmed": 1,
        "region looks non-EMEA": 1,
    }


def test_a_focused_placement_keeps_an_office_match(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The run places it, and a move or a manual add names no failed gate.
    With the city taken away, both moves and the add name it."""
    choose_cities("Izmir")
    junior = "Junior Frontend Developer"
    discover(
        monkeypatch,
        [at("Near Co", "Hybrid, Izmir", junior), at("Off Co", "Hybrid, Ankara", junior)],
    )
    assert set(rows(FOCUSED)) == {"Near Co"}
    job_id = rows(FOCUSED)["Near Co"]["id"]

    def moves_and_add(company: str) -> tuple[str, str, str]:
        capsys.readouterr()
        assert main(["--track", FOCUSED, "move", job_id, "--to", "job"]) == 0
        to_industry = capsys.readouterr().err
        assert main(["move", job_id, "--to", FOCUSED]) == 0
        to_focused = capsys.readouterr().err
        add = ["--track", FOCUSED, "add", "--company", company, "--title", junior]
        assert main([*add, "--location", "Hybrid, Izmir"]) == 0
        return to_industry, to_focused, rows(FOCUSED)[company]["signals"]

    assert not any(OFFICE_REJECTION in text for text in moves_and_add("Added Co"))
    choose_cities()
    assert all(OFFICE_REJECTION in text for text in moves_and_add("Later Co"))


def test_a_move_and_an_add_name_a_bad_office_cities_value(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """They read the setting too, so they refuse it in words and change nothing."""
    junior = "Junior Frontend Developer"
    discover(monkeypatch, [at("Remote Co", REMOTE_EMEA, junior)])
    # With no cached description no gate is reached, and it refuses all the same.
    assert main(["--track", FOCUSED, "add", "--company", "Bare Co", "--title", junior]) == 0
    before = rows(FOCUSED)
    store_raw_discovery({OFFICE_CITIES: "Exampleton"})
    capsys.readouterr()
    for company in ("Remote Co", "Bare Co"):
        assert main(["--track", FOCUSED, "move", before[company]["id"], "--to", "job"]) == 2
    assert main(["--track", FOCUSED, "add", "--company", "Added Co", "--title", junior]) != 0
    said = "".join(capsys.readouterr())
    assert said.count(f"{DISCOVERY}.{OFFICE_CITIES}") == 3
    assert "Exampleton" not in said
    assert rows(FOCUSED) == before


def test_reconsider_reopens_an_office_match(
    shared: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    near = at("Near Co", "Hybrid, Izmir")
    keep_only_confirmed()
    discover(monkeypatch, [near])
    assert rows(None) == {}
    choose_cities("Izmir", **{TURKIYE_CONFIRMED_ONLY: True})
    capsys.readouterr()
    assert main(["reconsider", "--source", "remoteok", "--apply"]) == 0
    assert "1 cleared" in capsys.readouterr().out
    discover(monkeypatch, [near, at("Off Co", "Hybrid, Ankara")])
    assert "Near Co" in {**rows(None), **rows(FOCUSED)}
    # The run and `reconsider` compute one version, or every rejection would
    # be reopened each time.
    assert main(["reconsider", "--source", "remoteok", "--apply"]) == 0
    assert "nothing is eligible to clear" in capsys.readouterr().out


def test_the_cities_move_the_policy_version() -> None:
    assert office_cities_policy_version("base", ()) == "base"
    one = office_cities_policy_version("base", ("Izmir",))
    assert one not in {"base", office_cities_policy_version("base", ("Ankara",))}
    two = office_cities_policy_version("base", ("Izmir", "Ankara"))
    assert two == office_cities_policy_version("base", ("ankara", "İzmir", "IZMIR"))
    assert two != one


@pytest.mark.parametrize(
    "bad", ["Exampleton", None, {"Exampleton": 1}, ["Exampleton", " "], [7], ["-"]]
)
def test_a_bad_office_cities_value_is_refused(
    env: Path, monkeypatch: pytest.MonkeyPatch, bad: object
) -> None:
    conn = connect()
    try:
        with pytest.raises(ConfigError, match=OFFICE_CITIES) as refused:
            set_config(conn, DISCOVERY, {OFFICE_CITIES: bad})
    finally:
        conn.close()
    assert "Exampleton" not in str(refused.value)
    store_raw_discovery({OFFICE_CITIES: bad})
    fetched: list[str] = []
    monkeypatch.setattr(discovery_module, "fetch_remoteok_jobs", lambda: fetched.append("remoteok"))
    conn = connect()
    try:
        with pytest.raises(ConfigError, match=OFFICE_CITIES) as failed:
            run_discovery(
                conn,
                default_scope(conn),
                DiscoveryOptions(notify=False, only_sources=frozenset({"remoteok"})),
            )
    finally:
        conn.close()
    assert "Exampleton" not in str(failed.value)
    assert fetched == []
