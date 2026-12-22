from flask import render_template, redirect, url_for, request, flash
from flask_login import login_required
from slugify import slugify

from . import admin_bp
from .forms import TrailerForm
from ..models import AllVideo, Trailer, db, MovieRequest, User
from ..indexnow import (
    submit_for_trailer, submit_indexnow_urls, build_trailer_url,
)
from .helpers import admin_required


def _unique_trailer_slug(raw_slug, fallback_name, exclude_id=None):
    base = slugify((raw_slug or "").strip() or (fallback_name or "").strip()) or "trailer"
    slug = base
    counter = 1
    while True:
        q = Trailer.query.filter_by(slug=slug)
        if exclude_id is not None:
            q = q.filter(Trailer.id != exclude_id)
        if not q.first():
            return slug
        slug = f"{base}-{counter}"
        counter += 1


@admin_bp.route("/trailers")
@admin_bp.route("/trailers/<int:page>")
@login_required
@admin_required
def view_trailers(page=1):
    per_page = 30
    trailers = Trailer.query.order_by(Trailer.date_added.desc()).paginate(page=page, per_page=per_page, error_out=False)
    return render_template("admin/trailers.html", trailers=trailers)


@admin_bp.route("/delete-trailer/<int:trailer_id>", methods=["POST"])
@login_required
@admin_required
def delete_trailer(trailer_id):
    trailer = Trailer.query.get_or_404(trailer_id)
    deleted_urls = [
        build_trailer_url(trailer),
        url_for("main.trailer", _external=True),
        url_for("main.index", _external=True),
        url_for("main.sitemap", _external=True),
    ]
    db.session.delete(trailer)
    db.session.commit()
    submit_indexnow_urls(deleted_urls)
    return redirect(url_for("admin.view_trailers"))


@admin_bp.route("/edit-trailer/<prev>/<slug>/<int:trailer_id>", methods=["GET", "POST"])
@login_required
@admin_required
def edit_trailer(prev, slug, trailer_id):
    trailer = Trailer.query.get_or_404(trailer_id)
    form = TrailerForm(obj=trailer)
    if form.validate_on_submit():
        form.populate_obj(trailer)
        trailer.slug = _unique_trailer_slug(form.slug.data, form.name.data, exclude_id=trailer.id)
        db.session.commit()
        submit_for_trailer(trailer)
        flash(f"Trailer {trailer.name} updated.", "success")
        return redirect(url_for("admin.view_trailers"))
    return render_template("admin/trailer_form.html", form=form)


@admin_bp.route("/add-trailer/<prev>", methods=["GET", "POST"])
@login_required
@admin_required
def add_trailer(prev):
    new_trailer = Trailer()
    form = TrailerForm()
    if form.validate_on_submit():
        form.populate_obj(new_trailer)
        new_trailer.slug = _unique_trailer_slug(form.slug.data, form.name.data)
        db.session.add(new_trailer)
        db.session.commit()
        submit_for_trailer(new_trailer)
        flash(f"Trailer '{new_trailer.name}' created.", "success")
        return redirect(url_for("admin.view_trailers"))
    return render_template("admin/trailer_form.html", form=form)
