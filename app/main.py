import hmac
import logging
import os
import platform
import re
import secrets
import socket
import sys
import threading
import time
from datetime import date, timedelta
from urllib.parse import urlparse

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_wtf.csrf import CSRFError, CSRFProtect
from sqlalchemy import text
from sqlalchemy.orm import joinedload, selectinload

from ._version import __version__
from .email_utils import EmailError, send_email
from .models import (
    CATEGORIES,
    FREQUENCY_TYPES,
    EmailSettings,
    Equipment,
    EquipmentGroup,
    MaintenanceTask,
    TaskLog,
    db,
    fmt_count,
)
from .scheduler import (
    compute_next_due,
    init_scheduler,
    reschedule,
    send_reminder_for_task,
)
from .tz import local_today, to_local, tz_details, utc_now

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("maintenance_scheduler")

START_TIME = utc_now()
csrf = CSRFProtect()

# Fields that are allowed to be edited via double-click. Anything not listed
# here (target, active, id, etc.) is only editable from the full edit pages.
TASK_EDITABLE_FIELDS = {
    "title",
    "description",
    "next_due_date",
    "reminder_days_before",
    "frequency_type",
    "frequency_interval",
    "notify_email",
}
EQUIPMENT_EDITABLE_FIELDS = {"name", "category", "location", "notes", "group_id"}
GROUP_EDITABLE_FIELDS = {"name", "category", "description"}

# Secret keys that ship in docs/compose files and must never be trusted.
_PLACEHOLDER_KEYS = {
    "",
    "dev-secret-change-me",
    "please-change-this-secret-key",
    "change-me",
}

# Indexes for databases created before they were declared on the models
# (create_all() never adds indexes to existing tables).
_INDEXES = [
    ("ix_maintenance_task_next_due_date", "maintenance_task", "next_due_date"),
    ("ix_maintenance_task_equipment_id", "maintenance_task", "equipment_id"),
    ("ix_maintenance_task_group_id", "maintenance_task", "group_id"),
    ("ix_task_log_task_id", "task_log", "task_id"),
    ("ix_equipment_group_id", "equipment", "group_id"),
]

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")

# Length limits (SQLite doesn't enforce String(n)).
MAX_NAME = 120
MAX_TITLE = 150
MAX_TEXT = 5000


# ---------------- Helpers ----------------
def _norm(value):
    """None and '' are the same thing for change detection."""
    return "" if value is None else value


def _clamp_int(raw, default, lo, hi):
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _valid_email(value):
    return len(value) <= 255 and bool(EMAIL_RE.match(value))


def _json_value(payload):
    """The 'value' from an update-field request as a stripped string. A JSON
    null (or missing key) becomes '' instead of the text 'None'."""
    value = payload.get("value")
    return "" if value is None else str(value).strip()


def _bad_request(message):
    return jsonify({"ok": False, "error": message}), 400


def _json_payload():
    """The request's JSON body, or {} if it isn't an object."""
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _parse_due(value):
    d = date.fromisoformat(value)
    if not 2000 <= d.year <= 2200:
        raise ValueError("year out of range")
    return d


def _load_secret_key(data_dir):
    """Use SECRET_KEY if it's a real value; otherwise generate a random key
    once and keep it in the data volume so sessions/CSRF survive restarts."""
    key = os.environ.get("SECRET_KEY", "").strip()
    if key not in _PLACEHOLDER_KEYS:
        return key

    path = os.path.join(data_dir, "secret_key")
    try:
        with open(path) as fh:
            stored = fh.read().strip()
        if stored:
            return stored
    except OSError:
        pass

    key = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(key)
        log.warning("SECRET_KEY not set; generated one and saved it to %s", path)
    except OSError:
        log.warning(
            "SECRET_KEY not set and %s isn't writable; using a temporary key "
            "(sessions reset on restart).",
            path,
        )
    return key


