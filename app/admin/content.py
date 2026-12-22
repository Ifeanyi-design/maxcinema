import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

from flask import render_template, redirect, url_for, request, flash
from flask_login import login_required

from . import admin_bp
from ..models import AllVideo, db, Trailer, MovieRequest, User, Series, Season, Episode, StorageServer
from ..indexnow import submit_for_video, submit_for_episode, urls_for_video, submit_indexnow_urls
from ..utils import ContentImporter
from .helpers import admin_required


def _extract_watch_code(text: str) -> str | None:
    m = re.search(r"/watch/([^/?#\s]+)", text)
    return m.group(1).strip() if m else None


def _extract_telegram_payload(text: str) -> str | None:
    """Extract the ?start= payload from a Telegram bot deep link.

    e.g. https://t.me/MaxStreamV2_Bot?start=Z2V0LTE5... -> Z2V0LTE5...
    """
    m = re.search(r"t\.me/[^/?#\s]+\?start=([^/?#&\s]+)", text)
    return m.group(1).strip() if m else None


def _normalize_bulk_link(raw_link: str) -> str:
    link = (raw_link or "").strip()
    if not link:
        return ""
    # If it's a full URL, try to extract the episode code from /watch/<code>
    code = _extract_watch_code(link)
    if code:
        return code
    # Telegram bot deep link: keep only the ?start= payload (the file hash).
    payload = _extract_telegram_payload(link)
    if payload:
        return payload
    # Fallback: if the user pasted just the code (no /watch/ segment), keep it.
    return link


def normalize_bulk_links(links_text: str) -> list:
    """Split pasted text into individual episode codes/links.

    Handles normal newline-separated input, \\r\\n / lone \\r line endings,
    and the edge case where the paste collapses into a single line but still
    contains multiple /watch/<code> URLs or Telegram deep links jammed together.
    """
    text = (links_text or "").strip()
    if not text:
        return []

    lines = [l.strip() for l in re.split(r"[\r\n]+", text) if l.strip()]

    if len(lines) <= 1:
        codes = re.findall(r"(?:t\.me/[^/?#\s]+\?start=|/watch/)([^/?#&\s]+)", text)
        if len(codes) > 1:
            return [c.strip() for c in codes]

    return [_normalize_bulk_link(line) for line in lines]


def apply_bulk_link_to_episode(episode: Episode, link: str, storage_server_id: int) -> None:
    """Make an imported primary download link available on one episode.

    A download code does not change the release date. Keep a future episode
    marked Coming Soon until the release date has arrived.
    """
    normalized_link = (link or "").strip()
    if not normalized_link:
        return

    episode.download_link = normalized_link
    episode.storage_server_id = storage_server_id
    release_date = getattr(episode, "released_date", None)
    today_lagos = (datetime.utcnow() + timedelta(hours=1)).date()
    episode.coming_soon = bool(release_date and release_date > today_lagos)


def _extract_tmdb_id(text: str) -> tuple:
    """Pull a TMDB id (and media type, when detectable) out of whatever was pasted.

    Admins copy the whole URL as often as the bare number, so accept both:
      60735
      https://www.themoviedb.org/tv/60735-the-flash
      https://www.themoviedb.org/movie/550-fight-club
    Returns (id_string_or_None, media_type_or_None).
    """
    raw = (text or "").strip()
    if not raw:
        return None, None

    if raw.isdigit():
        return raw, None

    match = re.search(r"themoviedb\.org/(tv|movie)/(\d+)", raw)
    if match:
        return match.group(2), "series" if match.group(1) == "tv" else "movie"

    # Last resort: the first standalone number in the string.
    match = re.search(r"(?<!\d)(\d{1,9})(?!\d)", raw)
    if match:
        return match.group(1), None

    return None, None


