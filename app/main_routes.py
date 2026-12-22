from flask import Blueprint, make_response, render_template, abort, redirect, url_for, flash, request, jsonify, current_app, Response, stream_with_context, session
from flask_login import current_user, login_user, logout_user, login_required
from sqlalchemy.sql import func
from sqlalchemy.orm import joinedload, defer
from sqlalchemy import or_, text, desc, select
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import random
from urllib.parse import quote

import os
import time
import requests
from datetime import datetime, timedelta, date
from functools import wraps
from slugify import slugify
import hashlib
from . import listeners
from .extensions import db, login_manager
from .indexnow import get_indexnow_key_record, get_site_base_url
from .seo import (
    DUPLICATE_MOVIE_REDIRECTS,
    build_article_seo,
    build_collection_seo,
    build_homepage_seo,
    build_page_seo,
    build_season_seo,
    build_trailer_seo,
    build_video_seo,
    duplicate_movie_target,
    episode_is_indexable,
    movie_is_indexable,
    season_is_indexable,
    season_url,
    video_entry_url,
    video_slug,
    video_url,
)
from .models import (
    AllVideo, Movie, Series, StorageServer, User, Season, Episode,
    Genre, RecentItem, Rating, Comment, Trailer, MovieRequest, SearchTerm, AnalyticsEvent,
    WatchlistNotify, WeeklyPoll, WeeklyPollOption, WeeklyPollVote, CourseLead, SocialVideo,
    BrokenLinkReport,
)
from .search import (
    live_search_filter,
    social_search_filter,
    title_hit_first,
    video_search_filter,
)

from types import SimpleNamespace

main_bp = Blueprint("main", __name__)

# Simple in-memory caches (5 min sidebar, 2 min comment badges)
_sidebar_cache = {"data": None, "timestamp": 0.0}
_SIDEBAR_CACHE_TTL = 300
_comment_badge_cache = {"data": None, "timestamp": 0.0}
_COMMENT_BADGE_CACHE_TTL = 120

_BOT_UA_MARKERS = (
    "googlebot", "bingbot", "slurp", "duckduckbot", "baiduspider", "yandex",
    "ahrefsbot", "semrushbot", "applebot", "mj12bot", "dotbot", "petalbot",
    "bytespider", "gptbot", "claudebot", "uptimerobot", "pingdom", "crawler",
    "spider", "bot/",
)


def _use_runtime_cache() -> bool:
    if current_app.config.get("TESTING"):
        return bool(current_app.config.get("ENABLE_RUNTIME_CACHES", False))
    return True


def clear_runtime_caches() -> None:
    _sidebar_cache["data"] = None
    _sidebar_cache["timestamp"] = 0.0
    _comment_badge_cache["data"] = None
    _comment_badge_cache["timestamp"] = 0.0


def invalidate_comment_badge_cache() -> None:
    _comment_badge_cache["data"] = None
    _comment_badge_cache["timestamp"] = 0.0


def _is_crawler_request() -> bool:
    ua = (request.headers.get("User-Agent") or "").lower()
    if not ua:
        return False
    return any(marker in ua for marker in _BOT_UA_MARKERS)


def get_rating_breakdown(video_id: int) -> dict:
    """Return {1: count, ..., 5: count} in a single grouped SQL query."""
    breakdown = {i: 0 for i in range(1, 6)}
    rows = (
        db.session.query(Rating.rating, func.count(Rating.id))
        .filter(Rating.video_id == video_id)
        .group_by(Rating.rating)
        .all()
    )
    for rating_val, cnt in rows:
        try:
            key = int(rating_val)
        except (TypeError, ValueError):
            continue
        if 1 <= key <= 5:
            breakdown[key] = int(cnt or 0)
    return breakdown


def _snapshot_video_for_sidebar(video) -> SimpleNamespace:
    series_snap = None
    if video.type == "series" and getattr(video, "series", None):
        season_snaps = []
        for s in (video.series.seasons or []):
            ep_snaps = [
                SimpleNamespace(episode_number=ep.episode_number)
                for ep in (s.episodes or [])
            ]
            season_snaps.append(
                SimpleNamespace(season_number=s.season_number, episodes=ep_snaps)
            )
        series_snap = SimpleNamespace(seasons=season_snaps)
    return SimpleNamespace(
        id=video.id,
        name=video.name,
        slug=video.slug,
        type=video.type,
        image=video.image,
        year_produced=video.year_produced,
        rating=video.rating,
        views=video.views,
        updated_at=video.updated_at,
        date_added=video.date_added,
        series=series_snap,
    )


def _snapshot_trailer_for_sidebar(trailer) -> SimpleNamespace:
    return SimpleNamespace(
        id=trailer.id,
        name=trailer.name,
        slug=trailer.slug,
        image=trailer.image,
        views=trailer.views,
        updated_at=getattr(trailer, "updated_at", None),
        date_added=trailer.date_added,
    )


def rank_social_videos(social_videos):
    """Rank social videos by matching popular search terms."""
    if not social_videos:
        return social_videos
    popular_terms = SearchTerm.query.order_by(SearchTerm.count.desc()).limit(20).all()
    if not popular_terms:
        return social_videos
    term_list = [t.term.lower() for t in popular_terms]

    def score(sv):
        s = 0
        text = f"{sv.title or ''} {sv.tags or ''} {sv.description or ''}".lower()
        for i, term in enumerate(term_list):
            if term in text:
                s += (20 - i)
        if sv.featured:
            s += 5
        return s

    return sorted(social_videos, key=score, reverse=True)


def social_follow_links():
    """Build Follow/Subscribe profile links from env config.
    YouTube derived from YOUTUBE_CHANNEL_ID if YOUTUBE_CHANNEL_URL unset."""
    import os
    yt = os.environ.get("YOUTUBE_CHANNEL_URL")
    if not yt:
        ch = os.environ.get("YOUTUBE_CHANNEL_ID")
        if ch:
            yt = f"https://www.youtube.com/channel/{ch}"
    tt = os.environ.get("TIKTOK_URL")
    links = {}
    if yt:
        links["youtube"] = yt
    if tt:
        links["tiktok"] = tt
    return links


# # ---------------- Admin Required ----------------
def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return f(*args, **kwargs)
    return decorated_function

# @login_manager.user_loader
# def load_user(user_id):
#     return User.query.get(int(user_id))

def get_sidebar_data_safe():
    now = time.time()
    use_cache = _use_runtime_cache()
    if use_cache and _sidebar_cache["data"] and (now - _sidebar_cache["timestamp"]) < _SIDEBAR_CACHE_TTL:
        return _sidebar_cache["data"]
    try:
        series_rows = (
            AllVideo.query
            .options(
                defer(AllVideo.video_qualities),
                joinedload(AllVideo.series)
                .joinedload(Series.seasons)
                .joinedload(Season.episodes),
            )
            .filter_by(trending=True, type="series", active=True)
            .order_by(AllVideo.views.desc())
            .limit(6)
            .all()
        )
        movie_rows = (
            AllVideo.query
            .options(defer(AllVideo.video_qualities))
            .filter_by(trending=True, type="movie", active=True)
            .order_by(AllVideo.views.desc())
            .limit(6)
            .all()
        )
        trailer_rows = Trailer.query.order_by(Trailer.views.desc()).limit(5).all()

        result = (
            [_snapshot_video_for_sidebar(v) for v in series_rows],
            [_snapshot_video_for_sidebar(v) for v in movie_rows],
            [_snapshot_trailer_for_sidebar(t) for t in trailer_rows],
        )
        if use_cache:
            _sidebar_cache["data"] = result
            _sidebar_cache["timestamp"] = now
        return result
    except Exception as e:
        db.session.rollback()
        print(f"Sidebar load failed: {e}")
        return [], [], []

def _error_seo(title, description):
    """Keep error pages out of the index while retaining their internal links."""
    try:
        path = request.path or "/"
    except Exception:
        path = "/"
    return build_page_seo(
        title=title,
        description=description,
        canonical_path=path,
        robots="noindex,follow",
    )


@main_bp.app_errorhandler(404)
def page_not_found(e):
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    return render_template(
        "404.html",
        seo=_error_seo("Page Not Found | MaxCinema", "The page you requested could not be found on MaxCinema."),
        trending_series=series_trend,
        trending_movie=movie_trend,
        trending_trailers=trending_trailers
    ), 404


@main_bp.app_errorhandler(500)
def internal_server_error(e):
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    return render_template(
        "500.html",
        seo=_error_seo("Server Error | MaxCinema", "MaxCinema could not complete this request."),
        trending_series=series_trend,
        trending_movie=movie_trend,
        trending_trailers=trending_trailers
    ), 500


@main_bp.app_errorhandler(403)
def access_forbidden(e):
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    return render_template(
        "403.html",
        seo=_error_seo("Access Denied | MaxCinema", "You do not have permission to view this page."),
        trending_series=series_trend,
        trending_movie=movie_trend,
        trending_trailers=trending_trailers
    ), 403

@main_bp.context_processor
def inject_now():
    # Nigeria is UTC + 1
    nigeria_time = datetime.utcnow() + timedelta(hours=1) 
    return {'now': nigeria_time}

    
def ping_search_engines():
    sitemap_url = f"{get_site_base_url()}/sitemap.xml"
    try:
        requests.get(f"http://www.google.com/ping?sitemap={sitemap_url}")
        requests.get(f"http://www.bing.com/ping?sitemap={sitemap_url}")
        print("Search engines notified!")
    except Exception as e:
        print("Ping failed:", e)


@main_bp.route("/robots.txt")
def robots_txt():
    # Disallow only non-HTML AJAX, tracking, health-ping, and redirect-helper
    # endpoints so crawlers focus budget on real catalog pages. Do not block
    # /api/ (public Sports JSON), /admin/ (auth-protected + noindex), or
    # noindex HTML pages that Google must crawl in order to observe noindex.
    body = "\n".join([
        "User-agent: *",
        "Allow: /",
        "Disallow: /live_search",
        "Disallow: /rate/",
        "Disallow: /track/",
        "Disallow: /ping",
        "Disallow: /watch_download/",
        f"Sitemap: {get_site_base_url()}/sitemap.xml",
    ])
    response = make_response(body)
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    return response


@main_bp.route("/<string:key>.txt")
def indexnow_key_file(key):
    record = get_indexnow_key_record()
    if not record or record["key"] != key:
        abort(404)

    response = make_response(record["content"])
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    return response

def get_up_next(trailer):
    # Same release year
    if trailer.release_year:
        up_next = Trailer.query.filter(
            Trailer.release_year == trailer.release_year,
            Trailer.id != trailer.id
        ).limit(6).all()

        if up_next:
            return up_next

    # Fallback: recent trailers
    up_next = Trailer.query.filter(
        Trailer.id != trailer.id
    ).order_by(Trailer.date_added.desc()).limit(6).all()

    if up_next:
        return up_next

    # Final fallback: random
    return Trailer.query.filter(
    Trailer.id != trailer.id
    ).order_by(func.random()).limit(6).all()


def _comment_badge_for_score(score: int):
    if score >= 80:
        return "Legend"
    if score >= 35:
        return "Top Fan"
    if score >= 12:
        return "Contributor"
    if score >= 4:
        return "Rising Voice"
    return None


def build_comment_badges():
    """
    Build badge map keyed by normalized identity (email first, fallback to name).
    Uses both volume and recency to rank active commenters.
    Single query with CASE for recent count to avoid N+1, cached briefly in memory.
    """
    now = time.time()
    use_cache = _use_runtime_cache()
    if use_cache and _comment_badge_cache["data"] is not None and (now - _comment_badge_cache["timestamp"]) < _COMMENT_BADGE_CACHE_TTL:
        return _comment_badge_cache["data"]

    three_months_ago = datetime.utcnow() - timedelta(days=90)
    rows = (
        db.session.query(
            Comment.email,
            func.min(Comment.name),
            func.count(Comment.id),
            func.sum(
                func.cast(
                    (Comment.date_added >= three_months_ago),
                    db.Integer
                )
            )
        )
        .group_by(Comment.email)
        .all()
    )

    badge_map = {}
    for email, any_name, total_count, recent_count in rows:
        identity = (email or any_name or "").strip().lower()
        if not identity:
            continue
        score = int(total_count or 0) + (int(recent_count or 0) * 2)
        badge = _comment_badge_for_score(score)
        if badge:
            badge_map[identity] = badge

    if use_cache:
        _comment_badge_cache["data"] = badge_map
        _comment_badge_cache["timestamp"] = now
    return badge_map


