"""SocialClips 2.0 — YouTube channel discovery, metadata-first Shorts detection,
multi-signal catalog matching, concurrency locking, CLI, and internal sync API.

Safety defaults:
- Publication mode defaults to ``review_all``: newly discovered clips are saved
  as inactive (``active=False``, ``review_status='pending_review'``) with a
  ``suggested_video_id`` and ``match_confidence`` for human review.
- Concurrency lock uses an atomic lease row in ``social_sync_lock`` so overlapping
  scheduled cron jobs, admin clicks, and CLI runs never duplicate work.
- Deduplication is enforced by ``(platform='youtube', platform_id=<video_id>)``.
"""

from __future__ import annotations

import hmac
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import click
import requests as http_requests
from flask import Blueprint, jsonify, request
from flask.cli import AppGroup
from sqlalchemy.exc import IntegrityError

from .extensions import db
from .models import AllVideo, SocialSyncLock, SocialVideo

SYNC_JOB_NAME = "youtube_channel_sync"
DEFAULT_LOCK_TTL_MINUTES = 15
ALLOWED_PUBLISH_MODES = {"review_all", "auto_high_confidence"}
DEFAULT_AUTO_CONFIDENCE_THRESHOLD = 0.90

_STOP_WORDS = {
    "the", "a", "an", "and", "or", "of", "in", "on", "to", "for", "with", "at",
    "by", "from", "is", "are", "was", "were", "be", "this", "that", "it", "my",
    "your", "our", "edit", "edits", "fan", "fanedit", "official", "trailer",
    "teaser", "clip", "clips", "scene", "scenes", "compilation", "best", "funny",
    "movie", "movies", "series", "show", "tv", "film", "films", "video", "videos",
    "tiktok", "youtube", "short", "shorts", "fyp", "viral", "trending", "hd",
    "4k", "full", "episode", "season", "recap", "review", "explained", "ending",
    "part", "maxcinema", "watch", "download", "new", "top", "moment", "moments",
    "vs", "ft", "feat", "amv", "anime", "nollywood", "hollywood",
}

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