def create_app():
    app = Flask(__name__)

    db_path = os.path.abspath(os.environ.get("DATABASE_PATH", "/data/maintenance.db"))
    data_dir = os.path.dirname(db_path)
    os.makedirs(data_dir, exist_ok=True)

    app.config.update(
        SECRET_KEY=_load_secret_key(data_dir),
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{db_path}",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        DATABASE_PATH=db_path,
        MAX_CONTENT_LENGTH=256 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        # Lifetime of a "remember me" login; otherwise the login ends when
        # the browser is closed.
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        SESSION_COOKIE_SAMESITE="Lax",
        # Set SESSION_COOKIE_SECURE=1 when serving over HTTPS.
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
        # Token lives as long as the session instead of expiring after 1h.
        WTF_CSRF_TIME_LIMIT=None,
    )

    db.init_app(app)
    csrf.init_app(app)

    with app.app_context():
        db.create_all()
        cols = [r[1] for r in db.session.execute(text("PRAGMA table_info(maintenance_task)"))]
        if "anchor_day" not in cols:
            db.session.execute(text("ALTER TABLE maintenance_task ADD COLUMN anchor_day INTEGER"))
        
        for name, table, column in _INDEXES:
            db.session.execute(
                text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})")
            )
        db.session.commit()
        EmailSettings.get()  # ensure a settings row exists

    register_auth(app)
    register_routes(app)

    init_scheduler(app)

    log.info("Starting maintenance-scheduler v%s", __version__)

    return app


# ---------------- Login ----------------
LOGIN_MAX_FAILS = 5  # failed attempts allowed per window...
LOGIN_WINDOW_SECONDS = 300  # ...within this many seconds, else locked out
_login_failures = {}  # ip -> {"n": count, "t": window start, "until": lock end}
_login_lock = threading.Lock()


def _client_ip():
    # Behind a reverse proxy this is the proxy's address, so the lockout then
    # applies to everyone at once. Fine for a small self-hosted app.
    return request.remote_addr or "unknown"


def _lock_seconds_left(ip):
    with _login_lock:
        rec = _login_failures.get(ip)
        if not rec:
            return 0
        left = rec["until"] - time.time()
        if left > 0:
            return int(left) + 1
        if rec["until"]:  # lock expired
            del _login_failures[ip]
        return 0


def _record_failure(ip):
    now = time.time()
    with _login_lock:
        rec = _login_failures.get(ip)
        if not rec or now - rec["t"] > LOGIN_WINDOW_SECONDS:
            rec = _login_failures[ip] = {"n": 0, "t": now, "until": 0}
        rec["n"] += 1
        if rec["n"] >= LOGIN_MAX_FAILS:
            rec["until"] = now + LOGIN_WINDOW_SECONDS
            rec["n"] = 0
        if len(_login_failures) > 1000:  # keep the table small
            for key in [
                k
                for k, r in _login_failures.items()
                if now - r["t"] > LOGIN_WINDOW_SECONDS
            ]:
                del _login_failures[key]


def _clear_failures(ip):
    with _login_lock:
        _login_failures.pop(ip, None)


def _safe_next(target):
    """Only follow same-site relative paths after login (no open redirect)."""
    default = url_for("dashboard")
    if not target or not target.startswith("/") or target.startswith("//"):
        return default
    if "\\" in target or urlparse(target).netloc or urlparse(target).scheme:
        return default
    if urlparse(target).path in ("/login", "/logout"):
        return default
    return target


