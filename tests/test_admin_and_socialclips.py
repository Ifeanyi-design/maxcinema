import os
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-pr5")

from werkzeug.security import generate_password_hash

from app import create_app
from app.extensions import db
from app.models import (
    AllVideo,
    BrokenLinkReport,
    EmailHistory,
    Episode,
    Movie,
    MovieRequest,
    RecentItem,
    SearchTerm,
    Season,
    Series,
    SocialSyncLock,
    SocialVideo,
    Trailer,
    User,
)
from app.social_sync import (
    acquire_sync_lock,
    build_youtube_url,
    classify_youtube_short,
    fetch_youtube_video_details_batched,
    match_social_video_to_catalog,
    parse_iso8601_duration,
    release_sync_lock,
    sync_youtube_channel,
)


def _extract_csrf_token(html: str) -> str:
    m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)
    if m:
        return m.group(1)
    m = re.search(r'name="csrf-token"[^>]*content="([^"]+)"', html)
    return m.group(1) if m else ""


class Pr5TestConfig:
    TESTING = True
    SECRET_KEY = "test-secret-key-for-pr5"
    SQLALCHEMY_DATABASE_URI = "sqlite://"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"connect_args": {"check_same_thread": False}}
    SITE_BASE_URL = "https://maxcinema.name.ng"
    PREFERRED_URL_SCHEME = "https"
    WTF_CSRF_ENABLED = True
    INDEXNOW_ENABLED = False
    INDEXNOW_KEY = ""
    INDEXNOW_KEY_FILENAME = ""
    INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
    SEO_EPISODE_INDEX_MODE = "all"


class AdminAndSocialClipsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(Pr5TestConfig)

    def setUp(self):
        self._prev_sync_secret = os.environ.get("SOCIAL_SYNC_SECRET")
        self._prev_publish_mode = os.environ.get("SOCIAL_SYNC_PUBLISH_MODE")
        os.environ["SOCIAL_SYNC_SECRET"] = "unit-test-sync-secret-123"
        os.environ.pop("SOCIAL_SYNC_PUBLISH_MODE", None)

        self.ctx = self.app.app_context()
        self.ctx.push()
        db.session.remove()
        db.drop_all()
        db.create_all()

        self.admin_user = User(
            username="admin_pr5",
            email="admin_pr5@maxcinema.test",
            password_hash=generate_password_hash("StrongPass!123"),
            is_admin=True,
        )
        db.session.add(self.admin_user)
        db.session.commit()

        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        if self._prev_sync_secret is None:
            os.environ.pop("SOCIAL_SYNC_SECRET", None)
        else:
            os.environ["SOCIAL_SYNC_SECRET"] = self._prev_sync_secret
        if self._prev_publish_mode is None:
            os.environ.pop("SOCIAL_SYNC_PUBLISH_MODE", None)
        else:
            os.environ["SOCIAL_SYNC_PUBLISH_MODE"] = self._prev_publish_mode

    def _login_admin(self):
        resp = self.client.get("/admin/login", base_url="https://maxcinema.name.ng")
        token = _extract_csrf_token(resp.get_data(as_text=True))
        login_resp = self.client.post(
            "/admin/login",
            data={
                "csrf_token": token,
                "email": "admin_pr5@maxcinema.test",
                "password": "StrongPass!123",
            },
            headers={"Referer": "https://maxcinema.name.ng/admin/login"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(login_resp.status_code, 302)
        return token

    def _get_csrf(self, path="/admin/"):
        resp = self.client.get(path, base_url="https://maxcinema.name.ng")
        return _extract_csrf_token(resp.get_data(as_text=True))

    # ------------------------------------------------------------------
    # 1. Admin bug fixes & UX workflows
    # ------------------------------------------------------------------
    def test_dead_zombie_templates_deleted_and_no_duplicate_alpine(self):
        templates_dir = os.path.join(
            os.path.dirname(__file__), "..", "app", "admin", "templates", "admin"
        )
        for dead in (
            "episode_form.html",
            "movie_form.html",
            "movies.html",
            "series_form.html",
            "servers.html",
            "view_trailer.html",
            "seasons..html",
        ):
            self.assertFalse(os.path.exists(os.path.join(templates_dir, dead)), f"{dead} should be removed")

        with open(os.path.join(templates_dir, "sidebar.html"), "r", encoding="utf-8") as fh:
            sidebar_html = fh.read()
        self.assertNotIn("alpinejs", sidebar_html)

    def test_incomplete_content_uses_all_video_id_and_groups_by_season(self):
        # Create dummy movies first so AllVideo.id != Series.id
        for i in range(3):
            m = AllVideo(name=f"Filler Movie {i}", slug=f"filler-movie-{i}", type="movie", active=True, download_link="code")
            db.session.add(m)
        db.session.commit()

        av = AllVideo(name="Arcane Show", slug="arcane-show", type="series", active=True)
        db.session.add(av)
        db.session.flush()
        ser = Series(all_video_id=av.id, num_seasons=1, num_episodes=1)
        db.session.add(ser)
        db.session.flush()
        season = Season(series_id=ser.id, season_number=1)
        db.session.add(season)
        db.session.flush()
        ep = Episode(season_id=season.id, episode_number=1, name="Pilot", download_link="")
        db.session.add(ep)
        db.session.commit()

        self.assertNotEqual(av.id, ser.id)

        self._login_admin()
        resp = self.client.get("/admin/incomplete-content", base_url="https://maxcinema.name.ng")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # Must NOT have duplicate heading
        self.assertEqual(html.count("Episodes without Links"), 1)
        # Must link using AllVideo.id (av.id), NOT Series.id (ser.id)
        expected_edit = f"/admin/episodes/{av.slug}/incomplete/{av.id}/{season.id}/{ep.id}/edit"
        self.assertIn(expected_edit, html)
        self.assertIn("Bulk Import Links", html)

    def test_stats_dashboard_renders_req_rejected_and_series_views(self):
        av = AllVideo(name="Hit Series", slug="hit-series", type="series", active=True, views=555, downloads=12)
        db.session.add(av)
        db.session.add(MovieRequest(name="Ada", email="ada@test.com", movie_name="Old Film", status="Rejected"))
        db.session.commit()

        from app.admin import analytics as admin_analytics
        admin_analytics._stats_cache["context"].clear()
        admin_analytics._stats_cache["timestamp"].clear()

        self._login_admin()
        resp = self.client.get("/admin/stats", base_url="https://maxcinema.name.ng")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # Rejected count = 1 should appear and seriesChart should use views (555), not downloads (12)
        self.assertIn("[555]", html)
        self.assertIn("Rejected", html)

    def test_add_series_defaults_type_and_add_trailer_auto_slugs(self):
        self._login_admin()

        resp = self.client.get("/admin/series/add/dashboard", base_url="https://maxcinema.name.ng")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertRegex(html, r'<option[^>]*selected[^>]*value="series"|<option[^>]*value="series"[^>]*selected')

        token = self._get_csrf("/admin/add-trailer/trailer")
        post_resp = self.client.post(
            "/admin/add-trailer/trailer",
            data={
                "csrf_token": token,
                "name": "Dune Part Three Official Trailer",
                "slug": "",
                "trailer_link": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            },
            headers={"Referer": "https://maxcinema.name.ng/admin/add-trailer/trailer"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(post_resp.status_code, 302)
        trailer = Trailer.query.filter_by(name="Dune Part Three Official Trailer").first()
        self.assertIsNotNone(trailer)
        self.assertEqual(trailer.slug, "dune-part-three-official-trailer")

    def test_edit_video_checks_slug_uniqueness_and_optional_bump_recent(self):
        old_time = datetime(2024, 1, 1, 12, 0, 0)
        v1 = AllVideo(name="Movie One", slug="movie-one", type="movie", active=True, date_added=old_time)
        v2 = AllVideo(name="Movie Two", slug="movie-two", type="movie", active=True, date_added=old_time)
        db.session.add_all([v1, v2])
        db.session.commit()
        db.session.add(Movie(all_video_id=v1.id, date_added=old_time))
        RecentItem.query.filter_by(video_id=v1.id).update({"date_added": old_time})
        db.session.commit()

        self._login_admin()
        token = self._get_csrf(f"/admin/edit_video/dashboard/{v1.id}")

        # Duplicate slug must NOT 500
        dup_resp = self.client.post(
            f"/admin/edit_video/dashboard/{v1.id}",
            data={
                "csrf_token": token,
                "name": "Movie One",
                "slug": "movie-two",
                "type": "movie",
                "active": "y",
            },
            headers={"Referer": f"https://maxcinema.name.ng/admin/edit_video/dashboard/{v1.id}"},
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertIn("already in use", dup_resp.get_data(as_text=True))

        # Editing without bump_recent preserves old RecentItem date_added
        ok_resp = self.client.post(
            f"/admin/edit_video/dashboard/{v1.id}",
            data={
                "csrf_token": token,
                "name": "Movie One Updated",
                "slug": "movie-one",
                "type": "movie",
                "active": "y",
            },
            headers={"Referer": f"https://maxcinema.name.ng/admin/edit_video/dashboard/{v1.id}"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(ok_resp.status_code, 302)
        recent = RecentItem.query.filter_by(video_id=v1.id).first()
        self.assertEqual(recent.date_added, old_time)

        # Editing WITH bump_recent=1 updates RecentItem date_added
        bump_resp = self.client.post(
            f"/admin/edit_video/dashboard/{v1.id}",
            data={
                "csrf_token": token,
                "name": "Movie One Bumped",
                "slug": "movie-one",
                "type": "movie",
                "active": "y",
                "bump_recent": "1",
            },
            headers={"Referer": f"https://maxcinema.name.ng/admin/edit_video/dashboard/{v1.id}"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(bump_resp.status_code, 302)
        recent = RecentItem.query.filter_by(video_id=v1.id).first()
        self.assertIsNotNone(recent)
        self.assertGreater(recent.date_added, old_time)

    def test_episodes_toolbar_and_save_and_add_next_episode(self):
        av = AllVideo(name="Hero Academia", slug="hero-academia", type="series", active=True)
        db.session.add(av)
        db.session.flush()
        ser = Series(all_video_id=av.id, num_seasons=1, num_episodes=1)
        db.session.add(ser)
        db.session.flush()
        season = Season(series_id=ser.id, season_number=1, completed=False)
        db.session.add(season)
        db.session.flush()
        ep1 = Episode(season_id=season.id, episode_number=1, name="Ep One", download_link="abc")
        db.session.add(ep1)
        db.session.commit()

        self._login_admin()
        list_resp = self.client.get(
            f"/admin/series/{av.slug}/season-1/episodes/series/{season.id}",
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(list_resp.status_code, 200)
        list_html = list_resp.get_data(as_text=True)
        self.assertIn("+ Add Episode", list_html)
        self.assertIn("Bulk Import Links", list_html)
        self.assertIn("Mark Season Completed", list_html)
        self.assertIn("Sub ✓", list_html)

        # Add episode GET pre-fills episode_number=2
        add_url = f"/admin/seasons/serie/{season.id}/episodes/add"
        get_add = self.client.get(add_url, base_url="https://maxcinema.name.ng")
        self.assertEqual(get_add.status_code, 200)
        self.assertIn('value="2"', get_add.get_data(as_text=True))

        token = _extract_csrf_token(get_add.get_data(as_text=True))
        post_add = self.client.post(
            add_url,
            data={
                "csrf_token": token,
                "episode_number": "2",
                "name": "Ep Two",
                "save_and_next": "1",
            },
            headers={"Referer": f"https://maxcinema.name.ng{add_url}"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(post_add.status_code, 302)
        self.assertIn("next_ep=3", post_add.location)

    # ------------------------------------------------------------------
    # 2. Broken Link Reporting (Public -> Admin Queue)
    # ------------------------------------------------------------------
    def test_broken_link_report_flow_dedup_and_admin_resolve(self):
        movie = AllVideo(
            name="Broken Link Movie",
            slug="broken-link-movie",
            type="movie",
            active=True,
            download_link="some_code",
            description="A full movie description for testing the broken link report workflow.",
        )
        db.session.add(movie)
        db.session.commit()
        db.session.add(Movie(all_video_id=movie.id))
        db.session.commit()

        # Without CSRF token -> 400
        no_csrf = self.client.post(
            "/report-broken-link",
            json={"video_id": movie.id, "reason": "dead_link"},
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(no_csrf.status_code, 400)

        # Fetch public movie page -> contains Report Broken Link button + CSRF meta
        page = self.client.get(
            f"/download/movie/{movie.slug}/{movie.id}",
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(page.status_code, 200)
        page_html = page.get_data(as_text=True)
        self.assertIn("Report Broken Link", page_html)
        csrf = _extract_csrf_token(page_html)
        self.assertTrue(csrf)

        # Submit report twice -> deduplicates and increments report_count to 2
        r1 = self.client.post(
            "/report-broken-link",
            json={"video_id": movie.id, "reason": "dead_link", "details": "Server 1 404"},
            headers={"X-CSRFToken": csrf, "Referer": f"https://maxcinema.name.ng/download/movie/{movie.slug}/{movie.id}"},
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.get_json()["report_count"], 1)

        r2 = self.client.post(
            "/report-broken-link",
            json={"video_id": movie.id, "reason": "dead_link", "details": "Still dead"},
            headers={"X-CSRFToken": csrf, "Referer": f"https://maxcinema.name.ng/download/movie/{movie.slug}/{movie.id}"},
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["report_count"], 2)
        self.assertEqual(BrokenLinkReport.query.count(), 1)

        report_id = r1.get_json()["report_id"]

        # Admin views queue and resolves
        self._login_admin()
        q_resp = self.client.get("/admin/broken-links", base_url="https://maxcinema.name.ng")
        self.assertEqual(q_resp.status_code, 200)
        q_html = q_resp.get_data(as_text=True)
        self.assertIn("Broken Link Movie", q_html)
        self.assertIn("×2", q_html)

        admin_csrf = _extract_csrf_token(q_html)
        res_resp = self.client.post(
            f"/admin/broken-links/{report_id}/status/resolved",
            data={"csrf_token": admin_csrf, "return_status": "open"},
            headers={"Referer": "https://maxcinema.name.ng/admin/broken-links"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(res_resp.status_code, 302)
        rep = BrokenLinkReport.query.get(report_id)
        self.assertEqual(rep.status, "resolved")
        self.assertIsNotNone(rep.resolved_at)

    # ------------------------------------------------------------------
    # 3. Requests Demand Queue & Fill + Email
    # ------------------------------------------------------------------
    def test_requests_demand_queue_and_fill_and_email(self):
        req = MovieRequest(name="Chidi", email="chidi@example.com", movie_name="Interstellar", status="Pending")
        db.session.add(req)
        db.session.add(SearchTerm(term="Unmatched SciFi Gem", count=14))
        db.session.commit()

        self._login_admin()
        resp = self.client.get("/admin/requests?status=Pending", base_url="https://maxcinema.name.ng")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Interstellar", html)
        self.assertIn("Unmatched SciFi Gem", html)

        csrf = _extract_csrf_token(html)
        with patch("app.admin.helpers._send_email_notification", return_value=(True, None)) as mock_send:
            fill_resp = self.client.post(
                f"/admin/requests/fill-and-notify/{req.id}",
                data={"csrf_token": csrf, "return_status": "Pending"},
                headers={"Referer": "https://maxcinema.name.ng/admin/requests"},
                base_url="https://maxcinema.name.ng",
                follow_redirects=False,
            )
            self.assertEqual(fill_resp.status_code, 302)
            mock_send.assert_called_once()

        db.session.refresh(req)
        self.assertEqual(req.status, "Filled")
        self.assertEqual(EmailHistory.query.filter_by(to_email="chidi@example.com", status="sent").count(), 1)

    # ------------------------------------------------------------------
    # 4. SocialClips 2.0 Engine: Shorts Detection, Batching, Matching,
    #    Review Queue Default, Concurrency Lock, Idempotency & API
    # ------------------------------------------------------------------
    def test_shorts_classification_uses_metadata_not_id_length(self):
        self.assertEqual(parse_iso8601_duration("PT45S"), 45)
        self.assertEqual(parse_iso8601_duration("PT2M15S"), 135)
        self.assertIsNone(parse_iso8601_duration("invalid"))

        # Both IDs are 11 chars — classification must use duration / hashtags!
        self.assertTrue(classify_youtube_short(title="Cool Edit", duration_seconds=45))
        self.assertFalse(classify_youtube_short(title="Full Breakdown", duration_seconds=420))
        self.assertTrue(classify_youtube_short(title="Best scene #shorts", duration_seconds=None))
        self.assertFalse(classify_youtube_short(title="Long video #shorts", duration_seconds=600))

        self.assertEqual(build_youtube_url("abcDEF12345", is_short=True), "https://www.youtube.com/shorts/abcDEF12345")
        self.assertEqual(build_youtube_url("abcDEF12345", is_short=False), "https://www.youtube.com/watch?v=abcDEF12345")

    def test_youtube_video_details_batches_by_50(self):
        ids = [f"vid{i:08d}" for i in range(120)]
        calls = []

        def fake_get(url, params=None, timeout=15):
            batch_ids = params["id"].split(",")
            calls.append(len(batch_ids))
            m = MagicMock()
            m.status_code = 200
            m.json.return_value = {
                "items": [
                    {
                        "id": vid,
                        "snippet": {"title": f"Title {vid}", "description": "Desc", "tags": ["edit"]},
                        "contentDetails": {"duration": "PT35S"},
                    }
                    for vid in batch_ids
                ]
            }
            return m

        with patch("app.social_sync.http_requests.get", side_effect=fake_get):
            out = fetch_youtube_video_details_batched(ids, api_key="fake-key")

        self.assertEqual(calls, [50, 50, 20])
        self.assertEqual(len(out), 120)
        self.assertEqual(out[ids[0]]["duration_seconds"], 35)

    def test_catalog_matcher_scores_specific_titles_high_and_guards_ambiguous_titles(self):
        dune = AllVideo(name="Dune Part Two", slug="dune-part-two", type="movie", year_produced=2024, active=True)
        dark = AllVideo(name="Dark", slug="dark", type="series", year_produced=2017, active=True)
        db.session.add_all([dune, dark])
        db.session.commit()

        # Specific multi-word title + year
        m1 = match_social_video_to_catalog("Dune Part Two (2024) Epic Sandworm Edit #shorts")
        self.assertTrue(m1)
        self.assertEqual(m1[0][0].id, dune.id)
        self.assertGreaterEqual(m1[0][1], 0.90)

        # Ambiguous single-word title without year must stay capped below auto-publish threshold
        m2 = match_social_video_to_catalog("Dark Edit #shorts")
        self.assertTrue(m2)
        self.assertEqual(m2[0][0].id, dark.id)
        self.assertLess(m2[0][1], 0.70)

    def test_sync_defaults_to_review_all_is_idempotent_and_enforces_lock(self):
        av = AllVideo(name="Stranger Things", slug="stranger-things", type="series", year_produced=2016, active=True)
        db.session.add(av)
        db.session.commit()

        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
              xmlns:media="http://search.yahoo.com/mrss/"
              xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <yt:videoId>AbCdEf12345</yt:videoId>
            <title>Stranger Things Best Edit #shorts</title>
            <published>2026-12-20T10:00:00+00:00</published>
            <media:group>
              <media:description>Epic Stranger Things scene</media:description>
              <media:thumbnail url="https://img.youtube.com/vi/AbCdEf12345/hqdefault.jpg"/>
            </media:group>
          </entry>
          <entry>
            <yt:videoId>ZyXwVu98765</yt:videoId>
            <title>Full 10 Minute Movie Breakdown</title>
            <published>2026-12-19T10:00:00+00:00</published>
            <media:group>
              <media:description>Detailed recap</media:description>
              <media:thumbnail url="https://img.youtube.com/vi/ZyXwVu98765/hqdefault.jpg"/>
            </media:group>
          </entry>
        </feed>"""

        def fake_rss_get(url, params=None, headers=None, timeout=15):
            m = MagicMock()
            m.status_code = 200
            m.text = rss_xml
            m.raise_for_status = MagicMock()
            return m

        with patch("app.social_sync.http_requests.get", side_effect=fake_rss_get):
            res1 = sync_youtube_channel(channel_id="UC_TEST_123", api_key="", actor="test")
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["mode"], "review_all")
            self.assertEqual(res1["imported"], 2)
            self.assertEqual(res1["review_queued"], 2)
            self.assertEqual(res1["auto_published"], 0)

            sv1 = SocialVideo.query.filter_by(platform_id="AbCdEf12345").first()
            sv2 = SocialVideo.query.filter_by(platform_id="ZyXwVu98765").first()
            self.assertIsNotNone(sv1)
            self.assertIsNotNone(sv2)
            # Review queue defaults: inactive, pending_review, suggested_video populated, all_videos empty
            self.assertFalse(sv1.active)
            self.assertEqual(sv1.review_status, "pending_review")
            self.assertEqual(sv1.suggested_video_id, av.id)
            self.assertEqual(sv1.all_videos, [])
            self.assertTrue(sv1.is_short)
            self.assertIn("/shorts/AbCdEf12345", sv1.video_url)

            # Standard video must use /watch?v=
            self.assertFalse(sv2.is_short)
            self.assertIn("/watch?v=ZyXwVu98765", sv2.video_url)

            # Second sync is strictly idempotent (0 new, 2 skipped)
            res2 = sync_youtube_channel(channel_id="UC_TEST_123", api_key="", actor="test")
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["imported"], 0)
            self.assertEqual(res2["skipped"], 2)
            self.assertEqual(SocialVideo.query.count(), 2)

        # Concurrency lock prevents overlapping runs
        self.assertTrue(acquire_sync_lock(actor="worker-1"))
        self.assertFalse(acquire_sync_lock(actor="worker-2"))
        locked_res = sync_youtube_channel(channel_id="UC_TEST_123", api_key="", actor="worker-2")
        self.assertFalse(locked_res["ok"])
        self.assertTrue(locked_res["locked"])

        # Internal API endpoint returns 401 on bad secret and 409 when locked
        bad_auth = self.client.post("/api/internal/social/sync-youtube", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(bad_auth.status_code, 401)
        with patch.dict(os.environ, {"YOUTUBE_CHANNEL_ID": "UC_TEST_123"}):
            locked_api = self.client.post(
                "/api/internal/social/sync-youtube",
                headers={"Authorization": "Bearer unit-test-sync-secret-123"},
            )
            self.assertEqual(locked_api.status_code, 409)

        # Stale lock (>15 min) can be reclaimed
        lock_row = SocialSyncLock.query.filter_by(job="youtube_channel_sync").first()
        lock_row.started_at = datetime.utcnow() - timedelta(minutes=30)
        db.session.commit()
        self.assertTrue(acquire_sync_lock(actor="worker-recovery"))
        release_sync_lock(status="idle")

    def test_admin_save_social_videos_works_without_checkboxes_and_approve_links(self):
        movie = AllVideo(name="Inception", slug="inception", type="movie", active=True, description="Dream heist movie.")
        db.session.add(movie)
        db.session.commit()

        sv = SocialVideo(
            platform="youtube",
            video_url="https://www.youtube.com/shorts/InCePt12345",
            platform_id="InCePt12345",
            title="Old Title",
            active=False,
            review_status="pending_review",
            suggested_video_id=movie.id,
            match_confidence=0.92,
            is_short=True,
        )
        db.session.add(sv)
        db.session.commit()

        self._login_admin()
        csrf = self._get_csrf("/admin/social-videos")

        # Save All Changes using row_ids[] WITHOUT ticking video_ids[] checkbox
        save_resp = self.client.post(
            "/admin/social-videos/save",
            data={
                "csrf_token": csrf,
                "row_ids[]": [str(sv.id)],
                f"title_{sv.id}": "Updated Inception Edit",
                f"sort_order_{sv.id}": "5",
            },
            headers={"Referer": "https://maxcinema.name.ng/admin/social-videos"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(save_resp.status_code, 302)
        db.session.refresh(sv)
        self.assertEqual(sv.title, "Updated Inception Edit")
        self.assertEqual(sv.sort_order, 5)

        # Approve + Link Suggested publishes and attaches suggested movie
        approve_resp = self.client.post(
            f"/admin/social-videos/{sv.id}/approve",
            data={"csrf_token": csrf, "apply_suggested": "1"},
            headers={"Referer": "https://maxcinema.name.ng/admin/social-videos"},
            base_url="https://maxcinema.name.ng",
            follow_redirects=False,
        )
        self.assertEqual(approve_resp.status_code, 302)
        db.session.refresh(sv)
        self.assertTrue(sv.active)
        self.assertEqual(sv.review_status, "approved")
        self.assertIn(movie, sv.all_videos)

        # Public /social renders the movie chip and inline player button
        pub = self.client.get("/social", base_url="https://maxcinema.name.ng")
        self.assertEqual(pub.status_code, 200)
        pub_html = pub.get_data(as_text=True)
        self.assertIn("Updated Inception Edit", pub_html)
        self.assertIn("Inception", pub_html)
        self.assertIn("data-play-social", pub_html)

    def test_series_and_season_pages_render_social_videos_and_sports_highlights_excludes_movies(self):
        av = AllVideo(name="Breaking Series", slug="breaking-series", type="series", active=True, description="A great chemistry series.")
        db.session.add(av)
        db.session.flush()
        ser = Series(all_video_id=av.id, num_seasons=1, num_episodes=1)
        db.session.add(ser)
        db.session.flush()
        season = Season(series_id=ser.id, season_number=1, description="Season one details.")
        db.session.add(season)
        db.session.flush()
        ep = Episode(season_id=season.id, episode_number=1, name="Pilot", download_link="code123", description="Pilot episode details.")
        db.session.add(ep)
        db.session.flush()

        movie_clip = SocialVideo(
            platform="youtube",
            video_url="https://www.youtube.com/watch?v=MoViEcLiP11",
            platform_id="MoViEcLiP11",
            title="Breaking Series Epic Scene",
            tags="drama, edit",
            active=True,
            review_status="approved",
        )
        movie_clip.all_videos = [av]

        sports_clip = SocialVideo(
            platform="youtube",
            video_url="https://www.youtube.com/watch?v=GoAlHiGh111",
            platform_id="GoAlHiGh111",
            title="Arsenal vs Chelsea Goals Highlights",
            tags="football, premier league, highlights",
            active=True,
            review_status="approved",
        )
        db.session.add_all([movie_clip, sports_clip])
        db.session.commit()

        # Series detail page includes linked social clip
        ser_resp = self.client.get(
            f"/download/series/{av.slug}/s1/e1/{av.id}",
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(ser_resp.status_code, 200)
        self.assertIn("Breaking Series Epic Scene", ser_resp.get_data(as_text=True))

        # Season hub page includes linked social clip
        season_resp = self.client.get(
            f"/download/series/{av.slug}/s1/{av.id}",
            base_url="https://maxcinema.name.ng",
        )
        self.assertEqual(season_resp.status_code, 200)
        self.assertIn("Breaking Series Epic Scene", season_resp.get_data(as_text=True))

        # /api/sports/highlights returns sports_clip ONLY (never leaks movie_clip!)
        hl_resp = self.client.get("/api/sports/highlights", base_url="https://maxcinema.name.ng")
        self.assertEqual(hl_resp.status_code, 200)
        hl_ids = [h["id"] for h in hl_resp.get_json()["highlights"]]
        self.assertIn("GoAlHiGh111", hl_ids)
        self.assertNotIn("MoViEcLiP11", hl_ids)


if __name__ == "__main__":
    unittest.main()