def parse_iso8601_duration(raw: str | None) -> int | None:
    """Parse an ISO-8601 YouTube duration (e.g. ``PT1M5S``, ``PT45S``) into seconds."""
    if not raw or not isinstance(raw, str):
        return None
    m = _ISO_DURATION_RE.match(raw.strip())
    if not m:
        return None
    if not any(m.groupdict().values()):
        return None
    days = int(m.group("days") or 0)
    hours = int(m.group("hours") or 0)
    minutes = int(m.group("minutes") or 0)
    seconds = int(m.group("seconds") or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def classify_youtube_short(
    title: str = "",
    description: str = "",
    tags: str = "",
    duration_seconds: int | None = None,
) -> bool:
    """Metadata-first Shorts classifier (never uses ``len(video_id) == 11``).

    A video is classified as a Short when:
    - Its duration from YouTube metadata is positive and <= 60 seconds, OR
    - Explicit ``#short`` / ``#shorts`` hashtag is present in title, tags, or description
      (unless duration is known to exceed 180 seconds).
    """
    if duration_seconds is not None:
        if duration_seconds <= 0:
            return False
        if duration_seconds <= 60:
            return True
        if duration_seconds > 180:
            return False

    combined = f"{title or ''} {description or ''} {tags or ''}".lower()
    if re.search(r"#shorts?\b", combined):
        return True
    tag_tokens = {t.strip().lower().lstrip("#") for t in (tags or "").split(",") if t.strip()}
    if "shorts" in tag_tokens or "youtubeshorts" in tag_tokens:
        return True
    return False


def build_youtube_url(video_id: str, is_short: bool = False) -> str:
    """Return canonical Shorts or standard watch URL based on verified classification."""
    if is_short:
        return f"https://www.youtube.com/shorts/{video_id}"
    return f"https://www.youtube.com/watch?v={video_id}"


def _normalize_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", text.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _meaningful_tokens(text: str | None) -> set[str]:
    norm = _normalize_text(text)
    if not norm:
        return set()
    return {tok for tok in norm.split() if len(tok) >= 2 and tok not in _STOP_WORDS}


def match_social_video_to_catalog(
    title: str,
    description: str = "",
    tags: str = "",
    catalog_videos: list[AllVideo] | None = None,
    limit: int = 3,
) -> list[tuple[AllVideo, float, str]]:
    """Score candidate AllVideo matches using multi-signal matching.

    Returns ``[(AllVideo, confidence_0_to_1, reason), ...]`` sorted descending.
    Ambiguous single-word titles (like ``Dark`` or ``Up``) have their confidence
    capped unless reinforced by year or explicit title context so they stay in
    manual review rather than falsely auto-linking.
    """
    title_norm = _normalize_text(title)
    desc_norm = _normalize_text(description)
    tags_norm = _normalize_text(tags)
    combined_norm = f"{title_norm} {tags_norm} {desc_norm}".strip()
    if not combined_norm:
        return []

    title_tokens = _meaningful_tokens(title)
    tags_tokens = _meaningful_tokens(tags)
    desc_tokens = _meaningful_tokens(description)
    all_clip_tokens = title_tokens | tags_tokens | desc_tokens

    if catalog_videos is None:
        catalog_videos = AllVideo.query.filter(AllVideo.active.is_(True)).all()

    scored: list[tuple[AllVideo, float, str]] = []
    for av in catalog_videos:
        av_norm = _normalize_text(av.name)
        if not av_norm or len(av_norm) < 2:
            continue

        av_words = av_norm.split()
        av_tokens = _meaningful_tokens(av.name) or set(av_words)
        is_single_word = len(av_words) == 1
        year_str = str(av.year_produced) if getattr(av, "year_produced", None) else ""
        has_year_match = bool(year_str and re.search(rf"\b{re.escape(year_str)}\b", combined_norm))

        score = 0.0
        reasons: list[str] = []

        # 1. Exact full-title match (after normalization)
        if title_norm == av_norm:
            score = 0.98
            reasons.append("exact_title")
        else:
            # 2. Whole-phrase boundary match in clip title
            phrase_re = re.compile(rf"(?:^|\s){re.escape(av_norm)}(?:\s|$)")
            if phrase_re.search(title_norm):
                score = max(score, 0.86 if not is_single_word else 0.58)
                reasons.append("title_phrase")

            # 3. Whole-phrase boundary match in tags or description
            if tags_norm and phrase_re.search(tags_norm):
                score = max(score, 0.80 if not is_single_word else 0.52)
                reasons.append("tag_phrase")
            elif desc_norm and phrase_re.search(desc_norm):
                score = max(score, 0.72 if not is_single_word else 0.45)
                reasons.append("desc_phrase")

            # 4. Token coverage overlap on multi-word titles
            if av_tokens and not is_single_word:
                title_overlap = len(av_tokens & (title_tokens | tags_tokens))
                coverage = title_overlap / len(av_tokens)
                if coverage >= 1.0:
                    score = max(score, 0.82)
                    reasons.append("all_tokens_in_title_or_tags")
                elif coverage >= 0.66 and title_overlap >= 2:
                    score = max(score, round(0.55 + 0.25 * coverage, 2))
                    reasons.append("partial_token_overlap")
                else:
                    any_overlap = len(av_tokens & all_clip_tokens)
                    if any_overlap >= 2:
                        any_cov = any_overlap / len(av_tokens)
                        if any_cov >= 0.75:
                            score = max(score, round(0.50 + 0.20 * any_cov, 2))
                            reasons.append("desc_token_overlap")

        if score <= 0.0:
            continue

        # Year reinforcement bonus
        if has_year_match:
            score = min(0.99, score + 0.12)
            reasons.append("year_match")

        # Ambiguity guard: single-word / very short titles without year confirmation
        if is_single_word and not has_year_match:
            if len(av_norm) <= 4:
                score = min(score, 0.55)
            else:
                score = min(score, 0.68)

        if score >= 0.45:
            scored.append((av, round(score, 3), "+".join(reasons) or "match"))

    scored.sort(key=lambda item: (item[1], len(item[0].name or "")), reverse=True)
    return scored[:limit]


def fetch_youtube_channel_rss(channel_id: str, timeout: int = 15) -> list[dict]:
    """Fetch recent uploads from a YouTube channel Atom RSS feed (zero API quota)."""
    resp = http_requests.get(
        "https://www.youtube.com/feeds/videos.xml",
        params={"channel_id": channel_id},
        headers={"User-Agent": "MaxCinemaSocialSync/2.0"},
        timeout=timeout,
    )
    resp.raise_for_status()

    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/",
    }
    root = ET.fromstring(resp.text)
    items: list[dict] = []
    for entry in root.findall("atom:entry", ns):
        vid_el = entry.find("yt:videoId", ns)
        if vid_el is None or not (vid_el.text or "").strip():
            continue
        vid_id = vid_el.text.strip()
        title_el = entry.find("atom:title", ns)
        pub_el = entry.find("atom:published", ns)
        media_group = entry.find("media:group", ns)
        desc_el = media_group.find("media:description", ns) if media_group is not None else None
        thumb_el = media_group.find("media:thumbnail", ns) if media_group is not None else None

        published_at = None
        if pub_el is not None and pub_el.text:
            try:
                published_at = datetime.fromisoformat(pub_el.text.strip().replace("Z", "+00:00")).replace(tzinfo=None)
            except Exception:
                published_at = None

        items.append({
            "video_id": vid_id,
            "title": (title_el.text or "").strip() if title_el is not None else "",
            "description": (desc_el.text or "").strip() if desc_el is not None else "",
            "thumbnail_url": (
                thumb_el.attrib.get("url")
                if thumb_el is not None and thumb_el.attrib.get("url")
                else f"https://img.youtube.com/vi/{vid_id}/hqdefault.jpg"
            ),
            "published_at": published_at,
            "tags": "",
            "duration_seconds": None,
        })
    return items


