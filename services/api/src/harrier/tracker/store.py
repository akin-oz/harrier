"""The tracker write path. Nothing else opens the database for writing.

Behavior ports from the old repo's scripts/jobs.py: status setting stamps
next_action defaults, and marking applied seeds the outreach block
(scripts/jobs.py:394 in the old repo).
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from collections.abc import Generator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import date, timedelta

from harrier.connection import (
    Connection,
    Row,
    StoreIntegrityError,
    ascii_folded,
    store_now,
)
from harrier.logredact import refresh_installed
from harrier.tracker.invariants import all_breaches
from harrier.tracker.reasons import (
    CANDIDATE,
    COMPANY,
    CREATED,
    DECISION,
    INTERVIEW_INVITED,
    MOVED,
    OUTCOME,
    SYSTEM,
    ReasonError,
    classify_move,
    company_engaged,
)
from harrier.tracker.schema import (
    CONTACT_FIELDS,
    ELIGIBILITY_EXCERPT_LIMIT,
    ELIGIBILITY_FIELDS,
    ELIGIBILITY_ORIGINS,
    ELIGIBILITY_ROUTES,
    ELIGIBILITY_VERDICTS,
    NOTE_KEYS,
    STATUSES,
    TRACKER_FIELDS,
    VERDICTS,
)
from harrier.tracker.score import score_fields
from harrier.tracker.transitions import check_transition, fields_a_move_clears
from harrier.tracks import (
    ArchivedTrackError,
    Scope,
    Track,
    list_tracks,
    refuse_archived_track,
    refuse_if_archived,
    rules_for,
)


class TrackerError(Exception):
    pass


class DuplicateJobError(TrackerError):
    pass


class UnknownStatusError(TrackerError):
    pass


class JobNotFoundError(TrackerError):
    pass


logger = logging.getLogger(__name__)


def extract_note_value(notes: str, key: str) -> str:
    """Port of the old repo's job_sources.extract_note_value, verbatim semantics."""
    match = re.search(rf"(?:^|;\s*){re.escape(key)}=([^;]+)(?:;|$)", notes or "")
    return match.group(1).strip() if match else ""


def expand_notes(notes: str) -> dict[str, str]:
    return {key: extract_note_value(notes, key) for key in NOTE_KEYS}


def _job_row_to_dict(row: Row) -> dict[str, str]:
    return {key: str(row[key]) for key in row.keys()}  # noqa: SIM118 - a Row iterates values


def find_duplicate(
    conn: Connection,
    url: str,
    company: str,
    title: str,
    external_key: str,
    *,
    deadline: str | None = None,
) -> dict[str, str] | None:
    """Dedupe order ports from the old screen path: url, external_key, company+title.

    `deadline` is passed for a row added to an academic track (spec 097):
    there a company-and-title match is a duplicate only when the two
    deadlines are equal or either is empty, so two distinct calls at one
    institution under one generic title are both kept. With either deadline
    empty the rule is exactly the old one. None keeps the old rule outright.
    """
    if url:
        row = conn.execute("SELECT * FROM jobs WHERE url = ?", (url,)).fetchone()
        if row is not None:
            return _job_row_to_dict(row)
    if external_key:
        row = conn.execute("SELECT * FROM jobs WHERE external_key = ?", (external_key,)).fetchone()
        if row is not None:
            return _job_row_to_dict(row)
    if company and title:
        # A to Z folded and nothing else, on both stores (spec 126).
        same_company_and_title = (
            f"SELECT * FROM jobs WHERE {ascii_folded(conn, 'company')} = {ascii_folded(conn, '?')}"
            f" AND {ascii_folded(conn, 'title')} = {ascii_folded(conn, '?')}"
        )
        if deadline is None:
            row = conn.execute(same_company_and_title, (company, title)).fetchone()
        else:
            row = conn.execute(
                f"{same_company_and_title} AND (? = '' OR deadline = '' OR deadline = ?)",
                (company, title, deadline, deadline),
            ).fetchone()
        if row is not None:
            return _job_row_to_dict(row)
    return None


@dataclass(frozen=True)
class OtherVerdict:
    """What a shared discovery run decided for the track a posting did not
    go to (spec 139): `pass` with that track's score, or `reject` with the
    gate's reason."""

    track_id: int
    verdict: str
    score: str = ""
    reasons: str = ""
    scoring_version: str = ""