@admin_bp.route('/api/tmdb-search')
@login_required
@admin_required
def admin_tmdb_search():
    """Live TMDB title search for the admin Import Content screen."""
    import os
    import requests as http_requests

    q = (request.args.get('q') or '').strip()
    media_type = (request.args.get('type') or 'multi').strip().lower()
    if media_type not in {'movie', 'series', 'tv', 'multi'}:
        media_type = 'multi'
    if len(q) < 2:
        return {"ok": True, "results": []}

    api_key = (os.environ.get('TMDB_API_KEY') or '').strip()
    if not api_key:
        return {"ok": False, "error": "TMDB_API_KEY is not configured on the server.", "results": []}, 503

    endpoint = {
        'movie': 'search/movie',
        'series': 'search/tv',
        'tv': 'search/tv',
        'multi': 'search/multi',
    }[media_type]

    try:
        resp = http_requests.get(
            f"https://api.themoviedb.org/3/{endpoint}",
            params={"api_key": api_key, "query": q, "language": "en-US", "page": 1},
            timeout=10,
        )
        if resp.status_code != 200:
            return {"ok": False, "error": f"TMDB returned HTTP {resp.status_code}.", "results": []}, 502
        data = resp.json() or {}
    except Exception as exc:
        return {"ok": False, "error": f"TMDB search failed: {type(exc).__name__}", "results": []}, 502

    raw_items = data.get("results") or []
    candidate_ids = []
    parsed = []
    for item in raw_items:
        kind = item.get("media_type") if endpoint == "search/multi" else ("series" if media_type in ("series", "tv") else "movie")
        if kind == "tv":
            kind = "series"
        if kind not in ("movie", "series"):
            continue
        tid = item.get("id")
        if not tid:
            continue
        title = (item.get("title") or item.get("name") or "").strip()
        release = (item.get("release_date") or item.get("first_air_date") or "").strip()
        year = release[:4] if len(release) >= 4 else ""
        poster = f"https://image.tmdb.org/t/p/w185{item['poster_path']}" if item.get("poster_path") else ""
        candidate_ids.append(int(tid))
        parsed.append({
            "tmdb_id": int(tid),
            "type": kind,
            "title": title,
            "year": year,
            "overview": (item.get("overview") or "")[:180],
            "poster": poster,
            "rating": round(float(item.get("vote_average") or 0), 1),
        })
        if len(parsed) >= 12:
            break

    existing_by_tmdb = {}
    if candidate_ids:
        for av in AllVideo.query.filter(AllVideo.tmdb_id.in_(candidate_ids)).all():
            existing_by_tmdb[(av.tmdb_id, av.type)] = av

    for entry in parsed:
        existing = existing_by_tmdb.get((entry["tmdb_id"], entry["type"]))
        if existing:
            entry["in_library"] = True
            entry["library_id"] = existing.id
            entry["library_url"] = (
                url_for("admin.view_series_specific", prev="series", name=existing.slug, id=existing.id)
                if existing.type == "series"
                else url_for("admin.edit_video", prev="movie", video_id=existing.id)
            )
        else:
            entry["in_library"] = False
            entry["library_id"] = None
            entry["library_url"] = None

    return {"ok": True, "results": parsed}


@admin_bp.route('/api/videos/search')
@login_required
@admin_required
def admin_videos_search():
    """Lightweight AJAX search for linking AllVideo records in admin pickers."""
    q = (request.args.get('q') or '').strip()
    limit = min(max(request.args.get('limit', 20, type=int), 1), 50)
    query = AllVideo.query
    if q:
        query = query.filter(AllVideo.name.ilike(f"%{q}%"))
    rows = query.order_by(AllVideo.created_at.desc()).limit(limit).all()
    return {
        "ok": True,
        "results": [
            {
                "id": av.id,
                "name": av.name,
                "type": av.type,
                "year": av.year_produced,
                "slug": av.slug,
                "active": bool(av.active),
            }
            for av in rows
        ],
    }