def fetch_youtube_video_details_batched(video_ids: list[str], api_key: str, timeout: int = 15) -> dict[str, dict]:
    """Fetch snippet + contentDetails from YouTube Data API v3 in compliant batches of 50."""
    if not video_ids or not api_key:
        return {}

    results: dict[str, dict] = {}
    unique_ids = list(dict.fromkeys([vid for vid in video_ids if vid]))
    for i in range(0, len(unique_ids), 50):
        batch = unique_ids[i : i + 50]
        try:
            resp = http_requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={
                    "part": "snippet,contentDetails",
                    "id": ",".join(batch),
                    "key": api_key,
                },
                timeout=timeout,
            )
            if resp.status_code != 200:
                continue
            data = resp.json() or {}
            for item in data.get("items", []):
                vid_id = item.get("id")
                if not vid_id:
                    continue
                snippet = item.get("snippet") or {}
                content_details = item.get("contentDetails") or {}
                tags_list = snippet.get("tags") or []
                thumbs = snippet.get("thumbnails") or {}
                thumb_url = (
                    (thumbs.get("high") or {}).get("url")
                    or (thumbs.get("medium") or {}).get("url")
                    or f"https://img.youtube.com/vi/{vid_id}/hqdefault.jpg"
                )
                results[vid_id] = {
                    "title": (snippet.get("title") or "").strip(),
                    "description": (snippet.get("description") or "").strip(),
                    "tags": ", ".join(tags_list) if tags_list else "",
                    "thumbnail_url": thumb_url,
                    "duration_seconds": parse_iso8601_duration(content_details.get("duration")),
                }
        except Exception:
            continue
    return results