def get_active_poll():
    now_ts = datetime.utcnow()
    try:
        return (
            WeeklyPoll.query
            .filter(
                WeeklyPoll.is_active.is_(True),
                or_(WeeklyPoll.ends_at.is_(None), WeeklyPoll.ends_at >= now_ts)
            )
            .order_by(WeeklyPoll.date_added.desc())
            .first()
        )
    except Exception:
        db.session.rollback()
        return None

def populate_recent_items_bulk():
    """
    Efficiently populate RecentItem table with latest movies and latest episodes per series.
    """
    try:
        # Clear existing RecentItem table in one go
        db.session.query(RecentItem).delete(synchronize_session=False)

        # --- Latest movies ---
        movies = (
            Movie.query
            .join(AllVideo, AllVideo.id == Movie.all_video_id)
            .filter(AllVideo.type == "movie", AllVideo.active.is_(True))
            .order_by(Movie.date_added.desc())
            .all()
        )
        recent_movie_items = [
            RecentItem(
                video_id=m.all_video_id,
                episode_id=None,
                date_added=m.date_added,
                type="movie"
            )
            for m in movies
        ]
        if recent_movie_items:
            db.session.bulk_save_objects(recent_movie_items)

        # --- Latest episode per series ---
        latest_episodes = (
            Episode.query
            .join(Season, Episode.season_id == Season.id)
            .join(Series, Season.series_id == Series.id)
            .join(AllVideo, Series.all_video_id == AllVideo.id)
            .filter(AllVideo.active.is_(True))
            .order_by(Episode.date_added.desc())
            .all()
        )
        seen_series = set()
        recent_series_items = []

        for e in latest_episodes:
            if not e.season or not e.season.series:
                continue

            series_id = e.season.series.id
            if series_id in seen_series:
                continue

            recent_series_items.append(
                RecentItem(
                    video_id=None,
                    episode_id=e.id,
                    date_added=e.date_added,
                    type="series",
                    series_id=series_id
                )
            )
            seen_series.add(series_id)

        if recent_series_items:
            db.session.bulk_save_objects(recent_series_items)

        # Commit everything at once
        db.session.commit()
        print("RecentItem table populated successfully (bulk)!")

    except Exception as e:
        db.session.rollback()
        raise e

from sqlalchemy.exc import OperationalError, PendingRollbackError

def safe_populate_bulk(retries=5, delay=0.2):
    for attempt in range(1, retries + 1):
        try:
            populate_recent_items_bulk()
            break
        except (OperationalError, PendingRollbackError) as e:
            if 'database is locked' in str(e):
                print(f"Database locked, retrying {attempt}/{retries} after {delay}s...")
                db.session.rollback()
                time.sleep(delay)
            else:
                raise
    else:
        print("Failed to populate RecentItem after multiple retries (bulk).")
safe_populate = safe_populate_bulk