@admin_bp.route('/import-tmdb', methods=['GET', 'POST'])
@login_required
@admin_required
def import_tmdb():
    if request.method == 'POST':
        try:
            importer = ContentImporter()
            tmdb_id_raw = request.form.get('tmdb_id', '').strip()
            media_type = request.form.get('type', 'movie').strip()
            season_input = request.form.get('seasons', '').strip() or None
            episode_input = request.form.get('episodes', '').strip() or None
            publish_mode = (request.form.get('publish_mode') or 'live').strip().lower()
            is_active = publish_mode != 'draft'

            if not tmdb_id_raw:
                flash("Please enter a TMDB ID.", "error")
                return redirect(url_for('admin.import_tmdb'))

            tmdb_id, detected_type = _extract_tmdb_id(tmdb_id_raw)
            if not tmdb_id:
                flash(
                    f"Could not find a TMDB ID in {tmdb_id_raw!r}. "
                    "Paste the number (e.g. 66732) or the full themoviedb.org link.",
                    "error",
                )
                return redirect(url_for('admin.import_tmdb'))

            if detected_type and detected_type != media_type:
                flash(
                    f"That link points at a {detected_type}, but the "
                    f"{media_type} form was submitted. Use the matching form.",
                    "error",
                )
                return redirect(url_for('admin.import_tmdb'))

            if media_type == 'movie':
                result = importer.import_movie(int(tmdb_id), active=is_active)
            else:
                result = importer.import_series(int(tmdb_id), season_input, episode_input, active=is_active)

            status = getattr(result, "status", None)
            if status in ("success", "warning", "error"):
                flash(str(result), status)
            else:
                text = str(result)
                flash(text, "error" if text.startswith("Error") else "success")

            imported_id = getattr(result, "video_id", None)
            if imported_id:
                return redirect(url_for('admin.import_tmdb', imported_id=imported_id))
        except Exception as e:
            db.session.rollback()
            flash(f"Import failed: {str(e)}", "error")

        return redirect(url_for('admin.import_tmdb'))

    prefill_q = (request.args.get('q') or '').strip()
    imported_video = None
    imported_id = request.args.get('imported_id', type=int)
    if imported_id:
        imported_video = AllVideo.query.get(imported_id)

    return render_template('admin/import.html', prefill_q=prefill_q, imported_video=imported_video)


@admin_bp.route('/series/<int:series_id>/season/<int:season_num>/bulk-links', methods=['GET', 'POST'])
@login_required
@admin_required
def bulk_link_season(series_id, season_num):
    series_obj = Series.query.get_or_404(series_id)
    season = Season.query.filter_by(series_id=series_obj.id, season_number=season_num).first_or_404()

    if request.method == 'POST':
        links_text = (request.form.get('link_list') or '').strip()
        links = [link for link in normalize_bulk_links(links_text) if link]

        # 'scratch'  -> overwrite starting from episode 1, ignoring existing links
        # 'continue' -> only fill episodes that don't already have a link, in order
        mode = (request.form.get('mode') or 'scratch').strip()

        # Which storage server these pasted links belong to (replaces the old
        # unused "distribute_telegram" checkbox with an explicit server pick).
        storage_server_id_raw = (request.form.get('storage_server_id') or '').strip()
        storage_server = None
        if storage_server_id_raw:
            try:
                storage_server = StorageServer.query.filter_by(
                    id=int(storage_server_id_raw), active=True
                ).first()
            except ValueError:
                storage_server = None

        if not storage_server:
            flash("Please select a valid, active storage server for these links.", "error")
            return redirect(url_for('admin.bulk_link_season', series_id=series_id, season_num=season_num))

        episodes = Episode.query.filter_by(season_id=season.id).order_by(Episode.episode_number).all()

        if not episodes:
            flash("No episodes found in this season.", "error")
            return redirect(url_for('admin.bulk_link_season', series_id=series_id, season_num=season_num))

        if mode == 'continue':
            target_episodes = [ep for ep in episodes if not (ep.download_link or '').strip()]
        else:
            target_episodes = episodes

        if not target_episodes:
            flash("Every episode in this season already has a link — nothing to continue.", "warning")
            return redirect(url_for('admin.bulk_link_season', series_id=series_id, season_num=season_num))

        updated = 0
        for i, episode in enumerate(target_episodes):
            if i < len(links):
                apply_bulk_link_to_episode(episode, links[i], storage_server.id)
                updated += 1

        db.session.commit()

        leftover_links = len(links) - updated
        remaining_unlinked = len(target_episodes) - updated
        mode_label = "continuing from unlinked episodes" if mode == 'continue' else "from scratch"

        msg = f"Updated {updated} episode(s) with download links on {storage_server.name} ({mode_label})."
        if leftover_links > 0:
            msg += f" {leftover_links} pasted link(s) were unused — more links than target episodes."
        if remaining_unlinked > 0:
            msg += f" {remaining_unlinked} target episode(s) still have no link — fewer links than episodes."

        flash(msg, "success" if leftover_links == 0 and remaining_unlinked == 0 else "warning")
        return redirect(url_for('admin.view_episodes', prev='serie', name=series_obj.all_video.slug, ns=season_num, season_id=season.id))

    episodes = Episode.query.filter_by(season_id=season.id).order_by(Episode.episode_number).all()
    storage_servers = StorageServer.query.filter_by(active=True).order_by(StorageServer.name).all()
    return render_template(
        'admin/bulk_links.html',
        series=series_obj,
        season=season,
        episodes=episodes,
        storage_servers=storage_servers,
    )