def fetch_youtube_uploads_playlist(channel_id: str, api_key: str, max_pages: int = 20, timeout: int = 15) -> list[dict]:
    """Fetch full channel uploads via Data API v3 channels + playlistItems."""
    ch_resp = http_requests.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "contentDetails", "id": channel_id, "key": api_key},
        timeout=timeout,
    )
    ch_resp.raise_for_status()
    ch_data = ch_resp.json() or {}
    ch_items = ch_data.get("items") or []
    if not ch_items:
        raise ValueError(f"YouTube channel not found: {ch_data.get('error', {}).get('message', channel_id)}")

    uploads_playlist_id = ch_items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    discovered: list[dict] = []
    next_page_token = None
    pages = 0

    while pages < max_pages:
        params = {
            "part": "snippet,contentDetails",
            "playlistId": uploads_playlist_id,
            "maxResults": 50,
            "key": api_key,
        }
        if next_page_token:
            params["pageToken"] = next_page_token
        pl_resp = http_requests.get(
            "https://www.googleapis.com/youtube/v3/playlistItems",
            params=params,
            timeout=timeout,
        )
        pl_resp.raise_for_status()
        pl_data = pl_resp.json() or {}
        for item in pl_data.get("items") or []:
            vid_id = (item.get("contentDetails") or {}).get("videoId")
            if not vid_id:
                continue
            snippet = item.get("snippet") or {}
            pub_raw = snippet.get("publishedAt") or ""
            pub_date = None
            if pub_raw:
                try:
                    pub_date = datetime.fromisoformat(pub_raw.replace("Z", "+00:00")).replace(tzinfo=None)
                except Exception:
                    pub_date = None
            discovered.append({
                "video_id": vid_id,
                "title": (snippet.get("title") or "").strip(),
                "description": (snippet.get("description") or "").strip(),
                "thumbnail_url": f"https://img.youtube.com/vi/{vid_id}/hqdefault.jpg",
                "published_at": pub_date,
                "tags": "",
                "duration_seconds": None,
            })
        next_page_token = pl_data.get("nextPageToken")
        pages += 1
        if not next_page_token:
            break

    return discovered


def acquire_sync_lock(
    job: str = SYNC_JOB_NAME,
    actor: str = "system",
    ttl_minutes: int = DEFAULT_LOCK_TTL_MINUTES,
) -> bool:
    """Atomically claim the sync lease row. Returns False if another run holds an active lease."""
    now = datetime.utcnow()
    stale_before = now - timedelta(minutes=ttl_minutes)

    updated = (
        db.session.query(SocialSyncLock)
        .filter(
            SocialSyncLock.job == job,
            (
                (SocialSyncLock.status != "running")
                | (SocialSyncLock.started_at.is_(None))
                | (SocialSyncLock.started_at < stale_before)
            ),
        )
        .update(
            {
                SocialSyncLock.status: "running",
                SocialSyncLock.locked_by: (actor or "system")[:120],
                SocialSyncLock.started_at: now,
                SocialSyncLock.last_error: None,
            },
            synchronize_session=False,
        )
    )
    db.session.commit()
    if updated > 0:
        return True

    # Row might not exist yet — try inserting it atomically.
    exists = db.session.query(SocialSyncLock.job).filter_by(job=job).first()
    if exists:
        return False

    try:
        db.session.add(SocialSyncLock(
            job=job,
            status="running",
            locked_by=(actor or "system")[:120],
            started_at=now,
        ))
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def release_sync_lock(
    job: str = SYNC_JOB_NAME,
    status: str = "idle",
    summary: dict | None = None,
    error: str | None = None,
) -> None:
    """Release the sync lease row and record telemetry."""
    now = datetime.utcnow()
    row = SocialSyncLock.query.filter_by(job=job).first()
    if row:
        row.status = status
        row.finished_at = now
        row.last_error = (error or "")[:1000] if error else None
        if summary is not None:
            row.last_summary = summary
        db.session.commit()


def get_sync_status(job: str = SYNC_JOB_NAME) -> dict | None:
    """Return latest SocialSyncLock state for admin UI display."""
    try:
        row = SocialSyncLock.query.filter_by(job=job).first()
        if not row:
            return None
        return {
            "status": row.status,
            "locked_by": row.locked_by,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
            "last_error": row.last_error,
            "last_summary": row.last_summary or {},
        }
    except Exception:
        return None


