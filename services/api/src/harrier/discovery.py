"""The discovery orchestrator (spec 011 port of run-job-imports.py and the
old run_source_import glue).

One run over all sources in priority order; screening, tracker writes, seen
state, per-source and aggregate summaries, and exactly one Telegram message.
Sources fetch; screening decides; the tracker's single write path persists.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from harrier.connection import Connection
from harrier.demo import is_demo_mode, resolve_config_path
from harrier.filestore import save_json
from harrier.notify import build_telegram_message, send_telegram_message
from harrier.outreach.contacts import normalize
from harrier.outreach.posters import contact_url_keys, profile_url, stage_poster
from harrier.runoutcome import DISCOVERY_JOB, classify_run, record_success
from harrier.screening import (
    build_tracker_indexes,
    dedupe_normalized_jobs,
    screen_jobs,
)
from harrier.screening.config import load_candidate_config
from harrier.screening.descriptions import cache_job_descriptions
from harrier.screening.linkedin import extract_publisher_contact
from harrier.screening.normalized import NormalizedJob
from harrier.screening.pipeline import FocusedGates
from harrier.screening.seen import load_seen, save_seen
from harrier.sources import fetch_many, scrub_secrets
from harrier.sources.apify_linkedin import (
    DEFAULT_COUNT as APIFY_DEFAULT_COUNT,
)
from harrier.sources.apify_linkedin import (
    fetch_apify_linkedin_jobs,
)
from harrier.sources.ashby import fetch_ashby_jobs
from harrier.sources.batch_exports import load_wellfound_exports, load_wttj_exports
from harrier.sources.feeds import DUPLICATE, UNROUTED
from harrier.sources.greenhouse import fetch_greenhouse_jobs
from harrier.sources.lever import fetch_lever_jobs
from harrier.sources.remoteok import fetch_remoteok_jobs
from harrier.tracker import DuplicateJobError, add_job
from harrier.tracker.store import all_tracks_dedupe_rows
from harrier.tracks import Scope
from harrier.userconfig import (
    load_ats_feeds,
    load_confirmed_only,
    load_discovery_settings,
    load_hold_companies,
    load_office_cities,
    load_search_urls,
)

logger = logging.getLogger(__name__)

SOURCE_ORDER = (
    "greenhouse",
    "ashby",
    "lever",
    "remoteok",
    "apify_linkedin",
    "wellfound",
    "wttj",
)
ProgressFn = Callable[[str, str], None]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


INCOMING = "incoming"


# The most a single scheduled run may ask a paid actor for. An unbounded
# count is unbounded spend, and the value reaching this point may have come
# from an HTTP request rather than from the operator (spec 035).
APIFY_MAX_COUNT = 500


def scheduled_apify_count(config_path: Path | None = None, conn: Connection | None = None) -> int:
    """The scheduled-run Apify count, from the store or config/discovery.json.

    Resolves the old repo's three-way discrepancy between 50, 150, and 200
    (docs/parity-matrix.md, section 8). The scheduled default is 50 because
    the old `scripts/run-all-intake.sh` passed `--apify-count 50`, with a
    comment calling it a per-search ceiling rather than a typical haul. 150
    stays the CLI default for a manual run.

    The numbers are values from the old repository's own scripts, not
    measurements of anyone's search, so they are design rationale rather than
    the observation class ADR-008 excludes. The phrase this replaced said
    what production "actually ran", which reads as an operational claim about
    a live install and is the reason it was queried on review (PR #39).

    Precedence is store, then file, then default, pinned by
    tests/test_discovery.py (test_scheduled_run_uses_configured_count for
    the store, test_scheduled_count_falls_back_to_the_file for the file,
    test_scheduled_count_defaults_when_nothing_is_configured for neither).
    config_path still overrides everything, for a caller that means one
    specific file."""
    if config_path is not None:
        settings = _settings_file(resolve_config_path(config_path))
    else:
        settings = load_discovery_settings(conn)
    raw = settings.get("apify_scheduled_count")
    if not isinstance(raw, int) or isinstance(raw, bool):
        return APIFY_DEFAULT_COUNT
    # Clamped where it is read, not only where it is written (spec 035).
    # This value is stored, so a count written before the validation existed,
    # or written directly into the database, is still executed by the next
    # scheduled run. Validating the write alone leaves that path open.
    return max(1, min(raw, APIFY_MAX_COUNT))


def _settings_file(path: Path) -> dict[str, object]:
    try:
        parsed: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return cast("dict[str, object]", parsed) if isinstance(parsed, dict) else {}


def apify_allowed_now(now: datetime | None = None) -> bool:
    """Scheduled policy: Apify runs on weekday mornings only (cost gate)."""
    current = now if now is not None else datetime.now()
    return current.hour < 12 and current.isoweekday() <= 5


@dataclass
class DiscoveryOptions:
    dry_run: bool = False
    notify: bool = True
    only_sources: frozenset[str] = frozenset()
    apify_count: int = APIFY_DEFAULT_COUNT
    dataset_files: list[str] = field(default_factory=list[str])
    wellfound_files: list[str] = field(default_factory=list[str])
    wttj_files: list[str] = field(default_factory=list[str])
    scheduled: bool = False
    now: datetime | None = None
    shadow: bool = False
    """Dual-run mode (spec 022): dry-run semantics plus no paid source.

    --dry-run alone still starts a billed Apify run and then discards the
    result, which is inherited from the old orchestrator. That is tolerable
    for a one-off preview and not for the cutover's dual-run period, which
    runs discovery on a schedule for a week.
    """

    def __post_init__(self) -> None:
        if self.shadow:
            self.dry_run = True


def _source_enabled(name: str, only_sources: frozenset[str]) -> bool:
    return not only_sources or name in only_sources


def _run_source(
    conn: Connection,
    scope: Scope,
    source_name: str,
    jobs: list[NormalizedJob],
    fetched_count: int,
    *,
    dry_run: bool,
    extra: dict[str, object],
    confirmed_only: bool,
    office_cities: Collection[str],
    focused: SharedRun | None = None,
    after_add: Callable[[dict[str, str]], None] | None = None,
) -> dict[str, object]:
    """The old run_source_import, against the new store: screen, persist,
    save seen state, write the per-source summary. Dry runs mutate nothing.

    `focused` makes the run shared (spec 139): each new row goes to the
    track it was placed in, with the other track's verdict. `after_add` sees
    each row once it is stored, and never on a dry run (spec 150)."""
    candidate_cfg = load_candidate_config(conn)
    hold_companies = load_hold_companies(conn)
    # Dedupe sees every track: url and external_key are unique across the
    # whole file, so a posting stored elsewhere is a duplicate here (spec 092).
    indexes = build_tracker_indexes(all_tracks_dedupe_rows(conn))
    source_seen = load_seen(source_name)
    normalized_jobs = dedupe_normalized_jobs(jobs)

    result = screen_jobs(
        normalized_jobs,
        candidate_cfg=candidate_cfg,
        hold_companies=hold_companies,
        indexes=indexes,
        source_seen=source_seen,
        cache_descriptions=not dry_run,
        focused=focused.gates if focused is not None else None,
        confirmed_only=confirmed_only,
        office_cities=office_cities,
    )

    persisted = 0
    if not dry_run:
        for row, eligibility, placement in zip(
            result.new_tracker_rows, result.new_eligibility, result.placements, strict=True
        ):
            target = focused.scope if focused is not None and placement.kind == "focused" else scope
            try:
                add_job(
                    conn, row, scope=target, eligibility=eligibility, other_verdict=placement.other
                )
                persisted += 1
            except DuplicateJobError:
                # The screen already deduped; a race with a concurrent add is
                # the only path here. Count it as a tracker duplicate.
                result.skipped_tracker_duplicate += 1
                continue
            if after_add is not None:
                after_add(row)
        save_seen(source_name, source_seen)

    summary: dict[str, object] = {
        "generated_at": _now_iso(),
        "dry_run": dry_run,
        "source": source_name,
        "fetched_count": fetched_count,
        "normalized_count": len(normalized_jobs),
        "source_duplicates": max(0, fetched_count - len(normalized_jobs)),
        "rejected_counts": result.rejected_counts,
        "new_prospects": len(result.new_tracker_rows) if dry_run else persisted,
        "tracker_duplicates": result.skipped_tracker_duplicate,
        "skipped_seen": result.skipped_seen,
        "skipped_hold": result.skipped_hold,
        "skipped_rejected": result.skipped_rejected,
        # LinkedIn jobs that passed with no page verdict: the fail-open hole,
        # sized per run (spec 055).
        "linkedin_unverified": result.linkedin_unverified,
        "items": result.latest_items,
    }
    summary.update(extra)
    if not dry_run:
        save_json(f"{INCOMING}/{source_name}_latest.json", summary, atomic=False)
    return summary


class PosterStaging:
    """Stages the poster of each Apify LinkedIn job the run adds (spec 150).

    The actor returns the person who posted a job when LinkedIn shows one.
    Each becomes a pending candidate on its job, as the guest backfill
    stages one; nothing here writes a contact. A failure skips that poster
    and never the run: the job is already stored.
    """

    def __init__(self, conn: Connection, jobs: list[NormalizedJob]) -> None:
        self._conn = conn
        # Read from the jobs screening's own dedupe keeps (by external id,
        # then URL), so a row's poster is the payload of the job that made
        # it, never a dropped repeat's (reviews of PR #381).
        self._items: dict[str, object] = {}
        for job in dedupe_normalized_jobs(jobs):
            url = job["url"].strip()
            if url:
                self._items.setdefault(url, job["raw_payload"])
        self._contact_keys: set[str] | None = None
        self.staged = 0

    def __call__(self, row: dict[str, str]) -> None:
        item = self._items.get((row.get("url") or "").strip())
        if not isinstance(item, dict):
            return
        poster = extract_publisher_contact(cast("dict[str, Any]", item))
        name = poster.get("name", "")
        url = profile_url(poster.get("linkedin_url", ""))
        if not name and not url:
            return
        try:
            if self._contact_keys is None:
                self._contact_keys = contact_url_keys(self._conn)
            if url and normalize(url) in self._contact_keys:
                return
            staged = stage_poster(
                row.get("company", ""),
                row.get("title", ""),
                row.get("url", ""),
                {"name": name, "linkedin_url": url, "title": poster.get("title", "")},
                source="apify_linkedin",
                raw_query="apify_discovery",
            )
        except Exception as error:
            # The class only: the message can carry the poster or the job.
            logger.warning("apify poster not staged: %s", type(error).__name__)
            return
        if staged:
            self.staged += 1


@dataclass(frozen=True)
class SharedRun:
    """The focused track a shared discovery run places postings in (spec 139)."""

    scope: Scope
    gates: FocusedGates


def shared_run(conn: Connection, scope: Scope) -> SharedRun | None:
    """The run's focused track when the industry track has one that is
    unarchived and configured, else None (spec 139). A focused track with no
    screening document is warned about once, and the run goes on as an
    industry run: a run never stops on this."""
    from harrier.screening.focused import load_screening
    from harrier.tracks import list_tracks

    if scope.track.kind != "industry":
        return None
    for track in list_tracks(conn):
        if track.kind != "focused" or track.archived:
            continue
        focused_scope = Scope(track=track)
        document = load_screening(conn, focused_scope)
        if document is None:
            logger.warning(
                "focused track %s has no screening configuration, so this run places "
                "every posting in the industry track; harrier --track %s profile put "
                "screening --file PATH",
                track.slug,
                track.slug,
            )
            return None
        return SharedRun(
            scope=focused_scope,
            gates=FocusedGates(
                document=document,
                industry_track_id=scope.track.id,
                focused_track_id=track.id,
            ),
        )
    return None


def run_discovery(
    conn: Connection,
    scope: Scope,
    options: DiscoveryOptions,
    progress: ProgressFn | None = None,
) -> dict[str, object]:
    def report(source: str, stage: str) -> None:
        if progress is not None:
            progress(source, stage)

    focused = shared_run(conn, scope)
    # Read once and before any fetch, so a setting that cannot be read stops
    # the run before a paid source is asked for anything (spec 169).
    confirmed_only = load_confirmed_only(conn)
    office_cities = load_office_cities(conn)

    summaries: list[dict[str, object]] = []
    skipped_sources: list[dict[str, object]] = []
    feeds = load_ats_feeds(conn)

    ats_fetchers: dict[str, Callable[[str], list[NormalizedJob]]] = {
        "greenhouse": fetch_greenhouse_jobs,
        "ashby": fetch_ashby_jobs,
        "lever": fetch_lever_jobs,
    }
    # An entry the router could not place used to be dropped in silence: no
    # error, no jobs, forever. For a watchlist edited by hand that is the most
    # likely real failure in the system, so it is named once per run and the
    # rest of discovery carries on (spec 041).
    unrouted = feeds.get(UNROUTED, [])
    if unrouted:
        logger.warning(
            "%d watchlist entr%s match no importer and were skipped: %s",
            len(unrouted),
            "y" if len(unrouted) == 1 else "ies",
            ", ".join(unrouted),
        )
        summaries.append(
            {
                "source": "unrouted",
                "fetched_count": 0,
                "new_prospects": 0,
                "errors": [f"no importer handles {url}" for url in unrouted],
            }
        )

    # An entry naming a board already listed is fetched once, under its
    # first spelling. Only a file watchlist can hold one: a stored list is
    # collapsed when it is saved and when it is read (spec 124). It is not a
    # source and not a failure, so it is recorded beside the source
    # summaries, never among them: an unsupported host is a fault, a skipped
    # repeat is not, and a summary with errors reads as a failed source in
    # the Telegram line (data-integrity review of PR #270).
    duplicates = feeds.get(DUPLICATE, [])
    if duplicates:
        logger.warning(
            "%d watchlist entr%s name a board already listed and were skipped: %s",
            len(duplicates),
            "y" if len(duplicates) == 1 else "ies",
            ", ".join(duplicates),
        )

    for source_name, fetcher in ats_fetchers.items():
        if not _source_enabled(source_name, options.only_sources):
            continue
        board_urls = feeds[source_name]
        if not board_urls:
            continue
        report(source_name, "fetching")
        jobs, board_errors = fetch_many(board_urls, fetcher, source_name)
        summaries.append(
            _run_source(
                conn,
                scope,
                source_name,
                jobs,
                len(jobs),
                dry_run=options.dry_run,
                focused=focused,
                confirmed_only=confirmed_only,
                office_cities=office_cities,
                extra={"board_urls": board_urls, "board_errors": board_errors},
            )
        )
        report(source_name, "done")

    if _source_enabled("remoteok", options.only_sources):
        report("remoteok", "fetching")
        try:
            remoteok_jobs = fetch_remoteok_jobs()
        except Exception as exc:
            logger.warning("RemoteOK import failed: %s", scrub_secrets(str(exc)))
            summaries.append(
                {
                    "source": "remoteok",
                    "fetched_count": 0,
                    "new_prospects": 0,
                    "errors": [scrub_secrets(str(exc))],
                }
            )
        else:
            summaries.append(
                _run_source(
                    conn,
                    scope,
                    "remoteok",
                    remoteok_jobs,
                    len(remoteok_jobs),
                    dry_run=options.dry_run,
                    focused=focused,
                    confirmed_only=confirmed_only,
                    office_cities=office_cities,
                    extra={},
                )
            )
        report("remoteok", "done")

    # What the actor was actually given, as opposed to what the caller
    # requested. On a scheduled run the count comes from the stored discovery
    # settings, so the two can differ, and the summary reported the one that
    # had no effect (spec 033). None means the actor was never reached: the
    # source was skipped, or the fetch failed before it ran, and in that case
    # the source summary carries the error instead.
    apify_count_used: int | None = None

    paid_allowed = not is_demo_mode() and not options.shadow
    if _source_enabled("apify_linkedin", options.only_sources) and paid_allowed:
        # Apify is the one paid source and reaches the network outside the
        # fixture seam. The demo skips it rather than reporting a missing
        # token as an error a stranger would read as a broken clone, and a
        # shadow run skips it because it must be repeatable for free.
        apify_gate_open = not options.scheduled or apify_allowed_now(options.now)
        if apify_gate_open:
            count = scheduled_apify_count(conn=conn) if options.scheduled else options.apify_count
            report("apify_linkedin", "fetching")
            try:
                apify_jobs = fetch_apify_linkedin_jobs(
                    dataset_files=options.dataset_files,
                    count=count,
                    search_urls=load_search_urls(conn),
                )
            except Exception as exc:
                logger.warning("Apify LinkedIn import failed: %s", scrub_secrets(str(exc)))
                summaries.append(
                    {
                        "source": "apify_linkedin",
                        "fetched_count": 0,
                        "new_prospects": 0,
                        "errors": [scrub_secrets(str(exc))],
                    }
                )
            else:
                apify_count_used = count
                if not options.dry_run:
                    cached = cache_job_descriptions(apify_jobs)
                    if cached:
                        logger.info("description cache populated: %d items", cached)
                posters = PosterStaging(conn, apify_jobs)
                summaries.append(
                    _run_source(
                        conn,
                        scope,
                        "apify_linkedin",
                        apify_jobs,
                        len(apify_jobs),
                        dry_run=options.dry_run,
                        focused=focused,
                        confirmed_only=confirmed_only,
                        office_cities=office_cities,
                        extra={"count": count, "dataset_files": options.dataset_files},
                        after_add=posters,
                    )
                )
                if not options.dry_run:
                    # A count only: a poster's name, title and link are
                    # contact identity and stay out of the log (spec 150).
                    logger.info("apify posters staged: %d", posters.staged)
            report("apify_linkedin", "done")
        else:
            # Recorded, not just logged. A paid source silently not running is
            # the case that motivated spec 029, and a skip that exists only in
            # a discarded log line is indistinguishable from a crash.
            skipped_sources.append(
                {
                    "source": "apify_linkedin",
                    "reason": "scheduled policy allows Apify on weekday mornings only",
                }
            )
            logger.warning("Apify skipped by scheduled policy (weekday mornings only)")

    if _source_enabled("wellfound", options.only_sources) and options.wellfound_files:
        report("wellfound", "fetching")
        wellfound_jobs = load_wellfound_exports(options.wellfound_files)
        summaries.append(
            _run_source(
                conn,
                scope,
                "wellfound",
                wellfound_jobs,
                len(wellfound_jobs),
                dry_run=options.dry_run,
                focused=focused,
                confirmed_only=confirmed_only,
                office_cities=office_cities,
                extra={"input_files": options.wellfound_files},
            )
        )
        report("wellfound", "done")

    if _source_enabled("wttj", options.only_sources) and options.wttj_files:
        report("wttj", "fetching")
        wttj_jobs = load_wttj_exports(options.wttj_files)
        summaries.append(
            _run_source(
                conn,
                scope,
                "wttj",
                wttj_jobs,
                len(wttj_jobs),
                dry_run=options.dry_run,
                focused=focused,
                confirmed_only=confirmed_only,
                office_cities=office_cities,
                extra={"input_files": options.wttj_files},
            )
        )
        report("wttj", "done")

    totals: Counter[str] = Counter()
    all_items: list[dict[str, object]] = []
    rejected_counts: Counter[str] = Counter()
    for summary in summaries:
        for key in (
            "fetched_count",
            "normalized_count",
            "new_prospects",
            "tracker_duplicates",
            "source_duplicates",
        ):
            totals[key] += int(str(summary.get(key, 0) or 0))
        items = summary.get("items")
        if isinstance(items, list):
            all_items.extend(cast_items(cast("list[object]", items)))
        raw_rejects = summary.get("rejected_counts")
        if isinstance(raw_rejects, dict):
            for key, value in cast("dict[str, object]", raw_rejects).items():
                rejected_counts[str(key)] += int(str(value))

    aggregate: dict[str, object] = {
        "generated_at": _now_iso(),
        "dry_run": options.dry_run,
        "sources_run": [str(summary.get("source", "")) for summary in summaries],
        "fetched_count": totals["fetched_count"],
        "normalized_count": totals["normalized_count"],
        "source_duplicates": totals["source_duplicates"],
        "tracker_duplicates": totals["tracker_duplicates"],
        "new_prospects": totals["new_prospects"],
        "rejected_counts": dict(rejected_counts),
        # The count the actor was given, not the one the caller asked for.
        # A scheduled run takes its count from the stored discovery settings,
        # which can differ from the caller's value and after spec 035 also
        # differs whenever an out-of-range value is clamped. They can also
        # coincide, and then both fields agree. A number in a summary that
        # does not describe the run it summarises is the same defect as a
        # score field nobody updated (spec 033). Proved by
        # `tests/test_discovery.py::test_the_summary_reports_the_count_the_actor_was_given`
        # and `::test_a_run_without_apify_claims_no_count`.
        "apify_count": apify_count_used,
        "apify_count_requested": options.apify_count,
        # Which sources did not run, so a quiet summary is distinguishable
        # from a complete one (spec 029).
        "skipped_sources": skipped_sources,
        "source_summaries": summaries,
        # Watchlist entries skipped as naming a board already listed (spec 124).
        "duplicate_feeds": duplicates,
    }
    outcome = classify_run(aggregate)
    aggregate["outcome"] = {
        "attempted": list(outcome.attempted),
        "failed": list(outcome.failed),
        "skipped": list(outcome.skipped),
        "ok": not outcome.total_failure,
        "summary": outcome.describe(),
    }

    # Dry runs have zero side effects: no writes and no notifications
    # (spec 011; stated change from the old accidental independence).
    #
    # Sent whether or not anything was found (spec 029). Gating on
    # new_prospects meant the run that found nothing was the run that said
    # nothing, and that is the shape both a quiet week and a total outage
    # take. Silence is now the only thing that means the job did not run.
    if options.notify and not options.dry_run:
        # send_telegram_message declines in demo mode, so no branch here.
        send_telegram_message(build_telegram_message(all_items, outcome=outcome))
    if not options.dry_run:
        if not outcome.total_failure:
            record_success(conn, DISCOVERY_JOB)
        save_json(f"{INCOMING}/job_imports_run.json", aggregate, atomic=False)

    return aggregate


def cast_items(items: list[object]) -> list[dict[str, object]]:
    return [cast("dict[str, object]", item) for item in items if isinstance(item, dict)]