def add_job(
    conn: Connection,
    fields: Mapping[str, str],
    *,
    scope: Scope,
    eligibility: EligibilityAssessment | None = None,
    other_verdict: OtherVerdict | None = None,
) -> int:
    """Insert one job in the scope's track (spec 091).

    Raises DuplicateJobError on a url, external_key or company+title match.
    The track is the scope's to say: a `track_id` in `fields` is refused
    rather than honoured, so no caller can file a row somewhere its scope
    was not resolved for.

    `eligibility` is the row's first assessment, written in the same
    transaction as the row, so neither exists without the other (spec 122).
    `other_verdict` is the other track's verdict from a shared discovery
    run, written in that transaction too (spec 139).
    """
    if eligibility is not None:
        _check_assessment(eligibility)
    if "track_id" in fields:
        raise TrackerError("track_id is set from the scope, not from the fields")
    _refuse_archived(conn, scope)
    values = {name: str(fields.get(name, "") or "") for name in TRACKER_FIELDS}
    promoted = expand_notes(values["notes"])
    for key in NOTE_KEYS:
        override = str(fields.get(key, "") or "")
        if override:
            promoted[key] = override

    status = values["status"] or "prospect"
    if status not in STATUSES:
        raise UnknownStatusError(f"unknown status {status!r}; legal: {', '.join(STATUSES)}")
    # The rule `record_eligibility` holds, on the first write too (post-merge
    # review of PR #242).
    if eligibility is not None and eligibility.origin == "rule" and status == "rejected":
        raise RejectedRowError("a row added as rejected is not assessed by rule")
    if not values["next_action"]:
        values["next_action"] = rules_for(scope.track.kind).next_action[status]
    deadline = str(fields.get("deadline", "") or "").strip()
    if deadline and not _is_iso_date(deadline):
        raise TrackerError(f"deadline must be a YYYY-MM-DD date, got {deadline!r}")

    # The deadline-aware rule is the academic kind's (spec 097); the industry
    # call is the one it always was.
    academic_rule = (
        {"deadline": deadline} if rules_for(scope.track.kind).screening == "academic" else {}
    )
    existing = find_duplicate(
        conn,
        values["url"],
        values["company"],
        values["title"],
        promoted["external_key"],
        **academic_rule,
    )
    if existing is not None:
        raise DuplicateJobError(
            f"duplicate of job id {existing['id']} in track "
            f"{_track_slug(conn, existing['track_id'])} "
            f"({existing['company']}: {existing['title']})"
        )

    columns = [name for name in TRACKER_FIELDS] + list(NOTE_KEYS)
    row_values: list[object] = [
        values[name] if name != "status" else status for name in TRACKER_FIELDS
    ]
    row_values += [promoted[key] for key in NOTE_KEYS]
    row_values.append(scope.track.id)
    row_values.append(deadline)
    placeholders = ", ".join("?" for _ in columns)
    description_sha256 = _description_sha256(values["url"])
    with conn.transaction():
        try:
            # The new id comes from the store, read in the transaction that
            # inserts, on both stores (spec 126).
            inserted = conn.execute(
                f"INSERT INTO jobs ({', '.join(columns)}, track_id, deadline) "
                f"VALUES ({placeholders}, ?, ?) RETURNING id",
                row_values,
            ).fetchone()
        except StoreIntegrityError as error:
            # A concurrent writer can insert between find_duplicate and this
            # INSERT; the unique indexes are the authority, so map their
            # refusal to the same domain error the pre-check raises.
            raise DuplicateJobError(f"duplicate detected by unique index: {error}") from error
        row_id = int(inserted[0])
        # The row and its first event commit together (spec 079). A row a
        # person added by hand was created by the candidate; one discovery
        # found was created by the system.
        _append_event(
            conn,
            job_id=row_id,
            kind=CREATED,
            actor=CANDIDATE if promoted["manual_added"].strip() else SYSTEM,
            to_status=status,
            fit_score=values["fit_score"],
            scoring_version=promoted["scoring_version"],
            description_sha256=description_sha256,
        )
        if eligibility is not None:
            _insert_assessment(conn, row_id, eligibility)
        if other_verdict is not None:
            _insert_verdict(conn, row_id, scope, other_verdict)
    return row_id


def _insert_verdict(conn: Connection, job_id: int, scope: Scope, verdict: OtherVerdict) -> None:
    """The only INSERT into `job_verdicts`, inside the caller's transaction
    (spec 139). A verdict for the row's own track says nothing a reader can
    use, so it is refused."""
    if verdict.verdict not in VERDICTS:
        raise TrackerError(f"unknown verdict {verdict.verdict!r}; legal: {', '.join(VERDICTS)}")
    if verdict.track_id == scope.track.id:
        raise TrackerError("a verdict is for the track the row did not go to")
    conn.execute(
        "INSERT INTO job_verdicts (job_id, track_id, verdict, score, reasons, scoring_version) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            job_id,
            verdict.track_id,
            verdict.verdict,
            verdict.score,
            verdict.reasons,
            verdict.scoring_version,
        ),
    )


def other_verdicts(conn: Connection, scope: Scope) -> dict[int, dict[str, str]]:
    """For each of the scope's rows that has one, the verdict for a track the
    row is not in, with that track's slug (spec 139). A row moved into the
    track its verdict names has none to show (spec 138)."""
    rows = conn.execute(
        "SELECT v.job_id, t.slug, v.verdict, v.score, v.reasons "
        "FROM job_verdicts AS v JOIN jobs AS j ON j.id = v.job_id "
        "JOIN tracks AS t ON t.id = v.track_id "
        "WHERE j.track_id = ? AND v.track_id <> j.track_id ORDER BY v.id",
        (scope.track.id,),
    ).fetchall()
    return {
        int(str(row[0])): {
            "slug": str(row[1]),
            "verdict": str(row[2]),
            "score": str(row[3]),
            "reasons": str(row[4]),
        }
        for row in rows
    }


def _refuse_archived(conn: Connection, scope: Scope) -> None:
    """An archived track reads and does not write, for every caller of the
    write path, not only the CLI (spec 093, review of PR #182), whenever the
    scope was resolved (review of PR #227)."""
    try:
        refuse_if_archived(conn, scope)
    except ArchivedTrackError as error:
        raise TrackerError(str(error)) from error


def _is_iso_date(value: str) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _track_slug(conn: Connection, track_id: str) -> str:
    row = conn.execute("SELECT slug FROM tracks WHERE id = ?", (int(track_id),)).fetchone()
    return str(row[0]) if row is not None else f"id {track_id}"


def get_job(conn: Connection, scope: Scope, job_id: int) -> dict[str, str]:
    """One row of the scope's track. An id from another track is not found,
    with the same error a missing id raises and nothing about the other
    track's row in it (spec 092)."""
    row = conn.execute(
        "SELECT * FROM jobs WHERE id = ? AND track_id = ?", (job_id, scope.track.id)
    ).fetchone()
    if row is None:
        raise JobNotFoundError(f"no job with id {job_id}")
    return _job_row_to_dict(row)


