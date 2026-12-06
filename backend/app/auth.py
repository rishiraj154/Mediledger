import secrets
from functools import wraps
from flask import session, redirect, jsonify, request
from . import database as db


def get_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def login_required(*roles):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **k):
            if "user" not in session:
                if request.path.startswith("/api"):
                    return jsonify(error="login required"), 401
                return redirect("/login")
            row = db.q("SELECT role, active FROM users WHERE username=?", (session["user"],), one=True)
            if not row or not row["active"]:
                session.clear()
                if request.path.startswith("/api"):
                    return jsonify(error="session invalid or account disabled"), 401
                return redirect("/login")
            session["role"] = row["role"]
            if roles and row["role"] not in roles:
                return jsonify(error="forbidden for your role"), 403
            return f(*a, **k)
        return wrapper
    return deco


def allowed_patients(user, role):
    if role == "Admin":
        rows = db.q("SELECT id FROM patients")
    else:
        rows = db.q("SELECT patient_id AS id FROM assignments WHERE username=?", (user,))
    return [r["id"] for r in rows]
