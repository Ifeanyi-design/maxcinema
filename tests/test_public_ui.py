import os
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-only-secret-public-ui")

from app import create_app, is_holiday_theme_active
from app.extensions import db
from app.models import AllVideo, Movie, Trailer


LONG = "A detailed, editorially useful plot synopsis that is comfortably over the minimum length. "


class PublicUiTestConfig:
    TESTING = True
    SECRET_KEY = "test-only-secret-public-ui"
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


class PublicUiModernizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(PublicUiTestConfig)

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
        self.movies = []
        for idx in range(26):
            movie = AllVideo(
                name=f"Cinema Feature {idx}",
                slug=f"cinema-feature-{idx}",
                type="movie",
                active=True,
                featured=(idx < 6),
                trending=(idx < 3),
                description=LONG,
                year_produced=2026,
                rating=4.5,
                image=f"https://example.test/poster-{idx}.jpg",
                date_added=datetime.utcnow(),
            )
            db.session.add(movie)
            db.session.flush()
            db.session.add(Movie(all_video_id=movie.id, date_added=datetime.utcnow()))
            self.movies.append(movie)

        trailer = Trailer(
            name="Cinema Feature Teaser",
            slug="cinema-feature-teaser",
            trailer_link="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            description=LONG,
            image="https://example.test/teaser.jpg",
            release_year=2026,
        )
        db.session.add(trailer)
        db.session.commit()
        self.first_movie_id = self.movies[0].id

    def test_unified_header_theme_toggle_and_active_links(self):
        for path in ("/", "/trailers", "/nav/all_movie"):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                html = resp.get_data(as_text=True)
                self.assertIn('<meta name="color-scheme" content="light dark">', html)
                self.assertIn("maxcinema-theme", html)
                self.assertIn('data-theme-toggle', html)
                self.assertIn(">Home<", html)
                self.assertNotIn(">Homes<", html)
                self.assertIn('href="/social"', html)
                self.assertIn('href="/sports/"', html)
                self.assertIn('aria-current="page"', html)
                self.assertNotIn("search=boy", html)
                self.assertNotIn("trending.js", html)
                self.assertIn('id="comment-notification"', html)

    def test_lcp_priority_no_opacity_delay_and_single_scroll_carousel(self):
        home_html = self.client.get("/").get_data(as_text=True)
        self.assertIn('fetchpriority="high"', home_html)
        self.assertNotIn("img.classList.add('opacity-0'", home_html)
        self.assertIn('id="ScrollLeft"', home_html)
        self.assertNotIn("id=\"ScrollLeft\" onclick=", home_html)
        self.assertIn("bottom-24 md:bottom-28", home_html)

        detail_html = self.client.get(
            f"/download/movie/cinema-feature-0/{self.first_movie_id}"
        ).get_data(as_text=True)
        self.assertIn('fetchpriority="high"', detail_html)

    def test_shared_pagination_macro_outputs_canonical_page_one_and_aria_current(self):
        resp_p2 = self.client.get("/2")
        self.assertEqual(resp_p2.status_code, 200)
        html_p2 = resp_p2.get_data(as_text=True)
        self.assertIn('aria-label="Pagination"', html_p2)
        self.assertIn('href="/"', html_p2)
        self.assertIn('aria-current="page"', html_p2)
        self.assertNotIn('href="/1"', html_p2)

    def test_social_banner_has_relative_positioning_when_links_configured(self):
        with patch.dict(os.environ, {"YOUTUBE_CHANNEL_URL": "https://youtube.com/@maxcinema"}):
            html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="social-banner"', html)
        self.assertIn('class="relative w-full bg-[#830506] text-white"', html)

    def test_holiday_theme_auto_window_and_env_override(self):
        with patch.dict(os.environ, {"HOLIDAY_THEME_MODE": "auto"}):
            self.assertTrue(is_holiday_theme_active(date(2026, 12, 1)))
            self.assertTrue(is_holiday_theme_active(date(2026, 12, 25)))
            self.assertTrue(is_holiday_theme_active(date(2027, 1, 3)))
            self.assertFalse(is_holiday_theme_active(date(2027, 1, 4)))
            self.assertFalse(is_holiday_theme_active(date(2026, 11, 30)))

        with patch.dict(os.environ, {"HOLIDAY_THEME_MODE": "on"}):
            html_on = self.client.get("/").get_data(as_text=True)
            self.assertIn('id="holiday-ribbon"', html_on)

        with patch.dict(os.environ, {"HOLIDAY_THEME_MODE": "off"}):
            html_off = self.client.get("/").get_data(as_text=True)
            self.assertNotIn('id="holiday-ribbon"', html_off)
            self.assertNotIn("Holiday Edition", html_off)

    def test_compiled_tailwind_css_uses_class_dark_mode(self):
        css_path = Path(self.app.static_folder) / "css" / "style.css"
        css = css_path.read_text(encoding="utf-8")
        self.assertIn(".dark\\:bg-\\[\\#0e0e13\\]:is(.dark *)", css)
        self.assertNotIn("@media (prefers-color-scheme:dark){.dark\\:", css)


if __name__ == "__main__":
    unittest.main()