def list_jobs(
    conn: Connection,
    scope: Scope,
    status: str | None = None,
    source: str | None = None,
) -> list[dict[str, str]]:
    """The scope's rows, in id order. Every reader of tracker rows reads one
    track (spec 092); the scope has no default so a reader cannot forget."""
    clauses: list[str] = []
    params: list[str | int] = [scope.track.id]
    if status is not None:
        clauses.append("AND status = ?")
        params.append(status)
    if source is not None:
        clauses.append("AND source = ?")
        params.append(source)
    rows = conn.execute(
        f"SELECT * FROM jobs WHERE track_id = ? {' '.join(clauses)} ORDER BY id", params
    ).fetchall()
    return [_job_row_to_dict(row) for row in rows]


def track_of_job(conn: Connection, job_id: int) -> int | None:
    """Which track a job id belongs to, or None when no job has it.

    For contact links only: a contact is the person's, not a track's, so a
    link can name a job in any track, and the checker has to tell a job in
    another track from one that is gone (review of PR #181). It returns the
    track and nothing of the row.
    """
    row = conn.execute("SELECT track_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return int(row[0]) if row is not None else None


def all_tracks_dedupe_rows(conn: Connection) -> list[dict[str, str]]:
    """The identity columns of every row in every track, for the dedupe
    index only (spec 092). url and external_key are unique across the whole
    file, so a posting stored in one track is a duplicate in every other;
    this is the one reader that may see across tracks, and it returns the
    columns dedupe compares and nothing else.
    """
    rows = conn.execute(
        "SELECT url, external_key, company, title, notes, track_id, deadline FROM jobs ORDER BY id"
    ).fetchall()
    return [_job_row_to_dict(row) for row in rows]


# The write lock is taken before reading what a write depends on (spec 079
# amendment, spec 126). A writer that read a row, decided, and only then
# opened its transaction let a second writer read the same row in between.
# On a job with no events both wrote its reconstructed history, permanently
# under the append-only trigger, and the later live event recorded a status
# the row no longer had. Each locked writer ends its block with its inner
# transaction, so the commit at the lock's exit runs no statement at another
# time than before.


@contextmanager
def _write_lock(conn: Connection, scope: Scope, job_id: int | None) -> Generator[None]:
    """A transaction in which every read of a job happens after every
    earlier writer of that job has committed (spec 126, The write lock).

    `job_id` names the job; None names the track's jobs that have no
    events, which is what a backfill plans from.

    SQLite: `transaction(immediate=True)`, so the outermost block begins with
    BEGIN IMMEDIATE and every writer of the file waits; one opened inside
    another is a savepoint, and the caller keeps the lock it holds (spec 112).

    Postgres: the job rows are locked first, `FOR UPDATE`, and every read the
    write depends on is a later statement, which at read committed sees every
    transaction committed before it began. Writers of other jobs do not wait.
    A job that does not exist, or is another track's or another owner's,
    locks nothing, and the read that follows raises JobNotFoundError. This is
    one of the two places in domain code that read the dialect; `lock_tracks`
    is the other.
    """
    with conn.transaction(immediate=True):
        if conn.dialect == "postgres":
            if job_id is None:
                # In id order, so two backfills cannot deadlock. The caller
                # reads which of them still have no events in a new statement.
                conn.execute(
                    "SELECT id FROM jobs WHERE track_id = ? "
                    "AND id NOT IN (SELECT job_id FROM job_events) ORDER BY id FOR UPDATE",
                    (scope.track.id,),
                ).fetchall()
            else:
                conn.execute(
                    "SELECT id FROM jobs WHERE id = ? AND track_id = ? FOR UPDATE",
                    (job_id, scope.track.id),
                ).fetchall()
        yield


def lock_tracks(conn: Connection) -> list[Track]:
    """Every track the connection sees, archived ones too, in id order, held
    until the caller's transaction ends (spec 144).

    SQLite: the caller's `transaction(immediate=True)` already holds the
    file's write lock. Postgres: the track rows, `FOR UPDATE` in id order, so
    two writers that lock them cannot interleave and cannot deadlock. Call it
    inside the transaction it is to hold for.
    """
    if conn.dialect == "postgres":
        conn.execute("SELECT id FROM tracks ORDER BY id FOR UPDATE").fetchall()
    return list_tracks(conn)


def company_has_responded(conn: Connection, scope: Scope, job_id: int) -> bool:
    """Whether a company outcome is recorded for this job (spec 079).

    The row forgets an invited interview once the company's first response
    closes it, and the events do not.
    """
    row = conn.execute(
        "SELECT 1 FROM job_events AS e JOIN jobs AS j ON j.id = e.job_id "
        "WHERE e.job_id = ? AND j.track_id = ? AND e.kind = 'outcome' AND e.actor = 'company' "
        "LIMIT 1",
        (job_id, scope.track.id),
    ).fetchone()
    return row is not None


def set_status(
    conn: Connection,
    scope: Scope,
    job_id: int,
    status: str,
    *,
    applied_date: str | None = None,
    rejection_reason: str | None = None,
    reason_code: str | None = None,
    actor: str | None = None,
    note: str | None = None,
) -> dict[str, str]:
    """The only status setter. Enforces the transition and stamps what it drags.

    Membership in STATUSES used to be the whole check, so a job could go from
    prospect straight to interviewing, and three illegal states were reachable
    through this path (spec 036). The permitted moves are derived in
    `harrier.tracker.transitions`, and what a move must clear comes from the
    same place, so a new status cannot gain a rule in one and not the other.

    Every move also appends its event, in the same transaction (spec 079),
    after the reconstructed history of a job that had none. Who made it and
    why is decided by `harrier.tracker.reasons.classify_move` from the row as
    it was, so a company's verdict is kept out of the candidate's decisions
    on every path that reaches here. `note` is free text for the event alone,
    for a move whose row has no field for it. The row is read under the
    write lock, so what the move is decided from is what it writes over.
    """
    if status not in STATUSES:
        raise UnknownStatusError(f"unknown status {status!r}; legal: {', '.join(STATUSES)}")
    _refuse_archived(conn, scope)
    with _write_lock(conn, scope, job_id):
        job = get_job(conn, scope, job_id)
        check_transition(job["status"], status)
        try:
            move = classify_move(
                job,
                status,
                reason_code=reason_code,
                reason_text=rejection_reason if status == "rejected" else None,
                actor=actor,
                engaged=company_engaged(job) or company_has_responded(conn, scope, job_id),
            )
        except ReasonError as error:
            raise TrackerError(str(error)) from error
        if note is not None:
            reason_text = note
        else:
            reason_text = (rejection_reason or "") if status == "rejected" else ""
        description_sha256 = _description_sha256(job["url"])
        # A job decided before spec 079 has no events. Its first live event used
        # to make it look backfilled, so `harrier events backfill` skipped it and
        # its earlier history was lost for good under the append-only trigger
        # (spec 079 amendment). Its reconstruction now comes first, in
        # the same transaction, so a partial history cannot exist.
        history = [] if _has_events(conn, scope, job_id) else _plan_backfill(job)

        rules = rules_for(scope.track.kind)
        updates: dict[str, str] = {"status": status}
        updates.update(fields_a_move_clears(job["status"], status))
        if status == "applied" and not rules.seeds_follow_up:
            # A kind with no follow-up cadence and no outreach records the
            # date it was submitted and the kind's next action, and seeds
            # nothing else (spec 093).
            updates["applied_date"] = applied_date or date.today().isoformat()
            updates["next_action"] = rules.next_action[status]
        elif status == "applied":
            applied = applied_date or date.today().isoformat()
            follow_up = (date.fromisoformat(applied) + timedelta(days=7)).isoformat()
            updates["applied_date"] = applied
            updates["last_contact"] = applied
            updates["next_action"] = f"follow up if no reply by {follow_up}"
            # Seed the outreach block, filling only blanks (old repo: command_applied).
            updates["outreach_status"] = job["outreach_status"].strip() or "needs_contacts"
            updates["next_outreach_action"] = job["next_outreach_action"].strip() or "find contacts"
            updates["contacts_found"] = job["contacts_found"].strip() or "0"
            updates["outreach_priority"] = job["outreach_priority"].strip() or "high"
        elif status == "rejected":
            updates["next_action"] = rules.next_action[status]
            if rejection_reason:
                updates["rejection_reason"] = rejection_reason
        else:
            updates["next_action"] = rules.next_action[status]

        assignments = ", ".join(f"{name} = ?" for name in updates)
        with conn.transaction():
            for event in history:
                _append_event(
                    conn,
                    job_id=job_id,
                    kind=event.kind,
                    actor=event.actor,
                    from_status=event.from_status,
                    to_status=event.to_status,
                    reason_code=event.code,
                    reason_text=event.text,
                    at=event.at,
                    backfilled=True,
                )
            conn.execute(
                f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ? AND track_id = ?",
                [*updates.values(), store_now(), job_id, scope.track.id],
            )
            # What the candidate was looking at when they decided: the score and
            # version from before this write, which a later rescore overwrites on
            # the row but never here.
            _append_event(
                conn,
                job_id=job_id,
                kind=move.kind,
                actor=move.actor,
                from_status=job["status"],
                to_status=status,
                reason_code=move.code,
                reason_text=reason_text,
                fit_score=job["fit_score"],
                scoring_version=job.get("scoring_version", ""),
                description_sha256=description_sha256,
            )
    return get_job(conn, scope, job_id)


def update_fields(
    conn: Connection, scope: Scope, job_id: int, fields: Mapping[str, str]
) -> dict[str, str]:
    """Update non-status columns, refusing writes that break a status invariant.

    Blocking the status column here was not enough. `applied_date` could be
    cleared independently, leaving `status=applied` with no date, which is one
    of the illegal states spec 036 exists to close. The invariant belongs to
    the row rather than to the verb that happened to write it, so it is
    checked on every path into the row and not only on the status move.
    """
    allowed = set(TRACKER_FIELDS) | set(NOTE_KEYS)
    allowed.discard("status")
    unknown = [name for name in fields if name not in allowed]
    if unknown:
        raise TrackerError(
            f"fields not updatable here: {', '.join(sorted(unknown))} "
            f"(status changes go through set_status)"
        )
    if not fields:
        return get_job(conn, scope, job_id)
    _refuse_archived(conn, scope)
    # Read under the write lock, so the invariants are checked against the
    # row this write lands on (spec 079 amendment).
    with _write_lock(conn, scope, job_id):
        current = get_job(conn, scope, job_id)
        # Only a breach this write introduces. Refusing every write to a row that
        # already breaks a rule would make rows written before these rules
        # unrepairable, and the spec is explicit that they are reported and left
        # alone rather than rewritten. `harrier check` is how they are found.
        before = set(all_breaches(current))
        after = all_breaches({**current, **{k: str(v) for k, v in fields.items()}})
        introduced = [breach for breach in after if breach not in before]
        if introduced:
            raise TrackerError(introduced[0])
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with conn.transaction():
            conn.execute(
                f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ? AND track_id = ?",
                [*[str(v) for v in fields.values()], store_now(), job_id, scope.track.id],
            )
    return get_job(conn, scope, job_id)


# --- moving a row between tracks (spec 138) ------------------------------------

# A move is between one industry track and one focused track. An academic row
# carries a deadline and no score, and its queue and labels differ.
MOVABLE_KINDS: frozenset[str] = frozenset({"industry", "focused"})


class MoveRefusedError(TrackerError):
    """A move the rules refuse: the same track, a pair that is not one
    industry and one focused track, an archived track, or a focused
    destination with no screening document (spec 138)."""


class MoveConflictError(TrackerError):
    """The row changed track, or went away, between the read and the write."""


@dataclass(frozen=True)
class _Rescored:
    score: int
    reasons: list[str]
    version: str
    gate: str


@dataclass(frozen=True)
class MoveResult:
    job: dict[str, str]
    previous: str
    current: str
    # Empty when the row was rescored; otherwise why it kept its score.
    not_rescored: str
    # The first destination gate the row fails, or empty.
    gate: str


NOT_RESCORED = "not rescored: no cached description"


def _rescore_for(conn: Connection, destination: Scope, row: Mapping[str, str]) -> _Rescored | None:
    """The destination kind's score for the row, from its cached description,
    and the first destination gate it fails. None when no description is
    cached. Imported here because the screening package imports the tracker."""
    from harrier.scoring.model import fit_score_for
    from harrier.screening.config import load_candidate_config
    from harrier.screening.descriptions import load_cached_description
    from harrier.screening.focused import failed_gate, focused_score, load_screening
    from harrier.screening.normalized import make_normalized_job
    from harrier.screening.rules import remote_region_allowed, title_allowed
    from harrier.userconfig import load_office_cities

    # First, so a bad value refuses every move, not only one whose gates are
    # reached (spec 171).
    office_cities = load_office_cities(conn)
    document = None
    if destination.track.kind == "focused":
        document = load_screening(conn, destination)
        if document is None:
            slug = destination.track.slug
            raise MoveRefusedError(
                f"track {slug} has no screening configuration; "
                f"harrier --track {slug} profile put screening --file PATH"
            )
    description = load_cached_description(row["url"]) if row["url"] else ""
    if not description:
        return None
    job = make_normalized_job(
        source=row["source"] or "manual",
        company=row["company"],
        title=row["title"],
        location=row["location"],
        url=row["url"],
        description=description,
    )
    candidate_cfg = load_candidate_config(conn)
    if document is not None:
        scored = focused_score(job, document)
        gate = failed_gate(job, document, candidate_cfg, office_cities) or ""
        reasons = [*scored.reasons, *([f"gate={gate}"] if gate else [])]
        return _Rescored(scored.score, reasons, scored.version, gate)
    fit = fit_score_for(job, candidate_cfg)
    if not title_allowed(job["title"], candidate_cfg):
        gate = "title"
    else:
        allowed, reason = remote_region_allowed(job, candidate_cfg, office_cities)
        gate = "" if allowed else reason
    return _Rescored(fit.score, list(fit.reasons), fit.version, gate)


def move_job(conn: Connection, scope: Scope, job_id: int, destination: Scope) -> MoveResult:
    """Move one row from the scope's track to `destination` (spec 138).

    The row keeps its status, dates, notes, outreach fields and events. It is
    rescored with the destination kind's scorer from its cached description,
    and one `decision` event records the move. The track change, the score
    and the event commit together or not at all. A destination gate the row
    fails does not stop the move: the operator chose it.
    """
    source = scope.track
    target = destination.track
    if target.id == source.id:
        raise MoveRefusedError(f"job {job_id} is already on track {source.slug}")
    if frozenset({source.kind, target.kind}) != MOVABLE_KINDS:
        raise MoveRefusedError(
            f"a move is between an industry and a focused track; "
            f"{source.slug} is {source.kind} and {target.slug} is {target.kind}"
        )
    for track_id in (source.id, target.id):
        try:
            refuse_archived_track(conn, track_id)
        except ArchivedTrackError as error:
            raise MoveRefusedError(str(error)) from error
    before = get_job(conn, scope, job_id)
    rescored = _rescore_for(conn, destination, before)
    previous = before.get("fit_score", "").strip() or "-"
    text = f"moved from {source.slug} to {target.slug}"
    if rescored is None:
        text = f"{text}; {NOT_RESCORED}"
        fields: dict[str, str] = {}
        current = previous
        score, version = before.get("fit_score", ""), before.get("scoring_version", "")
    else:
        if rescored.gate:
            text = f"{text}; failed gate: {rescored.gate}"
        fields = score_fields(rescored.score, rescored.reasons, rescored.version)
        current = str(rescored.score)
        score, version = current, rescored.version
    assignments = "".join(f", {name} = ?" for name in fields)
    with _write_lock(conn, scope, job_id):
        moved = conn.execute(
            f"UPDATE jobs SET track_id = ?{assignments}, updated_at = ? "
            "WHERE id = ? AND track_id = ?",
            [target.id, *fields.values(), store_now(), job_id, source.id],
        )
        if moved.rowcount != 1:
            # Raised inside the transaction, so nothing it wrote is kept.
            raise MoveConflictError(f"job {job_id} changed while moving; run it again")
        _append_event(
            conn,
            job_id=job_id,
            kind=DECISION,
            actor=CANDIDATE,
            from_status=before["status"],
            to_status=before["status"],
            reason_code=MOVED,
            reason_text=text,
            fit_score=score,
            scoring_version=version,
            description_sha256=_description_sha256(before["url"]),
        )
    return MoveResult(
        job=get_job(conn, destination, job_id),
        previous=previous,
        current=current,
        not_rescored="" if rescored is not None else NOT_RESCORED,
        gate=rescored.gate if rescored is not None else "",
    )


# --- decision history (spec 079) ----------------------------------------------


def _description_sha256(url: str) -> str:
    """The digest of the description cached for a URL, or empty when none is.

    It pins the text a decision was made on without copying it: the cache is
    keyed by URL and can be rewritten, and the event should still say which
    text was judged. Imported here rather than at module level because the
    screening package imports the tracker.
    """
    if not url:
        return ""
    from harrier.screening.descriptions import load_cached_description

    text = load_cached_description(url)
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""


def _append_event(
    conn: Connection,
    *,
    job_id: int,
    kind: str,
    actor: str,
    to_status: str,
    from_status: str = "",
    reason_code: str = "",
    reason_text: str = "",
    fit_score: str = "",
    scoring_version: str = "",
    description_sha256: str = "",
    at: str | None = None,
    backfilled: bool = False,
) -> None:
    """The only INSERT into `job_events`. Runs inside the caller's transaction,
    so the event and the change it records commit together or not at all.

    The log line carries ids and codes only: the reason text is the
    candidate's own words and the row's company and title identify them.
    """
    fields: dict[str, object] = {
        "job_id": job_id,
        "kind": kind,
        "actor": actor,
        "from_status": from_status,
        "to_status": to_status,
        "reason_code": reason_code,
        "reason_text": reason_text,
        "fit_score": fit_score,
        "scoring_version": scoring_version,
        "description_sha256": description_sha256,
        "backfilled": 1 if backfilled else 0,
    }
    if at is not None:
        fields["at"] = at
    placeholders = ", ".join("?" for _ in fields)
    conn.execute(
        f"INSERT INTO job_events ({', '.join(fields)}) VALUES ({placeholders})",
        list(fields.values()),
    )
    logger.debug("job event: job=%s kind=%s actor=%s code=%s", job_id, kind, actor, reason_code)


def _has_events(conn: Connection, scope: Scope, job_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM job_events AS e JOIN jobs AS j ON j.id = e.job_id "
        "WHERE e.job_id = ? AND j.track_id = ? LIMIT 1",
        (job_id, scope.track.id),
    ).fetchone()
    return row is not None


def list_events(conn: Connection, scope: Scope, job_id: int) -> list[dict[str, str]]:
    """A job's events in the order they were recorded, for a job of the
    scope's track. Another track's job is not found, with the same error a
    missing id raises (spec 092)."""
    get_job(conn, scope, job_id)
    rows = conn.execute(
        "SELECT e.* FROM job_events AS e JOIN jobs AS j ON j.id = e.job_id "
        "WHERE e.job_id = ? AND j.track_id = ? ORDER BY e.id",
        (job_id, scope.track.id),
    ).fetchall()
    return [_job_row_to_dict(row) for row in rows]


@dataclass(frozen=True)
class _PlannedEvent:
    at: str
    kind: str
    actor: str
    from_status: str
    to_status: str
    code: str = ""
    text: str = ""


_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _as_event_time(value: str) -> str:
    """A stored timestamp in the event's format. `store_now()` and the column
    defaults write `YYYY-MM-DD HH:MM:SS` in UTC; a bare date is taken as its
    midnight."""
    text = (value or "").strip()
    if _ISO_DATE.match(text):
        return f"{text}T00:00:00Z"
    if len(text) >= 19 and text[10] in " T":
        return f"{text[:10]}T{text[11:19]}Z"
    return ""


def _plan_backfill(job: Mapping[str, str]) -> list[_PlannedEvent]:
    """The events a row's current fields can still vouch for.

    Its arrival; its application, when dated; and how it reached its present
    status. Nothing the row cannot show is invented: no score at decision
    time, no description digest, and a decision time that is an upper bound
    where only `updated_at` survives.

    Arrival is `added_at` when that is an earlier day than `created_at`: rows
    imported from the old tracker were created on the day of the import, and
    `added_at` is when they actually arrived.
    """
    created = _as_event_time(job.get("created_at", ""))
    added = _as_event_time(job.get("added_at", ""))
    # By day, not by instant: `added_at` is a bare date, and on the day a row
    # really arrived `created_at` carries the time as well.
    start = added if added and (not created or added[:10] < created[:10]) else created
    actor = CANDIDATE if (job.get("manual_added") or "").strip() else SYSTEM
    planned = [_PlannedEvent(start, CREATED, actor, "", "prospect")]
    current = "prospect"
    at = start

    applied = _as_event_time(job.get("applied_date", ""))
    if applied:
        at = max(at, applied)
        planned.append(_PlannedEvent(at, DECISION, CANDIDATE, current, "applied"))
        current = "applied"

    status = job.get("status", "")
    last = max(at, _as_event_time(job.get("updated_at", "")) or at)
    if status == "rejected":
        reason = job.get("rejection_reason", "")
        move = classify_move(job, "rejected", reason_text=reason)
        planned.append(
            _PlannedEvent(last, move.kind, move.actor, current, "rejected", move.code, reason)
        )
    elif status == "interviewing":
        planned.append(
            _PlannedEvent(last, OUTCOME, COMPANY, current, "interviewing", INTERVIEW_INVITED)
        )
    elif status != current:
        planned.append(_PlannedEvent(last, DECISION, CANDIDATE, current, status))
    return planned


def backfill_events(
    conn: Connection, scope: Scope, *, dry_run: bool = False
) -> Counter[tuple[str, str, str]]:
    """Events for every job of the scope's track that has none, reconstructed
    and marked so. Per track, because the reconstruction rules are a kind's
    (spec 092).

    Idempotent: a job with any event is skipped, so a second run writes
    nothing. Returns the count per kind, actor and code, which `--dry-run`
    prints without writing.
    """
    # Selected under the write lock, so a live first move cannot write the
    # same history in between (spec 079 amendment). A dry run writes nothing.
    with nullcontext() if dry_run else _write_lock(conn, scope, None):
        rows = conn.execute(
            "SELECT * FROM jobs WHERE track_id = ? "
            "AND id NOT IN (SELECT job_id FROM job_events) ORDER BY id",
            (scope.track.id,),
        ).fetchall()
        plans = [(int(row["id"]), _plan_backfill(_job_row_to_dict(row))) for row in rows]
        counts: Counter[tuple[str, str, str]] = Counter(
            (event.kind, event.actor, event.code) for _, events in plans for event in events
        )
        if dry_run:
            return counts
        with conn.transaction():
            for job_id, events in plans:
                for event in events:
                    _append_event(
                        conn,
                        job_id=job_id,
                        kind=event.kind,
                        actor=event.actor,
                        from_status=event.from_status,
                        to_status=event.to_status,
                        reason_code=event.code,
                        reason_text=event.text,
                        at=event.at,
                        backfilled=True,
                    )
    return counts


# --- eligibility (spec 122) ----------------------------------------------------


class EligibilityError(TrackerError):
    """An assessment the write path refuses. The message is the operator's."""


class RejectedRowError(EligibilityError):
    """A rule assessment for a rejected row: a rejection is not revisited by
    rule, on any path (spec 122)."""


@dataclass(frozen=True)
class EligibilityAssessment:
    """One answer to: can this posting engage someone based in Türkiye, and how.

    `verdict` is geography only and `routes` engagement only (spec 122).
    `at` is when the row was written, empty until it is.
    """

    verdict: str
    routes: tuple[str, ...] = ()
    evidence_url: str = ""
    excerpt: str = ""
    field: str = ""
    matched: str = ""
    checked_at: str = ""
    origin: str = "rule"
    version: str = ""
    description_sha256: str = ""
    at: str = ""


@dataclass(frozen=True)
class EligibilityView:
    """What a row reads: its current assessment, and the rules' latest.

    The current one is the candidate's latest when there is one, and
    otherwise the rules' latest; None when the row has none, which reads as
    `unknown`. A later rule assessment never replaces a candidate one.
    """

    current: EligibilityAssessment | None
    latest_rule: EligibilityAssessment | None

    @property
    def disagrees(self) -> bool:
        """The rules' latest differs from the candidate's current verdict or
        routes. Nothing follows from it but this flag."""
        current, rule = self.current, self.latest_rule
        if current is None or rule is None or current.origin != "candidate":
            return False
        return (current.verdict, current.routes) != (rule.verdict, rule.routes)


_ISO_INSTANT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _check_assessment(assessment: EligibilityAssessment) -> None:
    """The refusals every writer of `job_eligibility` gets, in words."""
    if assessment.verdict not in ELIGIBILITY_VERDICTS:
        raise EligibilityError(
            f"unknown verdict {assessment.verdict!r}; legal: {', '.join(ELIGIBILITY_VERDICTS)}"
        )
    unknown_routes = [route for route in assessment.routes if route not in ELIGIBILITY_ROUTES]
    if unknown_routes:
        raise EligibilityError(
            f"unknown route {unknown_routes[0]!r}; legal: {', '.join(ELIGIBILITY_ROUTES)}"
        )
    if assessment.origin not in ELIGIBILITY_ORIGINS:
        raise EligibilityError(f"unknown origin {assessment.origin!r}")
    if assessment.field and assessment.field not in ELIGIBILITY_FIELDS:
        raise EligibilityError(
            f"unknown field {assessment.field!r}; legal: {', '.join(ELIGIBILITY_FIELDS)}"
        )
    if len(assessment.excerpt) > ELIGIBILITY_EXCERPT_LIMIT:
        raise EligibilityError(
            f"the excerpt is {len(assessment.excerpt)} characters; "
            f"at most {ELIGIBILITY_EXCERPT_LIMIT} are kept"
        )
    url = assessment.evidence_url
    if url and not re.match(r"^https?://\S+$", url):
        raise EligibilityError(f"the evidence URL must be an http or https URL, got {url!r}")
    if not _ISO_INSTANT.match(assessment.checked_at):
        raise EligibilityError(
            f"checked_at must be a UTC time like 2026-10-11T09:30:00Z, "
            f"got {assessment.checked_at!r}"
        )
    firm = assessment.verdict in ("confirmed", "excluded")
    if firm and assessment.origin == "candidate" and not (url and assessment.excerpt.strip()):
        raise EligibilityError(
            f"a {assessment.verdict} verdict needs its evidence: "
            "the URL it was read at and the words that decide it"
        )


def _insert_assessment(conn: Connection, job_id: int, assessment: EligibilityAssessment) -> None:
    """The only INSERT into `job_eligibility`, inside the caller's
    transaction. The log line carries ids and the verdict, never the
    excerpt or the matched phrases."""
    routes = "|".join(route for route in ELIGIBILITY_ROUTES if route in assessment.routes)
    conn.execute(
        "INSERT INTO job_eligibility (job_id, verdict, routes, evidence_url, excerpt, field, "
        "matched, checked_at, origin, version, description_sha256) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            job_id,
            assessment.verdict,
            routes,
            assessment.evidence_url,
            assessment.excerpt,
            assessment.field,
            assessment.matched,
            assessment.checked_at,
            assessment.origin,
            assessment.version,
            assessment.description_sha256,
        ),
    )
    logger.debug(
        "eligibility: job=%s origin=%s verdict=%s", job_id, assessment.origin, assessment.verdict
    )


