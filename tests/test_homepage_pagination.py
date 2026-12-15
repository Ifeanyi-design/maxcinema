import os
import re
import unittest
from datetime import date, datetime, timedelta

os.environ.setdefault("SECRET_KEY", "test-only-secret-homepage-pagination")

from app import create_app
import app.main_routes as main_routes
from app.extensions import db
from app.models import AllVideo, Episode, Movie, RecentItem, Season, Series


LONG = "A detailed, editorially useful summary that is comfortably over the minimum length. "


class HomepageTestConfig:
    TESTING = True
    SECRET_KEY = "test-only-secret-homepage-pagination"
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


class HomepageRecentPaginationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(HomepageTestConfig)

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

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self._ctx.pop()

    def _movie(self, name, slug, active=True):
        video = AllVideo(
            name=name,
            slug=slug,
            type="movie",
            active=active,
            description=LONG,
            year_produced=2026,
        )
        db.session.add(video)
        db.session.commit()
        db.session.add(Movie(all_video_id=video.id, date_added=datetime.utcnow()))
        db.session.commit()
        return video

    def _series_with_episodes(self, name, slug, active=True, episode_count=1):
        video = AllVideo(
            name=name,
            slug=slug,
            type="series",
            active=active,
            description=LONG,
        )
        db.session.add(video)
        db.session.commit()
        series = Series(all_video_id=video.id, num_seasons=1, num_episodes=episode_count)
        db.session.add(series)
        db.session.commit()
        season = Season(
            series_id=series.id,
            season_number=1,
            num_episodes=episode_count,
            description=LONG,
        )
        db.session.add(season)
        db.session.commit()
        episodes = []
        for number in range(1, episode_count + 1):
            episode = Episode(
                season_id=season.id,
                episode_number=number,
                name=f"Episode {number}",
                description=LONG,
                released_date=date.today(),
                date_added=datetime.utcnow() + timedelta(minutes=number),
            )
            db.session.add(episode)
            db.session.commit()
            episodes.append(episode)
        return video, series, season, episodes

    def _grid_cards(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        marker = html.find("justify-center py-8")
        self.assertNotEqual(marker, -1)
        start = html.rfind("<section", 0, marker)
        grid = html[start:marker]
        cards = re.findall(
            r'<a class="group download-ad-trigger[^"]*"\s+href="([^"]+)"', grid
        )
        return cards, html

    def test_homepage_pages_stay_full_and_skip_unrenderable_items(self):
        active_movies = [
            self._movie(f"Active Movie {i}", f"active-movie-{i}") for i in range(30)
        ]
        inactive_movies = [
            self._movie(f"Inactive Movie {i}", f"inactive-movie-{i}", active=False)
            for i in range(6)
        ]

        # Legacy feed rows for hidden movies would otherwise sit above active
        # titles and consume the first page's slots.
        future = datetime.utcnow() + timedelta(minutes=30)
        for i, video in enumerate(inactive_movies):
            db.session.add(RecentItem(
                video_id=video.id,
                episode_id=None,
                type="movie",
                date_added=future + timedelta(seconds=i),
            ))

        # Legacy rows: series AllVideo id without an episode, and an episode of
        # an inactive series. Neither can be rendered on the homepage.
        hidden_series_video, hidden_series, _, hidden_episodes = self._series_with_episodes(
            "Hidden Show", "hidden-show", active=False
        )
        db.session.add(RecentItem(
            video_id=hidden_series_video.id,
            episode_id=None,
            type="series",
            date_added=future + timedelta(minutes=5),
        ))
        db.session.add(RecentItem(
            video_id=None,
            episode_id=hidden_episodes[0].id,
            type="series",
            series_id=hidden_series.id,
            date_added=future + timedelta(minutes=6),
        ))
        db.session.commit()

        page1, html1 = self._grid_cards("/")
        page2, html2 = self._grid_cards("/2")

        self.assertEqual(len(page1), 24)
        self.assertEqual(len(page2), 6)

        expected = {
            f"https://maxcinema.name.ng/download/movie/active-movie-{i}/{video.id}"
            for i, video in enumerate(active_movies)
        }
        self.assertEqual(set(page1 + page2), expected)
        for href in page1 + page2:
            self.assertNotIn("inactive-movie", href)
            self.assertNotIn("hidden-show", href)
            self.assertNotIn("/download/series/", href)
        self.assertNotIn("Inactive Movie", html1)
        self.assertNotIn("Hidden Show", html2)

    def test_recent_items_track_only_published_content(self):
        movie = self._movie("Published Movie", "published-movie")
        self.assertEqual(RecentItem.query.filter_by(video_id=movie.id).count(), 1)

        movie.active = False
        db.session.commit()
        self.assertEqual(RecentItem.query.filter_by(video_id=movie.id).count(), 0)

        movie.active = True
        db.session.commit()
        self.assertEqual(RecentItem.query.filter_by(video_id=movie.id).count(), 1)

        hidden = self._movie("Hidden Movie", "hidden-movie", active=False)
        self.assertEqual(RecentItem.query.filter_by(video_id=hidden.id).count(), 0)

        series_video, series, season, episodes = self._series_with_episodes(
            "Live Show", "live-show", episode_count=1
        )
        self.assertEqual(RecentItem.query.filter_by(series_id=series.id).count(), 1)

        _, second_series, _, second_episodes = self._series_with_episodes(
            "Second Show", "second-show", episode_count=2
        )
        rows = RecentItem.query.filter_by(series_id=second_series.id).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].episode_id, second_episodes[-1].id)

        series_video.active = False
        db.session.commit()
        self.assertEqual(RecentItem.query.filter_by(series_id=series.id).count(), 0)

        late_episode = Episode(
            season_id=season.id,
            episode_number=2,
            name="Late Episode",
            description=LONG,
            released_date=date.today(),
            date_added=datetime.utcnow() + timedelta(minutes=5),
        )
        db.session.add(late_episode)
        db.session.commit()
        self.assertEqual(RecentItem.query.filter_by(series_id=series.id).count(), 0)

        series_video.active = True
        db.session.commit()
        rows = RecentItem.query.filter_by(series_id=series.id).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].episode_id, late_episode.id)

    def test_bulk_rebuild_uses_all_video_ids_and_skips_inactive(self):
        # Create the series first so Movie.id and AllVideo.id are not equal.
        _, series, _, episodes = self._series_with_episodes("Bulk Show", "bulk-show", episode_count=2)
        movie = self._movie("Bulk Movie", "bulk-movie")
        hidden = self._movie("Bulk Hidden", "bulk-hidden", active=False)
        _, hidden_series, _, _ = self._series_with_episodes(
            "Bulk Hidden Show", "bulk-hidden-show", active=False
        )
        movie_row = Movie.query.filter_by(all_video_id=movie.id).one()
        self.assertNotEqual(movie_row.id, movie.id)

        main_routes.populate_recent_items_bulk()

        movie_rows = RecentItem.query.filter_by(type="movie").all()
        self.assertEqual(len(movie_rows), 1)
        self.assertEqual(movie_rows[0].video_id, movie.id)

        series_rows = RecentItem.query.filter_by(series_id=series.id).all()
        self.assertEqual(len(series_rows), 1)
        self.assertEqual(series_rows[0].episode_id, episodes[-1].id)

        self.assertEqual(RecentItem.query.filter_by(series_id=hidden_series.id).count(), 0)
        self.assertEqual(RecentItem.query.filter_by(video_id=hidden.id).count(), 0)


if __name__ == "__main__":
    unittest.main()