@main_bp.route('/', defaults={'page': 1})
@main_bp.route('/<int:page>')
def index(page=1):
    if page < 1:
        abort(404)
    if page == 1 and request.path.rstrip("/") == "/1":
        return redirect(url_for("main.index"), code=301)
    per_page = 24
    today = (datetime.utcnow() + timedelta(hours=1)).date()  # Africa/Lagos
    features = AllVideo.query.filter_by(featured=True, active=True).order_by(AllVideo.date_added.desc()).limit(8).all()
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    top_rated_movies = AllVideo.query.filter(AllVideo.num_votes > 0, AllVideo.active == True)\
                                  .order_by(desc(AllVideo.rating))\
                                  .limit(10).all()

    # Keep the public home page stable for visitors and crawlers. A random
    # title rail made the same URL look materially different on every crawl.
    latest_titles = AllVideo.query.filter_by(active=True).order_by(AllVideo.date_added.desc()).limit(24).all()
    upcoming_video_rows = (
        AllVideo.query
        .filter(
            AllVideo.active.is_(True),
            AllVideo.coming_soon.is_(True),
            AllVideo.released_date.isnot(None),
            AllVideo.released_date >= today
        )
        .order_by(AllVideo.released_date.asc())
        .limit(20)
        .all()
    )
    upcoming_episode_rows = (
        Episode.query
        .options(
            joinedload(Episode.season)
            .joinedload(Season.series)
            .joinedload(Series.all_video)
        )
        .join(Season, Episode.season_id == Season.id)
        .join(Series, Season.series_id == Series.id)
        .join(AllVideo, Series.all_video_id == AllVideo.id)
        .filter(
            AllVideo.active.is_(True),
            Episode.coming_soon.is_(True),
            Episode.released_date.isnot(None),
            Episode.released_date >= today
        )
        .order_by(Episode.released_date.asc())
        .limit(20)
        .all()
    )

    upcoming_titles = []
    for v in upcoming_video_rows:
        upcoming_titles.append({
            "id": v.id,
            "name": video_slug(v),
            "title": v.name,
            "type": v.type,
            "badge": v.type,
            "image": v.image,
            "released_date": v.released_date,
            "season": None,
            "episode": None,
            "url": video_entry_url(v),
        })

    nearest_episode_by_series = {}
    for ep in upcoming_episode_rows:
        season_obj = ep.season
        if not season_obj or not season_obj.series or not season_obj.series.all_video:
            continue
        parent_video = season_obj.series.all_video
        parent_id = parent_video.id
        prev = nearest_episode_by_series.get(parent_id)
        if prev and prev.released_date and ep.released_date and prev.released_date <= ep.released_date:
            continue
        nearest_episode_by_series[parent_id] = ep

    for ep in nearest_episode_by_series.values():
        season_obj = ep.season
        parent_video = season_obj.series.all_video
        season_no = season_obj.season_number
        episode_no = ep.episode_number
        upcoming_titles.append({
            "id": parent_video.id,
            "name": video_slug(parent_video),
            "title": f"{parent_video.name} S{season_no}E{episode_no}",
            "type": "series",
            "badge": "Episode",
            "image": season_obj.image or parent_video.image,
            "released_date": ep.released_date,
            "season": season_no,
            "episode": episode_no,
            "url": video_url(parent_video, season=season_no, episode=episode_no),
        })

    upcoming_titles = sorted(upcoming_titles, key=lambda x: x["released_date"])[:8]
    active_poll = get_active_poll()
    poll_total_votes = 0
    if active_poll:
        poll_total_votes = sum((opt.votes or 0) for opt in active_poll.options)

    # Latest social edits for homepage section (true recency: featured pinned, then newest)
    social_videos = SocialVideo.query.filter(
        SocialVideo.active == True
    ).order_by(SocialVideo.featured.desc(), SocialVideo.created_at.desc()).limit(3).all()

    # Featured social edit for the first homepage card (manual Featured flag, auto-fallback to newest)
    featured_social = SocialVideo.query.filter_by(active=True, featured=True).order_by(SocialVideo.created_at.desc()).first()
    if not featured_social:
        featured_social = SocialVideo.query.filter_by(active=True).order_by(SocialVideo.created_at.desc()).first()

    # Paginate only RecentItem rows that resolve to active content. Filtering
    # after pagination left sparse pages whenever the feed still referenced
    # inactive titles or legacy rows that cannot be rendered.
    active_movie_ids = (
        select(Movie.all_video_id)
        .join(AllVideo, AllVideo.id == Movie.all_video_id)
        .where(AllVideo.active.is_(True))
    )
    active_episode_ids = (
        select(Episode.id)
        .join(Season, Episode.season_id == Season.id)
        .join(Series, Season.series_id == Series.id)
        .join(AllVideo, Series.all_video_id == AllVideo.id)
        .where(AllVideo.active.is_(True))
    )
    recent_paginated = (
        RecentItem.query
        .filter(
            or_(
                RecentItem.video_id.in_(active_movie_ids),
                RecentItem.episode_id.in_(active_episode_ids),
            )
        )
        .order_by(RecentItem.date_added.desc(), RecentItem.id.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    if page > 1 and (recent_paginated.pages == 0 or page > recent_paginated.pages):
        abort(404)

    # Collect IDs for this page
    video_ids = [r.video_id for r in recent_paginated.items if r.video_id]
    episode_ids = [r.episode_id for r in recent_paginated.items if r.episode_id]


    # Load all Video/Episode objects in one query each
    if video_ids:
        videos = {
            v.all_video_id: v for v in Movie.query
            .options(joinedload(Movie.all_video))
            .join(AllVideo)
            .filter(Movie.all_video_id.in_(video_ids), AllVideo.active == True)
            .all()
        }
    else:
        videos = {}
    if episode_ids:
        episodes = {
            e.id: e for e in Episode.query
            .options(
                joinedload(Episode.season)
                .joinedload(Season.series)
                .joinedload(Series.all_video)
            )
            .join(Season).join(Series).join(AllVideo)
            .filter(Episode.id.in_(episode_ids), AllVideo.active == True)
            .all()
        }
    else:
        episodes = {}
    # Prepare items for display
    items = []
    series_name = []
    index=True

    for r in recent_paginated.items:
        if r.video_id:
            v = videos.get(r.video_id)
            if v:
                items.append(v)
        elif r.episode_id:
            e = episodes.get(r.episode_id)
            if e and e.season.series.all_video.name not in series_name:
                series_name.append(e.season.series.all_video.name)
                items.append(e)
    if page > 1:
        homepage_seo = build_collection_seo(
            title="Latest Movies, TV Series & Anime",
            description="Browse recently added movies, TV series, anime, and trailers on MaxCinema.",
            canonical_path=url_for("main.index", page=page),
            items=latest_titles,
            keywords=["latest movies", "TV series", "anime"],
            page=page,
        )
    else:
        homepage_seo = build_homepage_seo(latest_titles)

    return render_template('index.html', features=features, data=latest_titles,
                            trending_series=series_trend,
                              trending_movie=movie_trend,
                                items=items, per_page=per_page,
                                  page=page, total_pages=recent_paginated.pages,
                                  top_rated_movies=top_rated_movies,
                                  videos=recent_paginated, index=index, trending_trailers=trending_trailers,
                                  upcoming_titles=upcoming_titles,
                                  active_poll=active_poll,
                                  poll_total_votes=poll_total_votes,
                                  social_videos=social_videos,
                                  featured_social=featured_social,
                                  seo=homepage_seo)


@main_bp.route("/release-calendar")
def release_calendar():
    today = (datetime.utcnow() + timedelta(hours=1)).date()  # Africa/Lagos
    start_month = today.replace(day=1)
    next_month = (start_month + timedelta(days=32)).replace(day=1)
    after_next_month = (next_month + timedelta(days=32)).replace(day=1)

    def _calendar_items_between(date_from, date_to, limit=120):
        video_rows = (
            AllVideo.query
            .filter(
                AllVideo.active.is_(True),
                AllVideo.coming_soon.is_(True),
                AllVideo.released_date.isnot(None),
                AllVideo.released_date >= date_from,
                AllVideo.released_date < date_to
            )
            .order_by(AllVideo.released_date.asc())
            .limit(limit)
            .all()
        )
        episode_rows = (
            Episode.query
            .options(
                joinedload(Episode.season)
                .joinedload(Season.series)
                .joinedload(Series.all_video)
            )
            .join(Season, Episode.season_id == Season.id)
            .join(Series, Season.series_id == Series.id)
            .join(AllVideo, Series.all_video_id == AllVideo.id)
            .filter(
                AllVideo.active.is_(True),
                Episode.coming_soon.is_(True),
                Episode.released_date.isnot(None),
                Episode.released_date >= date_from,
                Episode.released_date < date_to
            )
            .order_by(Episode.released_date.asc())
            .limit(limit)
            .all()
        )

        merged = []
        for v in video_rows:
            merged.append({
                "id": v.id,
                "name": video_slug(v),
                "title": v.name,
                "type": v.type,
                "display_type": (v.type or "").upper(),
                "image": v.image,
                "released_date": v.released_date,
                "season": None,
                "episode": None,
                "url": video_entry_url(v),
            })

        for ep in episode_rows:
            season_obj = ep.season
            if not season_obj or not season_obj.series or not season_obj.series.all_video:
                continue
            parent_video = season_obj.series.all_video
            season_no = season_obj.season_number
            episode_no = ep.episode_number
            merged.append({
                "id": parent_video.id,
                "name": video_slug(parent_video),
                "title": f"{parent_video.name} S{season_no}E{episode_no}",
                "type": "series",
                "display_type": "EPISODE",
                "image": season_obj.image or parent_video.image,
                "released_date": ep.released_date,
                "season": season_no,
                "episode": episode_no,
                "url": video_url(parent_video, season=season_no, episode=episode_no),
            })

        merged.sort(key=lambda x: (x["released_date"], x["title"]))
        return merged[:limit]

    current_month_items = _calendar_items_between(start_month, next_month)
    next_month_items = _calendar_items_between(next_month, after_next_month)

    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()

    return render_template(
        "release_calendar.html",
        current_month_items=current_month_items,
        next_month_items=next_month_items,
        month_label=start_month.strftime("%B %Y"),
        next_month_label=next_month.strftime("%B %Y"),
        trending_series=series_trend,
        trending_movie=movie_trend,
        trending_trailers=trending_trailers,
        seo=build_page_seo(
            title="Movie & TV Release Calendar",
            description="Track upcoming movie, TV series, and episode releases on MaxCinema.",
            canonical_path=url_for("main.release_calendar"),
            keywords=["movie release calendar", "TV release dates", "upcoming episodes"],
        ),
    )

@main_bp.route("/featured", defaults={"page": 1})
@main_bp.route("/featured/<int:page>")
def featured(page=1):
    if page < 1:
        abort(404)
    if page == 1 and request.path.rstrip("/") == "/featured/1":
        return redirect(url_for("main.featured"), code=301)
    per_page = 24
    feature = True
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    featured_videos = AllVideo.query.filter_by(featured=True, active=True).order_by(AllVideo.date_added.desc()).paginate(page=page, per_page=per_page)
    seo = build_collection_seo(
        title="Featured Movies & TV Series",
        description="Explore editor-selected movies and TV series featured on MaxCinema.",
        canonical_path=url_for("main.featured", page=page) if page > 1 else url_for("main.featured"),
        items=featured_videos.items,
        keywords=["featured movies", "featured series"],
        page=page,
    )
    return render_template("featured.html", trending_series=series_trend, trending_movie=movie_trend, videos=featured_videos, feature=feature, trending_trailers=trending_trailers, seo=seo)

@main_bp.route("/search_result", defaults={"page": 1})
@main_bp.route("/search_result/<int:page>")
def search_result(page=1):
    per_page=24
    query = request.args.get("search", "").strip()

    if not query:
        flash("Please enter a search term", "warning")
        return redirect(url_for("main.index"))
    
    if not _is_crawler_request():
        try:
            # 1. Normalize query (convert to lowercase so "Batman" == "batman")
            clean_term = query.lower()[:100] # Limit to 100 chars to match DB column size

            # 2. Check if term exists in DB
            existing_search = SearchTerm.query.filter_by(term=clean_term).first()
            
            if existing_search:
                # If exists, just add +1 to count and update time
                existing_search.count += 1
                existing_search.last_searched = datetime.utcnow()
            else:
                # If new, create it
                new_search = SearchTerm(term=clean_term, count=1)
                db.session.add(new_search)
            
            db.session.commit()
        except Exception as e:
            # 3. Safety Net: If logging fails, ROLLBACK so the user still sees their results
            db.session.rollback()
            print(f"Error logging search term: {e}")

    search_filter = video_search_filter(query)
    if search_filter is None:
        search_filter = AllVideo.id.is_(False)
    order_clauses = [clause for clause in (title_hit_first(query),) if clause is not None]
    order_clauses.append(AllVideo.date_added.desc())
    videos = (
        AllVideo.query.options(joinedload(AllVideo.genres)).filter(search_filter, AllVideo.active.is_(True)).order_by(
            *order_clauses
        ).paginate(page=page, per_page=per_page, error_out=False)
    )
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    searches = True

    # Contextual social CTA — match by query keywords in title/tags/description
    social_ctas = []
    social_filter = social_search_filter(query) if query else None
    if social_filter is not None:
        social_ctas = SocialVideo.query.filter(
            SocialVideo.active == True,
            social_filter,
        ).order_by(SocialVideo.created_at.desc()).limit(3).all()
    if not social_ctas:
        fallback = SocialVideo.query.filter(SocialVideo.active == True).order_by(SocialVideo.created_at.desc()).first()
        social_ctas = [fallback] if fallback else []

    seo = build_collection_seo(
        title=f"Search results for {query}",
        description=f"Search results for {query} on MaxCinema.",
        canonical_path=url_for("main.search_result"),
        items=videos.items,
        keywords=[query, "movie search", "TV series search"],
        page=page,
        robots="noindex,follow",
    )
    return render_template("search_results.html", trending_trailers=trending_trailers, videos=videos, query=query, searches=searches, trending_series=series_trend, trending_movie=movie_trend, social_ctas=social_ctas, seo=seo)

@main_bp.route("/contact_us")
def contact_us():
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    return render_template("contact_us.html", trending_series=series_trend, trending_movie=movie_trend, trending_trailers=trending_trailers, seo=build_page_seo(title="Contact MaxCinema", description="Contact the MaxCinema team for support, feedback, and enquiries.", canonical_path=url_for("main.contact_us"), keywords=["contact", "support"]))

@main_bp.route("/privacy_policy")
def privacy():
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    return render_template("privacy_policy.html", trending_series=series_trend, trending_movie=movie_trend, trending_trailers=trending_trailers, seo=build_page_seo(title="MaxCinema Privacy Policy", description="Read the MaxCinema privacy policy and learn how site information is handled.", canonical_path=url_for("main.privacy"), keywords=["privacy policy"]))

@main_bp.route("/dcma")
def dcma():
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    return render_template("dcma.html", trending_series=series_trend, trending_movie=movie_trend, trending_trailers=trending_trailers, seo=build_page_seo(title="MaxCinema DMCA Takedown", description="Submit or review copyright takedown information for MaxCinema.", canonical_path=url_for("main.dcma"), keywords=["DMCA", "copyright takedown"]))


@main_bp.route("/guides/street-fighter-games-characters-story-legacy")
def street_fighter_guide():
    title = "Street Fighter Guide: Games, Characters, Story & Legacy"
    description = (
        "An original guide to Street Fighter's games, characters, story, core "
        "fighting mechanics, and a practical starting point for newcomers."
    )
    street_fighter_film = {
        "title": "Street Fighter (2026)",
        "poster_url": "https://image.tmdb.org/t/p/w600_and_h900_face/pwUb3gdkSrlyMZWs0MFOQg3N5s7.jpg",
        "tmdb_url": "https://www.themoviedb.org/movie/1153576-street-fighter",
        "trailer_url": "https://www.youtube.com/watch?v=Xt4X4FvXk2A",
        "release_date": "October 16, 2026",
        "rating": "PG-13 (US)",
        "runtime": "2h",
        "genres": "Action & Fantasy",
        "director": "Kitao Sakurai",
        "cast": "Andrew Koji, Noah Centineo, Callina Liang, David Dastmalchian, Mel Jarnson, Cody Rhodes, Vidyut Jammwal, and Olivier Richters",
    }
    return render_template(
        "street_fighter_guide.html",
        article_published="October 20, 2026",
        street_fighter_film=street_fighter_film,
        seo=build_article_seo(
            title=title,
            description=description,
            canonical_path=url_for("main.street_fighter_guide"),
            date_published="2026-10-20T00:00:00+01:00",
            keywords=[
                "Street Fighter guide",
                "Street Fighter games",
                "Street Fighter characters",
                "Street Fighter story",
                "how to play Street Fighter",
            ],
        ),
    )

@main_bp.route("/genre/<string:contain>/<string:genre_type>", defaults={"page": 1})
@main_bp.route("/genre/<string:contain>/<string:genre_type>/page/<int:page>")
def genre(genre_type, contain="movie", page=1):
    if contain not in {"all", "movie", "series"} or page < 1:
        abort(404)
    if page == 1 and request.path.rstrip("/").endswith("/page/1"):
        return redirect(url_for("main.genre", contain=contain, genre_type=genre_type), code=301)

    per_page = 24
    
    # 1. Define Region Mapping
    # Maps the Button Name -> The keyword to search in your 'country' column
    region_map = {
        'Hollywood': 'United States',      # Searches for 'USA' or 'United States'
        'Nollywood': 'Nigeria',
        'Korean': 'Korea',       # Searches for 'South Korea' or 'Korea'
        'Indian': 'India',
        'Chinese': 'China'
    }

    type_filters = []
    if contain == 'movie':
        type_filters.append(AllVideo.type == "movie")
    elif contain == 'series':
        type_filters.append(AllVideo.type == "series")

    if genre_type == 'Hollywood':
        # Special check for Hollywood to catch BOTH "USA" and "United States"
        videos = AllVideo.query.filter(
            or_(AllVideo.country.ilike('%USA%'), AllVideo.country.ilike('%United States%')),
            AllVideo.active == True,
            *type_filters,
        ).order_by(AllVideo.date_added.desc()).paginate(page=page, per_page=per_page)
        
        # Create the mock genre for the title
        class MockGenre:
             def __init__(self, name): self.name = name
        genre = MockGenre(name=genre_type)
    
    # 2. Check if the user clicked a Region
    elif genre_type in region_map:
        search_country = region_map[genre_type]
        
        # Filter by COUNTRY, not Genre
        videos = AllVideo.query.filter(
            AllVideo.country.ilike(f'%{search_country}%'), 
            AllVideo.active == True,
            *type_filters,
        ).order_by(AllVideo.date_added.desc()).paginate(page=page, per_page=per_page)
        # Create a fake genre object so your template doesn't crash if it uses {{ genre.name }}
        class MockGenre:
            def __init__(self, name):
                self.name = name
        genre = MockGenre(name=genre_type)

    elif genre_type == "Old":
        # Adjust the year (2000, 2010) to whatever you consider "Old"
        videos = AllVideo.query.filter(
            AllVideo.year_produced < 2010, 
            AllVideo.active == True,
            *type_filters,
        ).order_by(AllVideo.date_added.desc()).paginate(page=page, per_page=per_page)
        class MockGenre:
            def __init__(self, name): self.name = name
        genre = MockGenre(name="Classic Movies")

    # 3. Handle Special "Sci-Fi" case
    elif genre_type == "Anime":
        # USE MOCK GENRE (Safer)
        # This prevents a 404 error if "Anime" isn't strictly in your genres table
        class MockGenre:
            def __init__(self, name): self.name = name
        genre = MockGenre(name="Anime")

        videos = (
            AllVideo.query.join(AllVideo.genres)
            .filter(
                Genre.name == "Animation",   # Looks for 'Animation'
                AllVideo.country == "Japan", # AND 'Japan'
                AllVideo.active == True,
                *type_filters,
            )
            .order_by(AllVideo.date_added.desc()).paginate(page=page, per_page=per_page)
        )

    elif genre_type == "Sci-Fi":
        genre = Genre.query.filter_by(name="Science Fiction").first_or_404()
        videos = (
            AllVideo.query.join(AllVideo.genres)
            .filter(Genre.name == "Science Fiction", AllVideo.active == True, *type_filters)
            .order_by(AllVideo.date_added.desc())
            .paginate(page=page, per_page=per_page)
        )

    # 4. Standard Genres (Action, Comedy, etc.)
    else:
        genre = Genre.query.filter_by(name=genre_type).first_or_404()
        videos = (
            AllVideo.query.join(AllVideo.genres)
            .filter(Genre.name == genre_type, AllVideo.active == True, *type_filters)
            .order_by(AllVideo.date_added.desc())
            .paginate(page=page, per_page=per_page)
        )

    # --- Sidebar Data (Cached) ---
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    
    seo = build_collection_seo(
        title=f"{genre.name} {'Movies' if contain == 'movie' else ('TV Series' if contain == 'series' else 'Movies & TV Series')}",
        description=f"Browse the latest {genre.name} {'movies' if contain == 'movie' else ('TV series' if contain == 'series' else 'movies and TV series')} on MaxCinema.",
        canonical_path=(
            url_for("main.genre", contain=contain, genre_type=genre_type, page=page)
            if page > 1 else url_for("main.genre", contain=contain, genre_type=genre_type)
        ),
        items=videos.items,
        keywords=[genre.name, contain, "movies", "TV series"],
        page=page,
        robots="noindex,follow" if (page > 1 or videos.total == 0) else None,
    )
    return render_template("genre.html", 
                           genre_type=genre_type, 
                           genre=genre, 
                           videos=videos, 
                           trending_series=series_trend, 
                           trending_movie=movie_trend, 
                           trending_trailers=trending_trailers, 
                           is_genre=True, context=contain, seo=seo)


@main_bp.route("/<det>/<name>/<int:id>")
@main_bp.route("/<det>/<name>/<int:id>/<int:season>/<int:episode>")
def detail(det, name, id, season=1, episode=1):
    video = AllVideo.query.get(id)
    if video and video.slug and det != "trailer_watch":
        name = video.slug
    
    # SEO: permanent (301) redirects so Google consolidates ranking signals on
    # the final /download/... and /trailers/... URLs. Flask's default 302
    # (temporary) redirect does NOT pass ranking signals and causes
    # "Page with redirect" errors in Google Search Console.
    if det == "movie":
        target = duplicate_movie_target(id)
        if target is not None:
            return redirect(
                url_for("main.movie_details", det="movie", name=video_slug(target), id=target.id),
                code=301,
            )
        return redirect(url_for("main.movie_details", det=det, name=name, id=id), code=301)
    elif det == "series":
        return redirect(url_for("main.series_details", det=det, name=name, season=season, episode=episode, id=id), code=301)
    elif det == "trailer_watch":
        return redirect(url_for("main.watch_trailer", det=det, name=name), code=301)
    abort(404)

@main_bp.route("/download/<det>/<name>/<int:id>")
def movie_details(det, name, id):
    movie = AllVideo.query.filter_by(id=id, active=True).first_or_404()
    if movie.type != "movie" or det != "movie":
        abort(404)

    duplicate_target = duplicate_movie_target(movie.id)
    if duplicate_target is not None:
        return redirect(
            url_for(
                "main.movie_details",
                det="movie",
                name=video_slug(duplicate_target),
                id=duplicate_target.id,
            ),
            code=301,
        )

    canonical_name = video_slug(movie)
    if name != canonical_name:
        return redirect(
            url_for("main.movie_details", det="movie", name=canonical_name, id=movie.id),
            code=301,
        )
    num_comment = Comment.query.filter_by(
        video_id=movie.id,
        parent_id=None
    ).count()
    comments = Comment.query.filter_by(video_id=movie.id, parent_id=None).order_by(Comment.date_added.desc()).all()    
    pinned_admin_comment = (Comment.query
        .filter_by(video_id=movie.id, parent_id=None)
        .filter(Comment.name.like('[ADMIN] %'))
        .order_by(Comment.date_added.desc())
        .first())
    comment_badges = build_comment_badges()
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    genre_ids = [g.id for g in movie.genres]
    suggested = (
        AllVideo.query.options(defer(AllVideo.video_qualities))
        .join(AllVideo.genres)
        .filter(Genre.id.in_(genre_ids), AllVideo.id != id, AllVideo.active == True)
        .distinct()
        .limit(12)
        .all()
    ) if genre_ids else []

    breakdown = get_rating_breakdown(movie.id)

    more_needed = max(0, 12 - len(suggested))
    if more_needed > 0:
        extra = (
            AllVideo.query
            .options(defer(AllVideo.video_qualities))
            .filter(AllVideo.id != id, ~AllVideo.id.in_([m.id for m in suggested]), AllVideo.active == True)
            .order_by(func.random())
            .limit(more_needed)
            .all()
        )
        suggested.extend(extra)

    # Social videos linked to this movie
    social_videos = SocialVideo.query.filter(
        SocialVideo.active == True,
        SocialVideo.all_videos.any(AllVideo.id == id)
    ).order_by(SocialVideo.sort_order.asc()).all()

    if not _is_crawler_request():
        try:
            # 1. Safety Valve: Clear any pending/accidental changes so we don't save garbage
            db.session.rollback()

            # 2. Atomic Update: Increase view count directly in DB
            # This is fast and DOES NOT trigger the 'updated_at' timestamp change
            AllVideo.query.filter_by(id=id).update({'views': AllVideo.views + 1})

            # 3. Save only this specific change
            db.session.commit()
            
        except Exception as e:
            # If the view count fails for some reason, just ignore it.
            # Don't crash the whole page just because a counter failed.
            db.session.rollback()
            print(f"Error updating view count: {e}")

    return render_template("movie.html", num_comment=num_comment, comments=comments, pinned_admin_comment=pinned_admin_comment, id=id, det=det, breakdown=breakdown, suggested=suggested, video=movie, trending_series=series_trend, trending_movie=movie_trend, trending_trailers=trending_trailers, comment_badges=comment_badges, social_videos=social_videos, follow_links=social_follow_links(), seo=build_video_seo(movie))

@main_bp.route("/download/<det>/<name>/s<int:season>/e<int:episode>/<int:id>")
def series_details(det, name, season, episode, id):
    series = AllVideo.query.filter_by(id=id, active=True).first_or_404()

    # 2. Ensure it is a series
    if not series.series:
        return "This is not a series", 404

    serie = series.series

    # 3. Get all seasons
    seasons = serie.seasons

    # 4. Get the requested season
    current_season = Season.query.filter_by(
        series_id=serie.id,
        season_number=season
    ).first()

    # 5. Get the requested episode
    current_episode = None
    if current_season:
        current_episode = Episode.query.filter_by(
            season_id=current_season.id,
            episode_number=episode
        ).first()

    if not current_season or not current_episode:
        # A missing season/episode is a genuine 404. Internal links use
        # video_entry_url(), so they point at a real first episode directly;
        # redirecting S1E1 to an episode from another season would be an
        # unrelated destination (and can be treated as a soft 404).
        abort(404)
    episode = current_episode.episode_number

    canonical_name = video_slug(series)
    canonical_season = current_season.season_number
    if (
        det != "series"
        or name != canonical_name
        or season != canonical_season
        or request.view_args.get("episode") != episode
    ):
        return redirect(
            url_for(
                "main.series_details",
                det="series",
                name=canonical_name,
                id=series.id,
                season=canonical_season,
                episode=episode,
            ),
            code=301,
        )

    ordered_seasons = sorted(
        list(seasons), key=lambda item: (item.season_number or 0, item.id or 0)
    )
    season_index = next(
        (i for i, item in enumerate(ordered_seasons) if item.id == current_season.id),
        None,
    )
    previous_season = (
        ordered_seasons[season_index - 1]
        if season_index not in (None, 0)
        else None
    )
    next_season = (
        ordered_seasons[season_index + 1]
        if season_index is not None and season_index + 1 < len(ordered_seasons)
        else None
    )

    ordered_episodes = sorted(
        list(current_season.episodes),
        key=lambda item: (item.episode_number or 0, item.id or 0),
    )
    episode_index = next(
        (i for i, item in enumerate(ordered_episodes) if item.id == current_episode.id),
        None,
    )
    previous_episode = (
        ordered_episodes[episode_index - 1]
        if episode_index not in (None, 0)
        else None
    )
    next_episode = (
        ordered_episodes[episode_index + 1]
        if episode_index is not None and episode_index + 1 < len(ordered_episodes)
        else None
    )

    num_comment = Comment.query.filter_by(
        video_id=series.id,
        parent_id=None
    ).count()
    comments = Comment.query.filter_by(video_id=series.id, parent_id=None).order_by(Comment.date_added.desc()).all()    
    pinned_admin_comment = (Comment.query
        .filter_by(video_id=series.id, parent_id=None)
        .filter(Comment.name.like('[ADMIN] %'))
        .order_by(Comment.date_added.desc())
        .first())
    comment_badges = build_comment_badges()
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    genre_ids = [g.id for g in series.genres]
    suggested = (
        AllVideo.query.options(defer(AllVideo.video_qualities))
        .join(AllVideo.genres)
        .filter(Genre.id.in_(genre_ids), AllVideo.id != id, AllVideo.type == "series", AllVideo.active == True)
        .distinct()
        .limit(12)
        .all()
    ) if genre_ids else []
    breakdown = get_rating_breakdown(series.id)

    more_needed = max(0, 12 - len(suggested))
    if more_needed > 0:
        extra = (
            AllVideo.query
            .options(defer(AllVideo.video_qualities))
            .filter(AllVideo.id != id, ~AllVideo.id.in_([m.id for m in suggested]), AllVideo.active == True)
            .order_by(func.random())
            .limit(more_needed)
            .all()
        )
        suggested.extend(extra)

    if not _is_crawler_request():
        try:
            db.session.rollback()
            AllVideo.query.filter_by(id=id).update({'views': func.coalesce(AllVideo.views, 0) + 1})
            if current_episode:
                Episode.query.filter_by(id=current_episode.id).update({'views': func.coalesce(Episode.views, 0) + 1})
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            print(f"Error updating view count: {e}")

    social_videos = SocialVideo.query.filter(
        SocialVideo.active == True,
        SocialVideo.all_videos.any(AllVideo.id == series.id)
    ).order_by(SocialVideo.sort_order.asc()).all()

    return render_template("movie.html", num_comment=num_comment, current_season=current_season, current_episode=current_episode, previous_episode=previous_episode, next_episode=next_episode, previous_season=previous_season, next_season=next_season, comments=comments, pinned_admin_comment=pinned_admin_comment, season=int(season), seasons=seasons, breakdown=breakdown, episode=episode, det=det, suggested=suggested, video=series, trending_series=series_trend, trending_movie=movie_trend, trending_trailers=trending_trailers, comment_badges=comment_badges, social_videos=social_videos, follow_links=social_follow_links(), seo=build_video_seo(series, season=current_season, episode=current_episode))


@main_bp.route("/download/series/<name>/s<int:season>/<int:id>")
def season_details(name, season, id):
    """Season hub: one indexable page per season instead of many thin episodes."""
    series = AllVideo.query.filter_by(id=id, active=True).first_or_404()
    if series.type != "series" or not series.series:
        abort(404)

    canonical_name = video_slug(series)
    if name != canonical_name:
        return redirect(
            url_for(
                "main.season_details",
                name=canonical_name,
                id=series.id,
                season=season,
            ),
            code=301,
        )

    current_season = Season.query.filter_by(
        series_id=series.series.id,
        season_number=season,
    ).first_or_404()

    ordered_seasons = sorted(
        list(series.series.seasons),
        key=lambda item: (item.season_number or 0, item.id or 0),
    )
    season_index = next(
        (i for i, item in enumerate(ordered_seasons) if item.id == current_season.id),
        None,
    )
    previous_season = (
        ordered_seasons[season_index - 1]
        if season_index not in (None, 0)
        else None
    )
    next_season = (
        ordered_seasons[season_index + 1]
        if season_index is not None and season_index + 1 < len(ordered_seasons)
        else None
    )
    episodes = sorted(
        list(current_season.episodes),
        key=lambda item: (item.episode_number or 0, item.id or 0),
    )
    social_videos = SocialVideo.query.filter(
        SocialVideo.active == True,
        SocialVideo.all_videos.any(AllVideo.id == series.id)
    ).order_by(SocialVideo.sort_order.asc()).all()

    return render_template(
        "season.html",
        video=series,
        current_season=current_season,
        episodes=episodes,
        seasons=ordered_seasons,
        previous_season=previous_season,
        next_season=next_season,
        social_videos=social_videos,
        seo=build_season_seo(series, current_season, episodes),
    )


@main_bp.route("/download/<string:slug>")
def movie_download_page(slug):
    """
    Public download hub page.
    Route: /download/<slug>
    Supports both movies and series (season/episode via query args).
    """
    # Try slug first, then name as fallback
    video = AllVideo.query.filter_by(slug=slug, active=True).first()
    if not video:
        video = AllVideo.query.filter_by(name=slug, active=True).first_or_404()

    # Series support — season/episode from query args
    season  = request.args.get('season',  1, type=int)
    episode = request.args.get('episode', 1, type=int)
    det     = video.type  # 'movie' or 'series'

    current_season  = None
    current_episode = None

    if video.type == 'series' and video.series:
        current_season = Season.query.filter_by(
            series_id=video.series.id,
            season_number=season
        ).first()
        if current_season:
            current_episode = Episode.query.filter_by(
                season_id=current_season.id,
                episode_number=episode
            ).first()
            if not current_episode:
                current_episode = (
                    Episode.query
                    .filter_by(season_id=current_season.id)
                    .order_by(Episode.episode_number.asc())
                    .first()
                )
            if current_episode:
                episode = current_episode.episode_number

    # Sidebar data (cached)
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()

    # Related content - Phase 2: 12 items for better pages/session
    genre_ids = [g.id for g in video.genres]
    suggested = (
        AllVideo.query
        .options(defer(AllVideo.video_qualities))
        .join(AllVideo.genres)
        .filter(Genre.id.in_(genre_ids), AllVideo.id != video.id, AllVideo.active == True)
        .distinct().limit(12).all()
    )
    if len(suggested) < 12:
        extra = AllVideo.query.filter(
            AllVideo.id != video.id,
            ~AllVideo.id.in_([s.id for s in suggested]),
            AllVideo.active == True
        ).order_by(func.random()).limit(12 - len(suggested)).all()
        suggested.extend(extra)

    # Social videos linked to this movie/series
    social_videos = SocialVideo.query.filter(
        SocialVideo.active == True,
        SocialVideo.all_videos.any(AllVideo.id == video.id)
    ).order_by(SocialVideo.sort_order.asc()).all()

    seo = build_video_seo(video, season=current_season, episode=current_episode)
    # This convenience URL contains the same title information as the primary
    # detail URL. Keep it usable, but prevent two URLs competing in search.
    seo["robots"] = "noindex,follow"

    return render_template(
        "movie_download.html",
        video=video,
        det=det,
        season=season,
        episode=episode,
        current_season=current_season,
        current_episode=current_episode,
        suggested=suggested,
        trending_series=series_trend,
        trending_movie=movie_trend,
        seo=seo,
        trending_trailers=trending_trailers,
        social_videos=social_videos,
        follow_links=social_follow_links(),
        today=(datetime.utcnow() + timedelta(hours=1)).date(),
        dark=True,
    )


@main_bp.route("/download/<type>/<int:id>")
@main_bp.route("/download/<type>/<int:id>/<int:season>/<int:episode>")
def download_dispatcher(type, id, season=None, episode=None):
    BRAND_TAG = "[MaxCinema.name.ng]"
    
    # --- 1. Fetch Media Object ---
    if type == "movie":
        video = AllVideo.query.filter_by(id=id, active=True).first_or_404()
        base_name = slugify(video.name)
    
    elif type == "series":
        video = Episode.query.get_or_404(id)
        # Hierarchy: Episode -> Season -> Series
        series_title = video.season.series.all_video.name
        base_name = f"{slugify(series_title)}_S{video.season.season_number:02d}E{video.episode_number:02d}"
    else:
        return "Invalid type", 400

    # --- 2. Determine Audio Type (Sub vs Dub) 🟢 ---
    audio_type = request.args.get('audio') # Get ?audio=dub from URL
    is_dub = (audio_type == 'dub')

    if is_dub:
        # Use the NEW column
        target_link = video.dub_download_link
        filename_suffix = "-ENG-DUB"
    else:
        # Use the STANDARD column
        target_link = video.download_link
        filename_suffix = ""

    # --- 3. Validate Link Exists ---
    if not target_link:
        flash("This audio version is not available yet.", "error")
        # Send user back to the movie page
        if type == 'movie':
            return redirect(url_for(
                "main.movie_details",
                det="movie",
                name=video_slug(video),
                id=video.id,
            ))
        else:
            series_video = video.season.series.all_video
            return redirect(url_for(
                "main.series_details",
                det="series",
                name=video_slug(series_video),
                id=series_video.id,
                season=season or 1,
                episode=episode or 1,
            ))

    # --- 4. Generate Clean Filename ---
    # Result: "[MaxCinema.name.ng]_Jujutsu-Kaisen-ENG-DUB.mp4"
    full_clean_name = f"{BRAND_TAG}_{base_name}{filename_suffix}"

    # --- 5. Increment Download Counters (Only once per click) ---
    try:
        video.downloads = (video.downloads or 0) + 1
    
        if type == "series":
            parent_video = video.season.series.all_video
            parent_video.downloads = (parent_video.downloads or 0) + 1
    
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"Error tracking download: {e}")

    # --- 6. Select Server ---
    # Get the assigned server (just to check the type)
    assigned_server = video.storage_server
    if not assigned_server or not assigned_server.active:
        return "Storage server not found or inactive", 404

    server_type = assigned_server.server_type.lower()

    # =====================================================
    # 🚀 TELEGRAM LOAD BALANCER
    # =====================================================
    if server_type == "telegram":
        telegram_pool = StorageServer.query.filter_by(server_type="telegram", active=True).all()

        if not telegram_pool:
            return "No active Telegram servers available", 503

        # Pick random worker
        selected_server = random.choice(telegram_pool)

        base = selected_server.base_url.rstrip("/")
        file_hash = target_link.strip() # 👈 Uses the selected link (Dub or Sub)
        
        # Pass the smart filename to the bot
        final_url = f"{base}/watch/{file_hash}?name={quote(full_clean_name, safe='')}"
        
        return redirect(final_url)

    # =====================================================
    # BYTESCALE
    # =====================================================
    elif server_type == "bytescale":
        # Redirect to your bytescale handler
        if type == "movie":
            return redirect(url_for("main.movie_start_download", type="movie", name=video.name, id=id))
        else:
            # Note: You might need to update movie_start_download to handle Dubs if you use Bytescale
            clean_name = f"{video.season.series.all_video.name}_S{season}E{episode}"
            return redirect(url_for("main.movie_start_download", type="series", name=clean_name, id=id, season=season, episode=episode))

    # =====================================================
    # OTHER SERVERS (Direct Redirects)
    # =====================================================
    elif server_type in ["gofile", "terabox", "streamwish", "doodstream"]:
        link = target_link.strip()
        
        if link.startswith("http"):
            return redirect(link)

        base = assigned_server.base_url.rstrip("/")
        path = link.lstrip("/")
        final_url = f"{base}/{path}"

        return redirect(final_url)

    # =====================================================
    # DEFAULT FALLBACK
    # =====================================================
    else:
        base = assigned_server.base_url.rstrip("/")
        path = target_link.lstrip("/")
        final_url = f"{base}/{path}"

        return redirect(final_url)


CHUNK_SIZE = 1024 * 1024  # 1 MB

@main_bp.route("/<type>/<name>/<int:id>/start")
@main_bp.route("/<type>/<name>/<int:id>/<season>/<episode>/start")
def movie_start_download(type, name, id, season=None, episode=None):
    """
    Specific Route for Bytescale Proxying.
    We only come here if the Dispatcher sent us.
    """
    
    # --- 1. Fetch Video ---
    if type == "movie":
        video = AllVideo.query.filter_by(id=id, active=True).first_or_404()
        clean_name = video.name
    else:
        video = Episode.query.get_or_404(id)
        clean_name = f"{video.season.series.all_video.name}_S{season}E{episode}"

    # --- 2. Construct Filename for User Download ---
    filename_in_db = (video.download_link or "").strip()
    if not filename_in_db or not video.storage_server or not video.storage_server.base_url:
        abort(404)
    root, ext = os.path.splitext(filename_in_db)
    if not ext: ext = ".mp4"
    
    output_filename = secure_filename(f"{clean_name}{ext}")

    # --- 3. Build The Source Link ---
    base = video.storage_server.base_url.rstrip('/')
    path = filename_in_db.lstrip('/')
    source_url = f"{base}/{path}"
    direct_url = source_url # Default if API fails

    # --- 4. BYTESCALE API LOGIC ---
    try:
        api_key = video.storage_server.api_key
        # Fallback to app config if server key is missing
        if not api_key:
            api_key = current_app.config.get("BYTESCALE_API_KEY")

        if api_key:
            headers_api = {"Authorization": f"Bearer {api_key}"}
            # Generate a temporary download URL from Bytescale
            resp = requests.post(
                "https://api.bytescale.com/v1/files/generate_download_url",
                json={"url": source_url},
                headers=headers_api,
                timeout=10
            )
            if resp.status_code == 200:
                direct_url = resp.json().get("download_url", source_url)
                print("Using Bytescale Generated URL")
    except Exception as e:
        print(f"Bytescale API Error: {e}")

    # --- 5. PROXY STREAMING ---
    # We stream the data so we can force the filename header
    
    try:
        head = requests.head(direct_url, allow_redirects=True, timeout=10)
        total_size = int(head.headers.get("Content-Length", 0))
    except:
        total_size = 0

    range_header = request.headers.get("Range", None)
    start = 0
    end = total_size - 1 if total_size > 0 else 0
    status_code = 200

    if range_header and total_size > 0:
        try:
            range_val = range_header.strip().split("=")[1]
            start = int(range_val.split("-")[0])
            if "-" in range_val and range_val.split("-")[1]:
                 end_val = int(range_val.split("-")[1])
                 if end_val < total_size:
                     end = end_val
            status_code = 206
        except:
            start = 0

    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": f'attachment; filename="{output_filename}"',
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1)
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"

    def generate():
        try:
            with requests.get(
                direct_url,
                stream=True,
                headers={"Range": f"bytes={start}-{end}"},
                timeout=15
            ) as r:
                r.raise_for_status()
                for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                    yield chunk
        except Exception as e:
            print(f"Stream broken: {e}")

    return Response(stream_with_context(generate()), status=status_code, headers=headers)