def record_eligibility(
    conn: Connection, scope: Scope, job_id: int, assessment: EligibilityAssessment
) -> EligibilityView:
    """Append one assessment to a job of the scope's track (spec 122).

    Every assessment is kept; none is ever overwritten. A rule assessment
    is refused on a rejected row: a rejection is not revisited by rule.
    Returns what the row reads after the write.
    """
    _check_assessment(assessment)
    _refuse_archived(conn, scope)
    with _write_lock(conn, scope, job_id):
        job = get_job(conn, scope, job_id)
        if assessment.origin == "rule" and job["status"] == "rejected":
            raise RejectedRowError(
                f"job {job_id} is rejected; a rejected row is not assessed by rule"
            )
        with conn.transaction():
            _insert_assessment(conn, job_id, assessment)
    return eligibility_of(conn, scope, job_id)


def _assessment_from_row(row: Row) -> EligibilityAssessment:
    return EligibilityAssessment(
        verdict=str(row["verdict"]),
        routes=tuple(route for route in str(row["routes"]).split("|") if route),
        evidence_url=str(row["evidence_url"]),
        excerpt=str(row["excerpt"]),
        field=str(row["field"]),
        matched=str(row["matched"]),
        checked_at=str(row["checked_at"]),
        origin=str(row["origin"]),
        version=str(row["version"]),
        description_sha256=str(row["description_sha256"]),
        at=str(row["at"]),
    )


