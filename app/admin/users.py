from flask import render_template, redirect, url_for, request, flash
from flask_login import login_required, current_user
from werkzeug.security import generate_password_hash

from . import admin_bp
from .forms import UserForm
from ..models import AllVideo, User, db, Trailer, MovieRequest
from .helpers import admin_required


@admin_bp.route("/users")
@admin_bp.route("/users/<int:page>")
@login_required
@admin_required
def view_users(page=1):
    per_page = 30
    total_movies = AllVideo.query.filter_by(type='movie').count()
    total_series = AllVideo.query.filter_by(type='series').count()
    total_trailers = Trailer.query.count()
    total_users = User.query.count()
    total_views = db.session.query(db.func.sum(AllVideo.views)).scalar() or 0
    total_requests = MovieRequest.query.filter_by(status='Pending').count()
    users = User.query.order_by(User.username).paginate(page=page, per_page=per_page, error_out=False)
    len_users = users.total
    user = True
    return render_template("admin/users.html", user=user, len_users=len_users, users=users, total_movies=total_movies, total_series=total_series, total_trailers=total_trailers, total_users=total_users, total_views=total_views, total_requests=total_requests)


@admin_bp.route("/add-user", methods=["GET", "POST"])
@login_required
@admin_required
def add_user():
    form = UserForm()
    if form.validate_on_submit():
        if not (form.new_password.data or "").strip():
            form.new_password.errors.append("Password is required when creating a user.")
            flash("Password is required when creating a user.", "danger")
            return render_template("admin/user_form.html", form=form, action="Add")
        if User.query.filter_by(email=form.email.data).first():
            flash("Email already exists.", "danger")
            return render_template("admin/user_form.html", form=form, action="Add")
        password = generate_password_hash(form.new_password.data)
        user = User(
            username=form.username.data,
            email=form.email.data,
            is_admin=form.is_admin.data,
            password_hash=password
        )
        db.session.add(user)
        db.session.commit()
        flash("User added successfully.", "success")
        return redirect(url_for("admin.view_users"))
    return render_template("admin/user_form.html", form=form, action="Add")


@admin_bp.route("/edit-user/<int:user_id>", methods=["GET", "POST"])
@login_required
@admin_required
def edit_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.is_admin and user.id != current_user.id:
        flash("You cannot edit another administrator's account.", "danger")
        return redirect(url_for("admin.view_users"))
    form = UserForm(obj=user)
    if form.validate_on_submit():
        if user.email != form.email.data and User.query.filter_by(email=form.email.data).first():
            flash("Email already exists.", "danger")
            return render_template("admin/user_form.html", form=form, user=user, action="Edit")
        user.username = form.username.data
        user.email = form.email.data
        user.is_admin = form.is_admin.data
        if form.new_password.data:
            user.password_hash = generate_password_hash(form.new_password.data)
        db.session.commit()
        flash("User updated successfully.", "success")
        return redirect(url_for("admin.view_users"))
    return render_template("admin/user_form.html", form=form, user=user, action="Edit")


@admin_bp.route("/delete-user/<int:user_id>", methods=["POST"])
@login_required
@admin_required
def delete_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.is_admin and user.id != current_user.id:
        flash("You cannot delete another administrator's account.", "danger")
        return redirect(url_for("admin.view_users"))
    db.session.delete(user)
    db.session.commit()
    flash("User deleted successfully.", "success")
    return redirect(url_for("admin.view_users"))