@main_bp.route("/trailers/<string:det>/<string:name>")
def watch_trailer(det="trailer_watch", name=None):
    if det != "trailer_watch":
        abort(404)
    dark = True

    trailer = Trailer.query.filter_by(slug=name).first_or_404()
    up_next = get_up_next(trailer)
    trending_trailers = Trailer.query.order_by(Trailer.views.desc()).limit(5).all()

    # Count only top-level
    num_comment = Comment.query.filter_by(
        trailer_id=trailer.id,
        parent_id=None
    ).count()

    # Increase views
    trailer.views += 1
    db.session.commit()

    # Load only main comments (NO replies)
    comments = Comment.query.filter_by(
        trailer_id=trailer.id,
        parent_id=None
    ).order_by(Comment.date_added.desc()).all()
    pinned_admin_comment = (Comment.query
        .filter_by(trailer_id=trailer.id, parent_id=None)
        .filter(Comment.name.like('[ADMIN] %'))
        .order_by(Comment.date_added.desc())
        .first())
    comment_badges = build_comment_badges()

    return render_template(
        "trailer_watch.html",
        trailer=trailer,
        comments=comments,
        pinned_admin_comment=pinned_admin_comment,
        dark=dark,
        up_next=up_next,
        num_comment=num_comment,
        trending_trailers=trending_trailers,
        comment_badges=comment_badges,
        seo=build_trailer_seo(trailer),
    )