def eligibility_history(conn: Connection, scope: Scope, job_id: int) -> list[EligibilityAssessment]:
    """A job's assessments, newest first. Another track's job is not found,
    with the error a missing id raises (spec 092)."""
    get_job(conn, scope, job_id)
    rows = conn.execute(
        "SELECT e.* FROM job_eligibility AS e JOIN jobs AS j ON j.id = e.job_id "
        "WHERE e.job_id = ? AND j.track_id = ? ORDER BY e.id DESC",
        (job_id, scope.track.id),
    ).fetchall()
    return [_assessment_from_row(row) for row in rows]


def eligibility_views(conn: Connection, scope: Scope) -> dict[int, EligibilityView]:
    """Every assessed job of the scope's track, by id, in one read. A job
    with no assessment is absent and reads `EligibilityView(None, None)`."""
    rows = conn.execute(
        "SELECT e.* FROM job_eligibility AS e JOIN jobs AS j ON j.id = e.job_id "
        "WHERE j.track_id = ? ORDER BY e.id",
        (scope.track.id,),
    ).fetchall()
    candidate: dict[int, EligibilityAssessment] = {}
    rule: dict[int, EligibilityAssessment] = {}
    for row in rows:
        latest = candidate if row["origin"] == "candidate" else rule
        latest[int(row["job_id"])] = _assessment_from_row(row)
    return {
        job_id: EligibilityView(candidate.get(job_id) or rule.get(job_id), rule.get(job_id))
        for job_id in candidate.keys() | rule.keys()
    }


