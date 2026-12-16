"""Cicero Volunteer Fire Department - membership roster (Flask + SQLite)."""
import base64
import csv
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import date
from functools import wraps
from itertools import groupby
from types import SimpleNamespace
from pathlib import Path
from urllib.parse import urlparse

import click
import config as settings
import application as appform
import docuseal
import interview as ivw
import sharepoint
from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   jsonify, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("CFD_DB", BASE_DIR / "data" / "cfd.db"))
try:
    APP_VERSION = (BASE_DIR / "VERSION").read_text().strip() or "dev"
except OSError:
    APP_VERSION = "dev"
CONFIG_PATH = Path(os.environ.get("CFD_CONFIG", DB_PATH.parent / "config.yaml"))

PAGE_SIZES = (10, 25, 50, 100)  # choices offered on the Members page
try:
    DEFAULT_PAGE_SIZE = int(os.environ.get("CFD_PAGE_SIZE", "25"))
except ValueError:
    DEFAULT_PAGE_SIZE = 25
if DEFAULT_PAGE_SIZE not in PAGE_SIZES:
    DEFAULT_PAGE_SIZE = 25

# (column, label, max length)
TEXT_FIELDS = [
    ("last_name", "Last Name", 100),
    ("first_name", "First Name", 100),
    ("member_id", "ID #", 30),
    ("status", "Membership Status", 100),
    ("job_title", "Job Title", 200),
    ("address", "Street", 200),
    ("city", "City", 100),
    ("state", "State", 50),
    ("zip", "Zip/Postal Code", 20),
    ("emergency_contact", "Emergency Contact", 200),
    ("home_phone", "Home Phone", 40),
    ("mobile_phone", "Mobile Phone", 40),
    ("email", "E-mail", 200),
    ("fire_station", "Fire Station", 20),
    ("response_type", "Response Type", 30),
    ("membership_class", "Membership Class", 30),
    ("notes", "Notes", 5000),
]
FIELD_MAX = {c: m for c, _, m in TEXT_FIELDS}

SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    last_name         TEXT NOT NULL DEFAULT '',
    first_name        TEXT NOT NULL DEFAULT '',
    member_id         TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT '01-Active Members',
    job_title         TEXT NOT NULL DEFAULT '',
    address           TEXT NOT NULL DEFAULT '',
    city              TEXT NOT NULL DEFAULT '',
    state             TEXT NOT NULL DEFAULT '',
    zip               TEXT NOT NULL DEFAULT '',
    emergency_contact TEXT NOT NULL DEFAULT '',
    home_phone        TEXT NOT NULL DEFAULT '',
    mobile_phone      TEXT NOT NULL DEFAULT '',
    email             TEXT NOT NULL DEFAULT '',
    fire_station      TEXT NOT NULL DEFAULT '',
    response_type     TEXT NOT NULL DEFAULT '',
    membership_class  TEXT NOT NULL DEFAULT '',
    notes             TEXT NOT NULL DEFAULT '',
    active            INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_members_name ON members(last_name COLLATE NOCASE, first_name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS docuseal_forms (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id      INTEGER NOT NULL,
    template_name  TEXT NOT NULL,
    submission_id  INTEGER NOT NULL,
    sent_at        TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',
    completed_at   TEXT NOT NULL DEFAULT '',
    checked_at     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_docuseal_member ON docuseal_forms(member_id);
CREATE TABLE IF NOT EXISTS member_folders (
    member_id  INTEGER PRIMARY KEY,
    rel        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    can_edit      INTEGER NOT NULL DEFAULT 1,
    is_admin      INTEGER NOT NULL DEFAULT 0
);
"""


# --------------------------------------------------------------------------
# setup
# --------------------------------------------------------------------------
def _connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = _connect()
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        # upgrade older databases: the first user ever created becomes the administrator
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "is_admin" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE users SET is_admin = 1, can_edit = 1 "
                         "WHERE id = (SELECT MIN(id) FROM users)")
        # upgrade older databases: response type / membership class columns
        mcols = {r["name"] for r in conn.execute("PRAGMA table_info(members)")}
        for col in ("response_type", "membership_class"):
            if col not in mcols:
                conn.execute(f"ALTER TABLE members ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        # upgrade older databases: signed DocuSeal forms saved to SharePoint
        fcols = {r["name"] for r in conn.execute("PRAGMA table_info(docuseal_forms)")}
        if "saved" not in fcols:
            conn.execute("ALTER TABLE docuseal_forms ADD COLUMN saved TEXT NOT NULL DEFAULT ''")
        if "signers" not in fcols:
            conn.execute("ALTER TABLE docuseal_forms ADD COLUMN signers TEXT NOT NULL DEFAULT ''")
        admin_pw = os.environ.get("CFD_ADMIN_PASSWORD")
        if admin_pw and not conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            conn.execute(
                "INSERT INTO users (username, password_hash, can_edit, is_admin) VALUES (?, ?, 1, 1)",
                (os.environ.get("CFD_ADMIN_USER", "admin"), generate_password_hash(admin_pw)),
            )
        conn.commit()
    finally:
        conn.close()


def load_secret_key():
    env = os.environ.get("CFD_SECRET_KEY")
    if env:
        return env
    path = DB_PATH.parent / ".secret_key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    for _ in range(20):  # tolerate another worker that is still writing it
        key = path.read_text().strip()
        if key:
            return key
        time.sleep(0.1)
    raise RuntimeError("could not load secret key")


init_db()

app = Flask(__name__)
app.config.update(
    SECRET_KEY=load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("CFD_COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
    MAX_CONTENT_LENGTH=256 * 1024,
)


def get_db():
    if "db" not in g:
        g.db = _connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# --------------------------------------------------------------------------
# auth / csrf / headers
# --------------------------------------------------------------------------
def pw_fingerprint(password_hash):
    """Ties a session to the current password, so a reset signs the user out everywhere."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


@app.before_request
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        user = get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if user is None or session.get("pv") != pw_fingerprint(user["password_hash"]):
            session.clear()
        else:
            g.user = user


@app.before_request
def csrf_protect():
    if request.method == "POST" and request.path != "/api/forms/register":  # that route has its own bearer token
        token = session.get("_csrf", "")
        sent = request.form.get("_csrf", "")
        if not token or not secrets.compare_digest(token, sent):
            abort(400, "Invalid or missing form token. Go back, reload the page and try again.")


def cfg():
    """Current settings from config.yaml (re-read automatically when the file changes)."""
    return SimpleNamespace(**settings.get_config(CONFIG_PATH))


@app.after_request
def security_headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if not request.path.startswith(("/static/", "/branding/")):
        resp.headers["Cache-Control"] = "no-store"  # pages contain personal data
    return resp


@app.context_processor
def inject_helpers():
    def csrf_token():
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_hex(16)
        return session["_csrf"]

    return {"csrf_token": csrf_token, "current_user": g.get("user"), "cfg": cfg(),
            "app_version": APP_VERSION}


@app.route("/branding/logo")
def branding_logo():
    """The department logo from config.yaml (also used on the sign-in page, so no login needed)."""
    data, mime = settings.logo(settings.get_config(CONFIG_PATH))
    resp = Response(data, mimetype=mime)
    resp.headers["Cache-Control"] = "no-cache"  # revalidate, so a changed logo shows up right away
    resp.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"  # SVG logos cannot run scripts
    resp.add_etag()
    return resp.make_conditional(request)


@app.template_filter("oneline")
def oneline(value):
    return " ".join((value or "").split())


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)

    return wrapped


def edit_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not g.user["can_edit"]:
            abort(403, "Your account is view-only.")
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not g.user["is_admin"]:
            abort(403, "This action is limited to administrators.")
        return view(*args, **kwargs)

    return wrapped


def safe_next(target):
    if not target:
        return None
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/") or target.startswith("//"):
        return None
    return target


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = get_db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            next_url = safe_next(request.args.get("next"))
            session.clear()
            session.permanent = True
            session["uid"] = user["id"]
            session["pv"] = pw_fingerprint(user["password_hash"])
            session["_csrf"] = secrets.token_hex(16)
            return redirect(next_url or url_for("members"))
        time.sleep(1)  # slow down password guessing
        flash("Incorrect username or password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------------------------------
# user management (administrators) and own password
# --------------------------------------------------------------------------
ROLES = {  # role -> (is_admin, can_edit)
    "admin": (1, 1),
    "editor": (0, 1),
    "viewer": (0, 0),
}
ROLE_LABELS = {"admin": "Administrator", "editor": "Editor", "viewer": "Viewer (read-only)"}
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,40}$")
MIN_PASSWORD = 10


def role_of(user):
    return "admin" if user["is_admin"] else ("editor" if user["can_edit"] else "viewer")


def admin_count(db):
    return db.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1").fetchone()[0]


def password_error(password, confirm):
    if password != confirm:
        return "The two passwords don't match."
    if len(password) < MIN_PASSWORD:
        return f"Password must be at least {MIN_PASSWORD} characters."
    if len(password) > 200:
        return "Password is too long."
    return None


def all_users():
    return get_db().execute("SELECT * FROM users ORDER BY username COLLATE NOCASE").fetchall()


@app.route("/users", methods=["GET", "POST"])
@admin_required
def users():
    form = {"username": "", "role": "editor"}
    if request.method == "POST":  # add a user
        username = request.form.get("username", "").strip()
        role = request.form.get("role", "")
        form = {"username": username, "role": role if role in ROLES else "editor"}
        error = None
        if not USERNAME_RE.match(username):
            error = "Username must be 3-40 characters: letters, numbers, dot, dash or underscore."
        elif role not in ROLES:
            error = "Choose a role."
        else:
            error = password_error(request.form.get("password", ""), request.form.get("password2", ""))
        if error is None:
            is_admin, can_edit = ROLES[role]
            try:
                get_db().execute(
                    "INSERT INTO users (username, password_hash, can_edit, is_admin) VALUES (?, ?, ?, ?)",
                    (username, generate_password_hash(request.form["password"]), can_edit, is_admin))
                get_db().commit()
            except sqlite3.IntegrityError:
                error = f"The username '{username}' is already taken."
        if error:
            flash(error, "error")
        else:
            flash(f"User '{username}' added.", "ok")
            return redirect(url_for("users"))
    return render_template("users.html", users=all_users(), roles=ROLE_LABELS, role_of=role_of, form=form)


def _get_user_or_404(user_id):
    user = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if user is None:
        abort(404)
    return user


@app.route("/users/<int:user_id>/role", methods=["POST"])
@admin_required
def user_role(user_id):
    user = _get_user_or_404(user_id)
    role = request.form.get("role", "")
    if role not in ROLES:
        abort(400)
    is_admin, can_edit = ROLES[role]
    db = get_db()
    if user["is_admin"] and not is_admin and admin_count(db) <= 1:
        flash("There must be at least one administrator.", "error")
    else:
        db.execute("UPDATE users SET is_admin = ?, can_edit = ? WHERE id = ?", (is_admin, can_edit, user_id))
        db.commit()
        flash(f"{user['username']} is now {ROLE_LABELS[role].lower()}.", "ok")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/password", methods=["POST"])
@admin_required
def user_password(user_id):
    user = _get_user_or_404(user_id)
    error = password_error(request.form.get("password", ""), request.form.get("password2", ""))
    if error:
        flash(error, "error")
    else:
        new_hash = generate_password_hash(request.form["password"])
        get_db().execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))
        get_db().commit()
        if user_id == g.user["id"]:
            session["pv"] = pw_fingerprint(new_hash)  # keep the current session signed in
        flash(f"Password for {user['username']} changed. Their other sessions were signed out.", "ok")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def user_delete(user_id):
    user = _get_user_or_404(user_id)
    db = get_db()
    if user_id == g.user["id"]:
        flash("You can't delete your own account.", "error")
    elif user["is_admin"] and admin_count(db) <= 1:
        flash("There must be at least one administrator.", "error")
    else:
        db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        db.commit()
        flash(f"User '{user['username']}' deleted.", "ok")
    return redirect(url_for("users"))


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if request.method == "POST":
        if not check_password_hash(g.user["password_hash"], request.form.get("current", "")):
            time.sleep(1)
            flash("Current password is incorrect.", "error")
        else:
            error = password_error(request.form.get("password", ""), request.form.get("password2", ""))
            if error:
                flash(error, "error")
            else:
                new_hash = generate_password_hash(request.form["password"])
                get_db().execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, g.user["id"]))
                get_db().commit()
                session["pv"] = pw_fingerprint(new_hash)
                flash("Password changed.", "ok")
                return redirect(url_for("account"))
    return render_template("account.html", role=ROLE_LABELS[role_of(g.user)], min_password=MIN_PASSWORD)


# --------------------------------------------------------------------------
# members
# --------------------------------------------------------------------------
def all_statuses():
    rows = get_db().execute("SELECT DISTINCT status FROM members WHERE status <> ''").fetchall()
    return sorted(set(cfg().groups) | {r["status"] for r in rows})


def distinct_stations():
    rows = get_db().execute(
        "SELECT DISTINCT fire_station FROM members WHERE fire_station <> '' ORDER BY fire_station"
    ).fetchall()
    return [r["fire_station"] for r in rows]


