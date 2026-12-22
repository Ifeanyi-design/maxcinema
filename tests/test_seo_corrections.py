import json
import os
import re
import unittest
from datetime import date, datetime, timedelta

os.environ.setdefault("SECRET_KEY", "test-only-secret-seo-corrections")

from app import create_app
from app.extensions import db
from app.indexnow import _dedupe_urls, _external_url, urls_for_video
from app.models import AllVideo, Episode, Genre, Movie, Season, Series, SportsSport, Trailer
from app.seo import build_collection_seo, video_url


LONG = "A detailed, editorially useful plot synopsis that is comfortably over the minimum length. "


class SeoCorrectionsTestConfig:
    TESTING = True
    SECRET_KEY = "test-only-secret-seo-corrections"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"check_same_thread": False}}
    SITE_BASE_URL = "https://maxcinema.name.ng"
    PREFERRED_URL_SCHEME = "https"
    INDEXNOW_ENABLED = False
    INDEXNOW_KEY = ""
    INDEXNOW_KEY_FILENAME = ""
    INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
    SEO_EPISODE_INDEX_MODE = "all"


class NonSitemapSeoCorrectionsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SeoCorrectionsTestConfig)

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.remove()

    def setUp(self):
        self._ctx = self.app.app_context()
        self._ctx.push()
        db.session.remove()
        db.drop_all()
        db.create_all()
        self._seed()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self._ctx.pop()

    def _seed(self):
        action = Genre(name="Action")
        empty_genre = Genre(name="Documentary")
        scifi = Genre(name="Science Fiction")

        movie = AllVideo(
            name="Solar Drift",
            slug="solar-drift",
            type="movie",
            active=True,
            featured=True,
            trending=True,
            description=LONG,
            year_produced=2026,
            image="https://example.test/solar.jpg",
            date_added=datetime.utcnow(),
        )
        movie.genres.append(action)

        later_season_show = AllVideo(
            name="Orbit Chronicles",
            slug="orbit-chronicles",
            type="series",
            active=True,
            featured=True,
            trending=True,
            coming_soon=True,
            released_date=date.today() + timedelta(days=5),
            description=LONG,
            year_produced=2026,
            image="https://example.test/orbit.jpg",
            date_added=datetime.utcnow(),
        )
        later_season_show.genres.append(action)

        trailer = Trailer(
            name="Solar Drift Teaser",
            slug="solar-drift-teaser",
            trailer_link="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            description=LONG,
            image="https://example.test/teaser.jpg",
            release_year=2026,
        )

        basketball = SportsSport(slug="basketball", name="Basketball", enabled=True)
        disabled_sport = SportsSport(slug="cricket", name="Cricket", enabled=False)

        db.session.add_all([
            action, empty_genre, scifi, movie, later_season_show, trailer, basketball, disabled_sport,
        ])
        db.session.commit()

        db.session.add(Movie(all_video_id=movie.id, date_added=datetime.utcnow()))

        orbit_series = Series(all_video_id=later_season_show.id, num_seasons=1, num_episodes=1)
        db.session.add(orbit_series)
        db.session.commit()

        orbit_season = Season(
            series_id=orbit_series.id,
            season_number=3,
            num_episodes=1,
            description=LONG,
        )
        db.session.add(orbit_season)
        db.session.commit()

        orbit_ep = Episode(
            season_id=orbit_season.id,
            episode_number=1,
            name="Orbit Return",
            description=LONG,
            released_date=date.today() + timedelta(days=5),
            date_added=datetime.utcnow(),
        )
        db.session.add(orbit_ep)
        db.session.commit()

        self.movie_id = movie.id
        self.series_id = later_season_show.id

    def test_duplicate_page_one_and_alias_urls_redirect_permanently(self):
        cases = [
            ("/1", "/"),
            ("/featured/1", "/featured"),
            ("/trailers/1", "/trailers"),
            ("/nav/all_movie/1", "/nav/all_movie"),
            ("/nav/all_series/1", "/nav/all_series"),
            ("/nav/all_movies", "/nav/all_movie"),
            ("/nav/all_movies/1", "/nav/all_movie"),
            ("/nav/trailers/1", "/trailers"),
            ("/nav/trending", "/trending"),
            ("/trending/all", "/trending"),
            ("/genre/all/Action/page/1", "/genre/all/Action"),
            ("/genre/movie/Action/page/1", "/genre/movie/Action"),
            ("/sports/football", "/sports/"),
        ]
        for source, expected_suffix in cases:
            with self.subTest(source=source):
                resp = self.client.get(source)
                self.assertIn(resp.status_code, (301, 308))
                location = resp.headers["Location"]
                if expected_suffix == "/":
                    self.assertTrue(location.endswith("/") and not location.endswith("/1"), location)
                else:
                    self.assertTrue(location.endswith(expected_suffix), f"{location} != *{expected_suffix}")

    def test_out_of_range_and_invalid_urls_return_404(self):
        invalid_paths = [
            "/99999",
            "/nav/request/2",
            "/genre/invalidscope/Action",
            "/sports/nonexistent-sport",
            "/sports/cricket",
        ]
        for path in invalid_paths:
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 404)

    def test_enabled_sport_slug_remains_accessible(self):
        resp = self.client.get("/sports/basketball")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Basketball", html)

    def test_empty_genre_marks_noindex_and_series_genre_filters_type(self):
        empty_resp = self.client.get("/genre/all/Documentary")
        self.assertEqual(empty_resp.status_code, 200)
        self.assertIn('name="robots" content="noindex,follow"', empty_resp.get_data(as_text=True))

        series_resp = self.client.get("/genre/series/Action")
        self.assertEqual(series_resp.status_code, 200)
        series_html = series_resp.get_data(as_text=True)
        self.assertIn("Orbit Chronicles", series_html)
        self.assertNotIn("Solar Drift", series_html.split("ResultsGrid")[1].split("TrendingCol")[0])

    def test_collection_seo_live_search_and_upcoming_use_real_series_entry_url(self):
        series_video = db.session.get(AllVideo, self.series_id)

        with self.app.test_request_context():
            expected_url = video_url(series_video, season=3, episode=1)
            seo = build_collection_seo(
                title="Test Listing",
                description="Test description",
                canonical_path="/nav/all_series",
                items=[series_video],
            )
        item_list = next(s for s in seo["schemas"] if s.get("@type") == "ItemList")
        self.assertEqual(item_list["itemListElement"][0]["url"], expected_url)
        self.assertNotIn("/s1/e1/", item_list["itemListElement"][0]["url"])

        search_resp = self.client.get("/live_search?q=Orbit")
        self.assertEqual(search_resp.status_code, 200)
        results = search_resp.get_json()
        self.assertTrue(results)
        self.assertEqual(results[0]["url"], expected_url)

        home_html = self.client.get("/").get_data(as_text=True)
        self.assertIn(f"/download/series/orbit-chronicles/s3/e1/{self.series_id}", home_html)
        self.assertNotIn(f"/download/series/orbit-chronicles/s1/e1/{self.series_id}", home_html)

        cal_html = self.client.get("/release-calendar").get_data(as_text=True)
        self.assertIn(f"/download/series/orbit-chronicles/s3/e1/{self.series_id}", cal_html)
        self.assertNotIn(f"/download/series/orbit-chronicles/s1/e1/{self.series_id}", cal_html)

    def test_indexnow_external_url_ignores_non_canonical_request_host(self):
        movie = db.session.get(AllVideo, self.movie_id)
        with self.app.test_request_context(
            "/admin/edit_video/1", base_url="https://www.maxcinema.name.ng"
        ):
            root_url = _external_url("main.index")
            deduped = urls_for_video(movie)

        self.assertEqual(root_url, "https://maxcinema.name.ng/")
        self.assertTrue(deduped)
        for url in deduped:
            self.assertTrue(url.startswith("https://maxcinema.name.ng/"), url)

    def test_learn_tech_canonical_uses_site_base_url_even_on_non_canonical_host(self):
        resp = self.client.get("/learn-tech", base_url="https://www.maxcinema.name.ng")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('<link rel="canonical" href="https://maxcinema.name.ng/learn-tech">', html)
        self.assertIn("MaxCinema Learn Tech Masterclass", html)

    def test_trust_pages_use_valid_https_and_domain_emails(self):
        privacy_html = self.client.get("/privacy_policy").get_data(as_text=True)
        self.assertIn('href="https://maxcinema.name.ng"', privacy_html)
        self.assertNotIn('href="maxcinema.name.ng"', privacy_html)

        contact_html = self.client.get("/contact_us").get_data(as_text=True)
        self.assertIn("contact@maxcinema.name.ng", contact_html)
        self.assertNotIn("maxcinema.com", contact_html.lower())

        dmca_html = self.client.get("/dcma").get_data(as_text=True)
        self.assertIn("mailto:contact@maxcinema.name.ng", dmca_html)
        self.assertNotIn("maxcinema.com", dmca_html.lower())

    def test_internal_nav_and_cards_use_clean_canonical_semantic_links(self):
        for path in ("/", "/featured", "/trailers", "/nav/all_movie"):
            with self.subTest(path=path):
                html = self.client.get(path).get_data(as_text=True)
                self.assertNotIn('onclick="window.location.href=', html)
                self.assertNotIn("/nav/all_movie/1", html)
                self.assertNotIn("/nav/all_series/1", html)
                self.assertNotIn("/nav/all_movies", html)
                self.assertNotIn("/nav/trailers", html)
                self.assertNotIn("/nav/trending", html)
                self.assertNotIn("/genre/all/Action/page/1", html)

    def test_robots_txt_disallows_only_verified_non_html_endpoints(self):
        resp = self.client.get("/robots.txt")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("Allow: /", body)
        self.assertIn("Sitemap: https://maxcinema.name.ng/sitemap.xml", body)
        for path in ("/live_search", "/rate/", "/track/", "/ping", "/watch_download/"):
            self.assertIn(f"Disallow: {path}", body)
        # Ensure we do NOT blanket-block /api/, /admin/, /download/, or /search_result
        for allowed in ("Disallow: /api", "Disallow: /admin", "Disallow: /download", "Disallow: /search_result"):
            self.assertNotIn(allowed, body)


if __name__ == "__main__":
    unittest.main()