@main_bp.route("/trending", defaults={"type": "all"})
@main_bp.route("/trending/<string:type>")
def trending(type="all"):
    # The old /trending/movie, /trending/series, and /trending/all URLs rendered the exact
    # same page. Consolidate them to one URL so they do not split authority.
    if type != "all" or request.path.rstrip("/") == "/trending/all":
        return redirect(url_for("main.trending"), code=301)

    series_trend = AllVideo.query.filter_by(trending=True, type="series", active=True).limit(10).all()
    movie_trend = AllVideo.query.filter_by(trending=True, type="movie", active=True).limit(10).all()
    trending_action = AllVideo.query.join(AllVideo.genres).filter(AllVideo.type == "movie", AllVideo.trending==True, Genre.name=="Action", AllVideo.active == True).order_by(AllVideo.date_added.desc()).limit(10).all()
    trending_animation = AllVideo.query.join(AllVideo.genres).filter(AllVideo.trending == True, Genre.name=="Animation", AllVideo.active == True).order_by(AllVideo.date_added.desc()).limit(10).all()
    trending_sci_fi = AllVideo.query.join(AllVideo.genres).filter(AllVideo.trending == True, Genre.name=="Science Fiction", AllVideo.active == True).order_by(AllVideo.date_added.desc()).limit(10).all()
    old_but_gold = AllVideo.query.filter(
        AllVideo.type == "movie",
        AllVideo.year_produced <= 2020,
        AllVideo.rating >= 4,
        AllVideo.active == True
    ).order_by(AllVideo.rating.desc()).limit(10).all()
        

    get_started_items = (
        AllVideo.query
            .filter(
                or_(
                    # Movies: short length
                    (AllVideo.type == "movie") & (AllVideo.length <= "1h 59m"),

                    # Series: few seasons (you could store num_seasons on AllVideo if you want)
                    (AllVideo.type == "series") & (AllVideo.series.has(Series.num_seasons <= 2))
                ),
                AllVideo.active == True
            )
            .order_by(AllVideo.views.desc())  # popular first
            .limit(10)
            .all()
    )
    seo = build_collection_seo(
        title="Trending Movies & TV Series",
        description="Explore the movies, TV series, anime, and classics trending on MaxCinema.",
        canonical_path=url_for("main.trending"),
        items=[*movie_trend, *series_trend, *trending_action, *trending_animation],
        keywords=["trending movies", "trending TV series", "anime", "classic movies"],
    )
    return render_template(f"trending.html", old_but_gold=old_but_gold, get_started_items=get_started_items, trending_series=series_trend, trending_movie=movie_trend, trending_actions=trending_action, trending_animations=trending_animation, trending_sci_fic=trending_sci_fi, seo=seo)

@main_bp.route("/trailers", defaults={"page": 1})
@main_bp.route("/trailers/<int:page>")
def trailer(page=1):
    if page < 1:
        abort(404)
    if page == 1 and request.path.rstrip("/") == "/trailers/1":
        return redirect(url_for("main.trailer"), code=301)
    dark = True
    trending_trailers = Trailer.query.order_by(Trailer.views.desc()).limit(5).all()
    trailers = True
    per_page = 24
    videos = Trailer.query.order_by(Trailer.date_added.desc()).paginate(page=page, per_page=per_page)
    seo = build_collection_seo(
        title="Latest Movie & TV Trailers",
        description="Watch the latest movie and TV series trailers, teasers, and previews on MaxCinema.",
        canonical_path=url_for("main.trailer", page=page) if page > 1 else url_for("main.trailer"),
        keywords=["movie trailers", "TV trailers", "new trailers"],
        page=page,
    )
    return render_template("trailers.html", dark=dark, videos=videos, per_page=per_page, page=page, trailers=trailers, trending_trailers=trending_trailers, seo=seo)


