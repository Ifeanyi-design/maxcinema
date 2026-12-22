from datetime import datetime
from sqlalchemy.orm import aliased
from sqlalchemy import func

from flask import render_template, redirect, url_for, request, flash
from flask_login import login_required, current_user, login_user, logout_user
from werkzeug.security import check_password_hash

from ..models import (
    AllVideo, Series, Trailer, StorageServer, User, db, MovieRequest,
    Season, Episode, AnalyticsEvent
)
from ..extensions import login_manager
from . import admin_bp
from .helpers import admin_required

import os


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


from sqlalchemy import case


@admin_bp.context_processor
def inject_admin_sidebar_counts():
    if not current_user.is_authenticated or not getattr(current_user, "is_admin", False):
        return {}

    video_totals = db.session.query(
        func.coalesce(func.sum(case((AllVideo.type == "movie", 1), else_=0)), 0),
        func.coalesce(func.sum(case((AllVideo.type == "series", 1), else_=0)), 0),
        func.coalesce(func.sum(AllVideo.views), 0),
    ).first()
    total_movies = int(video_totals[0] or 0) if video_totals else 0
    total_series = int(video_totals[1] or 0) if video_totals else 0
    total_views = int(video_totals[2] or 0) if video_totals else 0

    total_trailers = Trailer.query.count()
    total_users = User.query.count()
    total_requests = MovieRequest.query.filter_by(status="Pending").count()

    LatestSeason = aliased(Season)
    latest_season_subq = (
        db.session.query(
            Season.series_id.label("series_id"),
            func.max(Season.season_number).label("max_season_number")
        )
        .group_by(Season.series_id)
        .subquery()
    )

    incomplete_series_count = (
        db.session.query(func.count(Series.id))
        .join(AllVideo, AllVideo.id == Series.all_video_id)
        .join(latest_season_subq, latest_season_subq.c.series_id == Series.id)
        .join(
            LatestSeason,
            (LatestSeason.series_id == Series.id) &
            (LatestSeason.season_number == latest_season_subq.c.max_season_number)
        )
        .filter(AllVideo.type == "series")
        .filter(LatestSeason.completed == False)
        .scalar()
    ) or 0

    open_broken_links_count = 0
    pending_social_review_count = 0
    try:
        from ..models import BrokenLinkReport, SocialVideo
        open_broken_links_count = BrokenLinkReport.query.filter_by(status="open").count()
        pending_social_review_count = SocialVideo.query.filter_by(review_status="pending_review").count()
    except Exception:
        pass

    return dict(
        total_movies=total_movies,
        total_series=total_series,
        total_views=total_views,
        total_trailers=total_trailers,
        total_users=total_users,
        total_requests=total_requests,
        incomplete_series_count=incomplete_series_count,
        open_broken_links_count=open_broken_links_count,
        pending_social_review_count=pending_social_review_count,
    )


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        if getattr(current_user, "is_admin", False):
            return redirect(url_for("admin.dashboard"))
        logout_user()

    if request.method == "POST":
        email = (request.form.get("email") or "").strip()
        password = request.form.get("password") or ""
        user = User.query.filter_by(email=email).first()
        if user and user.is_admin and user.password_hash and check_password_hash(user.password_hash, password):
            login_user(user)
            try:
                user.last_login = datetime.utcnow()
                db.session.commit()
            except Exception:
                db.session.rollback()
            flash("Logged in successfully!", "success")
            return redirect(url_for("admin.dashboard"))
        flash("Invalid credentials", "danger")

    return render_template("login.html")


@admin_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flash("Logged out successfully!", "success")
    return redirect(url_for("admin.login"))