@admin_bp.route('/incomplete-content')
@login_required
@admin_required
def view_incomplete_content():
    from sqlalchemy import func
    from sqlalchemy.orm import joinedload

    movies = (
        AllVideo.query
        .filter(
            AllVideo.active.is_(True),
            AllVideo.type == 'movie',
            func.length(func.trim(func.coalesce(AllVideo.download_link, ''))) == 0,
            func.length(func.trim(func.coalesce(AllVideo.dub_download_link, ''))) == 0,
            func.length(func.trim(func.coalesce(AllVideo.backup_link, ''))) == 0,
        )
        .order_by(AllVideo.created_at.desc())
        .all()
    )

    episodes = (
        Episode.query
        .options(
            joinedload(Episode.season)
            .joinedload(Season.series)
            .joinedload(Series.all_video)
        )
        .filter(
            func.length(func.trim(func.coalesce(Episode.download_link, ''))) == 0,
            func.length(func.trim(func.coalesce(Episode.dub_download_link, ''))) == 0,
            func.length(func.trim(func.coalesce(Episode.backup_link, ''))) == 0,
        )
        .order_by(Episode.id.desc())
        .all()
    )

    groups_map = {}
    for ep in episodes:
        season = getattr(ep, "season", None)
        series_obj = getattr(season, "series", None) if season else None
        all_video = getattr(series_obj, "all_video", None) if series_obj else None
        if not (season and series_obj and all_video):
            continue
        key = (all_video.id, season.id)
        if key not in groups_map:
            groups_map[key] = {
                "all_video_id": all_video.id,
                "series_model_id": series_obj.id,
                "series_name": all_video.name,
                "series_slug": all_video.slug,
                "season_id": season.id,
                "season_number": season.season_number,
                "episodes": [],
            }
        groups_map[key]["episodes"].append(ep)

    grouped_episodes = list(groups_map.values())
    for grp in grouped_episodes:
        grp["episodes"].sort(key=lambda e: (e.episode_number or 0, e.id or 0))
    grouped_episodes.sort(key=lambda g: (g["series_name"] or "", g["season_number"] or 0))

    return render_template(
        'admin/incomplete_content.html',
        movies=movies,
        episodes=episodes,
        grouped_episodes=grouped_episodes,
    )