@main_bp.route("/watch_download/<type>/<name>/<int:id>")
@main_bp.route("/watch_download/<type>/<name>/<int:id>/<season>/<episode>")
def movie_stream_download(type, name, id, season=None, episode=None):
    

    if type == "movie":
        video = AllVideo.query.filter_by(id=id, active=True).first_or_404()
    else:
        video = Episode.query.get_or_404(id)

    # Choose best default quality (prioritize 720p > 1080p > 480p > 360p)
    for q in ["720p", "1080p", "480p", "360p"]:
        if getattr(video, f"video_{q}", None):
            default_quality = q
            break
    else:
        default_quality = None  # No video available

    if not default_quality:
        return "No available video for streaming", 404
    
    if type == "movie":
        return redirect(url_for("main.movie_download", type=type, id=id, name=name, quality=default_quality))
    else:
        return redirect(url_for("main.series_download", type=type, name=name, id=id, season=season, episode=episode))

@main_bp.route("/watch_movie/<type>/<name>/<int:id>")
def movie_download(type, name, id):
    series_trend = AllVideo.query.filter_by(trending=True, type="series", active=True).order_by(AllVideo.views.desc()).limit(6).all()
    movie_trend = AllVideo.query.filter_by(trending=True, type="movie", active=True).order_by(AllVideo.views.desc()).limit(6).all()
    trending_trailers = Trailer.query.order_by(Trailer.views.desc()).limit(5).all()
    movie = AllVideo.query.filter_by(id=id, active=True).first_or_404()

    # Get the best available quality

    
    genre_ids=[g.id for g in movie.genres]
    suggested = AllVideo.query.options(defer(AllVideo.video_qualities)).join(AllVideo.genres).filter(Genre.id.in_(genre_ids), AllVideo.id != id).distinct().limit(12).all()

    more_needed = max(0, 12 - len(suggested))
    if more_needed:
        extra = AllVideo.query.filter(AllVideo.id != id, ~AllVideo.id.in_([m.id for m in suggested]), AllVideo.active == True)\
            .order_by(func.random()).limit(more_needed).all()
        suggested.extend(extra)
    seo = build_video_seo(movie)
    seo["robots"] = "noindex,follow"
    return render_template("stream.html", video=movie, suggested=suggested, id=id, type=type, trending_series=series_trend, trending_movie=movie_trend, trending_trailers=trending_trailers, seo=seo)


@main_bp.route("/watch_series/<type>/<name>/<int:id>/s<season>/e<int:episode>")
def series_download(type, name, id, season, episode):
    try:
        season_num = int(season)
    except (TypeError, ValueError):
        abort(404)

    ep = Episode.query.get_or_404(id)
    if not ep.season or not ep.season.series or not ep.season.series.all_video:
        abort(404)
    series_video = ep.season.series.all_video
    if not series_video.active:
        abort(404)

    # Trending lists
    series_trend = AllVideo.query.filter_by(trending=True, type="series", active=True).order_by(AllVideo.views.desc()).limit(6).all()
    movie_trend = AllVideo.query.filter_by(trending=True, type="movie", active=True).order_by(AllVideo.views.desc()).limit(6).all()
    trending_trailers = Trailer.query.order_by(Trailer.views.desc()).limit(5).all()

    genre_ids = [g.id for g in series_video.genres]
    suggested = []
    if genre_ids:
        suggested = (
            AllVideo.query.options(defer(AllVideo.video_qualities))
            .join(AllVideo.genres)
            .filter(Genre.id.in_(genre_ids), AllVideo.id != series_video.id, AllVideo.active == True)
            .distinct()
            .limit(12)
            .all()
        )
    more_needed = max(0, 12 - len(suggested))
    if more_needed:
        extra = (
            AllVideo.query.filter(
                AllVideo.id != series_video.id,
                ~AllVideo.id.in_([m.id for m in suggested]),
                AllVideo.active == True,
            )
            .order_by(func.random())
            .limit(more_needed)
            .all()
        )
        suggested.extend(extra)

    qualities = ep.video_qualities or {}
    seo = build_video_seo(series_video, season=ep.season, episode=ep)
    seo["robots"] = "noindex,follow"
    return render_template(
        "stream.html",
        video=series_video,
        episode_obj=ep,
        suggested=suggested,
        qualities=qualities,
        id=series_video.id,
        type=type,
        season=season_num,
        episode=int(episode),
        trending_series=series_trend,
        trending_movie=movie_trend,
        trending_trailers=trending_trailers,
        seo=seo,
    )

@main_bp.route("/nav/all_movies/<int:page>")
def navbar_legacy_all_movies(page):
    if page < 1:
        abort(404)
    return redirect(url_for("main.navbar", nav="all_movie", page=page), code=301)


@main_bp.route("/nav/trailers/<int:page>")
@main_bp.route("/nav/all_trailers/<int:page>")
def navbar_legacy_trailers(page):
    if page < 1:
        abort(404)
    return redirect(url_for("main.trailer", page=page), code=301)


@main_bp.route("/nav/<nav>", defaults={"page": 1})
@main_bp.route("/nav/<nav>/<int:page>")
def navbar(nav, page=1):
    if page < 1:
        abort(404)
    # Normalize historic and duplicate navigation URLs before doing queries.
    if nav == "all_movies":
        return redirect(url_for("main.navbar", nav="all_movie", page=page), code=301)
    if nav in {"trailers", "all_trailers"}:
        return redirect(url_for("main.trailer", page=page), code=301)
    if nav == "trending":
        return redirect(url_for("main.trending"), code=301)
    if nav not in {"all_movie", "all_series", "request"}:
        abort(404)
    if page == 1 and request.path.rstrip("/").endswith("/1"):
        return redirect(url_for("main.navbar", nav=nav), code=301)
    if nav == "request" and page > 1:
        abort(404)

    dark = False
    videos = ""
    per_page = 24
    recent_requests = MovieRequest.query.order_by(MovieRequest.date_added.desc()).limit(10).all()
    series_trend = AllVideo.query.filter_by(trending=True, type="series", active=True).order_by(AllVideo.views.desc()).limit(6).all()
    movie_trend = AllVideo.query.filter_by(trending=True, type="movie", active=True).order_by(AllVideo.views.desc()).limit(6).all()
    trending_trailers = Trailer.query.order_by(Trailer.views.desc()).limit(5).all()
    trending_action = ""
    trending_animation = ""
    trending_sci_fi = ""
    old_but_gold = ""
    get_started_items = ""
    trailers = False
    if nav == "request":
        return render_template(
            "request.html",
            dark=dark,
            nav=nav,
            recent_requests=recent_requests,
            trending_series=series_trend,
            trending_movie=movie_trend,
            trending_trailers=trending_trailers,
            seo=build_page_seo(
                title="Request a Movie or TV Series",
                description="Request a movie or TV series you would like to see on MaxCinema.",
                canonical_path=url_for("main.navbar", nav="request"),
                keywords=["movie request", "TV series request"],
            ),
        )
    if nav == "all_movie":
        videos = AllVideo.query.filter_by(type="movie", active=True).order_by(AllVideo.date_added.desc()).paginate(page=page, per_page=per_page)
    if nav == "all_series":
        videos = AllVideo.query.filter_by(type="series", active=True).order_by(AllVideo.date_added.desc()).paginate(page=page, per_page=per_page)

    label = "Latest Movies" if nav == "all_movie" else "Latest TV Series"
    seo = build_collection_seo(
        title=label,
        description=f"Browse {label.lower()} added to MaxCinema.",
        canonical_path=url_for("main.navbar", nav=nav, page=page) if page > 1 else url_for("main.navbar", nav=nav),
        items=videos.items,
        keywords=[label, "movies", "TV series"],
        page=page,
    )
    return render_template(f"{nav}.html", trailers=trailers, dark=dark, nav=nav, videos=videos, old_but_gold=old_but_gold, get_started_items=get_started_items, trending_series=series_trend, trending_movie=movie_trend, trending_actions=trending_action, trending_animations=trending_animation, trending_sci_fic=trending_sci_fi, trending_trailers=trending_trailers, seo=seo,
recent_requests=recent_requests)


@main_bp.route('/rate/<int:video_id>', methods=['GET', 'POST'])
def rate_video(video_id):
    video = AllVideo.query.get_or_404(video_id)
    ip_address = request.remote_addr or "0.0.0.0"

    if request.method == 'GET':
        avg, count = (
            db.session.query(func.avg(Rating.rating), func.count(Rating.id))
            .filter(Rating.video_id == video.id)
            .first()
        )
        breakdown = get_rating_breakdown(video.id)
        return jsonify({
            'average_rating': round(float(avg or 0), 2),
            'num_votes': int(count or 0),
            'breakdown': breakdown
        })

    data = request.get_json(silent=True) or {}
    new_rating = int(data.get('rating', 0))

    if new_rating < 1 or new_rating > 5:
        return jsonify({'error': 'Invalid rating'}), 400

    # Check if this IP already rated
    existing = Rating.query.filter_by(video_id=video.id, ip_address=ip_address).first()
    if existing:
        existing.rating = new_rating  # UPDATE rating if IP exists
    else:
        rating = Rating(video_id=video.id, ip_address=ip_address, rating=new_rating)
        db.session.add(rating)

    db.session.commit()

    # Recalculate average rating in a single aggregate query
    avg, count = (
        db.session.query(func.avg(Rating.rating), func.count(Rating.id))
        .filter(Rating.video_id == video.id)
        .first()
    )

    video.rating = round(float(avg or 0), 2)
    video.num_votes = int(count or 0)
    db.session.commit()

    breakdown = get_rating_breakdown(video.id)

    return jsonify({
        'average_rating': video.rating,
        'num_votes': video.num_votes,
        'breakdown': breakdown
    })  


def _comment_spam_guard(scope: str, text: str):
    """
    Lightweight session-based anti-spam:
    - 12s cooldown between submissions in same scope.
    - duplicate message blocked for 10 minutes in same scope.
    """
    now_ts = int(time.time())
    min_interval = 12
    duplicate_window = 600
    clean_text = (text or "").strip().lower()
    text_hash = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

    last_ts_key = f"{scope}_last_ts"
    last_hash_key = f"{scope}_last_hash"
    last_hash_ts_key = f"{scope}_last_hash_ts"

    last_ts = session.get(last_ts_key, 0)
    last_hash = session.get(last_hash_key)
    last_hash_ts = session.get(last_hash_ts_key, 0)

    if now_ts - last_ts < min_interval:
        wait_for = min_interval - (now_ts - last_ts)
        return f"Please wait {wait_for}s before posting again."

    if last_hash == text_hash and (now_ts - last_hash_ts) < duplicate_window:
        return "Duplicate message detected. Please post a different message."

    session[last_ts_key] = now_ts
    session[last_hash_key] = text_hash
    session[last_hash_ts_key] = now_ts
    session.modified = True
    return None

