"""Small, database-driven helpers for public search metadata.

Keeping this logic out of templates gives every title the same canonical URL,
clean descriptions, and structured data while still using the fields editors
already manage in ``AllVideo``, ``Genre``, ``Season``, and ``Episode``.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from html import unescape
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin

from flask import current_app, g, has_request_context, url_for
from slugify import slugify
from sqlalchemy import case, func


DEFAULT_SOCIAL_IMAGE = "https://i.imgur.com/Ch4SMwG.png"
DEFAULT_BRAND_LOGO = "https://i.imgur.com/slhBAEp.png"
LOCAL_SOCIAL_IMAGE = "images/maxcinema-social.png"
LOCAL_BRAND_LOGO = "images/maxcinema-logo.png"


def _site_url() -> str:
    return current_app.config["SITE_BASE_URL"].rstrip("/")


def absolute_url(value: str | None, fallback: str | None = None) -> str:
    """Return an absolute, public URL without trusting the request host."""
    value = (value or fallback or "").strip()
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith(("http://", "https://")):
        return value
    return urljoin(f"{_site_url()}/", value.lstrip("/"))


def preferred_static_image(filename: str, fallback: str) -> str:
    """Prefer a committed brand asset, while keeping the current CDN fallback."""
    static_folder = current_app.static_folder
    if static_folder and (Path(static_folder) / filename).is_file():
        return absolute_url(url_for("static", filename=filename))
    return fallback


def default_social_image() -> str:
    """Return the local social image when deployed, otherwise the existing CDN URL."""
    return preferred_static_image(LOCAL_SOCIAL_IMAGE, DEFAULT_SOCIAL_IMAGE)


def default_brand_logo() -> str:
    """Return the local header logo when deployed, otherwise the existing CDN URL."""
    return preferred_static_image(LOCAL_BRAND_LOGO, DEFAULT_BRAND_LOGO)


def clean_text(value: Any, limit: int = 160) -> str:
    """Strip markup and trim text at a word boundary for meta descriptions."""
    text = unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    shortened = text[: limit + 1].rsplit(" ", 1)[0].strip()
    return f"{shortened}..."


DUPLICATE_MOVIE_REDIRECTS = {
    922: 379,  # "Avengers 5" -> "Avengers: Doomsday" (TMDB 1003596)
    938: 636,  # "The Odyssey HD" -> "The Odyssey" (official 2026 film, TMDB 1368337)
    914: 605,  # "Street Fighter: The Movie" -> "Street Fighter" (official 2026 film, TMDB 1153576)
}


def duplicate_movie_target(video_id: Any) -> Any:
    """Return the active canonical movie for a known duplicate movie id."""
    try:
        key = int(video_id)
    except (TypeError, ValueError):
        return None
    canonical_id = DUPLICATE_MOVIE_REDIRECTS.get(key)
    if not canonical_id:
        return None
    from .models import AllVideo

    return AllVideo.query.filter_by(
        id=canonical_id, type="movie", active=True
    ).first()


def video_slug(video: Any) -> str:
    return video.slug or slugify(video.name)


def video_url(video: Any, season: int | None = None, episode: int | None = None) -> str:
    """The one public, indexable URL for a movie or series episode."""
    name = video_slug(video)
    if video.type == "series":
        return absolute_url(
            url_for(
                "main.series_details",
                det="series",
                name=name,
                id=video.id,
                season=season or 1,
                episode=episode or 1,
            )
        )
    return absolute_url(
        url_for("main.movie_details", det="movie", name=name, id=video.id)
    )


def season_url(video: Any, season: int) -> str:
    """Canonical URL for a season hub page."""
    return absolute_url(
        url_for(
            "main.season_details",
            name=video_slug(video),
            id=video.id,
            season=int(season),
        )
    )


def _series_entry_points() -> dict[int, tuple[int | None, int | None]]:
    """Load the first real episode (or first season) for every active series once per request.

    A window query returns one compact row per series. This avoids both the
    broken S1E1 fallback and per-card lazy-load/N+1 queries in listing pages.
    Episode-bearing seasons are preferred over seasons with no episodes, so
    a series whose first season is empty still links to its first real episode.
    """
    cache_key = "_maxcinema_series_entry_points"
    if has_request_context():
        cached = getattr(g, cache_key, None)
        if cached is not None:
            return cached

    from .extensions import db
    from .models import AllVideo, Episode, Season, Series

    ranked = (
        db.session.query(
            AllVideo.id.label("video_id"),
            Season.season_number.label("season_number"),
            Episode.episode_number.label("episode_number"),
            func.row_number().over(
                partition_by=AllVideo.id,
                order_by=(
                    case((Episode.id.is_(None), 1), else_=0).asc(),
                    Season.season_number.asc(),
                    Episode.episode_number.asc(),
                    Season.id.asc(),
                    Episode.id.asc(),
                ),
            ).label("entry_rank"),
        )
        .select_from(AllVideo)
        .outerjoin(Series, Series.all_video_id == AllVideo.id)
        .outerjoin(Season, Season.series_id == Series.id)
        .outerjoin(Episode, Episode.season_id == Season.id)
        .filter(AllVideo.type == "series", AllVideo.active.is_(True))
        .subquery()
    )
    rows = (
        db.session.query(
            ranked.c.video_id,
            ranked.c.season_number,
            ranked.c.episode_number,
        )
        .filter(ranked.c.entry_rank == 1)
        .all()
    )
    entry_points = {
        row.video_id: (row.season_number, row.episode_number)
        for row in rows
    }
    if has_request_context():
        setattr(g, cache_key, entry_points)
    return entry_points


def video_entry_url(video: Any) -> str:
    """Return a real entry URL for a movie or series without per-card queries."""
    if getattr(video, "type", None) != "series":
        return video_url(video)

    season_number, episode_number = _series_entry_points().get(
        video.id, (None, None)
    )
    if season_number is not None and episode_number is not None:
        return video_url(video, int(season_number), int(episode_number))
    if season_number is not None:
        # A season with no imported episodes is still a valid, useful landing
        # page (it will remain noindex until its content qualifies).
        return season_url(video, int(season_number))

    # The series has no season/episode data yet. Keep the card usable without
    # inventing an S1E1 URL that the detail route correctly returns as 404.
    return absolute_url(
        url_for("main.movie_download_page", slug=video_slug(video))
    )


def _config_int(name: str, default: int) -> int:
    try:
        return int(current_app.config.get(name, default))
    except (TypeError, ValueError):
        return int(default)


def text_length(value: Any) -> int:
    """Length of user-visible text, ignoring markup and extra whitespace."""
    return len(clean_text(value, 20000))


def has_playable_source(item: Any) -> bool:
    """True when a page has something a visitor can actually watch or download."""
    if item is None:
        return False
    for attr in (
        "download_link",
        "dub_download_link",
        "backup_link",
        "video_360p",
        "video_480p",
        "video_720p",
        "video_1080p",
    ):
        value = getattr(item, attr, None)
        if isinstance(value, str) and value.strip():
            return True
    qualities = getattr(item, "video_qualities", None)
    if isinstance(qualities, dict) and any(
        isinstance(value, str) and value.strip() for value in qualities.values()
    ):
        return True
    return bool(getattr(item, "storage_server_id", None))


def series_description_ok(video: Any) -> bool:
    minimum = _config_int("SEO_SERIES_MIN_DESCRIPTION", 80)
    return text_length(getattr(video, "description", None)) >= minimum


def episode_synopsis_ok(episode: Any) -> bool:
    minimum = _config_int("SEO_EPISODE_MIN_SYNOPSIS", 80)
    return text_length(getattr(episode, "description", None)) >= minimum


def movie_is_indexable(video: Any) -> bool:
    """Movies deserve an index entry when the page is more than a shell.

    A download source is a bonus, not a requirement: upcoming titles (for
    example Avengers: Doomsday) should be discoverable before release, and a
    released movie whose link is temporarily unavailable can still be useful.
    Placeholder pages with a stub description and no real metadata stay out.
    """
    if video is None:
        return False
    minimum = _config_int("SEO_MOVIE_MIN_DESCRIPTION", 60)
    if text_length(getattr(video, "description", None)) < minimum:
        return False
    metadata_attrs = (
        "released_date",
        "year_produced",
        "image",
        "length",
        "star_cast",
        "cast",
        "country",
        "language",
    )
    has_metadata = any(getattr(video, attr, None) for attr in metadata_attrs)
    has_metadata = has_metadata or bool(getattr(video, "genres", None))
    return has_metadata or has_playable_source(video)


def episode_is_indexable(video: Any, season: Any, episode: Any) -> bool:
    """Indexing policy for the long tail of series episode URLs.

    The site can have thousands of near-identical episode pages. Only pages
    with enough unique, useful content stay indexable; the rest remain
    reachable and crawlable through ``noindex,follow``.

    A missing download source is not disqualifying by itself: an episode with
    a substantial synopsis, accurate metadata and working season navigation
    still helps visitors. Empty or placeholder pages stay out.

    Modes (``SEO_EPISODE_INDEX_MODE``):
      * ``all`` (default): every episode that passes the content checks.
      * ``recent``: additionally limits the long tail by air date.
      * ``strict``: only the series entry page (and trending/featured series).

    The age check in ``recent`` mode only applies when an air date is known;
    undated legacy rows are judged by their content instead of being treated
    as old.
    """
    if video is None or episode is None:
        return False
    if not series_description_ok(video):
        return False
    if not episode_synopsis_ok(episode):
        return False

    mode = (current_app.config.get("SEO_EPISODE_INDEX_MODE") or "all").strip().lower()
    if mode == "all":
        return True

    season_number = getattr(season, "season_number", None)
    episode_number = getattr(episode, "episode_number", None)
    is_series_entry = season_number == 1 and episode_number == 1
    is_priority = bool(
        getattr(video, "trending", False) or getattr(video, "featured", False)
    )

    if mode == "strict":
        return is_series_entry or is_priority

    if is_series_entry or is_priority:
        return True

    released = (
        getattr(episode, "released_date", None)
        or getattr(season, "release_date", None)
    )
    if not released:
        return True
    max_age = _config_int("SEO_EPISODE_MAX_AGE_DAYS", 730)
    return released >= (date.today() - timedelta(days=max_age))


def season_is_indexable(video: Any, season: Any, episodes: Iterable[Any]) -> bool:
    """Season hubs carry the episode list and are useful for completed shows."""
    if video is None or season is None:
        return False
    if not series_description_ok(video):
        return False
    episode_list = list(episodes)
    if not episode_list:
        return False
    if text_length(getattr(season, "description", None)) >= _config_int(
        "SEO_EPISODE_MIN_SYNOPSIS", 80
    ):
        return True
    return any(episode_synopsis_ok(episode) for episode in episode_list)


def _keywords(values: Iterable[Any]) -> str:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if not value:
            continue
        value = clean_text(value, 80)
        key = value.casefold()
        if value and key not in seen:
            seen.add(key)
            result.append(value)
    return ", ".join(result[:14])


def _breadcrumb(items: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": position,
                "name": name,
                "item": url,
            }
            for position, (name, url) in enumerate(items, start=1)
        ],
    }


def _page(
    *,
    title: str,
    description: str,
    canonical: str,
    image: str | None = None,
    page_type: str = "website",
    keywords: Iterable[Any] = (),
    schemas: Iterable[dict[str, Any]] = (),
    robots: str = "index,follow,max-image-preview:large",
) -> dict[str, Any]:
    return {
        "title": clean_text(title, 70),
        "description": clean_text(description, 160),
        "canonical": canonical,
        "image": absolute_url(image, default_social_image()),
        "type": page_type,
        "keywords": _keywords(keywords),
        "schemas": list(schemas),
        "robots": robots,
    }


def build_video_seo(video: Any, *, season: Any = None, episode: Any = None) -> dict[str, Any]:
    """Build metadata and schema from a movie or a specific series episode."""
    genres = [genre.name for genre in (video.genres or [])]
    page_type = "video.tv_show" if video.type == "series" else "video.movie"
    image = (
        getattr(episode, "thumb_720p", None)
        or getattr(season, "image", None)
        or video.image
    )
    year = video.year_produced
    year_label = f" ({year})" if year else ""

    if video.type == "series":
        season_number = getattr(season, "season_number", None) or 1
        episode_number = getattr(episode, "episode_number", None) or 1
        episode_name = clean_text(getattr(episode, "name", None), 100) or f"Episode {episode_number}"
        episode_description = clean_text(getattr(episode, "description", None), 110)
        title = f"{video.name} S{season_number}E{episode_number}: {episode_name} | MaxCinema"
        if episode_description:
            description = (
                f"{video.name} Season {season_number} Episode {episode_number}: "
                f"{episode_name}. {episode_description}"
            )
        else:
            description = (
                f"{video.name} Season {season_number} Episode {episode_number}: "
                f"{episode_name}. Check episode details, release information and "
                f"available download options on MaxCinema."
            )
        canonical = video_url(video, season_number, episode_number)
        series_url = video_entry_url(video)
        series_schema: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "TVSeries",
            "@id": f"{series_url}#series",
            "name": video.name,
            "description": clean_text(video.description, 300),
            "image": absolute_url(image, default_social_image()),
            "genre": genres,
        }
        if video.series and video.series.num_seasons:
            series_schema["numberOfSeasons"] = video.series.num_seasons
        if video.series and video.series.num_episodes:
            series_schema["numberOfEpisodes"] = video.series.num_episodes
        episode_schema: dict[str, Any] = {
            "@type": "TVEpisode",
            "name": episode_name,
            "url": canonical,
            "episodeNumber": episode_number,
            "partOfSeason": {"@type": "TVSeason", "seasonNumber": season_number},
            "partOfSeries": {"@id": f"{series_url}#series"},
        }
        if episode_description:
            episode_schema["description"] = clean_text(episode_description, 300)
        episode_image = getattr(episode, "thumb_720p", None) or image
        if episode_image:
            episode_schema["image"] = absolute_url(episode_image, default_social_image())
        if getattr(episode, "released_date", None):
            episode_schema["datePublished"] = episode.released_date.isoformat()
        series_schema["episode"] = episode_schema
        schemas = [
            series_schema,
            _breadcrumb([
                ("Home", absolute_url("/")),
                ("Series", absolute_url("/nav/all_series")),
                (video.name, series_url),
            ]),
        ]
        keywords = ["MaxCinema", video.name, "TV series", "Season", f"Season {season_number}", f"Episode {episode_number}", *genres, video.country, video.language]
        robots = (
            "index,follow,max-image-preview:large"
            if episode_is_indexable(video, season, episode)
            else "noindex,follow"
        )
    else:
        title = f"{video.name}{year_label} | MaxCinema"
        description = f"Watch {video.name}{year_label} on MaxCinema. {clean_text(video.description, 105)}"
        canonical = video_url(video)
        movie_schema: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Movie",
            "@id": f"{canonical}#movie",
            "name": video.name,
            "description": clean_text(video.description, 300),
            "image": absolute_url(image, default_social_image()),
            "genre": genres,
        }
        if year:
            movie_schema["dateCreated"] = str(year)
        if video.released_date:
            movie_schema["datePublished"] = video.released_date.isoformat()
        if video.country:
            movie_schema["countryOfOrigin"] = {"@type": "Country", "name": video.country}
        schemas = [
            movie_schema,
            _breadcrumb([
                ("Home", absolute_url("/")),
                ("Movies", absolute_url("/nav/all_movie")),
                (video.name, canonical),
            ]),
        ]
        keywords = ["MaxCinema", video.name, "movie", year, *genres, video.country, video.language]
        robots = (
            "index,follow,max-image-preview:large"
            if movie_is_indexable(video)
            else "noindex,follow"
        )

    return _page(
        title=title,
        description=description,
        canonical=canonical,
        image=image,
        page_type=page_type,
        keywords=keywords,
        schemas=schemas,
        robots=robots,
    )


def build_season_seo(
    video: Any,
    season: Any,
    episodes: Iterable[Any],
) -> dict[str, Any]:
    """Metadata for a season hub page that lists every episode in the season."""
    episode_list = list(episodes)
    season_number = getattr(season, "season_number", None) or 1
    canonical = season_url(video, season_number)
    series_canonical = video_entry_url(video)
    season_description = clean_text(getattr(season, "description", None), 160)
    if season_description:
        description = f"{video.name} Season {season_number}: {season_description}"
    else:
        description = (
            f"Browse all {len(episode_list)} episodes of {video.name} Season "
            f"{season_number} with episode titles, air dates, synopses and "
            "download options on MaxCinema."
        )

    list_entries = []
    for position, item in enumerate(episode_list[:100], start=1):
        episode_number = getattr(item, "episode_number", None)
        if not episode_number:
            continue
        list_entries.append({
            "@type": "ListItem",
            "position": position,
            "url": video_url(video, season=season_number, episode=episode_number),
            "name": getattr(item, "name", None) or f"Episode {episode_number}",
        })

    season_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "TVSeason",
        "@id": f"{canonical}#season",
        "name": f"{video.name} Season {season_number}",
        "url": canonical,
        "seasonNumber": season_number,
        "numberOfEpisodes": len(episode_list),
        "partOfSeries": {"@id": f"{series_canonical}#series", "name": video.name},
    }
    season_image = getattr(season, "image", None) or video.image
    if season_image:
        season_schema["image"] = absolute_url(season_image, default_social_image())
    if getattr(season, "release_date", None):
        season_schema["startDate"] = season.release_date.isoformat()

    schemas: list[dict[str, Any]] = [
        season_schema,
        _breadcrumb([
            ("Home", absolute_url("/")),
            ("Series", absolute_url("/nav/all_series")),
            (video.name, series_canonical),
            (f"Season {season_number}", canonical),
        ]),
    ]
    if list_entries:
        schemas.append({
            "@context": "https://schema.org",
            "@type": "ItemList",
            "name": f"{video.name} Season {season_number} Episodes",
            "itemListElement": list_entries,
        })

    return _page(
        title=f"{video.name} Season {season_number} Episodes | MaxCinema",
        description=description,
        canonical=canonical,
        image=season_image,
        page_type="video.tv_show",
        keywords=[
            "MaxCinema", video.name, "TV series", f"Season {season_number}",
            "episode list", *[genre.name for genre in (video.genres or [])],
        ],
        schemas=schemas,
        robots=(
            "index,follow,max-image-preview:large"
            if season_is_indexable(video, season, episode_list)
            else "noindex,follow"
        ),
    )


def build_collection_seo(
    *,
    title: str,
    description: str,
    canonical_path: str,
    items: Iterable[Any] = (),
    keywords: Iterable[Any] = (),
    page: int = 1,
    robots: str | None = None,
) -> dict[str, Any]:
    """Metadata for a DB-backed listing page, including an ItemList schema."""
    canonical = absolute_url(canonical_path)
    page_suffix = f" - Page {page}" if page > 1 else ""
    list_entries = []
    for position, item in enumerate(list(items)[:20], start=1):
        if not getattr(item, "id", None) or not getattr(item, "name", None):
            continue
        list_entries.append({
            "@type": "ListItem",
            "position": position,
            "url": video_entry_url(item),
            "name": item.name,
        })
    schemas: list[dict[str, Any]] = [_breadcrumb([("Home", absolute_url("/")), (title, canonical)])]
    if list_entries:
        schemas.append({
            "@context": "https://schema.org",
            "@type": "ItemList",
            "name": title,
            "itemListElement": list_entries,
        })
    return _page(
        title=f"{title}{page_suffix} | MaxCinema",
        description=description,
        canonical=canonical,
        keywords=["MaxCinema", *keywords],
        schemas=schemas,
        robots=robots or ("noindex,follow" if page > 1 else "index,follow,max-image-preview:large"),
    )


def build_homepage_seo(items: Iterable[Any]) -> dict[str, Any]:
    canonical = absolute_url("/")
    homepage_schema = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "@id": f"{canonical}#website",
        "url": canonical,
        "name": "MaxCinema",
        "description": "Discover movies, TV series, anime, and trailers on MaxCinema.",
    }
    seo = build_collection_seo(
        title="Latest Movies, TV Series & Anime",
        description="Discover the latest movies, TV series, anime, and trailers added to MaxCinema.",
        canonical_path="/",
        items=items,
        keywords=["latest movies", "TV series", "anime", "Nollywood", "Hollywood"],
    )
    seo["schemas"].insert(0, homepage_schema)
    return seo


def build_page_seo(
    *,
    title: str,
    description: str,
    canonical_path: str,
    keywords: Iterable[Any] = (),
    image: str | None = None,
    robots: str = "index,follow,max-image-preview:large",
) -> dict[str, Any]:
    """Metadata for a public informational page without a title collection."""
    canonical = absolute_url(canonical_path)
    return _page(
        title=title,
        description=description,
        canonical=canonical,
        image=image,
        keywords=["MaxCinema", *keywords],
        schemas=[_breadcrumb([("Home", absolute_url("/")), (title, canonical)])],
        robots=robots,
    )


def build_article_seo(
    *,
    title: str,
    description: str,
    canonical_path: str,
    date_published: str,
    date_modified: str | None = None,
    keywords: Iterable[Any] = (),
) -> dict[str, Any]:
    """Metadata and transparent JSON-LD for a standalone editorial article."""
    canonical = absolute_url(canonical_path)
    article_schema = {
        "@context": "https://schema.org",
        "@type": "Article",
        "mainEntityOfPage": {"@type": "WebPage", "@id": canonical},
        "headline": clean_text(title, 110),
        "description": clean_text(description, 200),
        "datePublished": date_published,
        "dateModified": date_modified or date_published,
        "inLanguage": "en",
        "isAccessibleForFree": True,
        "articleSection": "Gaming",
        "author": {
            "@type": "Organization",
            "name": "MaxCinema Editorial",
            "url": absolute_url("/"),
        },
        "publisher": {
            "@type": "Organization",
            "name": "MaxCinema",
            "url": absolute_url("/"),
        },
    }
    return _page(
        title=title,
        description=description,
        canonical=canonical,
        page_type="article",
        keywords=["MaxCinema", *keywords],
        schemas=[
            article_schema,
            _breadcrumb([
                ("Home", absolute_url("/")),
                (title, canonical),
            ]),
        ],
    )


def build_trailer_seo(trailer: Any) -> dict[str, Any]:
    """Metadata for a trailer page that contains an embedded playable video."""
    canonical = absolute_url(
        url_for("main.watch_trailer", det="trailer_watch", name=trailer.slug)
    )
    title = f"{trailer.name} Trailer | MaxCinema"
    video_schema: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "VideoObject",
        "name": f"{trailer.name} Trailer",
        "description": clean_text(trailer.description, 300),
        "thumbnailUrl": absolute_url(trailer.image, default_social_image()),
        "uploadDate": (trailer.date_added.isoformat() if trailer.date_added else None),
        "embedUrl": trailer.trailer_link,
    }
    if trailer.release_date:
        video_schema["datePublished"] = trailer.release_date.isoformat()
    # Schema properties with a null value are less useful and can trigger
    # validation warnings in search tools.
    video_schema = {key: value for key, value in video_schema.items() if value}
    return _page(
        title=title,
        description=f"Watch the official trailer for {trailer.name}. {clean_text(trailer.description, 105)}",
        canonical=canonical,
        image=trailer.image,
        page_type="video.other",
        keywords=["trailer", trailer.name, trailer.release_year, "movie trailer", "TV trailer"],
        schemas=[
            video_schema,
            _breadcrumb([
                ("Home", absolute_url("/")),
                ("Trailers", absolute_url("/trailers")),
                (trailer.name, canonical),
            ]),
        ],
    )