def sync_youtube_channel(
    channel_id: str | None = None,
    api_key: str | None = None,
    publish_mode: str | None = None,
    full_backfill: bool = False,
    dry_run: bool = False,
    actor: str = "system",
) -> dict:
    """Discover new YouTube uploads, enrich metadata, match catalog, and queue for review.

    Defaults to ``publish_mode='review_all'`` so nothing auto-publishes without
    human approval unless explicitly overridden.
    """
    channel_id = (channel_id if channel_id is not None else os.environ.get("YOUTUBE_CHANNEL_ID", "")).strip()
    api_key = (api_key if api_key is not None else os.environ.get("YOUTUBE_API_KEY", "")).strip()
    mode = (publish_mode or os.environ.get("SOCIAL_SYNC_PUBLISH_MODE") or "review_all").strip().lower()
    if mode not in ALLOWED_PUBLISH_MODES:
        mode = "review_all"

    if not channel_id:
        return {
            "ok": False,
            "error": "YOUTUBE_CHANNEL_ID is not configured.",
            "mode": mode,
        }

    if not dry_run:
        if not acquire_sync_lock(actor=actor):
            return {
                "ok": False,
                "locked": True,
                "error": "A YouTube sync is already running. Please wait for it to finish.",
                "mode": mode,
            }

    try:
        # 1. Discover uploads (full backfill via API v3 if requested & key present; otherwise RSS first)
        source_used = "rss"
        if full_backfill and api_key:
            items = fetch_youtube_uploads_playlist(channel_id, api_key)
            source_used = "api_playlist"
        else:
            try:
                items = fetch_youtube_channel_rss(channel_id)
                source_used = "rss"
            except Exception:
                if api_key:
                    items = fetch_youtube_uploads_playlist(channel_id, api_key)
                    source_used = "api_playlist_fallback"
                else:
                    raise

        # Deduplicate discovered list by video_id preserving order
        seen_batch: set[str] = set()
        deduped_items: list[dict] = []
        for item in items:
            vid = (item.get("video_id") or "").strip()
            if vid and vid not in seen_batch:
                seen_batch.add(vid)
                deduped_items.append(item)

        # Find which IDs already exist in DB (1 query)
        all_vid_ids = [item["video_id"] for item in deduped_items]
        existing_ids: set[str] = set()
        if all_vid_ids:
            existing_rows = (
                db.session.query(SocialVideo.platform_id)
                .filter(
                    SocialVideo.platform == "youtube",
                    SocialVideo.platform_id.in_(all_vid_ids),
                )
                .all()
            )
            existing_ids = {row[0] for row in existing_rows}

        new_items = [item for item in deduped_items if item["video_id"] not in existing_ids]
        skipped = len(deduped_items) - len(new_items)

        # 2. Enrich new items in compliant batches of 50 if YOUTUBE_API_KEY is available
        details_map = (
            fetch_youtube_video_details_batched([it["video_id"] for it in new_items], api_key)
            if (new_items and api_key)
            else {}
        )

        # 3. Load active catalog once for matching
        catalog_videos = AllVideo.query.filter(AllVideo.active.is_(True)).all() if new_items else []

        imported = 0
        review_queued = 0
        auto_published = 0
        matched_suggestions = 0
        preview_items = []

        for item in new_items:
            vid_id = item["video_id"]
            det = details_map.get(vid_id) or {}
            title = (det.get("title") or item.get("title") or f"YouTube Video {vid_id}")[:200]
            description = det.get("description") or item.get("description") or ""
            tags = (det.get("tags") or item.get("tags") or "")[:500]
            thumbnail_url = (
                det.get("thumbnail_url")
                or item.get("thumbnail_url")
                or f"https://img.youtube.com/vi/{vid_id}/hqdefault.jpg"
            )
            duration_seconds = det.get("duration_seconds")
            is_short = classify_youtube_short(
                title=title,
                description=description,
                tags=tags,
                duration_seconds=duration_seconds,
            )
            video_url = build_youtube_url(vid_id, is_short=is_short)

            candidates = match_social_video_to_catalog(
                title=title,
                description=description,
                tags=tags,
                catalog_videos=catalog_videos,
                limit=2,
            )
            top_video = candidates[0][0] if candidates else None
            top_conf = candidates[0][1] if candidates else None
            second_conf = candidates[1][1] if len(candidates) > 1 else 0.0

            if top_video:
                matched_suggestions += 1

            # Determine publication state
            should_auto_publish = (
                mode == "auto_high_confidence"
                and top_video is not None
                and top_conf is not None
                and top_conf >= DEFAULT_AUTO_CONFIDENCE_THRESHOLD
                and (top_conf - second_conf) >= 0.15
            )

            if dry_run:
                preview_items.append({
                    "video_id": vid_id,
                    "title": title,
                    "is_short": is_short,
                    "suggested_video": top_video.name if top_video else None,
                    "confidence": top_conf,
                    "would_auto_publish": should_auto_publish,
                })
                imported += 1
                if should_auto_publish:
                    auto_published += 1
                else:
                    review_queued += 1
                continue

            sv = SocialVideo(
                platform="youtube",
                video_url=video_url,
                platform_id=vid_id,
                title=title,
                description=description,
                thumbnail_url=thumbnail_url,
                tags=tags,
                published_at=item.get("published_at"),
                is_short=is_short,
                duration_seconds=duration_seconds,
                suggested_video_id=top_video.id if top_video else None,
                match_confidence=top_conf,
                active=bool(should_auto_publish),
                review_status="approved" if should_auto_publish else "pending_review",
            )
            if should_auto_publish and top_video:
                sv.all_videos = [top_video]

            try:
                nested = db.session.begin_nested()
                db.session.add(sv)
                db.session.flush()
                imported += 1
                if should_auto_publish:
                    auto_published += 1
                else:
                    review_queued += 1
            except IntegrityError:
                nested.rollback()
                skipped += 1

        if not dry_run:
            db.session.commit()

        summary = {
            "ok": True,
            "mode": mode,
            "source": source_used,
            "dry_run": bool(dry_run),
            "discovered": len(deduped_items),
            "imported": imported,
            "skipped": skipped,
            "review_queued": review_queued,
            "auto_published": auto_published,
            "matched_suggestions": matched_suggestions,
            "channel_id": channel_id,
        }
        if dry_run:
            summary["preview"] = preview_items

        if not dry_run:
            release_sync_lock(status="idle", summary=summary)
        return summary
    except Exception as exc:
        db.session.rollback()
        if not dry_run:
            try:
                release_sync_lock(status="failed", error=str(exc))
            except Exception:
                db.session.rollback()
        return {
            "ok": False,
            "error": str(exc),
            "mode": mode,
        }


