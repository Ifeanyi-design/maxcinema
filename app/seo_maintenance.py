"""One-shot SEO maintenance jobs.

The TMDB importer only fills missing metadata when an admin re-imports a
series. Many catalogue rows were created before that logic existed, so this
module backfills the gaps (episode synopsis, still image, cast, runtime, air
date) using the ``tmdb_id`` already stored on ``all_video``.

It is intentionally CLI-only; nothing runs it on application startup::

    flask seo tmdb-backfill --dry-run
    flask seo tmdb-backfill

A row in ``seo_backfill_state`` (created by an Alembic migration) makes the
job idempotent across invocations and dyno restarts.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

import click
from flask import current_app
from sqlalchemy import and_, inspect as sa_inspect, or_

from .extensions import db
from .models import AllVideo, SeoBackfillState

_JOB_NAME = "tmdb_missing_metadata"
_STATE_TABLE = "seo_backfill_state"
_GENERIC_EPISODE_NAME = re.compile(r"^episode\s+\d+$", re.IGNORECASE)
_MAX_PROPOSALS = 100
_MAX_MISSING_SAMPLE = 20


def _claim_job() -> bool:
    """Atomically claim the job. Exactly one worker wins the race."""
    if not sa_inspect(db.engine).has_table(_STATE_TABLE):
        raise RuntimeError(
            f"{_STATE_TABLE} is missing; run `flask db upgrade` before the backfill."
        )
    now = datetime.utcnow()
    try:
        db.session.add(
            SeoBackfillState(job=_JOB_NAME, status="running", started_at=now)
        )
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()

    # Retry failures automatically, and take over a run interrupted by a
    # dyno restart so a half-finished backfill resumes.
    stale_cutoff = now - timedelta(hours=6)
    updated = (
        SeoBackfillState.query
        .filter(SeoBackfillState.job == _JOB_NAME)
        .filter(or_(
            SeoBackfillState.status == "failed",
            and_(
                SeoBackfillState.status == "running",
                SeoBackfillState.started_at < stale_cutoff,
            ),
        ))
        .update(
            {
                SeoBackfillState.status: "running",
                SeoBackfillState.started_at: now,
                SeoBackfillState.finished_at: None,
                SeoBackfillState.details: None,
            },
            synchronize_session=False,
        )
    )
    db.session.commit()
    return updated == 1


def _reset_job() -> None:
    SeoBackfillState.query.filter_by(job=_JOB_NAME).delete()
    db.session.commit()


def _finish_job(status: str, details: dict) -> None:
    SeoBackfillState.query.filter_by(job=_JOB_NAME).update(
        {
            SeoBackfillState.status: status,
            SeoBackfillState.finished_at: datetime.utcnow(),
            SeoBackfillState.details: json.dumps(details, default=str),
        },
        synchronize_session=False,
    )
    db.session.commit()


def _episode_needs_metadata(episode) -> bool:
    name = (getattr(episode, "name", None) or "").strip()
    return bool(
        not (getattr(episode, "description", None) or "").strip()
        or not (getattr(episode, "thumb_720p", None) or "").strip()
        or not (getattr(episode, "cast", None) or "").strip()
        or not (getattr(episode, "length", None) or "").strip()
        or (getattr(episode, "length", "") == "0 min")
        or not getattr(episode, "released_date", None)
        or not name
        or _GENERIC_EPISODE_NAME.match(name)
    )


def _fill_missing(target, field: str, value, changed: list[str]) -> None:
    """Set a field only when it is empty; hand-written copy is never replaced."""
    if isinstance(value, str):
        value = value.strip()
    if not value:
        return
    current = getattr(target, field, None)
    if field == "name":
        current_text = (current or "").strip()
        if current_text and not _GENERIC_EPISODE_NAME.match(current_text):
            return
        generic = f"episode {getattr(target, 'episode_number', '')}".casefold()
        if value.casefold() == generic:
            return
    elif isinstance(current, str):
        if current.strip() and current != "0 min":
            return
    elif current not in (None, ""):
        return

    setattr(target, field, value)
    changed.append(field)


def _apply_tmdb_season(importer, season, tmdb_season, today) -> dict:
    """Fill only empty fields and report exactly what changed."""
    changes = {"season": [], "episodes": []}
    season_overview = (importer._val(tmdb_season, "overview") or "").strip()
    season_cast = importer._get_cast(tmdb_season)

    _fill_missing(season, "description", season_overview, changes["season"])
    _fill_missing(season, "cast", season_cast, changes["season"])
    poster = importer._val(tmdb_season, "poster_path")
    if poster and not (getattr(season, "image", None) or "").strip():
        season.image = f"https://image.tmdb.org/t/p/w500{poster}"
        changes["season"].append("image")
    _fill_missing(
        season,
        "release_date",
        importer._get_date(importer._val(tmdb_season, "air_date")),
        changes["season"],
    )

    tmdb_episodes = {}
    for item in getattr(tmdb_season, "episodes", []) or []:
        number = importer._val(item, "episode_number")
        if number is None:
            continue
        try:
            tmdb_episodes[int(number)] = item
        except (TypeError, ValueError):
            continue

    for episode in list(season.episodes):
        tmdb_episode = tmdb_episodes.get(episode.episode_number)
        if not tmdb_episode:
            continue
        fields: list[str] = []
        _fill_missing(
            episode, "description",
            importer._val(tmdb_episode, "overview"), fields,
        )
        _fill_missing(
            episode, "name",
            importer._val(tmdb_episode, "name"), fields,
        )
        _fill_missing(
            episode, "length",
            importer._get_runtime(importer._val(tmdb_episode, "runtime", 0)), fields,
        )
        air_date = importer._get_date(importer._val(tmdb_episode, "air_date"))
        _fill_missing(episode, "released_date", air_date, fields)
        still = importer._val(tmdb_episode, "still_path")
        if still and not (getattr(episode, "thumb_720p", None) or "").strip():
            episode.thumb_720p = f"https://image.tmdb.org/t/p/w500{still}"
            fields.append("thumb_720p")
        _fill_missing(episode, "cast", season_cast, fields)
        if getattr(episode, "coming_soon", False) and air_date and air_date <= today:
            episode.coming_soon = False
            fields.append("coming_soon")
        if fields:
            changes["episodes"].append(
                {
                    "id": episode.id,
                    "episode_number": episode.episode_number,
                    "fields": fields,
                }
            )
    return changes


def run_tmdb_backfill(
    force: bool = False,
    series_limit: int | None = None,
    dry_run: bool = False,
) -> dict:
    """Backfill missing episode/season metadata from TMDB.

    ``force`` clears the completion marker so the job can run again.
    ``series_limit`` is useful for a cautious first run on a large catalogue.
    ``dry_run`` reports what would change, then rolls every change back.
    """
    from .utils import ContentImporter, tmdb

    logger = current_app.logger if current_app else None

    def log(level, message, *args):
        if logger:
            getattr(logger, level)(message, *args)

    if not getattr(tmdb, "api_key", ""):
        log("warning", "TMDB backfill skipped: TMDB_API_KEY is not set.")
        return {"ok": False, "reason": "missing_api_key"}

    if not dry_run:
        if not sa_inspect(db.engine).has_table(_STATE_TABLE):
            log("warning", "TMDB backfill skipped: run `flask db upgrade` first.")
            return {
                "ok": False,
                "reason": "missing_state_table",
                "message": f"{_STATE_TABLE} does not exist; apply migrations.",
            }
        if force:
            _reset_job()
        if not _claim_job():
            log("info", "TMDB backfill already finished or running; skipping.")
            return {"ok": True, "reason": "already_done_or_running"}

    stats = {
        "series_eligible": 0,
        "series_scanned": 0,
        "series_without_tmdb_id": 0,
        "series_descriptions_filled": 0,
        "seasons_eligible": 0,
        "seasons_fetched": 0,
        "season_fields_filled": 0,
        "episodes_eligible": 0,
        "episodes_updated": 0,
        "episode_fields_filled": 0,
        "errors": 0,
    }
    proposals: list[dict] = []
    missing_sample: list[dict] = []

    try:
        importer = ContentImporter()
        if not importer._tmdb_id_available():
            stats["error"] = "all_video.tmdb_id column is missing"
            if not dry_run:
                _finish_job("failed", stats)
            log("warning", "TMDB backfill requires the all_video.tmdb_id column; run migrations first.")
            return {"ok": False, "reason": "missing_tmdb_id_column"}

        missing_query = (
            AllVideo.query
            .filter(AllVideo.type == "series")
            .filter(AllVideo.active.is_(True))
            .filter(AllVideo.tmdb_id.is_(None))
            .order_by(AllVideo.id.asc())
        )
        stats["series_without_tmdb_id"] = missing_query.count()
        missing_sample = [
            {"id": video.id, "name": video.name}
            for video in missing_query.limit(_MAX_MISSING_SAMPLE).all()
        ]

        query = (
            AllVideo.query
            .filter(AllVideo.type == "series")
            .filter(AllVideo.active.is_(True))
            .filter(AllVideo.tmdb_id.isnot(None))
            .order_by(AllVideo.id.asc())
        )
        stats["series_eligible"] = query.count()
        if series_limit:
            query = query.limit(int(series_limit))

        today = importer._today_lagos()
        for video in query.all():
            stats["series_scanned"] += 1
            if not video.series:
                continue
            try:
                if not (video.description or "").strip():
                    details = importer.tv_api.details(video.tmdb_id)
                    overview = (importer._val(details, "overview") or "").strip()
                    if overview:
                        video.description = overview
                        stats["series_descriptions_filled"] += 1
                        if len(proposals) < _MAX_PROPOSALS:
                            proposals.append(
                                {
                                    "series_id": video.id,
                                    "series": video.name,
                                    "target": "series",
                                    "fields": ["description"],
                                }
                            )
                        if not dry_run:
                            db.session.commit()

                for season in list(video.series.seasons):
                    episodes = list(season.episodes)
                    needs_work = (
                        not (season.description or "").strip()
                        or not (season.image or "").strip()
                        or any(_episode_needs_metadata(episode) for episode in episodes)
                    )
                    if not needs_work:
                        continue

                    stats["seasons_eligible"] += 1
                    stats["episodes_eligible"] += sum(
                        1 for episode in episodes if _episode_needs_metadata(episode)
                    )
                    tmdb_season = importer.season_api.details(
                        video.tmdb_id,
                        season.season_number,
                        append_to_response="credits",
                    )
                    changes = _apply_tmdb_season(importer, season, tmdb_season, today)
                    stats["seasons_fetched"] += 1
                    stats["season_fields_filled"] += len(changes["season"])
                    stats["episodes_updated"] += len(changes["episodes"])
                    stats["episode_fields_filled"] += sum(
                        len(item["fields"]) for item in changes["episodes"]
                    )

                    if len(proposals) < _MAX_PROPOSALS and changes["season"]:
                        proposals.append(
                            {
                                "series_id": video.id,
                                "series": video.name,
                                "season": season.season_number,
                                "target": "season",
                                "fields": changes["season"],
                            }
                        )
                    for item in changes["episodes"]:
                        if len(proposals) >= _MAX_PROPOSALS:
                            break
                        proposals.append(
                            {
                                "series_id": video.id,
                                "series": video.name,
                                "season": season.season_number,
                                "episode": item["episode_number"],
                                "episode_id": item["id"],
                                "target": "episode",
                                "fields": item["fields"],
                            }
                        )

                    if dry_run:
                        db.session.rollback()
                    else:
                        db.session.commit()
                    time.sleep(0.15)
            except Exception as exc:  # one bad series must not stop the job
                db.session.rollback()
                stats["errors"] += 1
                log("warning", "TMDB backfill failed for series %s (%s): %s", video.id, video.name, exc)

        if dry_run:
            db.session.rollback()
        else:
            # Successful series may already have been committed. The backfill
            # only fills empty fields, so retrying after a partial failure is
            # safe and lets transient TMDB/API errors recover on the next run.
            final_status = "failed" if stats["errors"] else "done"
            _finish_job(final_status, stats)
        log("info", "TMDB backfill complete (dry_run=%s): %s", dry_run, stats)
        return {
            "ok": stats["errors"] == 0,
            "dry_run": dry_run,
            "stats": stats,
            "proposed_changes": proposals,
            "missing_tmdb_ids": {
                "count": stats["series_without_tmdb_id"],
                "sample": missing_sample,
            },
        }
    except Exception as exc:
        db.session.rollback()
        if not dry_run:
            _finish_job("failed", {**stats, "error": str(exc)})
        log("exception", "TMDB backfill crashed")
        return {"ok": False, "reason": "crashed", "error": str(exc), "stats": stats}


@click.group("seo")
def seo_cli():
    """SEO maintenance commands."""


@seo_cli.command("tmdb-backfill")
@click.option("--force", is_flag=True, help="Run again even if the job already completed.")
@click.option("--limit", type=int, default=None, help="Only scan the first N series.")
@click.option("--dry-run", is_flag=True, help="Report proposed changes without saving them.")
def tmdb_backfill_command(force, limit, dry_run):
    result = run_tmdb_backfill(force=force, series_limit=limit, dry_run=dry_run)
    click.echo(json.dumps(result, indent=2, default=str))
