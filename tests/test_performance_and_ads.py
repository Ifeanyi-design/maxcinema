import os
import re
import unittest
from datetime import date, datetime
from unittest.mock import patch

os.environ.setdefault("SECRET_KEY", "test-only-secret-performance-ads")

from flask import render_template_string
from sqlalchemy import event
from werkzeug.security import generate_password_hash

from app import create_app
import app.main_routes as main_routes
from app.extensions import db
from app.models import (
    AllVideo,
    Comment,
    Episode,
    Movie,
    MovieRequest,
    Rating,
    RecentItem,
    SearchTerm,
    Season,
    Series,
    Trailer,
    User,
)


LONG_DESC = "A thorough editorial description that easily satisfies minimum length thresholds. "


class PerformanceAdsTestConfig:
    TESTING = True
    ENABLE_RUNTIME_CACHES = False
    SECRET_KEY = "test-only-secret-performance-ads"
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


class PerformanceAndAdsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(PerformanceAdsTestConfig)

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.remove()

    def setUp(self):
        self._ctx = self.app.app_context()
        self._ctx.push()
        self.app.config["ENABLE_RUNTIME_CACHES"] = False
        main_routes.clear_runtime_caches()
        db.session.remove()
        db.drop_all()
        db.create_all()
        self.client = self.app.test_client()

    def tearDown(self):
        self.app.config["ENABLE_RUNTIME_CACHES"] = False
        main_routes.clear_runtime_caches()
        db.session.remove()
        db.drop_all()
        self._ctx.pop()

    def _capture_sql(self, fn):
        queries = []

        def listener(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)

        event.listen(db.engine, "before_cursor_execute", listener)
        try:
            result = fn()
        finally:
            event.remove(db.engine, "before_cursor_execute", listener)
        return result, queries

    def _seed_trending_catalog(self):
        movie = AllVideo(
            name="Trending Film",
            slug="trending-film",
            type="movie",
            active=True,
            trending=True,
            views=100,
            description=LONG_DESC,
            year_produced=2026,
            image="https://example.com/movie.jpg",
        )
        series_vid = AllVideo(
            name="Trending Series",
            slug="trending-series",
            type="series",
            active=True,
            trending=True,
            views=200,
            description=LONG_DESC,
            year_produced=2026,
            image="https://example.com/series.jpg",
        )
        trailer = Trailer(
            name="Trending Trailer",
            slug="trending-trailer",
            description="Official trailer preview.",
            trailer_link="https://www.youtube.com/embed/abc12345678",
            views=50,
            image="https://example.com/trailer.jpg",
        )
        db.session.add_all([movie, series_vid, trailer])
        db.session.flush()
        db.session.add(Movie(all_video_id=movie.id))
        series = Series(all_video_id=series_vid.id, num_seasons=1)
        db.session.add(series)
        db.session.flush()
        season = Season(series_id=series.id, season_number=1, release_date=date(2026, 1, 1))
        db.session.add(season)
        db.session.flush()
        db.session.add(
            Episode(
                season_id=season.id,
                episode_number=1,
                name="Pilot",
                description=LONG_DESC,
                released_date=date(2026, 1, 1),
            )
        )
        db.session.commit()
        return movie, series_vid, trailer

    def test_public_pages_do_not_run_admin_sidebar_count_queries(self):
        self._seed_trending_catalog()

        resp, queries = self._capture_sql(lambda: self.client.get("/contact_us"))
        self.assertEqual(resp.status_code, 200)
        joined_sql = "\n".join(queries).lower()
        self.assertNotIn("from movie_request", joined_sql)
        self.assertNotIn('from "user"', joined_sql)
        self.assertNotIn("from user ", joined_sql)

    def test_admin_login_skips_sidebar_counts_and_authenticated_admin_gets_them(self):
        admin = User(
            username="adminperf",
            email="adminperf@maxcinema.name.ng",
            password_hash=generate_password_hash("AdminPass123!"),
            is_admin=True,
        )
        db.session.add(admin)
        db.session.add(MovieRequest(name="Fan", email="f@example.com", movie_name="Dune 3", status="Pending"))
        db.session.commit()

        login_resp, login_queries = self._capture_sql(lambda: self.client.get("/admin/login"))
        self.assertEqual(login_resp.status_code, 200)
        self.assertNotIn("from movie_request", "\n".join(login_queries).lower())

        # Log in and confirm sidebar counts inject accurately on admin pages
        login_data = {"email": admin.email, "password": "AdminPass123!"}
        csrf_match = re.search(
            r'name="csrf_token"[^>]*value="([^"]+)"',
            login_resp.get_data(as_text=True),
        )
        if csrf_match:
            login_data["csrf_token"] = csrf_match.group(1)
        login_post = self.client.post(
            "/admin/login",
            data=login_data,
            headers={"Referer": "https://maxcinema.name.ng/admin/login"},
        )
        self.assertIn(login_post.status_code, (200, 302))
        with patch("app.admin.backup._call_backup_api", return_value=(False, None)):
            backup_resp = self.client.get("/admin/backup")
        self.assertEqual(backup_resp.status_code, 200)
        html = backup_resp.get_data(as_text=True)
        # Pending request badge (1) should appear instead of hardcoded 0
        self.assertIn(">1<", html)

    def test_sidebar_cache_avoids_repeated_db_queries_and_detachment_errors(self):
        self._seed_trending_catalog()
        self.app.config["ENABLE_RUNTIME_CACHES"] = True
        main_routes.clear_runtime_caches()

        resp1, queries1 = self._capture_sql(lambda: self.client.get("/contact_us"))
        self.assertEqual(resp1.status_code, 200)
        self.assertGreater(len(queries1), 0)

        # Force session clear to verify cached plain snapshots never trigger DetachedInstanceError
        db.session.remove()

        resp2, queries2 = self._capture_sql(lambda: self.client.get("/contact_us"))
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(len(queries2), 0)
        html2 = resp2.get_data(as_text=True)
        self.assertIn("Trending Film", html2)
        self.assertIn("Trending Series", html2)
        self.assertIn("Trending Trailer", html2)

    def test_comment_badge_cache_and_invalidation(self):
        movie, _, _ = self._seed_trending_catalog()
        for idx in range(3):
            db.session.add(
                Comment(
                    video_id=movie.id,
                    name="Frequent Fan",
                    email="fan@example.com",
                    text=f"Great film #{idx}",
                    date_added=datetime.utcnow(),
                )
            )
        db.session.commit()

        self.app.config["ENABLE_RUNTIME_CACHES"] = True
        main_routes.clear_runtime_caches()

        badges1, q1 = self._capture_sql(main_routes.build_comment_badges)
        self.assertIn("fan@example.com", badges1)
        self.assertEqual(len(q1), 1)

        badges2, q2 = self._capture_sql(main_routes.build_comment_badges)
        self.assertEqual(badges2, badges1)
        self.assertEqual(len(q2), 0)

        main_routes.invalidate_comment_badge_cache()
        _, q3 = self._capture_sql(main_routes.build_comment_badges)
        self.assertEqual(len(q3), 1)

    def test_rating_breakdown_uses_single_grouped_query(self):
        movie, _, _ = self._seed_trending_catalog()
        db.session.add_all([
            Rating(video_id=movie.id, ip_address="1.1.1.1", rating=5),
            Rating(video_id=movie.id, ip_address="1.1.1.2", rating=5),
            Rating(video_id=movie.id, ip_address="1.1.1.3", rating=4),
            Rating(video_id=movie.id, ip_address="1.1.1.4", rating=2),
        ])
        db.session.commit()

        movie_id = movie.id
        breakdown, queries = self._capture_sql(lambda: main_routes.get_rating_breakdown(movie_id))
        self.assertEqual(len(queries), 1)
        self.assertEqual(breakdown, {1: 0, 2: 1, 3: 0, 4: 1, 5: 2})

    def test_crawler_user_agent_skips_view_and_search_term_writes(self):
        movie, _, _ = self._seed_trending_catalog()
        start_views = movie.views

        bot_resp = self.client.get(
            f"/download/movie/{movie.slug}/{movie.id}",
            headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"},
        )
        self.assertEqual(bot_resp.status_code, 200)
        db.session.expire_all()
        self.assertEqual(db.session.get(AllVideo, movie.id).views, start_views)

        human_resp = self.client.get(
            f"/download/movie/{movie.slug}/{movie.id}",
            headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/126.0 Mobile"},
        )
        self.assertEqual(human_resp.status_code, 200)
        db.session.expire_all()
        self.assertEqual(db.session.get(AllVideo, movie.id).views, start_views + 1)

        # SearchTerm logging skipped for crawler, recorded for real browser
        self.client.get(
            "/search_result?search=trending",
            headers={"User-Agent": "Mozilla/5.0 (compatible; Bingbot/2.0)"},
        )
        self.assertIsNone(SearchTerm.query.filter_by(term="trending").first())

        self.client.get(
            "/search_result?search=trending",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0"},
        )
        term = SearchTerm.query.filter_by(term="trending").first()
        self.assertIsNotNone(term)
        self.assertEqual(term.count, 1)

    def test_recent_item_listener_ignores_updated_at_only_changes(self):
        movie, _, _ = self._seed_trending_catalog()
        recent_before = RecentItem.query.filter_by(video_id=movie.id).first()
        self.assertIsNotNone(recent_before)
        recent_id_before = recent_before.id

        movie.views = (movie.views or 0) + 1
        movie.updated_at = datetime.utcnow()
        db.session.commit()

        recent_after = RecentItem.query.filter_by(video_id=movie.id).first()
        self.assertIsNotNone(recent_after)
        self.assertEqual(recent_after.id, recent_id_before)

    def test_ad_banner_and_sticky_prevent_dual_atoptions_and_empty_sticky_bar(self):
        with patch.dict(
            os.environ,
            {
                "AD_IFRAME_SCRIPT_URL_TEMPLATE": "",
                "AD_STICKY_DESKTOP_KEY": "",
                "AD_STICKY_MOBILE_KEY": "",
            },
        ):
            with self.app.test_request_context():
                sticky_empty = render_template_string("{% include 'ads/stickyads.html' %}")
        self.assertNotIn("sticky-footer", sticky_empty)
        self.assertNotIn("sticky-footer-spacer", sticky_empty)

        with patch.dict(
            os.environ,
            {
                "AD_IFRAME_SCRIPT_URL_TEMPLATE": "https://ads.example.test/22/{key}",
                "AD_BANNER_KEY": "desk-banner",
                "AD_BANNER_MOBILE_KEY": "mob-banner",
                "AD_STICKY_DESKTOP_KEY": "desk-sticky",
                "AD_STICKY_MOBILE_KEY": "mob-sticky",
            },
        ):
            with self.app.test_request_context():
                banner_html = render_template_string("{% include 'ads/banner.html' %}")
                sticky_html = render_template_string("{% include 'ads/stickyads.html' %}")

        # Single queued script block instead of two eager <script src=...> tags clobbering atOptions
        self.assertNotIn('<script src="https://ads.example.test/22/desk-banner"></script>', banner_html)
        self.assertIn("__mcAdQueue", banner_html)
        self.assertIn("matchMedia", banner_html)
        self.assertIn("min-h-[50px] md:min-h-[90px]", banner_html)
        self.assertIn("desk-banner", banner_html)
        self.assertIn("mob-banner", banner_html)

        self.assertIn("sticky-footer", sticky_html)
        self.assertIn("sticky-footer-spacer", sticky_html)
        self.assertIn("__mcAdQueue", sticky_html)
        self.assertIn("desk-sticky", sticky_html)
        self.assertIn("mob-sticky", sticky_html)


if __name__ == "__main__":
    unittest.main()