def eligibility_of(conn: Connection, scope: Scope, job_id: int) -> EligibilityView:
    history = eligibility_history(conn, scope, job_id)
    candidate = next((entry for entry in history if entry.origin == "candidate"), None)
    rule = next((entry for entry in history if entry.origin == "rule"), None)
    return EligibilityView(candidate or rule, rule)


def add_contact(conn: Connection, fields: Mapping[str, str]) -> int:
    values = [str(fields.get(name, "") or "") for name in CONTACT_FIELDS]
    placeholders = ", ".join("?" for _ in CONTACT_FIELDS)
    with conn.transaction():
        inserted = conn.execute(
            f"INSERT INTO contacts ({', '.join(CONTACT_FIELDS)}) VALUES ({placeholders}) "
            "RETURNING id",
            values,
        ).fetchone()
    row_id = int(inserted[0])
    # A contact is identity data the moment it exists, and this process may run
    # for days. Refreshing here rather than per log record keeps the database
    # off the logging path (spec 045, review of PR #49).
    refresh_installed(conn)
    return row_id


def list_contacts(conn: Connection) -> list[dict[str, str]]:
    rows = conn.execute("SELECT * FROM contacts ORDER BY id").fetchall()
    return [_job_row_to_dict(row) for row in rows]


def update_contact_fields(conn: Connection, contact_id: int, fields: Mapping[str, str]) -> None:
    """Update contact columns by id (spec 016). Unknown fields are an error."""
    unknown = [name for name in fields if name not in CONTACT_FIELDS]
    if unknown:
        raise TrackerError(f"unknown contact fields: {', '.join(sorted(unknown))}")
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with conn.transaction():
        conn.execute(
            f"UPDATE contacts SET {assignments} WHERE id = ?",
            [*[str(value) for value in fields.values()], contact_id],
        )
    # An edited name is identity data from the moment it is written, as a new
    # contact is (spec 045, amendment of 2026-10-13).
    refresh_installed(conn)


def delete_contact(conn: Connection, contact_id: int) -> bool:
    with conn.transaction():
        cursor = conn.execute("DELETE FROM contacts WHERE id = ?", (contact_id,))
    return cursor.rowcount > 0