@admin_bp.route('/')
@login_required
@admin_required
def dashboard():
    page = request.args.get('page', 1, type=int)
    per_page = 24
    kind_filter = (request.args.get('kind') or 'all').strip().lower()
    state_filter = (request.args.get('state') or 'all').strip().lower()
    today = datetime.utcnow().date()

    storage_servers = StorageServer.query.all()
    storage_info = []
    for server in storage_servers:
        storage_info.append({
            'name': server.name,
            'used': server.used_storage_gb,
            'available': server.available_storage()
        })

    video_query = AllVideo.query
    if kind_filter in {'movie', 'series'}:
        video_query = video_query.filter(AllVideo.type == kind_filter)

    video_missing_links_expr = (
        (func.length(func.trim(func.coalesce(AllVideo.download_link, ''))) == 0) &
        (func.length(func.trim(func.coalesce(AllVideo.dub_download_link, ''))) == 0) &
        (func.length(func.trim(func.coalesce(AllVideo.backup_link, ''))) == 0)
    )
    series_missing_episode_expr = (
        db.session.query(Episode.id)
        .join(Season, Episode.season_id == Season.id)
        .join(Series, Season.series_id == Series.id)
        .filter(
            Series.all_video_id == AllVideo.id,
            func.length(func.trim(func.coalesce(Episode.download_link, ''))) == 0
        )
        .exists()
    )
    missing_links_expr = video_missing_links_expr | series_missing_episode_expr
    if state_filter == 'coming_soon':
        video_query = video_query.filter(AllVideo.coming_soon.is_(True))
    elif state_filter == 'missing_links':
        video_query = video_query.filter(missing_links_expr)
    elif state_filter == 'inactive':
        video_query = video_query.filter(AllVideo.active.is_(False))

    videos_page = (
        video_query
        .order_by(AllVideo.created_at.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )

    all_videos_dict = []
    for v in videos_page.items:
        all_videos_dict.append({
            'id': v.id,
            'name': v.name,
            'type': v.type,
            'description': v.description,
            'poster_url': v.image,
            'views': v.views,
            'downloads': v.downloads,
            'slug': v.slug
        })

    recent_analytics = []
    analytics_available = True
    try:
        recent_analytics = (
            AnalyticsEvent.query
            .order_by(AnalyticsEvent.date_added.desc())
            .limit(20)
            .all()
        )
    except Exception:
        analytics_available = False
        recent_analytics = []

    social_cta_top = []
    social_cta_total = 0
    try:
        social_cta_total = AnalyticsEvent.query.filter_by(event='social_cta_click').count()
        social_cta_top = (
            db.session.query(
                AnalyticsEvent.target,
                func.count(AnalyticsEvent.id).label('cnt')
            )
            .filter(
                AnalyticsEvent.event == 'social_cta_click',
                AnalyticsEvent.target.isnot(None),
                AnalyticsEvent.target != ''
            )
            .group_by(AnalyticsEvent.target)
            .order_by(func.count(AnalyticsEvent.id).desc())
            .limit(8)
            .all()
        )
    except Exception:
        pass

    needs_poster = (
        AllVideo.query
        .filter(func.length(func.trim(func.coalesce(AllVideo.image, ''))) == 0)
        .count()
    )
    needs_missing_links = AllVideo.query.filter(missing_links_expr).count()
    needs_past_due = (
        AllVideo.query
        .filter(
            AllVideo.coming_soon.is_(True),
            AllVideo.released_date.isnot(None),
            AllVideo.released_date < today
        )
        .count()
    )
    needs_inactive = AllVideo.query.filter(AllVideo.active.is_(False)).count()

    return render_template(
        'admin/dashboard.html',
        storage_info=storage_info,
        all_videos=all_videos_dict,
        videos_page=videos_page,
        recent_analytics=recent_analytics,
        analytics_available=analytics_available,
        social_cta_top=social_cta_top,
        social_cta_total=social_cta_total,
        kind_filter=kind_filter,
        state_filter=state_filter,
        needs_poster=needs_poster,
        needs_missing_links=needs_missing_links,
        needs_past_due=needs_past_due,
        needs_inactive=needs_inactive
    )


@admin_bp.route('/requests')
@admin_bp.route('/requests/<int:page>')
@login_required
@admin_required
def view_requests(page=1):
    from ..models import SearchTerm

    per_page = 30
    status_filter = (request.args.get('status') or 'all').strip()
    q = (request.args.get('q') or '').strip()

    query = MovieRequest.query
    if status_filter in ('Pending', 'Filled', 'Rejected'):
        query = query.filter(MovieRequest.status == status_filter)
    if q:
        query = query.filter(
            (MovieRequest.movie_name.ilike(f'%{q}%')) |
            (MovieRequest.name.ilike(f'%{q}%')) |
            (MovieRequest.email.ilike(f'%{q}%'))
        )

    requests_page = query.order_by(MovieRequest.date_added.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    counts = {
        'all': MovieRequest.query.count(),
        'Pending': MovieRequest.query.filter_by(status='Pending').count(),
        'Filled': MovieRequest.query.filter_by(status='Filled').count(),
        'Rejected': MovieRequest.query.filter_by(status='Rejected').count(),
    }

    # Demand-to-catalog signal: top search terms with no matching active catalog title
    demand_terms = []
    try:
        top_terms = SearchTerm.query.order_by(SearchTerm.count.desc()).limit(40).all()
        active_titles = [
            (row[0] or '').lower()
            for row in db.session.query(AllVideo.name).filter(AllVideo.active.is_(True)).all()
        ]
        for st in top_terms:
            term_clean = (st.term or '').strip()
            if len(term_clean) < 3:
                continue
            tl = term_clean.lower()
            if not any(tl in title for title in active_titles):
                demand_terms.append(st)
            if len(demand_terms) >= 12:
                break
    except Exception:
        demand_terms = []

    return render_template(
        'admin/requests.html',
        requests=requests_page,
        status_filter=status_filter,
        q=q,
        counts=counts,
        demand_terms=demand_terms,
    )


@admin_bp.route('/requests/update/<int:id>/<status>', methods=['POST'])
@login_required
@admin_required
def update_request_status(id, status):
    req = MovieRequest.query.get_or_404(id)
    if status in ('Filled', 'Rejected', 'Pending'):
        req.status = status
        db.session.commit()
        flash(f'Request marked as {status}.', 'success')
    return redirect(url_for('admin.view_requests', status=request.form.get('return_status', 'all')))


@admin_bp.route('/requests/fill-and-notify/<int:id>', methods=['POST'])
@login_required
@admin_required
def fill_and_notify_request(id):
    from .helpers import _send_email_notification
    from ..models import EmailHistory

    req = MovieRequest.query.get_or_404(id)
    req.status = 'Filled'
    db.session.commit()

    email_addr = (req.email or '').strip()
    if not email_addr or '@' not in email_addr:
        flash(f'Request "{req.movie_name}" marked as Filled (no requester email on file).', 'success')
        return redirect(url_for('admin.view_requests', status=request.form.get('return_status', 'all')))

    site_url = url_for('main.index', _external=True)
    matched = (
        AllVideo.query
        .filter(AllVideo.active.is_(True), AllVideo.name.ilike(f'%{req.movie_name}%'))
        .first()
    )
    if matched:
        from ..seo import video_entry_url
        target_link = url_for('main.index', _external=True).rstrip('/') + video_entry_url(matched)
    else:
        target_link = site_url

    subject = f'Your MaxCinema request "{req.movie_name}" is now available!'
    body = (
        f"Hi {req.name or 'Movie Fan'},\n\n"
        f"Good news! Your requested title \"{req.movie_name}\" has been added to MaxCinema.\n\n"
        f"Watch or download it here: {target_link}\n\n"
        f"— MaxCinema Team"
    )
    ok, err = _send_email_notification(email_addr, subject, body)
    db.session.add(EmailHistory(
        to_email=email_addr,
        subject=subject,
        body=body,
        status='sent' if ok else 'failed',
        error_message=None if ok else err,
        sent_by=getattr(current_user, 'email', 'admin'),
    ))
    db.session.commit()

    if ok:
        flash(f'Request marked as Filled and email sent to {email_addr}.', 'success')
    else:
        flash(f'Request marked as Filled, but email to {email_addr} failed: {err}', 'warning')
    return redirect(url_for('admin.view_requests', status=request.form.get('return_status', 'all')))


@admin_bp.route('/requests/delete/<int:id>', methods=['POST'])
@login_required
@admin_required
def delete_request(id):
    req = MovieRequest.query.get_or_404(id)
    db.session.delete(req)
    db.session.commit()
    flash('Request deleted.', 'success')
    return redirect(url_for('admin.view_requests', status=request.form.get('return_status', 'all')))


@admin_bp.route('/broken-links')
@login_required
@admin_required
def view_broken_links():
    from sqlalchemy.orm import joinedload
    from ..models import BrokenLinkReport

    status_filter = (request.args.get('status') or 'open').strip().lower()
    if status_filter not in ('open', 'resolved', 'dismissed', 'all'):
        status_filter = 'open'
    page = request.args.get('page', 1, type=int)

    query = BrokenLinkReport.query.options(
        joinedload(BrokenLinkReport.video),
        joinedload(BrokenLinkReport.episode).joinedload(Episode.season),
    )
    if status_filter != 'all':
        query = query.filter(BrokenLinkReport.status == status_filter)

    reports = query.order_by(
        BrokenLinkReport.report_count.desc(),
        BrokenLinkReport.updated_at.desc(),
    ).paginate(page=page, per_page=30, error_out=False)

    counts = {
        'open': BrokenLinkReport.query.filter_by(status='open').count(),
        'resolved': BrokenLinkReport.query.filter_by(status='resolved').count(),
        'dismissed': BrokenLinkReport.query.filter_by(status='dismissed').count(),
        'all': BrokenLinkReport.query.count(),
    }

    return render_template(
        'admin/broken_links.html',
        reports=reports,
        status_filter=status_filter,
        counts=counts,
    )


@admin_bp.route('/broken-links/<int:report_id>/status/<status>', methods=['POST'])
@login_required
@admin_required
def update_broken_link_status(report_id, status):
    from ..models import BrokenLinkReport

    report = BrokenLinkReport.query.get_or_404(report_id)
    if status in ('open', 'resolved', 'dismissed'):
        report.status = status
        report.resolved_at = datetime.utcnow() if status in ('resolved', 'dismissed') else None
        db.session.commit()
        flash(f'Broken link report #{report.id} marked as {status}.', 'success')
    return redirect(url_for('admin.view_broken_links', status=request.form.get('return_status', 'open')))


@admin_bp.route('/broken-links/<int:report_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_broken_link_report(report_id):
    from ..models import BrokenLinkReport

    report = BrokenLinkReport.query.get_or_404(report_id)
    db.session.delete(report)
    db.session.commit()
    flash(f'Broken link report #{report_id} deleted.', 'success')
    return redirect(url_for('admin.view_broken_links', status=request.form.get('return_status', 'open')))