@admin_bp.route('/incomplete-series')
@login_required
@admin_required
def view_incomplete_series():
    from sqlalchemy.orm import joinedload

    q = request.args.get('q', '').strip()
    sort = request.args.get('sort', 'updated').strip()
    direction = request.args.get('dir', 'desc').strip()

    all_series = (
        AllVideo.query
        .options(
            joinedload(AllVideo.series)
            .joinedload(Series.seasons)
            .joinedload(Season.episodes)
        )
        .filter_by(type='series', active=True)
        .all()
    )
    incomplete = []
    for s in all_series:
        if s.series and s.series.current_season_incomplete:
            current_season = None
            for season in s.series.seasons:
                if not season.completed:
                    current_season = season
                    break
            if current_season:
                incomplete.append({
                    'title': s.name,
                    'slug': s.slug,
                    'season_number': current_season.season_number,
                    'season_eps_count': len(current_season.episodes),
                    'season_num_episodes_field': current_season.num_episodes if hasattr(current_season, 'num_episodes') else None,
                    'updated_at': s.updated_at,
                    'series_id': s.id,
                    'season_id': current_season.id,
                })

    if sort == 'name':
        incomplete.sort(key=lambda x: x['title'] or '', reverse=(direction == 'desc'))
    elif sort == 'season':
        incomplete.sort(key=lambda x: x['season_number'], reverse=(direction == 'desc'))
    elif sort == 'eps':
        incomplete.sort(key=lambda x: x['season_eps_count'], reverse=(direction == 'desc'))
    else:
        incomplete.sort(key=lambda x: x['updated_at'] or '', reverse=(direction == 'desc'))

    if q:
        incomplete = [i for i in incomplete if q.lower() in (i['title'] or '').lower()]

    return render_template('admin/incomplete_series.html', incomplete=incomplete, q=q, sort=sort, direction=direction)


@admin_bp.route('/season/<int:season_id>/set-completed', methods=['POST'])
@login_required
@admin_required
def set_season_completed(season_id):
    season = Season.query.get_or_404(season_id)
    season.completed = True
    db.session.commit()
    flash(f"Season {season.season_number} marked as completed.", "success")
    return redirect(url_for('admin.view_episodes', prev='serie', name=season.series.all_video.slug, ns=season.season_number, season_id=season.id))


@admin_bp.route('/season/<int:season_id>/set-incomplete', methods=['POST'])
@login_required
@admin_required
def set_season_incomplete(season_id):
    season = Season.query.get_or_404(season_id)
    season.completed = False
    db.session.commit()
    flash(f"Season {season.season_number} marked as incomplete.", "success")
    return redirect(url_for('admin.view_episodes', prev='serie', name=season.series.all_video.slug, ns=season.season_number, season_id=season.id))


@admin_bp.route('/search')
@login_required
@admin_required
def search():
    q = request.args.get('q', '').strip()
    movies = []
    series = []
    trailers = []
    users = []
    if q:
        results = AllVideo.query.filter(AllVideo.name.ilike(f'%{q}%')).all()
        for v in results:
            if v.type == 'movie':
                movies.append(v)
            elif v.type == 'series':
                series.append(v)
        trailers = Trailer.query.filter(Trailer.name.ilike(f'%{q}%')).all()
        users = User.query.filter(User.username.ilike(f'%{q}%')).all()

    return render_template('admin/search.html', movies=movies, series=series, trailers=trailers, users=users, q=q)


@admin_bp.route('/indexnow/resubmit', methods=['POST'])
@login_required
@admin_required
def resubmit_indexnow():
    from .helpers import _collect_manual_indexnow_urls
    try:
        urls = _collect_manual_indexnow_urls()
        from ..indexnow import submit_indexnow_urls
        result = submit_indexnow_urls(urls)
    except Exception as e:
        db.session.rollback()
        flash(f'IndexNow resubmit failed: {e}', 'error')
        return redirect(url_for('admin.dashboard'))

    if result.get('ok'):
        flash(f"IndexNow resubmitted {len(result.get('submitted', []))} URL(s).", 'success')
    else:
        reason = result.get('reason') or result.get('response_text') or 'unknown error'
        status = result.get('status_code')
        details = f" ({status})" if status else ""
        flash(f"IndexNow resubmit did not complete{details}: {reason}", 'warning')

    return redirect(url_for('admin.dashboard'))
