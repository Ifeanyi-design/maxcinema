# listeners.py
from sqlalchemy import event, text, inspect
from datetime import datetime
from slugify import slugify
from .models import Trailer, db, RecentItem, AllVideo, Episode, Series, Movie



# -------------------------------------------------------
# Helper function: Insert a new recent-item entry
# -------------------------------------------------------
def insert_recent(connection, *, video_id=None, episode_id=None, type=None, series_id=None):
    connection.execute(
        RecentItem.__table__.insert(),
        {
            "video_id": video_id,
            "episode_id": episode_id,
            "type": type,
            "series_id": series_id,
            "date_added": datetime.utcnow(),
        }
    )

from sqlalchemy.engine import Engine

@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    conn_type = str(type(dbapi_connection))
    if "sqlite" in conn_type.lower():
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

# -------------------------------------------------------
# Helper function: Delete all previous entries for this item
# -------------------------------------------------------
def delete_old_recent(connection, *, video_id=None, series_id=None):
    if video_id:
        connection.execute(
            RecentItem.__table__.delete().where(RecentItem.video_id == video_id)
        )
    if series_id:
        connection.execute(
            RecentItem.__table__.delete().where(RecentItem.series_id == series_id)
        )

# =======================================================
# 🔥 MOVIES (AllVideo) INSERT - FIXED
# =======================================================
@event.listens_for(AllVideo, "after_insert")
def recent_video_insert(mapper, connection, target):
    if target.type == "movie" and target.active:
        # FIX: Use target.id (AllVideo ID), not target.movie.id
        video_id = target.id 
        
        # Remove old entry (safety)
        if video_id:
            delete_old_recent(connection, video_id=video_id)
        
        # Insert new movie item
        insert_recent(
            connection,
            video_id=video_id,  # <--- Using the correct ID now
            episode_id=None,
            type="movie",
            series_id=None
        )

# =======================================================
# 🔥 MOVIES (AllVideo) UPDATE - FIXED
# =======================================================
@event.listens_for(AllVideo, "after_update")
def recent_video_update(mapper, connection, target):
    # 1. Inspect the object to see what changed
    state = inspect(target)
    
    # 2. Define columns to IGNORE (don't bump to top if these change)
    ignored_columns = ['views', 'downloads', 'num_votes', 'rating', 'total_comment', 'updated_at']
    
    # 3. Check if any RELEVANT column changed
    relevant_change = False
    for attr in state.attrs:
        # Check if the attribute has a history of change
        if attr.history.has_changes():
            if attr.key not in ignored_columns:
                relevant_change = True
                break
    
    # 4. If only views/downloads changed, or caller opted out of recency bump, DO NOTHING.
    if not relevant_change:
        return
    if getattr(target, "_skip_recent_bump", False) and target.active:
        return

    # 5. Proceed with logic if it's a Movie and a real change happened
    if target.type == "movie":
        video_id = target.id

        if video_id:
            delete_old_recent(connection, video_id=video_id)

            if target.active:
                insert_recent(
                    connection,
                    video_id=video_id,
                    episode_id=None,
                    type="movie",
                    series_id=None
                )
    elif target.type == "series":
        row = connection.execute(
            text("SELECT id FROM series WHERE all_video_id = :vid"),
            {"vid": target.id},
        ).fetchone()
        if row:
            series_id = row[0]
            delete_old_recent(connection, series_id=series_id)
            if target.active:
                latest = connection.execute(
                    text(
                        "SELECT e.id FROM episode e "
                        "JOIN season se ON e.season_id = se.id "
                        "WHERE se.series_id = :sid "
                        "ORDER BY e.date_added DESC, e.id DESC LIMIT 1"
                    ),
                    {"sid": series_id},
                ).fetchone()
                if latest:
                    insert_recent(
                        connection,
                        video_id=None,
                        episode_id=latest[0],
                        type="series",
                        series_id=series_id,
                    )

# =======================================================
# 🔥 EPISODES INSERT
# =======================================================
@event.listens_for(Episode, "after_insert")
def recent_episode_insert(mapper, connection, target):
    # 1. Look up the Series ID and whether its parent show is active.
    sql = text(
        "SELECT s.id, av.active FROM season se "
        "JOIN series s ON se.series_id = s.id "
        "JOIN all_video av ON av.id = s.all_video_id "
        "WHERE se.id = :sid"
    )
    result = connection.execute(sql, {"sid": target.season_id}).fetchone()
    series_id = result[0] if result else None
    series_active = bool(result[1]) if result else False

    # 2. Delete old recent items for this series
    if series_id:
        delete_old_recent(connection, series_id=series_id)

    # 3. Insert the new recent item only when the series is published
    if series_id and series_active:
        insert_recent(
            connection,
            video_id=None,
            episode_id=target.id,
            type="series",
            series_id=series_id
        )

# =======================================================
# 🔥 EPISODES UPDATE - FIXED
# =======================================================
@event.listens_for(Episode, "after_update")
def recent_episode_update(mapper, connection, target):
    # 1. Inspect state
    state = inspect(target)

    # 2. Define columns to IGNORE
    ignored_columns = ['views', 'downloads', 'updated_at']

    # 3. Check for relevant changes
    relevant_change = False
    for attr in state.attrs:
        if attr.history.has_changes():
            if attr.key not in ignored_columns:
                relevant_change = True
                break
    
    # 4. Stop if only views changed
    if not relevant_change:
        return

    # 5. Proceed with logic
    sql = text(
        "SELECT s.id, av.active FROM season se "
        "JOIN series s ON se.series_id = s.id "
        "JOIN all_video av ON av.id = s.all_video_id "
        "WHERE se.id = :sid"
    )
    result = connection.execute(sql, {"sid": target.season_id}).fetchone()

    series_id = result[0] if result else None
    series_active = bool(result[1]) if result else False

    if series_id:
        delete_old_recent(connection, series_id=series_id)

    if series_id and series_active:
        insert_recent(
            connection,
            video_id=None,
            episode_id=target.id,
            type="series",
            series_id=series_id
        )



@event.listens_for(AllVideo, "before_insert")
def generate_slug(mapper, connection, target):
    if not target.slug:
        target.slug = slugify(target.name)