@main_bp.route('/comment/add/<int:video_id>', methods=['POST'])
@main_bp.route('/comment/add/<int:video_id>/<string:type>', methods=['POST'])
def add_comment(video_id, type="video"):
    name = (request.form.get('name') or '').strip()
    email = (request.form.get('email') or '').strip()
    text = (request.form.get('text') or '').strip()
    is_admin_user = current_user.is_authenticated and getattr(current_user, "is_admin", False)

    # Basic Validation
    if not is_admin_user and not all([name, text]):
        return jsonify({'success': False, 'error': 'Name and comment are required'}), 400

    if is_admin_user:
        admin_name = (current_user.username or 'Admin').strip()
        name = f"[ADMIN] {admin_name}"
        email = (current_user.email or email).strip()
    elif name.upper().startswith('[ADMIN]'):
        # Prevent non-admin impersonation via name prefix.
        name = name[7:].strip() or "Guest"

    # Keep DB compatibility (Comment.email is non-nullable) while making email optional in UI.
    if not email:
        email = f"anonymous+{int(time.time() * 1000)}-{random.randint(1000, 9999)}@maxcinema.local"

    spam_error = _comment_spam_guard(f"comment_add_{type}_{video_id}", text)
    if spam_error:
        return jsonify({'success': False, 'error': spam_error}), 429

    video_obj = None
    comment = None

    if type == "trailer":
        # 1. Create Comment
        comment = Comment(
            trailer_id=video_id,
            name=name,
            email=email,
            text=text,
            parent_id=None
        )
        # 2. Get Video Object
        video_obj = Trailer.query.get_or_404(video_id)
        # 3. Update Count (Incrementing is faster than counting all rows every time)
        video_obj.total_comment = (video_obj.total_comment or 0) + 1

    else: # Default to "video" (Movie/Series)
        comment = Comment(
            video_id=video_id,
            name=name,
            email=email,
            text=text,
            parent_id=None
        )
        video_obj = AllVideo.query.get_or_404(video_id)
        video_obj.total_comment = (video_obj.total_comment or 0) + 1

    # 4. Single Commit for everything
    try:
        db.session.add(comment)
        db.session.add(video_obj) # Ensure video update is tracked
        db.session.commit()
        invalidate_comment_badge_cache()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

    if type == 'trailer':
        # dark_comments.html expects 'trailer', not 'video'
        html = render_template('dark_comments.html', comment=comment, trailer=video_obj, comment_badges=build_comment_badges())
    else:
        # comments.html expects 'video'
        html = render_template('comments.html', comment=comment, video=video_obj, comment_badges=build_comment_badges())
    return jsonify({'success': True, 'html': html})


@main_bp.route('/comment/reply/<int:video_id>', methods=['POST'])
@main_bp.route('/comment/reply/<int:video_id>/<string:type>', methods=['POST'])
def reply_comment(video_id, type="video"):
    name = (request.form.get('name') or '').strip()
    email = (request.form.get('email') or '').strip()
    text = (request.form.get('text') or '').strip()
    parent_id = request.form.get('parent_id', type=int)
    is_admin_user = current_user.is_authenticated and getattr(current_user, "is_admin", False)

    if not is_admin_user and not all([name, text]):
        return jsonify({'success': False, 'error': 'Name and reply are required'}), 400

    if not parent_id:
        return jsonify({'success': False, 'error': 'Invalid parent comment'}), 400

    if is_admin_user:
        admin_name = (current_user.username or 'Admin').strip()
        name = f"[ADMIN] {admin_name}"
        email = (current_user.email or email).strip()
    elif name.upper().startswith('[ADMIN]'):
        name = name[7:].strip() or "Guest"

    if not email:
        email = f"anonymous+{int(time.time() * 1000)}-{random.randint(1000, 9999)}@maxcinema.local"

    spam_error = _comment_spam_guard(f"comment_reply_{type}_{video_id}_{parent_id}", text)
    if spam_error:
        return jsonify({'success': False, 'error': spam_error}), 429

    video_obj = None
    reply = None

    if type == "trailer":
        reply = Comment(
            trailer_id=video_id,
            name=name, email=email, text=text,
            parent_id=parent_id
        )
        video_obj = Trailer.query.get_or_404(video_id)
    else:
        reply = Comment(
            video_id=video_id,
            name=name, email=email, text=text,
            parent_id=parent_id
        )
        video_obj = AllVideo.query.get_or_404(video_id)

    try:
        db.session.add(reply)
        db.session.commit()
        invalidate_comment_badge_cache()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

    # 👇 THIS IS THE FIX 👇
    if type == 'trailer':
        html = render_template('dark_comments.html', comment=reply, trailer=video_obj, comment_badges=build_comment_badges())
    else:
        html = render_template('comments.html', comment=reply, video=video_obj, comment_badges=build_comment_badges())
    
    return jsonify({'success': True, 'html': html})


@main_bp.route('/watchlist/notify/<int:video_id>', methods=['POST'])
def watchlist_notify(video_id):
    video = AllVideo.query.filter_by(id=video_id, active=True).first_or_404()
    name = (request.form.get('name') or '').strip()
    email = (request.form.get('email') or '').strip().lower()
    telegram = (request.form.get('telegram') or '').strip()

    if not email and not telegram:
        return jsonify({'success': False, 'error': 'Provide email or Telegram username.'}), 400

    existing = WatchlistNotify.query.filter_by(
        video_id=video.id,
        email=email or None,
        telegram=telegram or None
    ).first()
    if existing:
        return jsonify({'success': True, 'message': 'You are already on this notify list.'})

    try:
        db.session.add(WatchlistNotify(
            video_id=video.id,
            name=name or None,
            email=email or None,
            telegram=telegram or None,
            source="web"
        ))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

    return jsonify({'success': True, 'message': 'Added. We will notify you when it drops.'})


@main_bp.route('/poll/vote/<int:poll_id>', methods=['POST'])
def vote_poll(poll_id):
    poll = WeeklyPoll.query.get_or_404(poll_id)
    option_id = request.form.get('option_id', type=int)
    if not option_id:
        return jsonify({'success': False, 'error': 'Option is required'}), 400

    option = WeeklyPollOption.query.filter_by(id=option_id, poll_id=poll.id).first()
    if not option:
        return jsonify({'success': False, 'error': 'Invalid option'}), 400

    if not session.get('poll_voter_token'):
        session['poll_voter_token'] = hashlib.sha256(
            f"{request.remote_addr}-{time.time()}-{random.randint(1000, 9999)}".encode("utf-8")
        ).hexdigest()[:40]
        session.modified = True

    voter_token = session.get('poll_voter_token')
    already_voted = WeeklyPollVote.query.filter_by(poll_id=poll.id, voter_token=voter_token).first()
    if already_voted:
        return jsonify({'success': False, 'error': 'You already voted in this poll.'}), 409

    try:
        option.votes = (option.votes or 0) + 1
        db.session.add(WeeklyPollVote(
            poll_id=poll.id,
            option_id=option.id,
            voter_token=voter_token,
            ip_address=request.remote_addr
        ))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

    totals = {opt.id: (opt.votes or 0) for opt in poll.options}
    total_votes = sum(totals.values())
    return jsonify({'success': True, 'totals': totals, 'total_votes': total_votes})

@main_bp.route("/admin/uploads")
@login_required
@admin_required
def admin_uploads():

    # Get all videos and episodes
    movies = AllVideo.query.order_by(AllVideo.id.desc()).all()
    episodes = Episode.query.order_by(Episode.id.desc()).all()

    return render_template("download.html", movies=movies, episodes=episodes)

_sitemap_cache = {"xml": None, "timestamp": 0.0, "etag": None}


def _sitemap_lastmod(item, fallback=None):
    value = (
        getattr(item, "updated_at", None)
        or getattr(item, "date_added", None)
        or getattr(item, "release_date", None)
        or fallback
    )
    return value.strftime("%Y-%m-%d") if value else None


def _sitemap_urls():
    """Build sitemap entries for indexable pages only.

    The previous version listed every episode, so 7,500+ near-identical URLs
    were submitted for indexing while Google kept rejecting them. The sitemap
    now mirrors the robots policy: movies, series entries, season hubs and the
    episodes that actually have enough unique content.
    """
    host = get_site_base_url()
    urls = []
    seen_locs = set()

    def add(loc, lastmod=None, changefreq="weekly", priority="0.7"):
        if not loc:
            return
        # url_for() is relative in production but absolute when SERVER_NAME is
        # configured; normalise so the host is never doubled.
        if not loc.startswith(("http://", "https://")):
            loc = f"{host}{loc}"
        if loc in seen_locs:
            return
        seen_locs.add(loc)
        entry = {"loc": loc, "changefreq": changefreq, "priority": priority}
        if lastmod:
            entry["lastmod"] = lastmod
        urls.append(entry)

    add("/", None, "daily", "1.0")
    add(url_for('main.navbar', nav='all_movie'), None, "daily", "0.9")
    add(url_for('main.navbar', nav='all_series'), None, "daily", "0.9")
    add(url_for('main.featured'), None, "daily", "0.8")
    add("/social", None, "weekly", "0.7")
    add(url_for('main.trending'), None, "daily", "0.8")
    add(url_for('main.trailer'), None, "daily", "0.7")
    add(url_for('main.release_calendar'), None, "daily", "0.6")
    add(url_for('main.street_fighter_guide'), None, "monthly", "0.6")
    add(url_for('main.contact_us'), None, "monthly", "0.4")
    add(url_for('main.privacy'), None, "yearly", "0.3")
    add(url_for('main.dcma'), None, "yearly", "0.3")

    movies = (
        AllVideo.query
        .filter_by(type="movie", active=True)
        .order_by(AllVideo.date_added.desc())
        .limit(5000)
        .all()
    )
    for movie in movies:
        if movie.id in DUPLICATE_MOVIE_REDIRECTS:
            continue
        if movie_is_indexable(movie):
            add(video_url(movie), _sitemap_lastmod(movie), "weekly", "0.8")

    all_episodes = (
        Episode.query
        .options(
            joinedload(Episode.season)
            .joinedload(Season.series)
            .joinedload(Series.all_video)
        )
        .join(Season, Episode.season_id == Season.id)
        .join(Series, Season.series_id == Series.id)
        .join(AllVideo, Series.all_video_id == AllVideo.id)
        .filter(AllVideo.active.is_(True))
        .order_by(
            AllVideo.id.asc(),
            Season.season_number.asc(),
            Episode.episode_number.asc(),
        )
        .limit(30000)
        .all()
    )

    episodes_by_season = {}
    first_episode_by_series = {}
    for episode in all_episodes:
        season = getattr(episode, "season", None)
        series = getattr(season, "series", None) if season else None
        video = getattr(series, "all_video", None) if series else None
        if not video or not season:
            continue
        episodes_by_season.setdefault(season.id, []).append(episode)
        first_episode_by_series.setdefault(video.id, (season, episode))

    series_videos = (
        AllVideo.query
        .filter_by(type="series", active=True)
        .order_by(AllVideo.date_added.desc())
        .limit(2000)
        .all()
    )
    for video in series_videos:
        entry = first_episode_by_series.get(video.id)
        if not entry:
            continue
        season, episode = entry
        if episode_is_indexable(video, season, episode):
            add(
                video_url(video, season.season_number, episode.episode_number),
                _sitemap_lastmod(video),
                "weekly",
                "0.8",
            )

    indexable_season_ids = set()
    for episode in all_episodes:
        season = getattr(episode, "season", None)
        series = getattr(season, "series", None) if season else None
        video = getattr(series, "all_video", None) if series else None
        if not video or not season:
            continue
        if episode_is_indexable(video, season, episode):
            indexable_season_ids.add(season.id)

    all_seasons = (
        Season.query
        .options(joinedload(Season.series).joinedload(Series.all_video))
        .join(Series, Season.series_id == Series.id)
        .join(AllVideo, Series.all_video_id == AllVideo.id)
        .filter(AllVideo.active.is_(True))
        .order_by(AllVideo.id.asc(), Season.season_number.asc())
        .limit(5000)
        .all()
    )
    for season in all_seasons:
        series = getattr(season, "series", None)
        video = getattr(series, "all_video", None) if series else None
        if not video:
            continue
        if season.id not in indexable_season_ids:
            continue
        season_episodes = episodes_by_season.get(season.id, [])
        if season_is_indexable(video, season, season_episodes):
            add(
                season_url(video, season.season_number),
                _sitemap_lastmod(season),
                "weekly",
                "0.7",
            )

    seen = set()
    for episode in all_episodes:
        season = getattr(episode, "season", None)
        series = getattr(season, "series", None) if season else None
        video = getattr(series, "all_video", None) if series else None
        if not video or not season:
            continue
        if season.season_number == 1 and episode.episode_number == 1:
            continue
        key = (video.id, season.season_number, episode.episode_number)
        if key in seen:
            continue
        seen.add(key)
        if episode_is_indexable(video, season, episode):
            add(
                video_url(video, season.season_number, episode.episode_number),
                _sitemap_lastmod(episode, getattr(season, "release_date", None)),
                "weekly",
                "0.7",
            )

    trailers = Trailer.query.order_by(Trailer.date_added.desc()).limit(500).all()
    for trailer in trailers:
        add(
            url_for('main.watch_trailer', det='trailer_watch', name=trailer.slug),
            _sitemap_lastmod(trailer),
            "monthly",
            "0.6",
        )

    return urls