def register_auth(app):
    user = os.environ.get("BASIC_AUTH_USER", "").strip()
    pw = os.environ.get("BASIC_AUTH_PASS", "").strip()
    if not user or not pw:
        log.warning(
            "Login is DISABLED. Anyone who can reach this app can read and "
            "change everything, including SMTP settings. Only run it this way on "
            "a trusted network."
        )
        return  # auth disabled

    user_b, pw_b = user.encode(), pw.encode()
    # Stored in the session; changing the username/password (or SECRET_KEY)
    # invalidates every existing login.
    fingerprint = hmac.new(
        app.config["SECRET_KEY"].encode(), user_b + b"\0" + pw_b, "sha256"
    ).hexdigest()

    def logged_in():
        return hmac.compare_digest(str(session.get("auth_fp", "")), fingerprint)

    @app.before_request
    def require_login():
        # /healthz is the Docker liveness probe; static serves the login page.
        if request.endpoint in ("static", "login", "healthz") or logged_in():
            return None
        if request.is_json or request.path.endswith(("/data", "/update-field")):
            return jsonify({"ok": False, "error": "Please sign in again."}), 401
        nxt = request.full_path.rstrip("?") if request.method == "GET" else None
        return redirect(url_for("login", next=nxt))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if logged_in():
            return redirect(_safe_next(request.args.get("next")))

        error, status = None, 200
        if request.method == "POST":
            ip = _client_ip()
            wait = _lock_seconds_left(ip)
            if wait:
                minutes = -(-wait // 60)
                error = (
                    "Too many failed attempts. Try again in "
                    f"{minutes} minute{'s' if minutes != 1 else ''}."
                )
                status = 429
            else:
                # Check both fields (no short-circuit) so timing doesn't reveal
                # which one was wrong.
                ok = hmac.compare_digest(
                    request.form.get("username", "").encode(), user_b
                ) & hmac.compare_digest(request.form.get("password", "").encode(), pw_b)
                if ok:
                    _clear_failures(ip)
                    session.clear()  # fresh session on login
                    session["auth_fp"] = fingerprint
                    session.permanent = "remember" in request.form
                    return redirect(_safe_next(request.form.get("next")))
                _record_failure(ip)
                log.warning("Failed login attempt from %s", ip)
                time.sleep(0.5)
                error, status = "Incorrect username or password.", 401

        nxt = request.form.get("next") or request.args.get("next") or ""
        return render_template(
            "login.html", error=error, next=_safe_next(nxt) if nxt else ""
        ), status

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        flash("You have been signed out.", "success")
        return redirect(url_for("login"))


def _auth_enabled():
    return bool(
        os.environ.get("BASIC_AUTH_USER", "").strip()
        and os.environ.get("BASIC_AUTH_PASS", "").strip()
    )


def _server_info(app):
    """Read-only details about the running server, for the Settings page.
    Host-identifying details are hidden unless basic auth is on."""
    uptime = utc_now() - START_TIME
    days, rem = divmod(int(uptime.total_seconds()), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    uptime_text = f"{days}d {hours}h {minutes}m" if days else f"{hours}h {minutes}m"
    auth = _auth_enabled()
    hidden = "hidden (enable basic auth to show)"
    return {
        "hostname": socket.gethostname() if auth else hidden,
        "version": __version__,
        "platform": platform.platform() if auth else hidden,
        "python": sys.version.split()[0] if auth else hidden,
        "database_path": app.config.get("DATABASE_PATH", "") if auth else hidden,
        "started": to_local(START_TIME),
        "uptime": uptime_text,
        "auth_enabled": auth,
    }


# ---------------- Form parsing / validation ----------------
def _parse_target(form):
    """Parses the combined 'target' field ('equipment:5' or 'group:2') into
    (equipment_id, group_id). Returns (None, None) if missing or unknown."""
    kind, _, raw_id = form.get("target", "").partition(":")
    if not raw_id.isdecimal() or len(raw_id) > 18:
        return None, None
    rid = int(raw_id)
    if kind == "group" and db.session.get(EquipmentGroup, rid):
        return None, rid
    if kind == "equipment" and db.session.get(Equipment, rid):
        return rid, None
    return None, None


def parse_task_form(form):
    """Returns (data, error). Exactly one of them is None."""
    equipment_id, group_id = _parse_target(form)
    if not equipment_id and not group_id:
        return None, "Choose what this task applies to."

    title = form.get("title", "").strip()
    if not title:
        return None, "Task title is required."
    if len(title) > MAX_TITLE:
        return None, f"Task title must be {MAX_TITLE} characters or fewer."

    frequency_type = form.get("frequency_type", "once")
    if frequency_type not in FREQUENCY_TYPES:
        return None, "Invalid repeat setting."

    try:
        due = _parse_due(form.get("next_due_date", ""))
    except ValueError:
        return None, "Enter a valid due date."

    notify_email = form.get("notify_email", "").strip() or None
    if notify_email and not _valid_email(notify_email):
        return None, "Notify email doesn't look like a valid address."

    return {
        "equipment_id": equipment_id,
        "group_id": group_id,
        "title": title,
        "description": form.get("description", "").strip()[:MAX_TEXT],
        "frequency_type": frequency_type,
        "frequency_interval": _clamp_int(form.get("frequency_interval"), 1, 1, 1000),
        "next_due_date": due,
        "reminder_days_before": _clamp_int(
            form.get("reminder_days_before"), 3, 0, 3650
        ),
        "notify_email": notify_email,
    }, None


def parse_equipment_form(form):
    name = form.get("name", "").strip()
    if not name:
        return None, "Name can't be empty."
    if len(name) > MAX_NAME:
        return None, f"Name must be {MAX_NAME} characters or fewer."
    category = form.get("category", "Other")
    if category not in CATEGORIES:
        return None, "Invalid category."
    raw_gid = form.get("group_id", "").strip()
    group_id = None
    if raw_gid:
        if (
            not raw_gid.isdecimal()
            or len(raw_gid) > 18
            or db.session.get(EquipmentGroup, int(raw_gid)) is None
        ):
            return None, "That group no longer exists."
        group_id = int(raw_gid)
    return {
        "name": name,
        "category": category,
        "location": form.get("location", "").strip()[:MAX_NAME],
        "notes": form.get("notes", "").strip()[:MAX_TEXT],
        "group_id": group_id,
    }, None


def parse_group_form(form):
    name = form.get("name", "").strip()
    if not name:
        return None, "Group name can't be empty."
    if len(name) > MAX_NAME:
        return None, f"Group name must be {MAX_NAME} characters or fewer."
    category = form.get("category", "").strip() or None
    if category and category not in CATEGORIES:
        return None, "Invalid category."
    return {
        "name": name,
        "category": category,
        "description": form.get("description", "").strip()[:MAX_TEXT],
    }, None


def register_routes(app):
    @app.context_processor
    def inject_globals():
        return {
            "CATEGORIES": CATEGORIES,
            "FREQUENCY_TYPES": FREQUENCY_TYPES,
            "APP_VERSION": __version__,
            "auth_enabled": _auth_enabled(),
        }

    @app.template_filter("fmt_count")
    def fmt_count_filter(n, singular):
        return fmt_count(n, singular)

    @app.template_filter("localtime")
    def localtime_filter(dt, fmt="%b %d, %Y %H:%M"):
        return to_local(dt, fmt)

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        # Inline scripts still exist in the templates, so script-src is left
        # alone; these directives block framing, plugins, and form hijacking.
        resp.headers.setdefault(
            "Content-Security-Policy",
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; "
            "object-src 'none'",
        )
        if resp.mimetype == "application/json" or request.endpoint == "login":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(CSRFError)
    def handle_csrf_error(_exc):
        if request.is_json or request.path.endswith("/update-field"):
            return _bad_request("Your session expired. Reload the page and try again.")
        flash(
            "Your session expired or the form was invalid. Please try again.", "warning"
        )
        return redirect(url_for("dashboard"))

    @app.route("/healthz")
    def healthz():
        db.session.execute(text("SELECT 1"))
        return jsonify({"status": "ok"})

    # ---------------- Dashboard ----------------
    @app.route("/")
    def dashboard():
        status_filter = request.args.get("status", "")
        category_filter = request.args.get("category", "")

        # One query (with related rows eager-loaded) serves both the table
        # and the stat counters.
        all_tasks = (
            MaintenanceTask.query.options(
                joinedload(MaintenanceTask.equipment),
                joinedload(MaintenanceTask.group).selectinload(
                    EquipmentGroup.equipment
                ),
            )
            .order_by(MaintenanceTask.next_due_date.asc())
            .all()
        )

        # Category first, so the counters match the category being viewed.
        if category_filter:
            all_tasks = [t for t in all_tasks if t.target_category == category_filter]

        counts = {"overdue": 0, "due_soon": 0, "scheduled": 0, "completed": 0}
        for t in all_tasks:
            counts[t.status] += 1

        if status_filter:
            tasks = [t for t in all_tasks if t.status == status_filter]
        else:
            # Default view hides completed tasks; pick "Completed" to see them.
            tasks = [t for t in all_tasks if t.status != "completed"]
            
        return render_template(
            "index.html",
            tasks=tasks,
            counts=counts,
            status_filter=status_filter,
            category_filter=category_filter,
        )

    # ---------------- Equipment ----------------
    @app.route("/equipment")
    def equipment_list():
        groups = (
            EquipmentGroup.query.options(
                selectinload(EquipmentGroup.equipment).selectinload(Equipment.tasks)
            )
            .order_by(EquipmentGroup.name)
            .all()
        )
        ungrouped = (
            Equipment.query.filter_by(group_id=None)
            .options(selectinload(Equipment.tasks))
            .order_by(Equipment.name)
            .all()
        )
        group_options = [{"value": str(g.id), "label": g.name} for g in groups]
        return render_template(
            "equipment.html",
            groups=groups,
            ungrouped=ungrouped,
            group_options=group_options,
        )

    @app.route("/equipment/new", methods=["GET", "POST"])
    def equipment_new():
        groups = EquipmentGroup.query.order_by(EquipmentGroup.name).all()
        if request.method == "POST":
            data, error = parse_equipment_form(request.form)
            if error:
                flash(error, "danger")
                return render_template(
                    "equipment_form.html", item=None, groups=groups
                ), 400
            eq = Equipment(**data)
            db.session.add(eq)
            db.session.commit()
            flash(f"Added equipment '{eq.name}'.", "success")
            return redirect(url_for("equipment_list"))
        return render_template("equipment_form.html", item=None, groups=groups)

    @app.route("/equipment/<int:eq_id>/edit", methods=["GET", "POST"])
    def equipment_edit(eq_id):
        eq = db.get_or_404(Equipment, eq_id)
        groups = EquipmentGroup.query.order_by(EquipmentGroup.name).all()
        if request.method == "POST":
            data, error = parse_equipment_form(request.form)
            if error:
                flash(error, "danger")
                return render_template(
                    "equipment_form.html", item=eq, groups=groups
                ), 400
            for key, value in data.items():
                setattr(eq, key, value)
            db.session.commit()
            flash(f"Updated '{eq.name}'.", "success")
            return redirect(url_for("equipment_list"))
        return render_template("equipment_form.html", item=eq, groups=groups)

    @app.route("/equipment/<int:eq_id>/delete", methods=["POST"])
    def equipment_delete(eq_id):
        eq = db.get_or_404(Equipment, eq_id)
        name = eq.name
        db.session.delete(eq)
        db.session.commit()
        flash(f"Deleted '{name}' and its tasks.", "success")
        return redirect(url_for("equipment_list"))

    # ---------------- Equipment detail / edit modal (JSON) ----------------
    def _task_summary(task):
        return {
            "id": task.id,
            "title": task.title,
            "status": task.status,
            "next_due_date": task.next_due_date.strftime("%b %d, %Y"),
        }

    def _equipment_json(eq):
        return {
            "id": eq.id,
            "name": eq.name,
            "category": eq.category,
            "location": eq.location or "",
            "notes": eq.notes or "",
            "group_id": eq.group_id or "",
            "group_name": eq.group.name if eq.group else "",
            "tasks": [_task_summary(t) for t in eq.tasks],
        }

    @app.route("/equipment/<int:eq_id>/data")
    def equipment_data(eq_id):
        eq = db.get_or_404(Equipment, eq_id)
        return jsonify(_equipment_json(eq))

    @app.route("/equipment/<int:eq_id>/update-field", methods=["POST"])
    def equipment_update_field(eq_id):
        eq = db.get_or_404(Equipment, eq_id)
        payload = _json_payload()
        field = payload.get("field")
        value = _json_value(payload)

        if not isinstance(field, str) or field not in EQUIPMENT_EDITABLE_FIELDS:
            return _bad_request("That field can't be edited here.")

        if field == "name":
            if not value:
                return _bad_request("Name can't be empty.")
            if len(value) > MAX_NAME:
                return _bad_request(f"Name must be {MAX_NAME} characters or fewer.")
            eq.name = value
        elif field == "category":
            if value not in CATEGORIES:
                return _bad_request("Invalid category.")
            eq.category = value
        elif field == "group_id":
            if value == "":
                eq.group_id = None
            else:
                if len(value) > 18:
                    return _bad_request("That value doesn't look right.")
                try:
                    gid = int(value)
                except ValueError:
                    return _bad_request("That value doesn't look right.")
                if db.session.get(EquipmentGroup, gid) is None:
                    return _bad_request("That group no longer exists.")
                eq.group_id = gid
        elif field == "location":
            eq.location = value[:MAX_NAME]
        else:  # notes
            eq.notes = value[:MAX_TEXT]

        db.session.commit()
        return jsonify(_equipment_json(eq))

    # ---------------- Equipment Groups ----------------
    @app.route("/groups")
    def group_list():
        groups = (
            EquipmentGroup.query.options(
                selectinload(EquipmentGroup.equipment),
                selectinload(EquipmentGroup.tasks),
            )
            .order_by(EquipmentGroup.name)
            .all()
        )
        return render_template("groups.html", groups=groups)

    @app.route("/groups/new", methods=["GET", "POST"])
    def group_new():
        if request.method == "POST":
            data, error = parse_group_form(request.form)
            if error:
                flash(error, "danger")
                return render_template("group_form.html", group=None), 400
            group = EquipmentGroup(**data)
            db.session.add(group)
            db.session.commit()
            flash(f"Created group '{group.name}'.", "success")
            return redirect(url_for("group_list"))
        return render_template("group_form.html", group=None)

    @app.route("/groups/<int:group_id>/edit", methods=["GET", "POST"])
    def group_edit(group_id):
        group = db.get_or_404(EquipmentGroup, group_id)
        if request.method == "POST":
            data, error = parse_group_form(request.form)
            if error:
                flash(error, "danger")
                return render_template("group_form.html", group=group), 400
            for key, value in data.items():
                setattr(group, key, value)
            db.session.commit()
            flash(f"Updated group '{group.name}'.", "success")
            return redirect(url_for("group_list"))
        return render_template("group_form.html", group=group)

    @app.route("/groups/<int:group_id>/delete", methods=["POST"])
    def group_delete(group_id):
        group = db.get_or_404(EquipmentGroup, group_id)
        name = group.name
        # Un-group its equipment (don't delete the equipment itself);
        # tasks assigned to the group are removed via cascade.
        for eq in list(group.equipment):
            eq.group_id = None
        db.session.delete(group)
        db.session.commit()
        flash(
            f"Deleted group '{name}'. Its equipment was kept but ungrouped.", "success"
        )
        return redirect(url_for("group_list"))

    # ---------------- Group detail / edit modal (JSON) ----------------
    def _group_json(group):
        return {
            "id": group.id,
            "name": group.name,
            "category": group.category or "",
            "description": group.description or "",
            "item_count": group.item_count,
            "equipment": [
                {"id": e.id, "name": e.name, "category": e.category}
                for e in group.equipment
            ],
            "tasks": [_task_summary(t) for t in group.tasks],
        }

    @app.route("/groups/<int:group_id>/data")
    def group_data(group_id):
        group = db.get_or_404(EquipmentGroup, group_id)
        return jsonify(_group_json(group))

    @app.route("/groups/<int:group_id>/update-field", methods=["POST"])
    def group_update_field(group_id):
        group = db.get_or_404(EquipmentGroup, group_id)
        payload = _json_payload()
        field = payload.get("field")
        value = _json_value(payload)

        if not isinstance(field, str) or field not in GROUP_EDITABLE_FIELDS:
            return _bad_request("That field can't be edited here.")

        if field == "name":
            if not value:
                return _bad_request("Name can't be empty.")
            if len(value) > MAX_NAME:
                return _bad_request(f"Name must be {MAX_NAME} characters or fewer.")
            group.name = value
        elif field == "category":
            if value and value not in CATEGORIES:
                return _bad_request("Invalid category.")
            group.category = value or None
        else:  # description
            group.description = value[:MAX_TEXT]

        db.session.commit()
        return jsonify(_group_json(group))

    # ---------------- Tasks ----------------
    def _task_form_context():
        return {
            "equipment_items": Equipment.query.order_by(Equipment.name).all(),
            "groups": EquipmentGroup.query.order_by(EquipmentGroup.name).all(),
        }

    @app.route("/tasks/new", methods=["GET", "POST"])
    def task_new():
        ctx = _task_form_context()
        if not ctx["equipment_items"] and not ctx["groups"]:
            flash("Add a piece of equipment (or an equipment group) first.", "warning")
            return redirect(url_for("equipment_new"))

        if request.method == "POST":
            data, error = parse_task_form(request.form)
            if error:
                flash(error, "danger")
                return render_template("task_form.html", task=None, **ctx), 400

            task = MaintenanceTask(**data)
            db.session.add(task)
            db.session.flush()  # resolves task.group / task.equipment
            db.session.add(
                TaskLog(
                    task=task,
                    due_date=task.next_due_date,
                    event="created",
                    note=f"Task created for {task.target_name}",
                )
            )
            db.session.commit()
            flash(f"Created task '{task.title}'.", "success")
            return redirect(url_for("dashboard"))

        return render_template("task_form.html", task=None, **ctx)

    @app.route("/tasks/<int:task_id>/edit", methods=["GET", "POST"])
    def task_edit(task_id):
        task = db.get_or_404(MaintenanceTask, task_id)
        ctx = _task_form_context()

        if request.method == "POST":
            data, error = parse_task_form(request.form)
            if error:
                flash(error, "danger")
                return render_template("task_form.html", task=task, **ctx), 400

            tracked_fields = (*data.keys(), "active")
            before = {f: getattr(task, f) for f in tracked_fields}

            for key, value in data.items():
                setattr(task, key, value)
            task.active = "active" in request.form

            changed = [
                f for f in tracked_fields if _norm(before[f]) != _norm(getattr(task, f))
            ]

            if "next_due_date" in changed:
                task.anchor_day = None

            if changed:
                db.session.add(
                    TaskLog(
                        task_id=task.id,
                        due_date=task.next_due_date,
                        event="edited",
                        note=f"Changed: {', '.join(changed)}",
                    )
                )

            db.session.commit()
            flash(f"Updated task '{task.title}'.", "success")
            return redirect(url_for("dashboard"))

        return render_template("task_form.html", task=task, **ctx)

    @app.route("/tasks/<int:task_id>/delete", methods=["POST"])
    def task_delete(task_id):
        task = db.get_or_404(MaintenanceTask, task_id)
        title = task.title
        db.session.delete(task)
        db.session.commit()
        flash(f"Deleted task '{title}'.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/tasks/<int:task_id>/complete", methods=["POST"])
    def task_complete(task_id):
        task = db.get_or_404(MaintenanceTask, task_id)
        if not task.active:
            flash(f"'{task.title}' is already inactive.", "warning")
            return redirect(url_for("dashboard"))

        # The page was showing an older due date: already completed or edited.
        if request.form.get("due_date") != task.next_due_date.isoformat():
            flash("That task was already updated.", "warning")
            return redirect(url_for("dashboard"))

        old_due = task.next_due_date
        db.session.add(TaskLog(task_id=task.id, due_date=old_due, event="completed"))

        if task.is_recurring:
            task.anchor_day = task.anchor_day or old_due.day
            today = local_today()
            nxt = compute_next_due(
                old_due, task.frequency_type, task.frequency_interval, task.anchor_day
            )
            for _ in range(1000):
                if nxt > today:
                    break
                nxt = compute_next_due(
                    nxt, task.frequency_type, task.frequency_interval, task.anchor_day
                )
            task.next_due_date = nxt
            task.last_sent_for_due_date = None
        else:
            task.active = False

        db.session.commit()
        flash(f"Marked '{task.title}' complete.", "success")
        return redirect(url_for("dashboard"))

    @app.route("/tasks/<int:task_id>/send-now", methods=["POST"])
    def task_send_now(task_id):
        task = db.get_or_404(MaintenanceTask, task_id)
        if not task.active:
            flash(f"'{task.title}' is already inactive.", "warning")
            return redirect(url_for("dashboard"))
                            
        ok, info = send_reminder_for_task(task, EmailSettings.get(), manual=True)
        flash(
            f"Reminder email sent to {info}." if ok else info,
            "success" if ok else "danger",
        )
        return redirect(url_for("dashboard"))

    @app.route("/tasks/<int:task_id>/log")
    def task_log(task_id):
        task = db.get_or_404(MaintenanceTask, task_id)
        return render_template("task_log.html", task=task)

    # ---------------- Task detail / edit modal (JSON) ----------------
    def _task_json(task):
        """Serializes a task for the dashboard modal."""
        return {
            "id": task.id,
            "title": task.title,
            "description": task.description or "",
            "target_name": task.target_name,
            "target_subtitle": task.target_subtitle,
            "is_group_task": task.is_group_task,
            "next_due_date": task.next_due_date.isoformat(),
            "reminder_days_before": task.reminder_days_before,
            "frequency_type": task.frequency_type,
            "frequency_interval": task.frequency_interval or 1,
            "frequency_label": task.frequency_label,
            "notify_email": task.notify_email or "",
            "active": task.active,
            "status": task.status,
            "days_until_due": task.days_until_due,
            "email_sent_for_current_due": task.email_sent_for_current_due,
            "last_sent_at": to_local(task.last_sent_at, "%b %d, %Y")
            if task.last_sent_at
            else None,
        }

    @app.route("/tasks/<int:task_id>/data")
    def task_data(task_id):
        task = db.get_or_404(MaintenanceTask, task_id)
        return jsonify(_task_json(task))

    @app.route("/tasks/<int:task_id>/update-field", methods=["POST"])
    def task_update_field(task_id):
        """Saves a single field, for the dashboard modal's double-click-to-edit.
        Target (equipment/group) reassignment and the active toggle stay on the
        dedicated edit page - this only covers TASK_EDITABLE_FIELDS."""
        task = db.get_or_404(MaintenanceTask, task_id)
        payload = _json_payload()
        field = payload.get("field")
        value = _json_value(payload)

        if not isinstance(field, str) or field not in TASK_EDITABLE_FIELDS:
            return _bad_request("That field can't be edited here.")

        old_value = getattr(task, field)

        try:
            if field == "title":
                if not value:
                    return _bad_request("Title can't be empty.")
                if len(value) > MAX_TITLE:
                    return _bad_request(
                        f"Title must be {MAX_TITLE} characters or fewer."
                    )
                task.title = value
            elif field == "description":
                task.description = value[:MAX_TEXT]
            elif field == "next_due_date":
                task.next_due_date = _parse_due(value)
            elif field == "reminder_days_before":
                task.reminder_days_before = _clamp_int(value, 0, 0, 3650)
            elif field == "frequency_type":
                if value not in FREQUENCY_TYPES:
                    return _bad_request("Invalid repeat setting.")
                task.frequency_type = value
            elif field == "frequency_interval":
                task.frequency_interval = _clamp_int(value, 1, 1, 1000)
            elif field == "notify_email":
                if value and not _valid_email(value):
                    return _bad_request("That doesn't look like a valid email address.")
                task.notify_email = value or None
        except (ValueError, TypeError):
            return _bad_request("That value doesn't look right.")

        if _norm(getattr(task, field)) != _norm(old_value):
            if field == "next_due_date":
                task.anchor_day = None
            db.session.add(
                TaskLog(
                    task_id=task.id,
                    due_date=task.next_due_date,
                    event="edited",
                    note=f"Changed {field}",
                )
            )

        db.session.commit()
        return jsonify(_task_json(task))

    # ---------------- Settings ----------------
    @app.route("/settings", methods=["GET", "POST"])
    def settings_page():
        settings = EmailSettings.get()
        if request.method == "POST":
            form = request.form
            from_email = form.get("from_email", "").strip()
            default_to = form.get("default_to_email", "").strip()
            use_tls = "use_tls" in form
            use_ssl = "use_ssl" in form

            error = None
            if use_tls and use_ssl:
                error = "Choose either STARTTLS or SSL, not both."
            elif from_email and not _valid_email(from_email):
                error = "'From' address doesn't look like a valid email."
            elif default_to and not _valid_email(default_to):
                error = "Default recipient doesn't look like a valid email."

            new_host = form.get("smtp_host", "").strip()[:255]
            if (
                not error
                and settings.smtp_password
                and new_host != (settings.smtp_host or "")
                and not form.get("smtp_password")
                and "clear_smtp_password" not in form
            ):
                error = "Re-enter the SMTP password when changing the host."
           
            if error:
                flash(error, "danger")
                return redirect(url_for("settings_page"))

            settings.smtp_host = form.get("smtp_host", "").strip()[:255]
            settings.smtp_port = _clamp_int(form.get("smtp_port"), 587, 1, 65535)
            settings.smtp_username = form.get("smtp_username", "").strip()[:255]
            new_pw = form.get("smtp_password", "")
            if "clear_smtp_password" in form:
                settings.smtp_password = None
            elif new_pw:  # keep existing password if left blank
                settings.smtp_password = new_pw
            settings.use_tls = use_tls
            settings.use_ssl = use_ssl
            settings.from_email = from_email
            settings.default_to_email = default_to
            settings.check_interval_minutes = _clamp_int(
                form.get("check_interval_minutes"), 60, 5, 10080
            )
            db.session.commit()
            reschedule(app)
            flash("Email settings saved.", "success")
            return redirect(url_for("settings_page"))
        return render_template(
            "settings.html",
            settings=settings,
            server=_server_info(app),
            tz=tz_details(),
        )

    @app.route("/settings/test", methods=["POST"])
    def settings_test():
        settings = EmailSettings.get()
        to_addr = request.form.get("test_to", "").strip() or settings.default_to_email
        if to_addr and not _valid_email(to_addr):
            flash("That doesn't look like a valid email address.", "danger")
            return redirect(url_for("settings_page"))
        try:
            send_email(
                settings,
                to_addr,
                "Maintenance Scheduler - Test Email",
                "This is a test email from your Maintenance Scheduler app. "
                "If you received this, your SMTP settings are working.",
            )
            flash(f"Test email sent to {to_addr}.", "success")
        except EmailError as exc:
            flash(str(exc), "danger")
        return redirect(url_for("settings_page"))


app = create_app()

if __name__ == "__main__":
    # Local development only: run with `python -m app.main` from the repo root.
    # Production uses gunicorn (see Dockerfile). Never expose debug mode.
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
