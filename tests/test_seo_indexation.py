import os
import re
import unittest
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from urllib.parse import urlparse

os.environ.setdefault("SECRET_KEY", "test-only-secret-seo-indexation")

from app import create_app
import app.main_routes as main_routes
from app.extensions import db
from app.main_routes import _sitemap_urls
from app.models import AllVideo, Episode, Genre, Season, SeoBackfillState, Series, Trailer
from app.seo import (
    build_season_seo,
    build_video_seo,
    episode_is_indexable,
    movie_is_indexable,
    season_is_indexable,
    season_url,
    video_entry_url,
    video_url,
)


class SeoTestConfig:
    TESTING = True
    SECRET_KEY = "test-only-secret-seo-indexation"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"check_same_thread": False}}
    SITE_BASE_URL = "https://maxcinema.name.ng"
    SERVER_NAME = "maxcinema.name.ng"
    PREFERRED_URL_SCHEME = "https"
    INDEXNOW_ENABLED = False
    INDEXNOW_KEY = ""
    INDEXNOW_KEY_FILENAME = ""
    INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
    SEO_EPISODE_INDEX_MODE = "all"
    SEO_SITEMAP_CACHE_TTL = 3600


LONG = "A detailed, editorially useful summary that is comfortably over the minimum length. "


class SeoIndexationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SeoTestConfig)

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.remove()

    def setUp(self):
        main_routes._sitemap_cache.update({"xml": None, "timestamp": 0.0, "etag": None})
        self.app.config["SEO_EPISODE_INDEX_MODE"] = "all"
        with self.app.app_context():
            db.drop_all()
            db.create_all()
            self._seed()
        self.client = self.app.test_client()

    def _seed(self):
        alpha = AllVideo(
            name="Alpha Show", slug="alpha-show", type="series", active=True,
            description=LONG, tmdb_id=1001,
        )
        beta = AllVideo(
            name="Beta Show", slug="beta-show", type="series", active=True, featured=True, trending=True,
            description=LONG, tmdb_id=1002,
        )
        single = AllVideo(
            name="Single Episode Show", slug="single-episode-show", type="series",
            active=True, description=LONG,
        )
        good_movie = AllVideo(
            name="Avengers Doomsday", slug="avengers-doomsday", type="movie",
            active=True, description=LONG, coming_soon=True,
            released_date=date.today() + timedelta(days=60),
            year_produced=2026, image="https://example.test/doomsday.jpg",
        )
        unlinked_movie = AllVideo(
            name="Unlinked Movie", slug="unlinked-movie", type="movie",
            active=True, description=LONG, released_date=date.today() - timedelta(days=30),
            year_produced=2024,
        )
        placeholder_movie = AllVideo(
            name="Mystery Placeholder", slug="mystery-placeholder", type="movie",
            active=True, description="Coming soon",
        )
        action = Genre(name="Action")
        beta.genres.append(action)
        good_movie.genres.append(action)
        db.session.add_all([
            action, alpha, beta, single, good_movie, unlinked_movie, placeholder_movie,
        ])
        db.session.commit()

        alpha_series = Series(all_video_id=alpha.id, num_seasons=1, num_episodes=4)
        beta_series = Series(all_video_id=beta.id, num_seasons=1, num_episodes=1)
        single_series = Series(all_video_id=single.id, num_seasons=1, num_episodes=1)
        db.session.add_all([alpha_series, beta_series, single_series])
        db.session.commit()

        alpha_season = Season(
            series_id=alpha_series.id, season_number=1, num_episodes=4,
            description=LONG, image="https://example.test/alpha-s1.jpg",
        )
        beta_season = Season(
            series_id=beta_series.id, season_number=3, num_episodes=1,
            description=LONG,
        )
        single_season = Season(
            series_id=single_series.id, season_number=1, num_episodes=1,
            description=LONG,
        )
        db.session.add_all([alpha_season, beta_season, single_season])
        db.session.commit()

        alpha_episodes = [
            Episode(
                season_id=alpha_season.id, episode_number=1, name="Pilot",
                description=LONG, download_link="https://example.test/a1.mp4",
                released_date=date.today() - timedelta(days=5),
            ),
            Episode(
                season_id=alpha_season.id, episode_number=2, name="Old Gem",
                description=LONG, download_link="https://example.test/a2.mp4",
                released_date=date.today() - timedelta(days=900),
            ),
            Episode(
                season_id=alpha_season.id, episode_number=3, name="No Link",
                description=LONG, released_date=None,
            ),
            Episode(
                season_id=alpha_season.id, episode_number=4, name="Thin",
                description="Too short", download_link="https://example.test/a4.mp4",
                released_date=date.today(),
            ),
        ]
        beta_episode = Episode(
            season_id=beta_season.id, episode_number=1, name="Later Entry",
            description=LONG, download_link="https://example.test/b1.mp4",
            released_date=date.today(),
        )
        single_episode = Episode(
            season_id=single_season.id, episode_number=1, name="Only One",
            description=LONG, download_link="https://example.test/s1.mp4",
            released_date=date.today(),
        )
        trailer = Trailer(
            name="Sample Trailer", slug="sample-trailer",
            trailer_link="https://www.youtube.com/watch?v=abc123",
            description="Trailer description", release_year=2026,
        )
        db.session.add_all([*alpha_episodes, beta_episode, single_episode, trailer])
        db.session.commit()

        self.ids = {
            "alpha": alpha.id,
            "beta": beta.id,
            "single": single.id,
            "good_movie": good_movie.id,
            "unlinked_movie": unlinked_movie.id,
            "placeholder_movie": placeholder_movie.id,
            "alpha_season": alpha_season.id,
            "beta_season": beta_season.id,
            "single_season": single_season.id,
            "alpha_episode_1": alpha_episodes[0].id,
            "alpha_episode_2": alpha_episodes[1].id,
            "alpha_episode_3": alpha_episodes[2].id,
            "alpha_episode_4": alpha_episodes[3].id,
        }

    def _video(self, key):
        return db.session.get(AllVideo, self.ids[key])

    def _episode(self, key):
        return db.session.get(Episode, self.ids[key])

    def _add_duplicate_movies(self):
        with self.app.app_context():
            canonical = AllVideo(
                id=379, name="Avengers: Doomsday", slug="avengers-doomsday-official",
                type="movie", active=True, description=LONG, year_produced=2026,
                image="https://example.test/doomsday.jpg",
            )
            duplicate = AllVideo(
                id=922, name="Avengers 5", slug="avengers-5", type="movie",
                active=True, description=LONG, year_produced=2026,
                image="https://example.test/avengers5.jpg",
            )
            odyssey = AllVideo(
                id=636, name="The Odyssey", slug="the-odyssey", type="movie",
                active=True, description=LONG, year_produced=2026,
                image="https://example.test/odyssey.jpg",
            )
            odyssey_hd = AllVideo(
                id=938, name="The Odyssey HD", slug="the-odyssey-hd", type="movie",
                active=True, description=LONG, year_produced=2026,
                image="https://example.test/odyssey-hd.jpg",
            )
            street_fighter = AllVideo(
                id=605, name="Street Fighter", slug="street-fighter", type="movie",
                active=True, description=LONG, year_produced=2026,
                image="https://example.test/street-fighter.jpg",
            )
            street_fighter_movie = AllVideo(
                id=914, name="Street Fighter: The Movie", slug="street-fighter-the-movie",
                type="movie", active=True, description=LONG, year_produced=2026,
                image="https://example.test/street-fighter-movie.jpg",
            )
            db.session.add_all([
                canonical, duplicate, odyssey, odyssey_hd,
                street_fighter, street_fighter_movie,
            ])
            db.session.commit()

    # --- policy ---------------------------------------------------------

    def test_old_but_useful_episode_stays_indexable(self):
        with self.app.app_context():
            old = self._episode("alpha_episode_2")
            self.assertTrue(
                episode_is_indexable(old.season.series.all_video, old.season, old)
            )

    def test_undated_episode_is_indexable(self):
        with self.app.app_context():
            undated = self._episode("alpha_episode_3")
            self.assertTrue(
                episode_is_indexable(
                    undated.season.series.all_video, undated.season, undated
                )
            )

    def test_substantial_synopsis_without_source_is_indexable(self):
        with self.app.app_context():
            no_link = self._episode("alpha_episode_3")
            self.assertIsNone(no_link.download_link)
            self.assertTrue(
                episode_is_indexable(
                    no_link.season.series.all_video, no_link.season, no_link
                )
            )

    def test_thin_episode_is_not_indexable(self):
        with self.app.app_context():
            thin = self._episode("alpha_episode_4")
            self.assertFalse(
                episode_is_indexable(thin.season.series.all_video, thin.season, thin)
            )

    def test_upcoming_movie_without_download_is_indexable(self):
        with self.app.app_context():
            movie = self._video("good_movie")
            self.assertIsNone(movie.download_link)
            self.assertTrue(movie.coming_soon)
            self.assertTrue(movie_is_indexable(movie))

    def test_unlinked_released_movie_with_metadata_is_indexable(self):
        with self.app.app_context():
            self.assertTrue(movie_is_indexable(self._video("unlinked_movie")))

    def test_placeholder_movie_is_not_indexable(self):
        with self.app.app_context():
            self.assertFalse(movie_is_indexable(self._video("placeholder_movie")))

    def test_one_episode_season_hub_is_indexable(self):
        with self.app.app_context():
            season = db.session.get(Season, self.ids["single_season"])
            episodes = list(season.episodes)
            self.assertEqual(len(episodes), 1)
            self.assertTrue(
                season_is_indexable(season.series.all_video, season, episodes)
            )

    # --- entry URLs -----------------------------------------------------

    def test_entry_url_uses_first_available_season_when_loaded(self):
        with self.app.app_context():
            video = self._video("beta")
            # Force the relationships into memory, then resolve the entry.
            _ = video.series.seasons
            for season in video.series.seasons:
                _ = season.episodes
            self.assertEqual(
                video_entry_url(video),
                video_url(video, season=3, episode=1),
            )

    def test_entry_url_resolves_without_preloaded_relationships(self):
        with self.app.app_context():
            video = self._video("beta")
            self.assertEqual(
                video_entry_url(video),
                video_url(video, season=3, episode=1),
            )

    def test_series_seo_uses_real_entry_url_in_schema_and_breadcrumb(self):
        with self.app.app_context():
            video = self._video("beta")
            season = db.session.get(Season, self.ids["beta_season"])
            episode = db.session.query(Episode).filter_by(
                season_id=season.id, episode_number=1
            ).one()
            seo = build_video_seo(video, season=season, episode=episode)
            series_schema = next(
                schema for schema in seo["schemas"] if schema.get("@type") == "TVSeries"
            )
            breadcrumb = next(
                schema for schema in seo["schemas"]
                if schema.get("@type") == "BreadcrumbList"
            )
            expected = video_url(video, season=3, episode=1)
            self.assertEqual(series_schema["@id"], f"{expected}#series")
            self.assertEqual(
                series_schema["episode"]["partOfSeries"]["@id"],
                f"{expected}#series",
            )
            self.assertEqual(
                breadcrumb["itemListElement"][-1]["item"],
                expected,
            )
            self.assertNotIn("/s1/e1/", series_schema["@id"])

    def test_season_seo_uses_real_entry_url_in_parent_breadcrumb(self):
        with self.app.app_context():
            video = self._video("beta")
            season = db.session.get(Season, self.ids["beta_season"])
            episodes = list(season.episodes)
            seo = build_season_seo(video, season, episodes)
            season_schema = next(
                schema for schema in seo["schemas"] if schema.get("@type") == "TVSeason"
            )
            breadcrumb = next(
                schema for schema in seo["schemas"]
                if schema.get("@type") == "BreadcrumbList"
            )
            expected = video_url(video, season=3, episode=1)
            self.assertEqual(
                season_schema["partOfSeries"]["@id"],
                f"{expected}#series",
            )
            self.assertEqual(
                breadcrumb["itemListElement"][-2]["item"],
                expected,
            )

    def test_listing_and_related_pages_link_to_later_season_entry(self):
        expected_path = f"/download/series/beta-show/s3/e1/{self.ids['beta']}"
        paths = [
            "/",
            "/featured",
            "/genre/series/Action",
            "/search_result?search=Beta",
            "/trending",
            "/nav/all_series",
            "/sitemap",
            f"/download/movie/avengers-doomsday/{self.ids['good_movie']}",
        ]
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.get_data(as_text=True)[:500])
                html = response.get_data(as_text=True)
                self.assertIn(expected_path, html)

    def test_nonexistent_s1e1_url_is_404(self):
        response = self.client.get(
            f"/download/series/beta-show/s1/e1/{self.ids['beta']}"
        )
        self.assertEqual(response.status_code, 404)

    def test_same_episode_moved_to_canonical_url_redirects(self):
        response = self.client.get(
            f"/download/tv/beta-show/s3/e1/{self.ids['beta']}"
        )
        self.assertEqual(response.status_code, 301)
        self.assertTrue(
            response.headers["Location"].endswith(
                f"/download/series/beta-show/s3/e1/{self.ids['beta']}"
            )
        )

    def test_missing_non_entry_episode_is_404(self):
        response = self.client.get(
            f"/download/series/alpha-show/s1/e99/{self.ids['alpha']}"
        )
        self.assertEqual(response.status_code, 404)

    def test_duplicate_movie_urls_redirect_permanently_to_canonical(self):
        self._add_duplicate_movies()
        cases = [
            ("/download/movie/avengers-5/922", "/download/movie/avengers-doomsday-official/379"),
            ("/download/movie/any-old-slug/922", "/download/movie/avengers-doomsday-official/379"),
            ("/download/movie/the-odyssey-hd/938", "/download/movie/the-odyssey/636"),
            ("/download/movie/street-fighter-the-movie/914", "/download/movie/street-fighter/605"),
            ("/movie/avengers-5/922", "/download/movie/avengers-doomsday-official/379"),
            ("/movie/the-odyssey-hd/938", "/download/movie/the-odyssey/636"),
            ("/movie/street-fighter-the-movie/914", "/download/movie/street-fighter/605"),
        ]
        for path, target in cases:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 301)
                self.assertTrue(response.headers["Location"].endswith(target))
                self.assertEqual(self.client.get(target).status_code, 200)

    # --- sitemap --------------------------------------------------------

    def test_sitemap_inclusion_and_exclusion_rules(self):
        with self.app.app_context():
            locs = [item["loc"] for item in _sitemap_urls()]
            alpha = self._video("alpha")
            beta = self._video("beta")
            single = self._video("single")

            self.assertIn(video_url(self._video("good_movie")), locs)
            self.assertIn(video_url(self._video("unlinked_movie")), locs)
            self.assertNotIn(video_url(self._video("placeholder_movie")), locs)

            self.assertIn(video_url(alpha, 1, 1), locs)
            self.assertIn(season_url(alpha, 1), locs)
            self.assertIn(video_url(alpha, 1, 2), locs)  # old but useful
            self.assertIn(video_url(alpha, 1, 3), locs)  # undated, no source
            self.assertNotIn(video_url(alpha, 1, 4), locs)  # thin

            self.assertIn(video_url(beta, 3, 1), locs)
            self.assertNotIn(video_url(beta, 1, 1), locs)

            self.assertIn(season_url(single, 1), locs)  # one-episode season

            self.assertIn(
                "https://maxcinema.name.ng/trailers/trailer_watch/sample-trailer",
                locs,
            )
            self.assertEqual(len(locs), len(set(locs)))

    def test_sitemap_adds_trust_pages_and_excludes_duplicate_movies(self):
        self._add_duplicate_movies()
        with self.app.app_context():
            locs = [item["loc"] for item in _sitemap_urls()]

            for trust in (
                "https://maxcinema.name.ng/contact_us",
                "https://maxcinema.name.ng/privacy_policy",
                "https://maxcinema.name.ng/dcma",
            ):
                self.assertIn(trust, locs)

            for canonical in (
                "https://maxcinema.name.ng/download/movie/avengers-doomsday-official/379",
                "https://maxcinema.name.ng/download/movie/the-odyssey/636",
                "https://maxcinema.name.ng/download/movie/street-fighter/605",
            ):
                self.assertIn(canonical, locs)

            for duplicate in (
                "https://maxcinema.name.ng/download/movie/avengers-5/922",
                "https://maxcinema.name.ng/download/movie/the-odyssey-hd/938",
                "https://maxcinema.name.ng/download/movie/street-fighter-the-movie/914",
            ):
                self.assertNotIn(duplicate, locs)

    def test_sitemap_etag_and_304(self):
        response = self.client.get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)
        etag = response.headers.get("ETag")
        self.assertTrue(etag)
        cached = self.client.get(
            "/sitemap.xml", headers={"If-None-Match": etag}
        )
        self.assertEqual(cached.status_code, 304)

    def test_every_sitemap_url_is_200_indexable_and_self_canonical(self):
        response = self.client.get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)
        root = ET.fromstring(response.get_data(as_text=True))
        namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        locs = [node.text for node in root.findall("sm:url/sm:loc", namespace)]
        self.assertTrue(locs)

        for loc in locs:
            path = urlparse(loc).path or "/"
            with self.subTest(url=loc):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                html = page.get_data(as_text=True)
                robots = re.search(
                    r'<meta name="robots" content="([^"]+)"', html
                )
                self.assertIsNotNone(robots)
                self.assertTrue(robots.group(1).startswith("index"))
                canonical = re.search(
                    r'<link rel="canonical" href="([^"]+)"', html
                )
                self.assertIsNotNone(canonical)
                self.assertEqual(canonical.group(1), loc)

    def test_season_hub_is_self_canonical_with_tvseason_schema(self):
        with self.app.app_context():
            canonical = season_url(self._video("single"), 1)
        response = self.client.get(urlparse(canonical).path)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn(f'<link rel="canonical" href="{canonical}">', html)
        self.assertIn('"@type": "TVSeason"', html)

    def test_backfill_state_claim_is_exclusive_and_retries_failures(self):
        from app.seo_maintenance import _claim_job, _finish_job, _reset_job

        with self.app.app_context():
            _reset_job()
            self.assertTrue(_claim_job())
            self.assertFalse(_claim_job())
            _finish_job("failed", {"ok": False})
            self.assertTrue(_claim_job())
            _finish_job("done", {"ok": True})
            self.assertFalse(_claim_job())
            _reset_job()
            self.assertTrue(_claim_job())

    def test_backfill_dry_run_reports_changes_without_saving(self):
        import app.utils as utils_module
        from app.seo_maintenance import run_tmdb_backfill

        class FakeObj:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)

        class FakeTV:
            def details(self, tmdb_id, **kwargs):
                return FakeObj(overview="A much longer series description " * 3)

        class FakeSeasonAPI:
            def details(self, tmdb_id, season_number, **kwargs):
                episodes = [
                    FakeObj(
                        episode_number=number,
                        name=f"Story Part {number}",
                        overview=f"Synopsis for episode {number} " * 6,
                        air_date=f"2020-01-0{number}",
                        runtime=45,
                        still_path=f"/still{number}.jpg",
                    )
                    for number in range(1, 5)
                ]
                return FakeObj(
                    overview=f"Season {season_number} overview " * 6,
                    poster_path=f"/season{season_number}.jpg",
                    air_date="2020-01-01",
                    episodes=episodes,
                )

        class FakeImporter:
            def __init__(self):
                self.tv_api = FakeTV()
                self.season_api = FakeSeasonAPI()

            @staticmethod
            def _today_lagos():
                return date.today()

            @staticmethod
            def _tmdb_id_available():
                return True

            def _val(self, obj, key, default=None):
                return getattr(obj, key, default)

            def _get_date(self, value):
                return date.fromisoformat(value) if value else None

            def _get_runtime(self, value):
                return f"{int(value)} min" if value else "0 min"

            def _get_cast(self, obj):
                return "Actor One, Actor Two"

        real_importer = utils_module.ContentImporter
        real_key = utils_module.tmdb.api_key
        utils_module.ContentImporter = FakeImporter
        utils_module.tmdb.api_key = "fake-key"
        try:
            with self.app.app_context():
                before = db.session.get(Episode, self.ids["alpha_episode_3"])
                self.assertIsNone(before.thumb_720p)
                result = run_tmdb_backfill(dry_run=True)
                self.assertTrue(result["ok"], result)
                self.assertTrue(result["dry_run"])
                self.assertGreater(result["stats"]["episodes_updated"], 0)
                self.assertTrue(result["proposed_changes"])
                after = db.session.get(Episode, self.ids["alpha_episode_3"])
                self.assertIsNone(after.thumb_720p)
                self.assertIsNone(
                    SeoBackfillState.query.filter_by(job="tmdb_missing_metadata").first()
                )
        finally:
            utils_module.ContentImporter = real_importer
            utils_module.tmdb.api_key = real_key


if __name__ == "__main__":
    unittest.main()