@app.route("/")
@login_required
def members():
    q = request.args.get("q", "").strip()
    active = request.args.get("active", "1")
    status = request.args.get("status", "")
    station = request.args.get("station", "")

    sql = "SELECT * FROM members WHERE 1=1"
    params = []
    if q:
        like = f"%{q}%"
        cols = ["last_name", "first_name", "member_id", "email", "mobile_phone",
                "home_phone", "job_title", "city", "address"]
        sql += " AND (" + " OR ".join(f"{c} LIKE ?" for c in cols) + ")"
        params += [like] * len(cols)
    if active in ("0", "1"):
        sql += " AND active = ?"
        params.append(int(active))
    if status:
        sql += " AND status = ?"
        params.append(status)
    if station:
        sql += " AND fire_station = ?"
        params.append(station)
    db = get_db()
    total = db.execute("SELECT COUNT(*) FROM" + sql[len("SELECT * FROM"):], params).fetchone()[0]
    per = request.args.get("per", type=int)
    if per in PAGE_SIZES:
        session["per"] = per            # remembered for next time
    else:
        per = session.get("per") if session.get("per") in PAGE_SIZES else DEFAULT_PAGE_SIZE
    pages = max(1, -(-total // per))
    try:
        page = min(max(1, int(request.args.get("page", "1"))), pages)
    except ValueError:
        page = 1
    sql += " ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE LIMIT ? OFFSET ?"
    rows = db.execute(sql, params + [per, (page - 1) * per]).fetchall()
    first = (page - 1) * per + 1 if total else 0
    filters = {k: v for k, v in (("q", q), ("active", active), ("status", status),
                                 ("station", station)) if v}
    filters["per"] = per
    return render_template(
        "members.html", rows=rows, q=q, active=active, status=status, station=station,
        statuses=all_statuses(), stations=distinct_stations(),
        per=per, page_sizes=PAGE_SIZES, total=total, page=page, pages=pages, first=first, last=first + len(rows) - 1 if rows else 0,
        filters=filters,
    )


@app.route("/members/search.json")
@login_required
def member_search():
    """Small on-demand lookup for the 'Go to' box: at most 10 names, only after 2+ characters."""
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return jsonify([])
    like = f"%{q}%"
    rows = get_db().execute(
        "SELECT id, last_name, first_name FROM members "
        "WHERE last_name LIKE ? OR first_name LIKE ? OR (first_name || ' ' || last_name) LIKE ? "
        "ORDER BY last_name COLLATE NOCASE, first_name COLLATE NOCASE LIMIT 10", (like, like, like)).fetchall()
    return jsonify([{"url": url_for("member_edit", member_id=r["id"]),
                     "name": r["last_name"] + (", " + r["first_name"] if r["first_name"] else "")}
                    for r in rows])


def form_values(member=None):
    if member is not None:
        return {c: member[c] for c, _, _ in TEXT_FIELDS} | {"active": bool(member["active"])}
    return {c: "" for c, _, _ in TEXT_FIELDS} | {"status": cfg().groups[0], "active": True}


def format_phone(raw):
    """10-digit US numbers become (315) 555-0100; anything else is left as typed."""
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10 and re.fullmatch(r"[\d\s().+\-]*", raw):
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return raw


def read_form():
    values = {}
    errors = []
    for col, label, maxlen in TEXT_FIELDS:
        raw = request.form.get(col, "").replace("\r\n", "\n").strip()
        if col in ("home_phone", "mobile_phone"):
            raw = format_phone(raw)
        elif col == "state":
            raw = appform.state_code(raw)
        if len(raw) > maxlen:
            errors.append(f"{label} is too long (max {maxlen} characters).")
        values[col] = raw
    for col, label, options in (("response_type", "Response Type", cfg().response_types),
                                ("membership_class", "Membership Class", cfg().membership_classes)):
        if values[col] and values[col] not in options:
            errors.append(f"{label} must be one of: {', '.join(options)}.")
    values["active"] = request.form.get("active") == "1"
    if not values["last_name"]:
        errors.append("Last Name is required.")
    return values, errors


def storage_targets(c):
    """Which places get the folder: a list of 'local' / 'sharepoint', per the storage setting."""
    local_ok = bool(os.environ.get("NEW_MEMBER_DIR", "").strip())
    sp_ok = sharepoint.is_configured(c)
    mode = c.storage
    if mode == "auto":
        targets = (["local"] if local_ok else []) + (["sharepoint"] if sp_ok else [])
        if not targets:
            raise ivw.InterviewError("The new member folder is not set up (NEW_MEMBER_DIR, or SharePoint).")
        return targets
    wanted = ["local", "sharepoint"] if mode == "both" else [mode]
    if "local" in wanted and not local_ok:
        raise ivw.InterviewError("storage includes the local folder, but NEW_MEMBER_DIR is not set.")
    if "sharepoint" in wanted and not sp_ok:
        raise ivw.InterviewError("storage includes SharePoint, but sharepoint_site_url or SP_TENANT_ID / "
                                 "SP_CLIENT_ID / SP_CLIENT_SECRET is missing.")
    return wanted


def _write_local(rel, name, pdf):
    root = Path(os.environ["NEW_MEMBER_DIR"].strip())
    if not root.is_dir():
        raise ivw.InterviewError("The local new member folder is not available. Check that it is mounted at NEW_MEMBER_DIR.")
    folder = root / rel
    if root.resolve() not in folder.resolve().parents:
        raise ivw.InterviewError("The member's name or ID # gives an invalid folder name.")
    folder.mkdir(parents=True, exist_ok=True)
    if pdf is None:
        return rel
    target = folder / name  # same name = the earlier form is replaced
    tmp = target.with_name("." + target.name + ".tmp")
    tmp.write_bytes(pdf)
    os.replace(tmp, target)
    return f"{rel}/{target.name}"


def _write_sharepoint(c, rel, name, pdf):
    where = (c.sharepoint_folder or "").strip("/ ")
    if pdf is None:
        return sharepoint.make_folders(c, rel), ""
    used, link = sharepoint.upload(c, rel, name, pdf)
    return "/".join(p for p in (where, rel, used) if p), link


APPLICATIONS = "SharePoint applications"


def folder_rel(m, c, member_id=None):
    """<year>/<MM-Month>/<ID>_<Last>_<First>: where a member's folder goes. A member who already has a folder
    keeps its year and month; otherwise it is NEXT month."""
    if member_id:
        known = get_db().execute("SELECT rel FROM member_folders WHERE member_id = ?", (member_id,)).fetchone()
        if known:
            leaf = ivw.folder_name(m["member_id"], m["last_name"], m["first_name"])
            if not leaf or ".." in leaf or "/" in leaf:
                raise ivw.InterviewError("The member's name or ID # gives an invalid folder name.")
            return known["rel"].rsplit("/", 1)[0] + "/" + leaf
    now = settings.now_local(c.timezone)
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    rel = f"{year}/{month:02d}-{ivw.MONTHS[month - 1]}/" + ivw.folder_name(
        m["member_id"], m["last_name"], m["first_name"])
    if ".." in rel.split("/") or rel.count("/") != 2:
        raise ivw.InterviewError("The member's name or ID # gives an invalid folder name.")
    return rel


def create_member_folder(m, member_id=None):
    """Make <year>/<MM-Month>/<ID>_<Last>_<First>/ for NEXT month in each storage place (local folder and/or
    SharePoint) and put a filled-in New Member Interview PDF in it. Returns (folder, pdf name or None,
    problem or None, results): results is a list of (place, ok, text, link). The folder is made even when the
    form can't be (for example no Membership Class yet)."""
    c = cfg()
    targets = storage_targets(c)
    now = settings.now_local(c.timezone)
    rel = folder_rel(m, c, member_id)
    name = pdf = problem = None
    try:
        req = ivw.requirements(m["membership_class"], m["response_type"])
    except ivw.InterviewError as exc:
        problem, req = str(exc), None
    if req:
        dates = ivw.next_month_dates(now.date())
        fields = {
            "date": ivw.fmt_date(now.date()),
            "name": " ".join(p for p in (m["first_name"], m["last_name"]) if p),
            "address": ivw.address_text(m),
            "location": ivw.station_text(m["fire_station"]),
            "response_type": m["response_type"],
            "email": m["email"],
            "membership_class": m["membership_class"],
            "drills": req["drills"], "meetings": req["meetings"],
            "call_label": req["call_label"], "call_value": req["call_value"],
            "membership_date": ivw.fmt_date(dates["membership"]),
            "commissioners_date": ivw.fmt_date(dates["commissioners"]),
            "physical_date": ivw.fmt_date(dates["physical"]),
            "interviewers": c.interviewers,
        }
        from weasyprint import HTML  # imported lazily so the rest works without it

        pdf = HTML(string=render_template("interview.html", f=fields), base_url=str(BASE_DIR)).write_pdf()
        name = ivw.file_name(m["last_name"], m["first_name"], now)
    results = []
    for place in targets:
        label = "Local folder" if place == "local" else "SharePoint"
        try:
            link = ""
            if place == "local":
                where = _write_local(rel, name, pdf)
            else:
                where, link = _write_sharepoint(c, rel, name, pdf)
            results.append((label, True, where, link))
            if place == "sharepoint" and c.sharepoint_applications_folder:
                try:
                    copied, pending = sharepoint.copy_applications(
                        c, rel, m["last_name"], m["first_name"], c.sharepoint_applications_days)
                    results.append((APPLICATIONS, True, copied, ""))
                except sharepoint.SharePointError as exc:
                    results.append((APPLICATIONS, False, str(exc), ""))
        except (ivw.InterviewError, sharepoint.SharePointError) as exc:
            results.append((label, False, str(exc), ""))
        except OSError as exc:
            app.logger.warning("new member folder (%s) failed: %s", place, exc)
            results.append((label, False, f"{exc.__class__.__name__}: {exc.strerror or exc}", ""))
    return rel, name if pdf else None, problem, results


FOLDER_LINE = re.compile(r"^.{1,120} Folder: https://\S+$")
SAVED_LINE = re.compile(r"saved to SharePoint: https://", re.I)


def has_folder_link(notes):
    return any(FOLDER_LINE.match(ln.strip()) for ln in (notes or "").splitlines())


def set_folder_link(member_id):
    """Make the member's Notes link point at their whole SharePoint folder, labelled '<Last>_<First> Folder': it
    replaces the 'Interview Form' link (or an older folder link), or is added if there is neither."""
    c = cfg()
    db = get_db()
    rec = db.execute("SELECT rel FROM member_folders WHERE member_id = ?", (member_id,)).fetchone()
    m = db.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    if not (rec and m and sharepoint.is_configured(c)):
        return
    try:
        url = sharepoint.folder_url(c, rec["rel"])
    except sharepoint.SharePointError as exc:
        app.logger.warning("could not get the folder link for member %s: %s", member_id, exc)
        return
    label = c.folder_link_label.format(last=ivw._clean(m["last_name"]), first=ivw._clean(m["first_name"]),
                                       id=ivw._clean(m["member_id"]))
    line = f"{label}: {url}"
    lines = (m["notes"] or "").splitlines()
    at = next((i for i, ln in enumerate(lines) if FOLDER_LINE.match(ln.strip())), None)
    if at is None:
        at = next((i for i, ln in enumerate(lines) if ln.strip().startswith("New Member Interview form:")), None)
    if at is None:
        lines.append(line)
    else:
        lines[at] = line
    # the folder link covers every file in it, so the separate per-form SharePoint links are not needed any more
    notes = "\n".join(ln for ln in lines if not SAVED_LINE.search(ln)).strip()
    if len(notes) <= FIELD_MAX["notes"] and notes != (m["notes"] or ""):
        db.execute("UPDATE members SET notes = ? WHERE id = ?", (notes, member_id))
        db.commit()


def add_note_link(member_id, link, pdf_name):
    """Append '<form name>: <link>' to the member's Notes, unless that link is already there."""
    db = get_db()
    row = db.execute("SELECT notes FROM members WHERE id = ?", (member_id,)).fetchone()
    if row is None or link in (row["notes"] or "") or any(FOLDER_LINE.match(ln.strip()) for ln in (row["notes"] or "").splitlines()):
        return  # already there, or the folder link has taken its place
    line = f"New Member Interview form: {link}"
    notes = ((row["notes"] or "").rstrip() + "\n" + line).strip()
    if len(notes) > 5000:
        flash("The SharePoint link was not added to Notes (Notes would be too long).", "error")
        return
    db.execute("UPDATE members SET notes = ? WHERE id = ?", (notes, member_id))
    db.commit()


def sync_member_folder(member_id, values):
    """After a member is saved: if a folder was made for them earlier and its name no longer matches (an ID # was
    assigned or changed, or the name was corrected), rename that folder (SharePoint and/or local) instead of
    leaving it behind and making a new one. Links in Notes and the remembered paths follow the new name."""
    db = get_db()
    rec = db.execute("SELECT rel FROM member_folders WHERE member_id = ?", (member_id,)).fetchone()
    if not rec:
        return
    c = cfg()
    old_rel = rec["rel"]
    try:
        new_rel = folder_rel(values, c, member_id)
        targets = storage_targets(c)
    except ivw.InterviewError:
        return
    if new_rel == old_rel:
        return
    old_leaf, new_leaf = old_rel.rsplit("/", 1)[1], new_rel.rsplit("/", 1)[1]
    ok = True
    for place in targets:
        try:
            if place == "sharepoint":
                sharepoint.rename_folder(c, old_rel, new_leaf)
            else:
                root = Path(os.environ["NEW_MEMBER_DIR"].strip())
                src, dst = root / old_rel, root / new_rel
                if src.is_dir():
                    if dst.exists():
                        raise ivw.InterviewError(f"A local folder named '{new_leaf}' already exists there.")
                    os.rename(src, dst)
        except (ivw.InterviewError, sharepoint.SharePointError, OSError) as exc:
            ok = False
            app.logger.warning("renaming member folder (%s) failed: %s", place, exc)
            flash(f"Member saved, but the {'SharePoint' if place == 'sharepoint' else 'local'} folder "
                  f"'{old_leaf}' could not be renamed to '{new_leaf}': {exc}", "error")
            break  # leave the rest as they are; the next save tries again
    if not ok:
        return
    db.execute("UPDATE member_folders SET rel = ? WHERE member_id = ?", (new_rel, member_id))
    db.execute("UPDATE docuseal_forms SET saved = replace(saved, ?, ?) WHERE member_id = ?", (old_rel, new_rel, member_id))
    row = db.execute("SELECT notes FROM members WHERE id = ?", (member_id,)).fetchone()
    if row and row["notes"]:
        from urllib.parse import quote
        # only whole folder names inside a path (.../<folder>/...), never a piece of a file name
        notes = row["notes"]
        for old_seg, new_seg in (("/" + quote(old_leaf) + "/", "/" + quote(new_leaf) + "/"),
                                 ("/" + old_leaf + "/", "/" + new_leaf + "/")):
            notes = notes.replace(old_seg, new_seg)
        if notes != row["notes"]:
            db.execute("UPDATE members SET notes = ? WHERE id = ?", (notes, member_id))
    db.commit()
    check = db.execute("SELECT notes FROM members WHERE id = ?", (member_id,)).fetchone()
    if check and any(FOLDER_LINE.match(ln.strip()) for ln in (check["notes"] or "").splitlines()):
        set_folder_link(member_id)  # a folder link in Notes follows the new folder name
    flash(f"Member folder renamed: {old_leaf} \u2192 {new_leaf}.", "ok")


def folder_after_save(values, member_id):
    """Runs after a successful Save / Save and New when 'Create new member folder' is ticked."""
    try:
        rel, pdf, problem, results = create_member_folder(values, member_id)
    except ivw.InterviewError as exc:
        flash(f"Member saved, but no folder was made: {exc}", "error")
        return
    if any(ok for label, ok, _, _ in results if label != APPLICATIONS):
        get_db().execute("INSERT OR REPLACE INTO member_folders (member_id, rel) VALUES (?, ?)", (member_id, rel))
        get_db().commit()
    for label, ok, text, link in results:
        if label == APPLICATIONS:
            days = cfg().sharepoint_applications_days
            if not ok:
                flash(f"Member saved, but copying their application files failed: {text}", "error")
            elif text:
                flash(f"Copied {len(text)} application file{'s' if len(text) != 1 else ''} into their SharePoint folder: "
                      + ", ".join(text), "ok")
            else:
                flash(f"No application file for {values['last_name']} (changed in the last {days} days) was found "
                      "in the applications folder.", "ok")
            continue
        if ok and pdf and link:
            add_note_link(member_id, link, pdf)
        if not ok:
            app.logger.warning("new member folder (%s) failed: %s", label, text)
            flash(f"Member saved, but the {label} copy failed: {text}", "error")
        elif pdf:
            flash(f"New member folder ready in {label}: {text}", "ok")
        else:
            flash(f"New member folder created in {label}: {text}. No interview form yet: {problem}", "error")


@app.route("/applications/search")
@edit_required
def application_search():
    c = cfg()
    if not (c.sharepoint_applications_folder and sharepoint.is_configured(c)):
        return {"error": "Application search needs SharePoint and sharepoint_applications_folder in config.yaml."}, 400
    last, first = request.args.get("last", "").strip(), request.args.get("first", "").strip()
    if not last:
        return {"error": "Type a last name."}, 400
    try:
        return {"files": sharepoint.find_applications(c, last, first)}
    except sharepoint.SharePointError as exc:
        return {"error": str(exc)}, 502


@app.route("/applications/<item_id>/fields")
@edit_required
def application_fields(item_id):
    c = cfg()
    if not (c.sharepoint_applications_folder and sharepoint.is_configured(c)) or not re.fullmatch(r"[A-Za-z0-9!_-]{1,200}", item_id):
        return {"error": "Application search is not set up."}, 400
    try:
        name, data = sharepoint.get_application(c, item_id)
        fields, notes = appform.parse(data, request.args.get("last", "").strip(), request.args.get("first", "").strip(),
                                      c.membership_classes, c.response_types)
    except sharepoint.SharePointError as exc:
        return {"error": str(exc)}, 502
    except Exception as exc:  # unreadable PDF
        app.logger.warning("could not read application %s: %s", item_id, exc)
        return {"error": "That file could not be read as an application form."}, 422
    if "mobile_phone" in fields:
        fields["mobile_phone"] = format_phone(fields["mobile_phone"])
    return {"file": name, "fields": fields, "notes": notes}


@app.template_filter("note_links")
def note_links_filter(text):
    """Web links in Notes with a short label: Interview Form / SharePoint (set in config.yaml) or 'Link'.
    Returns [{url, label, title}]; the title is the rest of the note line (for example which form it is)."""
    c = cfg()
    out, seen = [], set()
    folder_link = has_folder_link(text)
    for line in (text or "").splitlines():
        low = line.lower()
        if folder_link and SAVED_LINE.search(line):
            continue  # the folder link replaces the separate SharePoint links
        fm = re.match(r"^(.{1,120} Folder):\s*https://", line)
        label = (fm.group(1) if fm else c.interview_link_label if "interview form" in low
                 else c.sharepoint_link_label if "saved to sharepoint" in low else "Link")
        for u in re.findall(r"https://[^\s<>\"']+", line):
            u = u.rstrip(".,;)")
            if u not in seen:
                seen.add(u)
                out.append({"url": u, "label": label, "title": line.replace(u, "").strip(" :")})
    return out


@app.template_filter("urls")
def urls_filter(text):
    """Web links (https://...) found in a block of text, without duplicates."""
    found = re.findall(r"https://[^\s<>\"']+", text or "")
    return list(dict.fromkeys(u.rstrip(".,;)") for u in found))


@app.route("/members/new", methods=["GET", "POST"])
@edit_required
def member_new():
    values = form_values()
    if request.method == "POST":
        values, errors = read_form()
        if not errors:
            cols = [c for c, _, _ in TEXT_FIELDS] + ["active"]
            cur = get_db().execute(
                f"INSERT INTO members ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [values[c] if c != "active" else int(values[c]) for c in cols],
            )
            get_db().commit()
            flash("Member added.", "ok")
            if request.form.get("create_folder") == "1":
                folder_after_save(values, cur.lastrowid)
            if request.form.get("action") == "save_new":
                return redirect(url_for("member_new"))
            return redirect(url_for("member_edit", member_id=cur.lastrowid))
        for e in errors:
            flash(e, "error")
    return render_template("member_form.html", m=None, v=values, statuses=all_statuses(),
                           create_folder=request.form.get("create_folder") == "1",
                           app_search=bool(cfg().sharepoint_applications_folder and sharepoint.is_configured(cfg())))


@app.route("/members/<int:member_id>", methods=["GET", "POST"])
@login_required
def member_edit(member_id):
    if request.method == "GET":
        refresh_forms(member_id)
    row = get_db().execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    if row is None:
        abort(404)
    values = form_values(row)
    if request.method == "POST":
        if not g.user["can_edit"]:
            abort(403, "Your account is view-only.")
        values, errors = read_form()
        if not errors:
            cols = [c for c, _, _ in TEXT_FIELDS] + ["active"]
            get_db().execute(
                f"UPDATE members SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?",
                [values[c] if c != "active" else int(values[c]) for c in cols] + [member_id],
            )
            get_db().commit()
            flash("Saved.", "ok")
            sync_member_folder(member_id, values)
            if request.form.get("create_folder") == "1":
                folder_after_save(values, member_id)
            if request.form.get("action") == "save_new":
                return redirect(url_for("member_new"))
            return redirect(url_for("member_edit", member_id=member_id))
        for e in errors:
            flash(e, "error")
    return render_template("member_form.html", m=row, v=values, statuses=all_statuses(),
                           create_folder=request.form.get("create_folder") == "1",
                           forms_enabled=forms_enabled(), forms_sent=forms_last_sent(row["notes"]),
                           forms_count=len(cfg().docuseal_templates),
                           forms=forms_view(get_db().execute("SELECT * FROM docuseal_forms WHERE member_id = ? ORDER BY id",
                                                             (member_id,)).fetchall(), cfg()))




def forms_enabled():
    return docuseal.is_configured(cfg())


def forms_last_sent(notes):
    """The last '<label> forms sent <date>: ...' line in Notes (for the 'send again?' question), or ''."""
    lines = [ln.strip() for ln in (notes or "").splitlines() if re.match(r"^.{1,60} forms sent \d{4}-\d\d-\d\d:", ln.strip())]
    return lines[-1] if lines else ""


def _local_date(iso_text, c):
    """'2026-11-30T14:03:11Z' -> '2026-11-30' in the configured time zone (today if it can't be read)."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(iso_text.replace("Z", "+00:00")).astimezone(
            settings.ZoneInfo(c.timezone)).date().isoformat()
    except (ValueError, AttributeError):
        return settings.now_local(c.timezone).date().isoformat()


def _add_note(member_id, line):
    db = get_db()
    m = db.execute("SELECT notes FROM members WHERE id = ?", (member_id,)).fetchone()
    if m is None:
        return
    notes = ((m["notes"] or "").rstrip() + "\n" + line).strip()
    if len(notes) <= FIELD_MAX["notes"]:
        db.execute("UPDATE members SET notes = ? WHERE id = ?", (notes, member_id))
        db.commit()


def _append_pdfs(main, others):
    """The signed PDF with the uploaded files added after it (PDF, or PNG/JPG turned into a page). A file that can't
    be read is skipped, so the signed form is still saved."""
    import io
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter()
    w.append(PdfReader(io.BytesIO(main)))
    for data in others:
        try:
            if data[:5] == b"%PDF-":
                w.append(PdfReader(io.BytesIO(data)))
            else:
                from PIL import Image
                buf = io.BytesIO()
                Image.open(io.BytesIO(data)).convert("RGB").save(buf, "PDF", resolution=150)
                w.append(PdfReader(io.BytesIO(buf.getvalue())))
        except Exception as exc:  # unreadable upload: keep going
            app.logger.warning("could not add an uploaded file to the signed form: %s", exc)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def save_signed_form(r, c):
    """Copy a completed form's signed PDF(s) into the member's SharePoint folder (the remembered one, otherwise
    the standard folder). Returns a note line. Raises DocuSealError / SharePointError / InterviewError."""
    db = get_db()
    m = db.execute("SELECT * FROM members WHERE id = ?", (r["member_id"],)).fetchone()
    if m is None:
        return ""
    known = db.execute("SELECT rel FROM member_folders WHERE member_id = ?", (r["member_id"],)).fetchone()
    rel = known["rel"] if known else folder_rel(m, c)
    docs = docuseal.completed_documents(c, r["submission_id"])
    extra = docuseal.attachment_files(c, r["submission_id"], c.docuseal_attachment_fields)
    if extra:  # e.g. the EMT PILOT transcript: added to the end of the signed form
        docs = [(docs[0][0], _append_pdfs(docs[0][1], [b for _, b in extra]))] + docs[1:]
    base = "_".join(p for p in (ivw._clean(r["template_name"]), ivw._clean(m["last_name"]), ivw._clean(m["first_name"]),
                                r["completed_at"]) if p)
    links, names = [], []
    for n, (_, data) in enumerate(docs, 1):
        fname = base + (f"_{n}" if len(docs) > 1 else "") + ".pdf"
        used, link = sharepoint.upload(c, rel, fname, data)
        names.append(used)
        links.append(link)
    db.execute("INSERT OR IGNORE INTO member_folders (member_id, rel) VALUES (?, ?)", (r["member_id"], rel))
    db.execute("UPDATE docuseal_forms SET saved = ? WHERE id = ?", (f"{rel}/{names[0]}", r["id"]))
    db.commit()
    if has_folder_link(m["notes"]):
        return ""  # the folder link already gives access to the signed form
    return f"{c.docuseal_label}: signed {r['template_name']} saved to SharePoint: " + (links[0] or f"{rel}/{names[0]}")


def forms_view(rows, c):
    """Rows for the 'forms' list under Notes: name, a dot per signer (open circle = e-mail sent, orange = opened,
    green = completed; a faint open circle = not sent yet) or, once everything is signed AND saved to SharePoint, a single green dot. Only the latest send of each form is listed."""
    saving = bool(c.docuseal_save_to_sharepoint and sharepoint.is_configured(c))
    out = []
    latest = {}
    for f in rows:  # one line per form: the most recent time it was sent
        latest[f["template_name"]] = f
    for f in latest.values():
        try:
            signers = json.loads(f["signers"] or "[]")
        except ValueError:
            signers = []
        if not signers:  # forms sent before signers were tracked: one dot for the member
            signers = [{"role": "Member", "status": "completed" if f["status"] == "completed" else "sent"}]
        if f["status"] == "completed":
            signers = [dict(s, status="completed") for s in signers]
        words = {"completed": "completed", "opened": "opened", "sent": "e-mail sent", "awaiting": "not sent yet",
                 "declined": "declined"}
        dots = [{"cls": {"completed": "done", "opened": "opened", "sent": "sent", "awaiting": "wait",
                         "declined": "bad"}.get(s["status"], "sent"),
                 "title": f"{s['role']}: {words.get(s['status'], s['status'])}".strip(": ")} for s in signers]
        if f["status"] == "completed" and f["saved"] and saving:  # everything signed and filed: one green dot
            dots = [{"cls": "done", "title": "Signed and saved to SharePoint"}]
        out.append({"name": f["template_name"], "status": f["status"], "sent_at": f["sent_at"],
                    "completed_at": f["completed_at"], "saved": f["saved"], "dots": dots})
    return out


def refresh_forms(member_id, force=False):
    """Ask DocuSeal about this member's forms that are still waiting; note completed ones in Notes and (if
    docuseal_save_to_sharepoint) save the signed PDF in the member's SharePoint folder. At most once a minute per
    form unless forced. Never raises: a failure is logged and the page still loads."""
    c = cfg()
    if not docuseal.is_configured(c):
        return
    db = get_db()
    now = time.time()
    fresh = set()
    rows = db.execute("SELECT * FROM docuseal_forms WHERE member_id = ? AND status = 'pending'", (member_id,)).fetchall()
    for r in rows:
        if not force and now - r["checked_at"] < 60:
            continue
        db.execute("UPDATE docuseal_forms SET checked_at = ? WHERE id = ?", (now, r["id"]))
        db.commit()
        try:
            state, done, signers = docuseal.submission_status(c, r["submission_id"])
        except docuseal.DocuSealError as exc:
            app.logger.warning("DocuSeal status check failed for member %s: %s", member_id, exc)
            return
        if signers:
            try:  # keep the order the form was sent in (the member first, then the next signer)
                order = [x["role"] for x in json.loads(r["signers"] or "[]")]
            except (ValueError, TypeError, KeyError):
                order = []
            if order:
                signers.sort(key=lambda x: order.index(x["role"]) if x["role"] in order else len(order))
            db.execute("UPDATE docuseal_forms SET signers = ? WHERE id = ?", (json.dumps(signers), r["id"]))
            db.commit()
        if state == "pending":
            continue
        day = _local_date(done, c) if state == "completed" else ""
        db.execute("UPDATE docuseal_forms SET status = ?, completed_at = ? WHERE id = ?", (state, day, r["id"]))
        db.commit()
        if state == "completed":
            _add_note(member_id, f"{c.docuseal_label}: {r['template_name']} completed {day}")
            fresh.add(r["id"])
    if not (c.docuseal_save_to_sharepoint and sharepoint.is_configured(c)):
        return
    for r in db.execute("SELECT * FROM docuseal_forms WHERE member_id = ? AND status = 'completed' AND saved = ''",
                        (member_id,)).fetchall():
        if not (force or r["id"] in fresh or now - r["checked_at"] >= 60):
            continue
        db.execute("UPDATE docuseal_forms SET checked_at = ? WHERE id = ?", (now, r["id"]))
        db.commit()
        try:
            line = save_signed_form(r, c)
        except (docuseal.DocuSealError, sharepoint.SharePointError, ivw.InterviewError) as exc:
            app.logger.warning("saving signed form %s for member %s failed: %s", r["template_name"], member_id, exc)
            continue
        if line:
            _add_note(member_id, line)


@app.route("/api/forms/register", methods=["POST"])
def api_register_form():
    """Called by another CFD app (the training/EMT PILOT page) right after it creates a DocuSeal submission, so the
    form shows up under the member's Notes and is saved to SharePoint when everyone has signed. Needs
    'Authorization: Bearer <ROSTER_API_TOKEN>'. Body: {"email", "submission_id", "form", "signers": [roles in order]}.
    The member is found by e-mail address; if there is no match nothing is added (answer 404)."""
    token = os.environ.get("ROSTER_API_TOKEN", "").strip()
    sent = request.headers.get("Authorization", "")
    if not token or not secrets.compare_digest(sent, "Bearer " + token):
        return {"error": "unauthorized"}, 401
    d = request.get_json(silent=True) or {}
    email = str(d.get("email") or "").strip().lower()
    form = str(d.get("form") or "").strip()[:100]
    try:
        sub_id = int(d.get("submission_id"))
    except (TypeError, ValueError):
        return {"error": "submission_id is required"}, 400
    if not email or not form:
        return {"error": "email and form are required"}, 400
    db = get_db()
    m = db.execute("SELECT id FROM members WHERE lower(trim(email)) = ? ORDER BY active DESC, id LIMIT 1", (email,)).fetchone()
    if m is None:
        return {"matched": False}, 404
    if db.execute("SELECT 1 FROM docuseal_forms WHERE submission_id = ?", (sub_id,)).fetchone():
        return {"matched": True, "duplicate": True}
    roles = [str(x).strip()[:60] for x in (d.get("signers") or []) if str(x).strip()][:10]
    signers = [{"role": r, "status": "sent" if i == 0 else "awaiting"} for i, r in enumerate(roles)]
    c = cfg()
    today = settings.now_local(c.timezone).date().isoformat()
    db.execute("INSERT INTO docuseal_forms (member_id, template_name, submission_id, sent_at, signers) VALUES (?, ?, ?, ?, ?)",
               (m["id"], form, sub_id, today, json.dumps(signers)))
    db.commit()
    _add_note(m["id"], f"{c.docuseal_label}: {form} started {today}")
    return {"matched": True}


@app.route("/members/<int:member_id>/refresh-forms", methods=["POST"])
@login_required
def member_refresh_forms(member_id):
    if get_db().execute("SELECT 1 FROM members WHERE id = ?", (member_id,)).fetchone() is None:
        abort(404)
    refresh_forms(member_id, force=True)
    flash(f"{cfg().docuseal_label} form status refreshed.", "ok")
    return redirect(url_for("member_edit", member_id=member_id))


@app.route("/members/<int:member_id>/forms/choices")
@edit_required
def member_forms_choices(member_id):
    row = get_db().execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    c = cfg()
    if row is None or not docuseal.is_configured(c):
        return {"error": "DocuSeal is not set up."}, 400
    sent = {r["template_name"]: r for r in get_db().execute(
        "SELECT * FROM docuseal_forms WHERE member_id = ? ORDER BY id", (member_id,))}
    templates = docuseal.list_templates(c)
    for t in templates:
        r = sent.get(t["name"])
        t["history"] = ("" if r is None else f"signed {r['completed_at']}" if r["status"] == "completed"
                        else f"already sent {r['sent_at']}, waiting" if r["status"] == "pending" else f"{r['status']}")
    return {"templates": templates, "name": " ".join(p for p in (row["first_name"], row["last_name"]) if p),
            "email": row["email"] or "", "label": c.docuseal_label}


@app.route("/members/<int:member_id>/send-forms", methods=["POST"])
@edit_required
def member_send_forms(member_id):
    row = get_db().execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    if row is None:
        abort(404)
    c = cfg()
    back = redirect(url_for("member_edit", member_id=member_id))
    if not docuseal.is_configured(c):
        flash("DocuSeal is not set up (docuseal_url, docuseal_templates and DOCUSEAL_API_KEY).", "error")
        return back
    email = (row["email"] or "").strip()
    if not email:
        flash("This member has no saved e-mail address. Add one, click Save, then send the forms.", "error")
        return back
    name = " ".join(p for p in (row["first_name"], row["last_name"]) if p)
    only = None
    if request.form.get("chosen"):  # the Send Forms window: only the ticked forms
        only = set(request.form.getlist("template"))
        if not only:
            flash("No forms were selected, so nothing was sent.", "error")
            return back
    results = docuseal.send_forms(c, name, email, dict(row), only)
    sent = [r[0] for r in results if r[1]]
    today = settings.now_local(c.timezone).date().isoformat()
    for label, ok, text, sub_id, signers in results:
        if ok and sub_id:
            get_db().execute("INSERT INTO docuseal_forms (member_id, template_name, submission_id, sent_at, signers) "
                             "VALUES (?, ?, ?, ?, ?)", (member_id, label, sub_id, today, json.dumps(signers)))
            get_db().commit()
        if ok:
            flash(f"{c.docuseal_label}: {label} sent to {email}" + (text[4:] if text.startswith("sent (") else "") + ".", "ok")
        else:
            app.logger.warning("DocuSeal send failed (%s): %s", label, text)
            flash(f"{c.docuseal_label}: {label} was NOT sent. {text}", "error")
    if sent:
        line = f"{c.docuseal_label} forms sent {today}: {', '.join(sent)}"
        notes = ((row["notes"] or "").rstrip() + "\n" + line).strip()
        if len(notes) <= FIELD_MAX["notes"]:
            get_db().execute("UPDATE members SET notes = ? WHERE id = ?", (notes, member_id))
            get_db().commit()
        else:
            flash("The forms were sent, but the note was not added to Notes (Notes would be too long).", "error")
        set_folder_link(member_id)  # the Interview Form link becomes a link to the whole member folder
    return back


@app.route("/members/<int:member_id>/delete", methods=["POST"])
@admin_required
def member_delete(member_id):
    get_db().execute("DELETE FROM docuseal_forms WHERE member_id = ?", (member_id,))
    cur = get_db().execute("DELETE FROM members WHERE id = ?", (member_id,))
    get_db().commit()
    if cur.rowcount:
        flash("Member deleted.", "ok")
    return redirect(url_for("members"))


# --------------------------------------------------------------------------
# roster report
# --------------------------------------------------------------------------
@app.template_filter("group_name")
def group_name(status):
    """'03-In-Active Life Members' -> 'In-Active Life Members' (the number only sorts the groups)."""
    return re.sub(r"^\d+\s*-\s*", "", status or "").strip() or "Other"


def render_roster(inline):
    rows = get_db().execute(
        "SELECT * FROM members WHERE active = 1 "
        "ORDER BY status, last_name COLLATE NOCASE, first_name COLLATE NOCASE"
    ).fetchall()
    groups = [(status, list(items)) for status, items in groupby(rows, key=lambda r: r["status"])]
    today = settings.now_local(cfg().timezone).date()
    css = logo = None
    if inline:  # self-contained page for PDF / saved HTML
        css = (BASE_DIR / "static" / "roster.css").read_text()
        data, mime = settings.logo(settings.get_config(CONFIG_PATH))
        logo = f"data:{mime};base64," + base64.b64encode(data).decode()
    return render_template("roster.html", groups=groups, total=len(rows), inline=inline, css=css,
                           logo=logo, date_str=f"{today.month}/{today.day}/{today.year}")


@app.route("/roster.pdf")
@login_required
def roster_pdf():
    from weasyprint import HTML  # imported lazily so the rest works without it

    pdf = HTML(string=render_roster(inline=True), base_url=str(BASE_DIR)).write_pdf()
    name = f"CFD_Membership_Roster_{settings.now_local(cfg().timezone):%Y%m%d}.pdf"
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"'})


# --------------------------------------------------------------------------
# Mobile Info export (mi.json) - replaces MobileInfo.xlsx + CreateKBMemberForm.ps1
# --------------------------------------------------------------------------
def contact_name(first, last):
    """Access 'Contact Name': First + ' ' + Last (either part may be missing)."""
    return " ".join(p for p in ((first or "").strip(), (last or "").strip()) if p)


def mobile_info_json(db):
    rows = db.execute("SELECT * FROM members WHERE active = 1").fetchall()
    rows = sorted(rows, key=lambda r: (contact_name(r["first_name"], r["last_name"]).lower(), r["id"]))
    records = [{
        "name": contact_name(r["first_name"], r["last_name"]),
        "id": r["member_id"] or "",
        "phone": r["mobile_phone"] or "",
        "email": r["email"] or "",
        # multi-line titles keep Windows-style line breaks, as the old export did
        "title": (r["job_title"] or "").replace("\r\n", "\n").replace("\n", "\r\n"),
    } for r in rows]
    # CRLF between lines like the old PowerShell output; newlines inside values stay escaped
    return json.dumps(records, indent=4, ensure_ascii=False).replace("\n", "\r\n") + "\r\n"


@app.route("/export/mi.json")
@admin_required
def export_mi_json():
    return Response(mobile_info_json(get_db()), mimetype="application/json",
                    headers={"Content-Disposition": 'attachment; filename="mi.json"'})


# --------------------------------------------------------------------------
# command line helpers:  flask --app app <command>
# --------------------------------------------------------------------------
@app.cli.command("create-user")
@click.argument("username")
@click.option("--viewer", is_flag=True, help="View-only account (cannot add/edit/delete).")
@click.option("--admin", is_flag=True, help="Administrator (can also manage users).")
@click.password_option()
def create_user(username, viewer, admin, password):
    """Create a login."""
    if viewer and admin:
        raise click.ClickException("Choose either --viewer or --admin.")
    conn = _connect()
    try:
        conn.execute("INSERT INTO users (username, password_hash, can_edit, is_admin) VALUES (?, ?, ?, ?)",
                     (username, generate_password_hash(password), 0 if viewer else 1, 1 if admin else 0))
        conn.commit()
    except sqlite3.IntegrityError:
        raise click.ClickException(f"User '{username}' already exists (use set-password).")
    finally:
        conn.close()
    click.echo(f"Created {'administrator' if admin else 'view-only' if viewer else 'editor'} user '{username}'.")


@app.cli.command("set-password")
@click.argument("username")
@click.password_option()
def set_password(username, password):
    """Change a user's password."""
    conn = _connect()
    cur = conn.execute("UPDATE users SET password_hash = ? WHERE username = ?",
                       (generate_password_hash(password), username))
    conn.commit()
    conn.close()
    if not cur.rowcount:
        raise click.ClickException(f"No such user '{username}'.")
    click.echo("Password updated.")


@app.cli.command("list-users")
def list_users():
    """List logins."""
    conn = _connect()
    for r in conn.execute("SELECT username, can_edit, is_admin FROM users ORDER BY username"):
        click.echo(f"{r['username']}\t{role_of(r)}")
    conn.close()


@app.cli.command("delete-user")
@click.argument("username")
def delete_user(username):
    """Remove a login."""
    conn = _connect()
    cur = conn.execute("DELETE FROM users WHERE username = ?", (username,))
    conn.commit()
    conn.close()
    click.echo("Deleted." if cur.rowcount else "No such user.")


ACCESS_COLUMNS = {
    "Unique_ID": "id", "Last Name": "last_name", "First Name": "first_name",
    "Emergency Contact": "emergency_contact", "ID #": "member_id", "Address": "address",
    "City": "city", "State": "state", "ZIP/Postal Code": "zip", "Fire Station": "fire_station",
    "Job Title": "job_title", "Home Phone": "home_phone", "Mobile Phone": "mobile_phone",
    "E-mail Address": "email", "Membership Status": "status", "Notes": "notes", "Active": "active",
}
STATE_FIXES = {"new york": "NY"}


@app.cli.command("import-csv")
@click.argument("csv_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--replace", is_flag=True, help="Delete existing members first.")
def import_csv(csv_path, replace):
    """Load the Access Contacts table exported as CSV (header row required)."""
    canonical = {s.lower(): s for s in cfg().groups}
    conn = _connect()
    try:
        if conn.execute("SELECT 1 FROM members LIMIT 1").fetchone():
            if not replace:
                raise click.ClickException("members table is not empty; use --replace to overwrite.")
            conn.execute("DELETE FROM members")
        count = 0
        with open(csv_path, newline="", encoding="utf-8-sig") as f:
            for raw in csv.DictReader(f):
                rec = {new: (raw.get(old) or "").replace("\r\n", "\n").strip()
                       for old, new in ACCESS_COLUMNS.items()}
                rec["state"] = STATE_FIXES.get(rec["state"].lower(), rec["state"])
                rec["home_phone"] = format_phone(rec["home_phone"])
                rec["mobile_phone"] = format_phone(rec["mobile_phone"])
                rec["status"] = canonical.get(rec["status"].lower(), rec["status"])
                rec["active"] = 1 if rec["active"].lower() in ("1", "-1", "true", "yes", "y") else 0
                rec["id"] = int(rec["id"]) if rec["id"].isdigit() else None
                cols = list(rec)
                conn.execute(
                    f"INSERT INTO members ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    [rec[c] for c in cols])
                count += 1
        conn.commit()
    finally:
        conn.close()
    click.echo(f"Imported {count} members.")


@app.cli.command("export-mi")
@click.argument("out", type=click.Path(dir_okay=False))
def export_mi(out):
    """Write mi.json to OUT (e.g. a mounted share)."""
    target = out
    conn = _connect()
    try:
        data = mobile_info_json(conn)
    finally:
        conn.close()
    with open(target, "wb") as f:
        f.write(data.encode("utf-8"))
    click.echo(f"Wrote {target}")


if __name__ == "__main__":
    app.run(debug=False, port=int(os.environ.get("PORT", 8000)))
