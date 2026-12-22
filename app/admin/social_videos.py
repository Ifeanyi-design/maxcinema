import os
import re
import requests as http_requests
from flask import render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload

from . import admin_bp
from .helpers import admin_required
from ..extensions import db
from ..models import SocialVideo, AllVideo
from ..social_sync import (
    classify_youtube_short,
    fetch_youtube_video_details_batched,
    get_sync_status,
    match_social_video_to_catalog,
    sync_youtube_channel,
)


def _parse_social_url(url):
    """Extract platform and video ID from a YouTube or TikTok URL."""
    url = url.strip()

    # YouTube patterns (covers shorts, watch, embed, youtu.be, m., music., query params)
    yt_match = re.search(
        r'(?:www\.|m\.|music\.)?(?:youtube\.com/(?:shorts/|watch\?v=|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})',
        url
    )
    if yt_match:
        return 'youtube', yt_match.group(1)

    # TikTok patterns
    tt_match = re.search(
        r'tiktok\.com/@[^/]+/video/(\d+)',
        url
    )
    if tt_match:
        return 'tiktok', tt_match.group(1)

    return None, None


def _fetch_youtube_oembed(video_id):
    """Fetch YouTube metadata via oEmbed (no API key needed)."""
    try:
        resp = http_requests.get(
            f'https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json',
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json()
            thumbnail = f'https://img.youtube.com/vi/{video_id}/hqdefault.jpg'
            return {
                'title': data.get('title', ''),
                'description': data.get('author_name', ''),
                'thumbnail_url': thumbnail,
            }
    except Exception:
        pass
    return None


def _fetch_tiktok_oembed(video_url):
    """Fetch TikTok title + thumbnail via oEmbed (no API key needed)."""
    try:
        resp = http_requests.get(
            'https://www.tiktok.com/oembed',
            params={'url': video_url},
            headers={'User-Agent': 'Mozilla/5.0'},
            timeout=10
        )
        if resp.status_code == 200:
            data = resp.json()
            return {
                'title': data.get('title', ''),
                'description': data.get('title', ''),
                'thumbnail_url': data.get('thumbnail_url', ''),
            }
    except Exception:
        pass
    return None


def _fetch_youtube_video_details(video_ids, api_key):
    """Fetch YouTube video details via Data API v3 in compliant batches of 50."""
    return fetch_youtube_video_details_batched(video_ids, api_key)


def _auto_match_all_video(title, description="", tags=""):
    """Return best candidate (AllVideo, confidence) or (None, None)."""
    matches = match_social_video_to_catalog(title, description=description, tags=tags, limit=1)
    if matches:
        return matches[0][0], matches[0][1]
    return None, None


@admin_bp.route('/social-videos')
@login_required
@admin_required
def view_social_videos():
    platform = (request.args.get('platform') or '').strip()
    status = (request.args.get('status') or '').strip()
    page = request.args.get('page', 1, type=int)
    per_page = 30

    query = SocialVideo.query.options(
        joinedload(SocialVideo.all_videos),
        joinedload(SocialVideo.suggested_video),
    )

    if platform in ('youtube', 'tiktok'):
        query = query.filter(SocialVideo.platform == platform)
    if status == 'pending_review':
        query = query.filter(SocialVideo.review_status == 'pending_review')
    elif status == 'rejected':
        query = query.filter(SocialVideo.review_status == 'rejected')
    elif status == 'active':
        query = query.filter(SocialVideo.active.is_(True))
    elif status == 'inactive':
        query = query.filter(SocialVideo.active.is_(False))
    elif status == 'featured':
        query = query.filter(SocialVideo.featured.is_(True))

    query = query.order_by(SocialVideo.sort_order.asc(), SocialVideo.created_at.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    total = SocialVideo.query.count()
    total_active = SocialVideo.query.filter_by(active=True).count()
    total_featured = SocialVideo.query.filter_by(featured=True).count()
    total_youtube = SocialVideo.query.filter_by(platform='youtube').count()
    total_tiktok = SocialVideo.query.filter_by(platform='tiktok').count()
    total_pending_review = SocialVideo.query.filter_by(review_status='pending_review').count()
    total_rejected = SocialVideo.query.filter_by(review_status='rejected').count()

    publish_mode = (os.environ.get('SOCIAL_SYNC_PUBLISH_MODE') or 'review_all').strip().lower()
    if publish_mode not in ('review_all', 'auto_high_confidence'):
        publish_mode = 'review_all'

    return render_template(
        'admin/social_videos.html',
        videos=pagination.items,
        pagination=pagination,
        total=total,
        total_active=total_active,
        total_featured=total_featured,
        total_youtube=total_youtube,
        total_tiktok=total_tiktok,
        total_pending_review=total_pending_review,
        total_rejected=total_rejected,
        current_platform=platform,
        current_status=status,
        sync_status=get_sync_status(),
        publish_mode=publish_mode,
        channel_configured=bool((os.environ.get('YOUTUBE_CHANNEL_ID') or '').strip()),
    )


@admin_bp.route('/social-videos/save', methods=['POST'])
@login_required
@admin_required
def save_social_videos():
    # Read row_ids[] emitted for every rendered row (fixes bug where edited rows
    # were ignored unless their bulk-selection checkbox was ticked).
    ids = request.form.getlist('row_ids[]') or request.form.getlist('video_ids[]')
    updated = 0

    for vid_id in ids:
        try:
            sv = SocialVideo.query.get(int(vid_id))
        except (TypeError, ValueError):
            continue
        if not sv:
            continue

        sv.title = request.form.get(f'title_{vid_id}', sv.title).strip() or sv.title
        sv.sort_order = request.form.get(f'sort_order_{vid_id}', sv.sort_order, type=int)

        # Many-to-many linked video IDs (submitted via hidden chips or select)
        if f'links_managed_{vid_id}' in request.form or f'all_video_ids_{vid_id}[]' in request.form:
            all_video_ids = request.form.getlist(f'all_video_ids_{vid_id}[]')
            parsed_ids = []
            for raw_x in all_video_ids:
                try:
                    parsed_ids.append(int(raw_x))
                except (TypeError, ValueError):
                    pass
            sv.all_videos = AllVideo.query.filter(AllVideo.id.in_(parsed_ids)).all() if parsed_ids else []

        sv.featured = f'featured_{vid_id}' in request.form
        sv.active = f'active_{vid_id}' in request.form
        if sv.active and sv.review_status == 'pending_review':
            sv.review_status = 'approved'

        updated += 1

    db.session.commit()
    flash(f'Updated {updated} social video(s).', 'success')
    return redirect(url_for(
        'admin.view_social_videos',
        platform=request.form.get('return_platform', ''),
        status=request.form.get('return_status', ''),
    ))


@admin_bp.route('/social-videos/<int:sv_id>/approve', methods=['POST'])
@login_required
@admin_required
def approve_social_video(sv_id):
    sv = SocialVideo.query.get_or_404(sv_id)
    apply_suggested = request.form.get('apply_suggested') == '1'
    if apply_suggested and sv.suggested_video_id:
        suggested = AllVideo.query.get(sv.suggested_video_id)
        if suggested and suggested not in sv.all_videos:
            sv.all_videos.append(suggested)
    sv.review_status = 'approved'
    sv.active = True
    db.session.commit()
    flash(f'Approved and published "{sv.title}".', 'success')
    return redirect(url_for(
        'admin.view_social_videos',
        platform=request.form.get('return_platform', ''),
        status=request.form.get('return_status', ''),
    ))


@admin_bp.route('/social-videos/<int:sv_id>/reject', methods=['POST'])
@login_required
@admin_required
def reject_social_video(sv_id):
    sv = SocialVideo.query.get_or_404(sv_id)
    sv.review_status = 'rejected'
    sv.active = False
    db.session.commit()
    flash(f'Rejected "{sv.title}" (kept hidden).', 'info')
    return redirect(url_for(
        'admin.view_social_videos',
        platform=request.form.get('return_platform', ''),
        status=request.form.get('return_status', ''),
    ))


@admin_bp.route('/social-videos/bulk-approve', methods=['POST'])
@login_required
@admin_required
def bulk_approve_social_videos():
    ids = request.form.getlist('video_ids[]')
    apply_suggested = request.form.get('apply_suggested') == '1'
    count = 0
    for vid_id in ids:
        try:
            sv = SocialVideo.query.get(int(vid_id))
        except (TypeError, ValueError):
            continue
        if sv:
            if apply_suggested and sv.suggested_video_id:
                suggested = AllVideo.query.get(sv.suggested_video_id)
                if suggested and suggested not in sv.all_videos:
                    sv.all_videos.append(suggested)
            sv.review_status = 'approved'
            sv.active = True
            count += 1
    db.session.commit()
    flash(f'Approved and published {count} video(s).', 'success')
    return redirect(url_for(
        'admin.view_social_videos',
        platform=request.form.get('return_platform', ''),
        status=request.form.get('return_status', ''),
    ))


@admin_bp.route('/social-videos/delete', methods=['POST'])
@login_required
@admin_required
def delete_social_videos():
    ids = request.form.getlist('video_ids[]')
    deleted = 0
    for vid_id in ids:
        try:
            sv = SocialVideo.query.get(int(vid_id))
        except (TypeError, ValueError):
            continue
        if sv:
            db.session.delete(sv)
            deleted += 1
    db.session.commit()
    flash(f'Deleted {deleted} social video(s).', 'success')
    return redirect(url_for(
        'admin.view_social_videos',
        platform=request.form.get('return_platform', ''),
        status=request.form.get('return_status', ''),
    ))


@admin_bp.route('/social-videos/bulk-featured', methods=['POST'])
@login_required
@admin_required
def bulk_featured_social_videos():
    ids = request.form.getlist('video_ids[]')
    value = request.form.get('value', 'true') == 'true'
    count = 0
    for vid_id in ids:
        try:
            sv = SocialVideo.query.get(int(vid_id))
        except (TypeError, ValueError):
            continue
        if sv:
            sv.featured = value
            count += 1
    db.session.commit()
    flash(f'Set featured={value} for {count} video(s).', 'success')
    return redirect(url_for(
        'admin.view_social_videos',
        platform=request.form.get('return_platform', ''),
        status=request.form.get('return_status', ''),
    ))


@admin_bp.route('/social-videos/bulk-active', methods=['POST'])
@login_required
@admin_required
def bulk_active_social_videos():
    ids = request.form.getlist('video_ids[]')
    value = request.form.get('value', 'true') == 'true'
    count = 0
    for vid_id in ids:
        try:
            sv = SocialVideo.query.get(int(vid_id))
        except (TypeError, ValueError):
            continue
        if sv:
            sv.active = value
            if value and sv.review_status == 'pending_review':
                sv.review_status = 'approved'
            count += 1
    db.session.commit()
    flash(f'Set active={value} for {count} video(s).', 'success')
    return redirect(url_for(
        'admin.view_social_videos',
        platform=request.form.get('return_platform', ''),
        status=request.form.get('return_status', ''),
    ))


@admin_bp.route('/social-videos/fetch-meta', methods=['POST'])
@login_required
@admin_required
def social_fetch_meta():
    payload = request.get_json(silent=True) or {}
    video_url = (payload.get('video_url') or '').strip()
    platform, platform_id = _parse_social_url(video_url)
    if not platform:
        return jsonify({'ok': False, 'error': 'Could not detect platform from URL.'}), 400

    title = description = thumbnail_url = tags = ''
    duration_seconds = None
    if platform == 'youtube':
        oe = _fetch_youtube_oembed(platform_id)
        if oe:
            title = oe.get('title', '')
            description = oe.get('description', '')
            thumbnail_url = oe.get('thumbnail_url', '')
        api_key = os.environ.get('YOUTUBE_API_KEY', '')
        if api_key:
            details = _fetch_youtube_video_details([platform_id], api_key)
            if platform_id in details:
                item_det = details[platform_id]
                tags = item_det.get('tags', '')
                duration_seconds = item_det.get('duration_seconds')
                if not description:
                    description = item_det.get('description', '')
    else:
        oe = _fetch_tiktok_oembed(video_url)
        if oe:
            title = oe.get('title', '')
            description = oe.get('description', '')
            thumbnail_url = oe.get('thumbnail_url', '')

    suggested_video, confidence = _auto_match_all_video(title, description=description, tags=tags)
    return jsonify({
        'ok': True,
        'platform': platform,
        'title': title,
        'description': description,
        'thumbnail_url': thumbnail_url,
        'tags': tags,
        'duration_seconds': duration_seconds,
        'suggested_video': (
            {
                'id': suggested_video.id,
                'name': suggested_video.name,
                'type': suggested_video.type,
                'confidence': confidence,
            }
            if suggested_video else None
        ),
    })


@admin_bp.route('/social-videos/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_social_video():
    if request.method == 'POST':
        video_url = request.form.get('video_url', '').strip()
        platform, platform_id = _parse_social_url(video_url)

        if not platform:
            flash('Could not detect platform from URL. Use a YouTube or TikTok video URL.', 'danger')
            return render_template('admin/add_social_video.html', prefilled={'video_url': video_url})

        # Check for duplicate
        existing = SocialVideo.query.filter_by(platform=platform, platform_id=platform_id).first()
        if existing:
            flash(f'This video already exists (ID: {existing.id}).', 'warning')
            return redirect(url_for('admin.view_social_videos'))

        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        thumbnail_url = request.form.get('thumbnail_url', '').strip()
        tags = request.form.get('tags', '').strip()
        featured = 'featured' in request.form
        active = 'active' in request.form
        sort_order = request.form.get('sort_order', 0, type=int)
        duration_seconds = None

        if platform == 'youtube':
            oembed = _fetch_youtube_oembed(platform_id)
            if oembed:
                if not title:
                    title = oembed['title']
                if not description:
                    description = oembed['description']
                if not thumbnail_url:
                    thumbnail_url = oembed['thumbnail_url']
            api_key = os.environ.get('YOUTUBE_API_KEY', '')
            if api_key:
                details = _fetch_youtube_video_details([platform_id], api_key)
                if platform_id in details:
                    item_det = details[platform_id]
                    duration_seconds = item_det.get('duration_seconds')
                    if not tags:
                        tags = item_det.get('tags', '')
                    if not description:
                        description = item_det.get('description', '')
        elif platform == 'tiktok':
            oembed = _fetch_tiktok_oembed(video_url)
            if oembed:
                if not thumbnail_url:
                    thumbnail_url = oembed.get('thumbnail_url', '')
                if not title and oembed.get('title'):
                    title = oembed['title']

        if not title:
            title = f'{platform.title()} Video {platform_id}'

        is_short = (
            ('/shorts/' in video_url.lower())
            or (platform == 'youtube' and classify_youtube_short(title, description, tags, duration_seconds))
        )

        # Suggested catalog match (never auto-links blindly if user explicitly picked videos)
        all_video_ids = [int(x) for x in request.form.getlist('all_video_ids[]') if str(x).isdigit()]
        suggested_video, confidence = _auto_match_all_video(title, description=description, tags=tags)
        if not all_video_ids and suggested_video and confidence and confidence >= 0.85:
            all_video_ids = [suggested_video.id]

        sv = SocialVideo(
            platform=platform,
            video_url=video_url,
            platform_id=platform_id,
            title=title[:200],
            description=description,
            thumbnail_url=thumbnail_url,
            tags=tags[:500],
            featured=featured,
            active=active,
            review_status='approved' if active else 'pending_review',
            suggested_video_id=suggested_video.id if suggested_video else None,
            match_confidence=confidence,
            is_short=is_short,
            duration_seconds=duration_seconds,
            sort_order=sort_order,
        )
        if all_video_ids:
            sv.all_videos = AllVideo.query.filter(AllVideo.id.in_(all_video_ids)).all()
        db.session.add(sv)
        db.session.commit()

        match_names = ', '.join([av.name for av in sv.all_videos])
        match_msg = f' (linked to: {match_names})' if match_names else ''
        flash(f'Added "{sv.title}" ({platform}){match_msg}.', 'success')
        return redirect(url_for('admin.view_social_videos'))

    return render_template('admin/add_social_video.html', prefilled={})


@admin_bp.route('/social-videos/sync-youtube', methods=['POST'])
@login_required
@admin_required
def sync_youtube():
    full_backfill = request.form.get('full_backfill') == '1'
    actor = f"admin:{getattr(current_user, 'email', 'admin')}"
    result = sync_youtube_channel(full_backfill=full_backfill, actor=actor)

    if result.get('locked'):
        flash(result.get('error') or 'YouTube sync is already running.', 'warning')
        return redirect(url_for('admin.view_social_videos'))

    if not result.get('ok'):
        flash(f"YouTube sync failed: {result.get('error', 'unknown error')}", 'danger')
        return redirect(url_for('admin.view_social_videos'))

    flash(
        f"YouTube sync complete ({result['source']}, mode={result['mode']}): "
        f"{result['imported']} new ({result['review_queued']} queued for review, "
        f"{result['auto_published']} auto-published), {result['skipped']} already existed.",
        'success',
    )
    if result.get('review_queued', 0) > 0:
        return redirect(url_for('admin.view_social_videos', status='pending_review'))
    return redirect(url_for('admin.view_social_videos'))


@admin_bp.route('/social-videos/edit/<int:sv_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_social_video(sv_id):
    sv = SocialVideo.query.options(
        joinedload(SocialVideo.all_videos),
        joinedload(SocialVideo.suggested_video),
    ).get_or_404(sv_id)

    if request.method == 'POST':
        sv.video_url = request.form.get('video_url', sv.video_url).strip()
        sv.title = request.form.get('title', sv.title).strip()
        sv.description = request.form.get('description', '').strip()
        sv.thumbnail_url = request.form.get('thumbnail_url', '').strip()
        sv.tags = request.form.get('tags', '').strip()
        sv.featured = 'featured' in request.form
        sv.active = 'active' in request.form
        sv.sort_order = request.form.get('sort_order', sv.sort_order, type=int)
        if sv.active and sv.review_status == 'pending_review':
            sv.review_status = 'approved'

        platform, platform_id = _parse_social_url(sv.video_url)
        if platform and platform_id:
            sv.platform = platform
            sv.platform_id = platform_id

        all_video_ids = [int(x) for x in request.form.getlist('all_video_ids[]') if str(x).isdigit()]
        sv.all_videos = AllVideo.query.filter(AllVideo.id.in_(all_video_ids)).all() if all_video_ids else []

        db.session.commit()
        flash(f'Updated "{sv.title}".', 'success')
        return redirect(url_for('admin.view_social_videos'))

    return render_template('admin/edit_social_video.html', sv=sv)