@main_bp.route('/sitemap.xml')
def sitemap():
    """Cached dynamic sitemap of indexable URLs only."""
    try:
        ttl = int(current_app.config.get("SEO_SITEMAP_CACHE_TTL", 3600) or 3600)
    except (TypeError, ValueError):
        ttl = 3600
    ttl = max(60, ttl)

    now = time.time()
    if (
        not _sitemap_cache["xml"]
        or (now - _sitemap_cache["timestamp"]) > ttl
    ):
        xml_content = render_template("sitemap.xml", urls=_sitemap_urls())
        etag = hashlib.sha1(xml_content.encode("utf-8")).hexdigest()
        _sitemap_cache.update({
            "xml": xml_content,
            "timestamp": now,
            "etag": etag,
        })

    response = make_response(_sitemap_cache["xml"])
    response.headers["Content-Type"] = "application/xml; charset=utf-8"
    response.headers["Cache-Control"] = (
        f"public, max-age={ttl}, stale-while-revalidate=86400"
    )
    response.set_etag(_sitemap_cache["etag"])
    return response.make_conditional(request)

@main_bp.route("/sitemap")
def sitemap_page():
    # 1. Fetch Movies
    movies = AllVideo.query.filter_by(type="movie", active=True).order_by(AllVideo.date_added.desc()).all()

    # 2. Fetch Series (This returns a list of AllVideo objects)
    series_list = AllVideo.query.filter_by(type="series", active=True).order_by(AllVideo.date_added.desc()).all()

    # 3. Fetch Trailers
    trailers = Trailer.query.order_by(Trailer.date_added.desc()).all()
    return render_template("sitemap.html",
                           movies=movies,
                           series_list=series_list,
                           trailers=trailers)


@main_bp.route('/request/movie', methods=['POST'])
def request_movie():
    name = request.form.get('name')
    email = request.form.get('email')
    movie_name = request.form.get('movie_name')
    description = request.form.get('description')

    # Basic Validation
    if not all([name, email, movie_name]):
        return jsonify({'success': False, 'error': 'Name, Email, and Movie Name are required'}), 400

    new_request = MovieRequest(
        name=name,
        email=email,
        movie_name=movie_name,
        description=description,
        status='Pending'
    )

    try:
        db.session.add(new_request)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Request submitted successfully!'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500



@main_bp.route('/live_search')
def live_search():
    """
    Returns the top 5 matches as JSON for the dropdown.
    """
    query = request.args.get("q", "").strip()
    
    # If empty, return nothing
    if not query or len(query) < 2:
        return jsonify([])

    search_filter = live_search_filter(query)
    if search_filter is None:
        return jsonify([])

    order_clauses = [clause for clause in (title_hit_first(query),) if clause is not None]
    order_clauses.append(AllVideo.views.desc())
    results = AllVideo.query.filter(search_filter, AllVideo.active.is_(True))\
              .order_by(*order_clauses)\
              .limit(5).all()

    # Convert database objects to a simple JSON list
    suggestions = []
    for video in results:
        suggestions.append({
            "name": video.name,
            "image": video.image, # Ensure you have this column or use a placeholder
            "year": video.date_added.year,
            "url": video_entry_url(video)
        })

    return jsonify(suggestions)


from sqlalchemy import text  # Ensure this is imported at the top

@main_bp.route('/learn-tech')
def learn_tech():
    series_trend, movie_trend, trending_trailers = get_sidebar_data_safe()
    return render_template("learn_tech.html", trending_series=series_trend, trending_movie=movie_trend, trending_trailers=trending_trailers)

@main_bp.route('/api/leads/submit', methods=['POST'])
def submit_course_lead():
    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()
    email = data.get('email', '').strip()
    phone = data.get('phone', '').strip()
    course_interest = data.get('course_interest', '').strip()

    if not name or not email or not course_interest:
        return jsonify({'success': False, 'error': 'Name, email, and course interest are required'}), 400

    try:
        new_lead = CourseLead(
            name=name,
            email=email,
            phone=phone,
            course_interest=course_interest
        )
        db.session.add(new_lead)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Lead saved successfully'})
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error saving lead: {e}")
        return jsonify({'success': False, 'error': 'Internal server error'}), 500

@main_bp.route('/ping')
def ping():
    # =========================================================
    # ✅ OPTION 1: LIGHTWEIGHT PING (ACTIVE)
    # This keeps your Flask App awake, but lets Neon DB sleep.
    # This is CRITICAL for the Free Tier (saves your 100 hours).
    # =========================================================
    return "App is awake (DB Sleeping)", 200


@main_bp.route('/track/event', methods=['POST'])
def track_event():
    payload = request.get_json(silent=True) or {}
    event = (payload.get('event') or '').strip().lower()
    target = (payload.get('target') or '').strip()[:120]
    page = (payload.get('page') or '').strip()[:240]

    allowed = {
        'download_click',
        'search_submit',
        'request_submit',
        'share_click',
        'social_cta_click',
    }
    if event not in allowed:
        return jsonify({'success': False, 'error': 'Invalid event'}), 400

    current_app.logger.info(
        "analytics_event event=%s target=%s page=%s ip=%s ua=%s",
        event,
        target,
        page,
        request.remote_addr,
        request.headers.get('User-Agent', '')[:180]
    )

    # Persist when table exists; keep endpoint resilient if migration is pending.
    try:
        db.session.add(AnalyticsEvent(
            event=event,
            target=target,
            page=page,
            ip_address=request.remote_addr,
            user_agent=request.headers.get('User-Agent', '')[:180]
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()

    return jsonify({'success': True}), 200


    # =========================================================
    # ❌ OPTION 2: HEAVY PING (OLD CODE - COMMENTED OUT)
    # This wakes up the Database every time. 
    # WARNING: This will use up your 100 hours in 4 days.
    # Only uncomment this if you start paying for a Database.
    # =========================================================
    # try:
    #     # 1. Try to wake the DB with a tiny, zero-cost query
    #     db.session.execute(text("SELECT 1"))
    #     return "OK (DB Awake)", 200
    # except Exception as e:
    #     # 2. If Neon is sleeping or erroring, CATCH the error.
    #     # Do not let the app crash.
    #     print(f"Ping managed a DB Error: {e}")
    #
    #     # 3. CRITICAL: Rollback the session so the NEXT user doesn't get an error
    #     db.session.rollback()
    #
    #     # 4. Return OK anyway so Cron Job doesn't get red alerts
    #     return "OK (DB Reset)", 200


# # ---------------- Dashboard ----------------
# @main_bp.route("/admin")
# @login_required
# @admin_required
# def admin_dashboard():
#     movies_count = AllVideo.query.filter_by(type="movie").count()
#     series_count = Series.query.count()
#     episodes_count = Episode.query.count()
#     genres_count = Genre.query.count()
#     servers_count = StorageServer.query.count()
#     return render_template("admin/dashboard.html",
#                            movies_count=movies_count,
#                            series_count=series_count,
#                            episodes_count=episodes_count,
#                            genres_count=genres_count,
#                            servers_count=servers_count)



# if __name__ == '__main__':
#     with app.app_context():
#         db.create_all()
        # video = Episode.query.all()
        # d = AllVideo.query.get_or_404(1).date_added
        # for v in video:
        #     v.date_added = d
        #     db.session.commit()
        
        # edit = Series.query.get(9)
        # edit.seasons[-1].completed = True
        # db.session.commit()
        # safe_populate()
        
        
        # for movie in AllVideo.query.limit(60).all():
        #     movie.download_link = "https://upcdn.io/W23MTTR/raw/Mr%20Beast%E2%80%99s%20insane%20%241%20million%20challenge.mp4"
        # db.session.commit()

        # # For Episode
        # for ep in Episode.query.all():
        #     ep.update_video_qualities()
        # db.session.commit()
        # videos = AllVideo.query.all()
        # for video in videos:
        #     if not video.slug:
        #         video.slug = slugify(video.name)
        # db.session.commit()
        # generate_sitemap()
        # existing = StorageServer.query.filter_by(name="Bytescale").first()
        # if not existing:
        #     bytescale_server = StorageServer(
        #         name="Bytescale",
        #         server_type="bytescale",
        #         active=True
        #     )
        #     db.session.add(bytescale_server)
        #     db.session.commit()
        #     print("Bytescale storage server added successfully.")
        # else:
        #     print("Bytescale storage server already exists.")

        # Get Bytescale server
        # bytescale_server = StorageServer.query.filter_by(name="Bytescale").first()
        # if not bytescale_server:
        #     raise ValueError("Bytescale server not found. Add it first.")

        # # Update all movies
        # AllVideo.query.update({AllVideo.storage_server_id: bytescale_server.id})

        # # Update all episodes
        # Episode.query.update({Episode.storage_server_id: bytescale_server.id})

        # # Commit changes
        # db.session.commit()

        # print("All videos and episodes assigned to Bytescale server.")

        # video = AllVideo.query.get(60)

        # if video:
        #     # Delete related Ratings
        #     Rating.query.filter_by(video_id=video.id).delete()

        #     # Delete related Comments
        #     Comment.query.filter_by(video_id=video.id).delete()

        #     # Remove from VideoGenre association table
        #     video.genres = []

        #     # Delete associated Movie or Series objects
        #     if video.movie:
        #         db.session.delete(video.movie)
        #     if video.series:
        #         # Delete all seasons and episodes via cascade
        #         db.session.delete(video.series)

        #     # Delete from RecentItem if it exists
        #     RecentItem.query.filter_by(video_id=video.id).delete()

        #     # Finally, delete the video
        #     db.session.delete(video)

        #     try:
        #         db.session.commit()
        #         print("AllVideo with id 60 deleted successfully!")
        #     except Exception as e:
        #         db.session.rollback()
        #         print("Error deleting video:", e)
        # else:
        #     print("Video not found.")
        

@main_bp.route("/report-broken-link", methods=["POST"])
def report_broken_link():
    """Accept a visitor report for a broken download or stream link."""
    payload = request.get_json(silent=True) or request.form or {}
    try:
        video_id = int(payload.get("video_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Invalid video ID."}), 400

    video = AllVideo.query.filter_by(id=video_id, active=True).first()
    if not video:
        return jsonify({"ok": False, "error": "Title not found."}), 404

    episode_id = None
    raw_ep_id = payload.get("episode_id")
    if raw_ep_id not in (None, "", 0, "0"):
        try:
            ep = Episode.query.get(int(raw_ep_id))
            if ep:
                episode_id = ep.id
        except (TypeError, ValueError):
            episode_id = None

    def _opt_int(val):
        try:
            return int(val) if val not in (None, "") else None
        except (TypeError, ValueError):
            return None

    season_number = _opt_int(payload.get("season_number"))
    episode_number = _opt_int(payload.get("episode_number"))

    allowed_reasons = {"dead_link", "wrong_file", "stream_error", "audio_subtitle", "other", "broken_link"}
    reason = (payload.get("reason") or "dead_link").strip().lower()
    if reason not in allowed_reasons:
        reason = "other"

    details = (payload.get("details") or "").strip()[:500] or None
    page_url = (payload.get("page_url") or request.referrer or "").strip()[:500] or None
    reporter_ip = (request.headers.get("CF-Connecting-IP") or request.remote_addr or "").strip()[:64] or None

    existing = (
        BrokenLinkReport.query
        .filter_by(
            video_id=video.id,
            episode_id=episode_id,
            reason=reason,
            status="open",
        )
        .first()
    )
    if existing:
        existing.report_count = (existing.report_count or 1) + 1
        existing.updated_at = datetime.utcnow()
        if details:
            existing.details = details
        if page_url:
            existing.page_url = page_url
        db.session.commit()
        return jsonify({
            "ok": True,
            "report_id": existing.id,
            "report_count": existing.report_count,
            "message": "Thanks! We added your report to our priority fix queue.",
        }), 200

    report = BrokenLinkReport(
        video_id=video.id,
        episode_id=episode_id,
        season_number=season_number,
        episode_number=episode_number,
        reason=reason,
        details=details,
        page_url=page_url,
        reporter_ip=reporter_ip,
        status="open",
        report_count=1,
    )
    db.session.add(report)
    db.session.commit()
    return jsonify({
        "ok": True,
        "report_id": report.id,
        "report_count": 1,
        "message": "Thanks! Our team has been notified and will fix this link soon.",
    }), 201


@main_bp.route("/social")
def social_page():
    # Cap before Python ranking and eager-load linked videos to avoid N+1 queries
    social_videos = (
        SocialVideo.query
        .options(joinedload(SocialVideo.all_videos))
        .filter(SocialVideo.active == True)
        .order_by(SocialVideo.featured.desc(), SocialVideo.created_at.desc())
        .limit(200)
        .all()
    )
    social_videos = rank_social_videos(social_videos)
    return render_template(
        "social.html",
        social_videos=social_videos,
        seo=build_page_seo(
            title="MaxCinema Social Edits",
            description="Watch MaxCinema movie edits, trailers, and fan cuts from YouTube and TikTok.",
            canonical_path=url_for("main.social_page"),
            keywords=["movie edits", "TikTok", "YouTube", "trailers"],
        ),
    )