# ---------------------------------------------------------------------------
# Internal secret-authenticated API endpoint (for GitHub Actions / cron)
# ---------------------------------------------------------------------------
social_sync_api_bp = Blueprint("social_sync_api", __name__, url_prefix="/api/internal/social")


def _extract_sync_secret() -> str:
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("X-Sync-Secret") or "").strip()


@social_sync_api_bp.route("/sync-youtube", methods=["POST"])
def internal_sync_youtube():
    expected = (os.environ.get("SOCIAL_SYNC_SECRET") or "").strip()
    provided = _extract_sync_secret()
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        return jsonify({"ok": False, "error": "Unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    full_backfill = bool(payload.get("full_backfill", False))
    dry_run = bool(payload.get("dry_run", False))
    mode = payload.get("mode")

    result = sync_youtube_channel(
        publish_mode=mode,
        full_backfill=full_backfill,
        dry_run=dry_run,
        actor="api-cron",
    )
    if result.get("locked"):
        return jsonify(result), 409
    if not result.get("ok"):
        return jsonify(result), 400
    return jsonify(result), 200


# ---------------------------------------------------------------------------
# Flask CLI group: `flask social sync-youtube`
# ---------------------------------------------------------------------------
social_cli = AppGroup("social", help="SocialClips maintenance and YouTube sync commands.")


@social_cli.command("sync-youtube")
@click.option("--full", "full_backfill", is_flag=True, help="Backfill full channel uploads via Data API v3.")
@click.option("--dry-run", is_flag=True, help="Preview discovered clips and catalog suggestions without writing.")
@click.option(
    "--mode",
    type=click.Choice(["review_all", "auto_high_confidence"]),
    default=None,
    help="Publication mode (defaults to SOCIAL_SYNC_PUBLISH_MODE or review_all).",
)
def cli_sync_youtube(full_backfill: bool, dry_run: bool, mode: str | None):
    """Sync latest videos from the configured YouTube channel."""
    result = sync_youtube_channel(
        publish_mode=mode,
        full_backfill=full_backfill,
        dry_run=dry_run,
        actor="cli",
    )
    if not result.get("ok"):
        raise click.ClickException(result.get("error") or "YouTube sync failed.")
    click.echo(
        f"YouTube sync complete ({result['mode']}, source={result['source']}): "
        f"discovered={result['discovered']}, imported={result['imported']}, "
        f"review_queued={result['review_queued']}, auto_published={result['auto_published']}, "
        f"skipped={result['skipped']}, suggestions={result['matched_suggestions']}."
    )
