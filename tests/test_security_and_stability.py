import os
import re
import unittest
from datetime import date, datetime

os.environ.setdefault("SECRET_KEY", "test-only-secret-security-stability")

from werkzeug.security import check_password_hash, generate_password_hash

from app import create_app
from app.extensions import db
from app.models import (
    AllVideo,
    Episode,
    Movie,
    MovieRequest,
    Season,
    Series,
    SportsCompetition,
    SportsSport,
    SportsStanding,
    SportsTeam,
    Trailer,
    User,
    WatchlistNotify,
    WeeklyPoll,
    WeeklyPollOption,
)


LONG_DESC = (
    "A detailed editorial overview with apostrophes like O'Connor's Journey "
    "and safe handling of </script><script>alert('xss')</script> characters."
)


class SecurityStabilityTestConfig:
    TESTING = True
    WTF_CSRF_ENABLED = True
    SECRET_KEY = "test-only-secret-security-stability"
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


class SecurityAndStabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SecurityStabilityTestConfig)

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
        self.client = self.app.test_client()

        self.admin = User(
            username="adminuser",
            email="admin@maxcinema.name.ng",
            password_hash=generate_password_hash("AdminPass123!"),
            is_admin=True,
        )
        self.regular_user = User(
            username="member1",
            email="member@maxcinema.name.ng",
            password_hash=generate_password_hash("MemberPass123!"),
            is_admin=False,
        )
        db.session.add_all([self.admin, self.regular_user])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self._ctx.pop()

    def _extract_csrf(self, html: str) -> str:
        match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)
        if not match:
            match = re.search(r'name="csrf-token"[^>]*content="([^"]+)"', html)
        self.assertIsNotNone(match, "Expected CSRF token in HTML response")
        return match.group(1)

    def _post(self, url: str, headers=None, **kwargs):
        merged_headers = {"Referer": f"https://maxcinema.name.ng{url}"}
        if headers:
            merged_headers.update(headers)
        return self.client.post(url, headers=merged_headers, **kwargs)

    def _login_admin(self) -> str:
        resp = self.client.get("/admin/login")
        self.assertEqual(resp.status_code, 200)
        token = self._extract_csrf(resp.get_data(as_text=True))
        login_resp = self._post(
            "/admin/login",
            data={
                "csrf_token": token,
                "email": self.admin.email,
                "password": "AdminPass123!",
            },
            follow_redirects=False,
        )
        self.assertEqual(login_resp.status_code, 302)
        dash = self.client.get("/admin/")
        self.assertEqual(dash.status_code, 200)
        return self._extract_csrf(dash.get_data(as_text=True))

    def _create_movie(self, name="Test Movie", slug="test-movie", description=LONG_DESC):
        video = AllVideo(
            name=name,
            slug=slug,
            type="movie",
            active=True,
            description=description,
            year_produced=2026,
            image="https://example.com/poster.jpg",
        )
        db.session.add(video)
        db.session.flush()
        db.session.add(Movie(all_video_id=video.id))
        db.session.commit()
        return video

    def _create_series_with_episode(self):
        video = AllVideo(
            name="Cyber Show",
            slug="cyber-show",
            type="series",
            active=True,
            description=LONG_DESC,
            year_produced=2026,
            image="https://example.com/series.jpg",
        )
        db.session.add(video)
        db.session.flush()
        series = Series(all_video_id=video.id, num_seasons=1)
        db.session.add(series)
        db.session.flush()
        season = Season(series_id=series.id, season_number=1, release_date=date(2026, 1, 1))
        db.session.add(season)
        db.session.flush()
        episode = Episode(
            season_id=season.id,
            episode_number=1,
            name="Pilot",
            description=LONG_DESC,
            released_date=date(2026, 1, 1),
        )
        db.session.add(episode)
        db.session.commit()
        return video, season, episode

    def test_edit_user_does_not_expose_or_rehash_password(self):
        self._login_admin()
        original_hash = self.regular_user.password_hash

        get_resp = self.client.get(f"/admin/edit-user/{self.regular_user.id}")
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.get_data(as_text=True)
        self.assertNotIn(original_hash, html)
        self.assertIn('name="new_password"', html)
        self.assertNotIn('name="password_hash"', html)

        token = self._extract_csrf(html)
        post_resp = self._post(
            f"/admin/edit-user/{self.regular_user.id}",
            data={
                "csrf_token": token,
                "username": "member1_renamed",
                "email": self.regular_user.email,
                "new_password": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(post_resp.status_code, 302)

        updated = db.session.get(User, self.regular_user.id)
        self.assertEqual(updated.username, "member1_renamed")
        self.assertEqual(updated.password_hash, original_hash)
        self.assertTrue(check_password_hash(updated.password_hash, "MemberPass123!"))

        # Explicitly providing a new password hashes it once and replaces the old hash
        get_resp2 = self.client.get(f"/admin/edit-user/{self.regular_user.id}")
        token2 = self._extract_csrf(get_resp2.get_data(as_text=True))
        post_resp2 = self._post(
            f"/admin/edit-user/{self.regular_user.id}",
            data={
                "csrf_token": token2,
                "username": "member1_renamed",
                "email": self.regular_user.email,
                "new_password": "BrandNewPassword99!",
            },
            follow_redirects=False,
        )
        self.assertEqual(post_resp2.status_code, 302)

        updated2 = db.session.get(User, self.regular_user.id)
        self.assertNotEqual(updated2.password_hash, original_hash)
        self.assertTrue(check_password_hash(updated2.password_hash, "BrandNewPassword99!"))
        self.assertFalse(check_password_hash(updated2.password_hash, "MemberPass123!"))

    def test_add_user_requires_password(self):
        self._login_admin()
        get_resp = self.client.get("/admin/add-user")
        token = self._extract_csrf(get_resp.get_data(as_text=True))

        resp = self._post(
            "/admin/add-user",
            data={
                "csrf_token": token,
                "username": "nopassuser",
                "email": "nopass@maxcinema.name.ng",
                "new_password": "   ",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(User.query.filter_by(email="nopass@maxcinema.name.ng").first())

    def test_admin_login_rejects_non_admin_and_uses_noindex_layout(self):
        get_resp = self.client.get("/admin/login")
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.get_data(as_text=True)
        self.assertIn("noindex, nofollow", html)
        self.assertNotIn("ad-controller.js", html)

        token = self._extract_csrf(html)
        resp = self._post(
            "/admin/login",
            data={
                "csrf_token": token,
                "email": self.regular_user.email,
                "password": "MemberPass123!",
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 200)
        # Still cannot reach admin dashboard
        dash = self.client.get("/admin/")
        self.assertEqual(dash.status_code, 302)

    def test_global_csrf_enforced_and_bearer_agent_api_exempt(self):
        movie = self._create_movie()

        # Public POST endpoints reject missing CSRF token
        self.assertEqual(
            self._post(f"/rate/{movie.id}", json={"rating": 5}).status_code,
            400,
        )
        self.assertEqual(
            self._post("/track/event", json={"event": "share_click"}).status_code,
            400,
        )
        self.assertEqual(
            self._post("/request/movie", data={"name": "A", "movie_name": "B"}).status_code,
            400,
        )

        # Public POST with valid X-CSRFToken header succeeds
        home = self.client.get("/")
        csrf_token = self._extract_csrf(home.get_data(as_text=True))
        ok_rate = self._post(
            f"/rate/{movie.id}",
            json={"rating": 4},
            headers={"X-CSRFToken": csrf_token},
        )
        self.assertEqual(ok_rate.status_code, 200)
        ok_track = self._post(
            "/track/event",
            json={"event": "share_click", "target": "btn", "page": "/"},
            headers={"X-CSRFToken": csrf_token},
        )
        self.assertEqual(ok_track.status_code, 200)

        # Stateless Bearer-token Agent API is exempt from cookie CSRF (returns 401, not 400)
        agent_resp = self.client.post("/api/agent/v1/movies/import", json={})
        self.assertEqual(agent_resp.status_code, 401)

    def test_state_changing_admin_routes_reject_get_and_require_csrf_on_post(self):
        csrf_token = self._login_admin()
        movie = self._create_movie()
        trailer = Trailer(
            name="Test Trailer",
            slug="test-trailer",
            description="Official trailer description",
            trailer_link="https://www.youtube.com/embed/abc12345678",
        )
        req = MovieRequest(name="Visitor", email="v@example.com", movie_name="Wanted Film")
        watch = WatchlistNotify(video_id=movie.id, email="w@example.com")
        poll = WeeklyPoll(question="Best movie?", is_active=False, starts_at=datetime.utcnow())
        db.session.add_all([trailer, req, watch, poll])
        db.session.flush()
        db.session.add_all([
            WeeklyPollOption(poll_id=poll.id, option_text="A", votes=0),
            WeeklyPollOption(poll_id=poll.id, option_text="B", votes=0),
        ])
        db.session.commit()

        mutation_urls = [
            f"/admin/release-notify/{movie.id}",
            f"/admin/delete_video/dashboard/{movie.id}",
            f"/admin/delete-trailer/{trailer.id}",
            f"/admin/polls/activate/{poll.id}",
            f"/admin/polls/delete/{poll.id}",
            f"/admin/requests/update/{req.id}/Filled",
            f"/admin/requests/delete/{req.id}",
            f"/admin/watchlist-notify/mark/{watch.id}",
            "/admin/logout",
        ]

        for url in mutation_urls:
            with self.subTest(method="GET", url=url):
                # 3-segment /admin/<action>/<id> GETs fall through to /<det>/<name>/<int:id>
                # which aborts with 404; all other routes return 405 Method Not Allowed.
                self.assertIn(self.client.get(url).status_code, (404, 405))
            with self.subTest(method="POST_no_csrf", url=url):
                self.assertEqual(self._post(url).status_code, 400)

        # Valid POST with CSRF works on state transitions
        self.assertEqual(
            self._post(
                f"/admin/requests/update/{req.id}/Filled",
                data={"csrf_token": csrf_token},
            ).status_code,
            302,
        )
        self.assertEqual(db.session.get(MovieRequest, req.id).status, "Filled")

        self.assertEqual(
            self._post(
                f"/admin/polls/activate/{poll.id}",
                data={"csrf_token": csrf_token},
            ).status_code,
            302,
        )
        self.assertTrue(db.session.get(WeeklyPoll, poll.id).is_active)

        self.assertEqual(
            self._post(
                f"/admin/watchlist-notify/mark/{watch.id}",
                data={"csrf_token": csrf_token},
            ).status_code,
            302,
        )
        self.assertTrue(db.session.get(WatchlistNotify, watch.id).notified)

    def test_sports_competition_route_works_with_standings(self):
        sport = SportsSport(name="Football", slug="football", enabled=True)
        db.session.add(sport)
        db.session.flush()
        comp = SportsCompetition(
            sport_id=sport.id,
            provider_name="thesportsdb",
            provider_competition_id="epl-1",
            name="Premier League",
            slug="premier-league",
            enabled=True,
            hidden=False,
        )
        team = SportsTeam(
            sport_id=sport.id,
            name="Arsenal",
            slug="arsenal",
            provider_name="thesportsdb",
            provider_team_id="ars-1",
        )
        db.session.add_all([comp, team])
        db.session.flush()
        standing = SportsStanding(
            competition_id=comp.id,
            team_id=team.id,
            position=1,
            played=10,
            won=8,
            drawn=1,
            lost=1,
            points=25,
        )
        db.session.add(standing)
        db.session.commit()

        resp = self.client.get("/sports/football/competitions/premier-league")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Premier League", html)
        self.assertIn("Arsenal", html)

    def test_watch_series_renders_stream_template_without_500(self):
        series_video, season, ep = self._create_series_with_episode()
        resp = self.client.get(
            f"/watch_series/series/{series_video.slug}/{ep.id}/s{season.season_number}/e{ep.episode_number}"
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Cyber Show", html)
        self.assertIn("noindex,follow", html)

        bad_season = self.client.get(
            f"/watch_series/series/{series_video.slug}/{ep.id}/sabc/e1"
        )
        self.assertEqual(bad_season.status_code, 404)

    def test_catchall_detail_and_watch_trailer_reject_invalid_segments(self):
        trailer = Trailer(
            name="O'Connor's </script><script>alert(1)</script> Trailer",
            slug="oconnor-trailer",
            description="Official trailer preview",
            trailer_link="https://www.youtube.com/embed/abc12345678",
        )
        db.session.add(trailer)
        db.session.commit()

        self.assertEqual(self.client.get("/unknown/foo/123").status_code, 404)
        self.assertEqual(self.client.get("/trailers/login/oconnor-trailer").status_code, 404)
        self.assertEqual(self.client.get("/trailers/nonexistent/oconnor-trailer").status_code, 404)

        ok_trailer = self.client.get("/trailers/trailer_watch/oconnor-trailer")
        self.assertEqual(ok_trailer.status_code, 200)
        html = ok_trailer.get_data(as_text=True)
        self.assertNotIn("</script><script>alert(1)</script>", html)

    def test_xss_escaping_and_telegram_cta_links_on_movie_and_stream_pages(self):
        movie = self._create_movie(
            name="O'Connor's </script><script>alert(1)</script>",
            slug="oconnors-movie",
            description=LONG_DESC,
        )

        movie_resp = self.client.get(f"/download/movie/{movie.slug}/{movie.id}")
        self.assertEqual(movie_resp.status_code, 200)
        movie_html = movie_resp.get_data(as_text=True)
        self.assertNotIn("</script><script>alert(1)</script>", movie_html)
        self.assertNotIn('id="banner-close"', movie_html)
        self.assertIn('href="https://t.me/MaxCinemaOfficial"', movie_html)

        stream_resp = self.client.get(f"/watch_movie/movie/{movie.slug}/{movie.id}")
        self.assertEqual(stream_resp.status_code, 200)
        stream_html = stream_resp.get_data(as_text=True)
        self.assertNotIn("</script><script>alert(1)</script>", stream_html)

    def test_movie_start_download_handles_missing_link_gracefully(self):
        movie = self._create_movie(name="No Link Film", slug="no-link-film")
        resp = self.client.get(f"/movie/{movie.slug}/{movie.id}/start")
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
