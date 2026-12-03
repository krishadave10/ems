import csv
import io
import logging
import os
import secrets
import threading
import time
from flask import Flask, Response, render_template, request, redirect, url_for, session, flash, abort, jsonify
import sqlite3
from dotenv import load_dotenv
from functools import wraps
from datetime import datetime, date, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
import re

load_dotenv()

app = Flask(__name__)
IS_PRODUCTION = os.environ.get("EMS_ENV", "development").strip().lower() == "production"
secret_key = os.environ.get("EMS_SECRET_KEY", "").strip()
if IS_PRODUCTION and len(secret_key) < 32:
    raise RuntimeError(
        "Set EMS_SECRET_KEY to at least 32 characters before running EMS_ENV=production."
    )
app.secret_key = secret_key or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
)

@app.after_request
def prevent_page_cache(response):
    if request.path.startswith("/student/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

DB_NAME = os.environ.get("EMS_DB_PATH", "ems.db")

GVP_EMAIL_DOMAIN = "@gujaratvidyapith.org"

FACULTIES = [
    "Faculty of Languages and Literature",
    "Faculty of Social Science",
    "Faculty of Education",
    "Faculty of Physical Education",
    "Faculty of Science",
    "Faculty of Information, Communication and Technology",
    "Faculty of Management and Commerce",
]
ALL_DEPARTMENTS = "All Departments"
MAX_EVENT_CATEGORIES_PER_STUDENT = 3
logger = logging.getLogger(__name__)


def is_valid_gvp_email(email):
    email = (email or "").strip().lower()
    pattern = r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@gujaratvidyapith\.org$"
    return bool(re.fullmatch(pattern, email))


def is_group_activity(activity):
    return activity.startswith("Group ")


def is_registration_closed(event_date):
    event_day = datetime.strptime(event_date, "%Y-%m-%d").date()
    return date.today() >= event_day - timedelta(days=1)


def create_event_reminders():
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    conn = get_db()
    try:
        conn.execute("""
            INSERT OR IGNORE INTO notifications(user_id,title,message,kind,event_id)
            SELECT DISTINCT r.student_id,
                   'Event reminder: ' || e.title,
                   'Your registration for ' || e.title || ' is approved. The event is tomorrow, '
                       || e.event_time || ' at ' || e.venue || '.',
                   'event_reminder',
                   e.id
            FROM registrations r
            JOIN events e ON e.id=r.event_id
            WHERE r.status='Approved'
              AND e.event_date=? AND e.status!='Completed'
        """, (tomorrow,))
        conn.commit()
    finally:
        conn.close()


def run_event_reminder_scheduler():
    while True:
        try:
            create_event_reminders()
        except sqlite3.Error:
            logger.exception("Failed to create scheduled event reminders.")
        time.sleep(60)


def start_event_reminder_scheduler():
    thread = threading.Thread(
        target=run_event_reminder_scheduler,
        name="event-reminder-scheduler",
        daemon=True
    )
    thread.start()


def parse_registration_options(raw_options):
    options = []
    seen = set()
    for option in raw_options.splitlines():
        option = option.strip()
        normalized = option.casefold()
        if not option or normalized in seen:
            continue
        if len(option) > 100:
            return None
        seen.add(normalized)
        options.append(option)
    return options or None


def find_event_location_conflict(event_date, event_time, venue):
    return query_db(
        """
        SELECT id, title, event_date, event_time, venue
        FROM events
        WHERE event_date=?
          AND event_time=?
          AND LOWER(TRIM(venue))=LOWER(TRIM(?))
        LIMIT 1
        """,
        (event_date, event_time, venue),
        one=True
    )


def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def query_db(sql, params=(), one=False):
    conn = get_db()
    try:
        cur = conn.execute(sql, params)
        rows = cur.fetchall()
        return (rows[0] if rows else None) if one else rows
    finally:
        conn.close()


def execute_db(sql, params=()):
    conn = get_db()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def migrate_multiple_event_registrations(conn):
    registration_unique_sets = []
    for index in conn.execute("PRAGMA index_list(registrations)").fetchall():
        if index["unique"]:
            columns = [
                row["name"]
                for row in conn.execute(f"PRAGMA index_info('{index['name']}')").fetchall()
            ]
            registration_unique_sets.append(columns)

    members_unique_sets = []
    for index in conn.execute("PRAGMA index_list(event_registration_members)").fetchall():
        if index["unique"]:
            columns = [
                row["name"]
                for row in conn.execute(f"PRAGMA index_info('{index['name']}')").fetchall()
            ]
            members_unique_sets.append(columns)

    rebuild_registrations = ["event_id", "student_id"] in registration_unique_sets
    rebuild_members = ["event_id", "roll_number"] in members_unique_sets
    if not rebuild_registrations and not rebuild_members:
        return

    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN")
        if rebuild_registrations:
            conn.execute("""
                CREATE TABLE registrations_rebuilt (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL,
                    student_id INTEGER NOT NULL,
                    team_id INTEGER,
                    registration_mode TEXT NOT NULL DEFAULT 'Solo',
                    event_category TEXT NOT NULL DEFAULT '',
                    event_activity TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'Pending'
                        CHECK(status IN ('Pending','Approved','Rejected')),
                    registered_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
                    FOREIGN KEY(student_id) REFERENCES users(id) ON DELETE CASCADE,
                    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE SET NULL
                )
            """)
            conn.execute("""
                INSERT INTO registrations_rebuilt(
                    id,event_id,student_id,team_id,registration_mode,
                    event_category,event_activity,status,registered_at
                )
                SELECT id,event_id,student_id,team_id,registration_mode,
                       event_category,event_activity,status,registered_at
                FROM registrations
            """)
            conn.execute("DROP TABLE registrations")
            conn.execute("ALTER TABLE registrations_rebuilt RENAME TO registrations")

        if rebuild_members:
            conn.execute("""
                CREATE TABLE event_registration_members_rebuilt (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL,
                    registration_id INTEGER NOT NULL,
                    student_name TEXT NOT NULL,
                    roll_number TEXT NOT NULL,
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
                    FOREIGN KEY(registration_id) REFERENCES registrations(id) ON DELETE CASCADE,
                    UNIQUE(registration_id, roll_number)
                )
            """)
            conn.execute("""
                INSERT INTO event_registration_members_rebuilt(
                    id,event_id,registration_id,student_name,roll_number
                )
                SELECT id,event_id,registration_id,student_name,roll_number
                FROM event_registration_members
            """)
            conn.execute("DROP TABLE event_registration_members")
            conn.execute(
                "ALTER TABLE event_registration_members_rebuilt "
                "RENAME TO event_registration_members"
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def init_db():
    conn = get_db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('admin','faculty','student')),
        department TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL
    );

    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        category_id INTEGER,
        department TEXT DEFAULT '',
        event_date TEXT NOT NULL,
        event_time TEXT NOT NULL,
        venue TEXT NOT NULL,
        description TEXT DEFAULT '',
        registration_type TEXT NOT NULL CHECK(registration_type IN ('Individual','Team')),
        max_participants INTEGER DEFAULT 0,
        faculty_id INTEGER,
        coordinator_department TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'Upcoming' CHECK(status IN ('Upcoming','Ongoing','Completed')),
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(category_id) REFERENCES categories(id) ON DELETE SET NULL,
        FOREIGN KEY(faculty_id) REFERENCES users(id) ON DELETE SET NULL
    );

    CREATE TABLE IF NOT EXISTS event_registration_options (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        UNIQUE(event_id, name),
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS teams (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        team_name TEXT NOT NULL,
        captain_id INTEGER NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(event_id, team_name),
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY(captain_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS team_members (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        team_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        UNIQUE(team_id, student_id),
        FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE,
        FOREIGN KEY(student_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS registrations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        team_id INTEGER,
        registration_mode TEXT NOT NULL DEFAULT 'Solo',
        status TEXT NOT NULL DEFAULT 'Pending' CHECK(status IN ('Pending','Approved','Rejected')),
        registered_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(event_id, student_id),
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY(student_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE SET NULL
    );

    CREATE TABLE IF NOT EXISTS event_registration_members (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        registration_id INTEGER NOT NULL,
        student_name TEXT NOT NULL,
        roll_number TEXT NOT NULL,
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY(registration_id) REFERENCES registrations(id) ON DELETE CASCADE,
        UNIQUE(event_id, roll_number)
    );

    CREATE TABLE IF NOT EXISTS attendance (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'Absent' CHECK(status IN ('Present','Absent')),
        UNIQUE(event_id, student_id),
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY(student_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        student_id INTEGER,
        team_id INTEGER,
        position TEXT NOT NULL,
        remarks TEXT DEFAULT '',
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY(student_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        student_id INTEGER NOT NULL,
        rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
        comment TEXT DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(event_id, student_id),
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY(student_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS event_updates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        faculty_id INTEGER NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
        FOREIGN KEY(faculty_id) REFERENCES users(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        read_at TEXT,
        kind TEXT NOT NULL DEFAULT 'admin',
        event_id INTEGER,
        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
        FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE
    );

    CREATE INDEX IF NOT EXISTS idx_notifications_user_created
        ON notifications(user_id, created_at DESC);
    """)
    conn.execute("DROP TABLE IF EXISTS password_reset_requests")
    conn.execute("DROP TABLE IF EXISTS password_reset_otps")

    notification_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(notifications)").fetchall()
    }
    if "kind" not in notification_columns:
        conn.execute(
            "ALTER TABLE notifications ADD COLUMN kind TEXT NOT NULL DEFAULT 'admin'"
        )
    if "event_id" not in notification_columns:
        conn.execute(
            "ALTER TABLE notifications ADD COLUMN event_id INTEGER REFERENCES events(id) ON DELETE CASCADE"
        )
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_event_reminder
        ON notifications(user_id,event_id)
        WHERE kind='event_reminder' AND event_id IS NOT NULL
    """)

    event_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()
    }
    if "coordinator_department" not in event_columns:
        conn.execute("ALTER TABLE events ADD COLUMN coordinator_department TEXT DEFAULT ''")
    if "event_category" not in event_columns:
        conn.execute("ALTER TABLE events ADD COLUMN event_category TEXT DEFAULT ''")
    if "event_activity" not in event_columns:
        conn.execute("ALTER TABLE events ADD COLUMN event_activity TEXT DEFAULT ''")

    duplicate_location_slots = conn.execute("""
        SELECT 1
        FROM events
        GROUP BY event_date, event_time, LOWER(TRIM(venue))
        HAVING COUNT(*) > 1
        LIMIT 1
    """).fetchone()
    if not duplicate_location_slots:
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_events_unique_location_slot
            ON events(event_date, event_time, LOWER(TRIM(venue)))
        """)

    registration_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(registrations)").fetchall()
    }
    if "registration_mode" not in registration_columns:
        conn.execute("ALTER TABLE registrations ADD COLUMN registration_mode TEXT NOT NULL DEFAULT 'Solo'")
    if "event_category" not in registration_columns:
        conn.execute("ALTER TABLE registrations ADD COLUMN event_category TEXT NOT NULL DEFAULT ''")
    if "event_activity" not in registration_columns:
        conn.execute("ALTER TABLE registrations ADD COLUMN event_activity TEXT NOT NULL DEFAULT ''")

    migrate_multiple_event_registrations(conn)

    if not IS_PRODUCTION:
        defaults = [
            ("Main Admin", "admin@ems.local", "admin123", "admin", "Administration"),
            ("Faculty Coordinator", "faculty@ems.local", "faculty123", "faculty", FACULTIES[5]),
            ("Student User", "student@ems.local", "student123", "student", FACULTIES[5]),
        ]
        for name, email, password, role, department in defaults:
            exists = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if not exists:
                conn.execute(
                    "INSERT INTO users(name,email,password,role,department) VALUES (?,?,?,?,?)",
                    (name, email, generate_password_hash(password), role, department)
                )
            elif role == "faculty":
                conn.execute(
                    "UPDATE users SET department=? "
                    "WHERE email=? AND role='faculty'",
                    (department, email)
                )

    old_demo_faculty = conn.execute(
        "SELECT id FROM users WHERE email='faculty@ems.local' AND role='faculty'"
    ).fetchone()
    valid_demo_faculty = conn.execute(
        "SELECT id FROM users WHERE email='faculty@gujaratvidyapith.org' AND role='faculty'"
    ).fetchone()
    if old_demo_faculty and not valid_demo_faculty:
        conn.execute(
            "UPDATE users SET email='faculty@gujaratvidyapith.org' "
            "WHERE id=?",
            (old_demo_faculty["id"],)
        )

    for category in ["Sports", "Cultural", "Technical", "Workshop", "Seminar"]:
        conn.execute("INSERT OR IGNORE INTO categories(name) VALUES (?)", (category,))

    conn.execute("""
        UPDATE events
        SET faculty_id=(
            SELECT u.id
            FROM users u
            WHERE u.role='faculty'
              AND u.department=events.coordinator_department
            ORDER BY u.id
            LIMIT 1
        )
        WHERE faculty_id IS NULL
          AND NULLIF(coordinator_department,'') IS NOT NULL
    """)

    if IS_PRODUCTION:
        demo_account = conn.execute(
            "SELECT email FROM users WHERE email IN "
            "('admin@ems.local','faculty@ems.local','student@ems.local') LIMIT 1"
        ).fetchone()
        if demo_account:
            conn.close()
            raise RuntimeError(
                "Remove or replace the default demo accounts in ems.db before production startup."
            )

    conn.commit()
    conn.close()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def role_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if "user_id" not in session:
                return redirect(url_for("login"))
            if session.get("role") not in roles:
                flash("You are not authorized to access this page.", "danger")
                return redirect(url_for("dashboard"))
            return view(*args, **kwargs)
        return wrapped
    return decorator


@app.context_processor
def inject_globals():
    user = None
    if session.get("user_id"):
        user = query_db(
            "SELECT * FROM users WHERE id=?",
            (session["user_id"],),
            one=True
        )
    unread_notification_count = 0
    if user and user["role"] in ("student", "faculty"):
        unread_notification_count = query_db(
            "SELECT COUNT(*) AS count FROM notifications WHERE user_id=? AND read_at IS NULL",
            (user["id"],),
            one=True
        )["count"]
    return {
        "current_user": user,
        "faculties": FACULTIES,
        "unread_notification_count": unread_notification_count,
    }


@app.context_processor
def inject_year():
    return {"current_year": datetime.now().year}


@app.route("/")
def index():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "").strip().lower()

        if role not in ("admin", "faculty", "student"):
            flash("Please select a valid login role.", "danger")
            return render_template("login.html")

        if role in ("student", "faculty") and not is_valid_gvp_email(email):
            flash("Students and faculty must use an @gujaratvidyapith.org email.", "danger")
            return render_template("login.html")

        user = query_db(
            "SELECT * FROM users WHERE email=? AND role=?",
            (email, role),
            one=True
        )

        if user and check_password_hash(user["password"], password):
            if user["role"] in ("student", "faculty") and not is_valid_gvp_email(user["email"]):
                flash("Student and faculty accounts must use an official GVP email.", "danger")
                return render_template("login.html")

            session.clear()
            session["user_id"] = user["id"]
            session["role"] = user["role"]
            session["name"] = user["name"]
            return redirect(url_for("dashboard"))

        flash("Invalid email, password, or role.", "danger")

    return render_template("login.html")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    flash(
        "Forgotten passwords must be reset by an EMS administrator. "
        "If you can sign in, change your password from Profile.",
        "info"
    )
    return redirect(url_for("login"))


@app.route("/reset-password", defaults={"token": None}, methods=["GET", "POST"])
@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    return redirect(url_for("forgot_password"))


@app.route("/register", methods=["GET", "POST"])
def register():
    """Public self-registration is available to students only."""
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        department = request.form.get("department", "").strip()

        if not all([name, email, password, confirm_password, department]):
            flash("Please fill in all fields.", "danger")
            return render_template("register.html", faculties=FACULTIES)

        if not is_valid_gvp_email(email):
            flash("Student registration requires an official @gujaratvidyapith.org email address.", "danger")
            return render_template("register.html", faculties=FACULTIES)

        if department not in FACULTIES:
            flash("Please select your faculty.", "danger")
            return render_template("register.html", faculties=FACULTIES)

        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "danger")
            return render_template("register.html", faculties=FACULTIES)

        if password != confirm_password:
            flash("Password and confirm password do not match.", "danger")
            return render_template("register.html", faculties=FACULTIES)

        existing = query_db("SELECT id FROM users WHERE email=?", (email,), one=True)
        if existing:
            flash("An account with this email already exists. Please sign in.", "warning")
            return render_template("register.html", faculties=FACULTIES)

        try:
            execute_db(
                "INSERT INTO users(name,email,password,role,department) VALUES (?,?,?,?,?)",
                (name, email, generate_password_hash(password), "student", department)
            )
        except sqlite3.IntegrityError:
            flash("This email is already registered. Please sign in.", "warning")
            return render_template("register.html", faculties=FACULTIES)

        flash("Student account created successfully. You can now sign in.", "success")
        return redirect(url_for("login"))

    return render_template("register.html", faculties=FACULTIES)


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out successfully.", "success")
    return redirect(url_for("login"))


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    user = query_db(
        "SELECT * FROM users WHERE id=?",
        (session["user_id"],),
        one=True
    )
    if not user:
        abort(404)

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        department = request.form.get("department", "").strip()
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_new_password", "")

        if not name or len(name) > 100:
            flash("Name is required and must be 100 characters or fewer.", "danger")
            return render_template("profile.html", user=user)
        if user["role"] == "student" and department not in FACULTIES:
            flash("Select a valid faculty or department.", "danger")
            return render_template("profile.html", user=user)

        password_hash = user["password"]
        if current_password or new_password or confirm_password:
            if not current_password or not check_password_hash(user["password"], current_password):
                flash("Enter your correct current password to change it.", "danger")
                return render_template("profile.html", user=user)
            if len(new_password) < 8:
                flash("New password must contain at least 8 characters.", "danger")
                return render_template("profile.html", user=user)
            if new_password != confirm_password:
                flash("New password and confirmation do not match.", "danger")
                return render_template("profile.html", user=user)
            password_hash = generate_password_hash(new_password)

        if user["role"] == "student":
            execute_db(
                "UPDATE users SET name=?,department=?,password=? WHERE id=?",
                (name, department, password_hash, user["id"])
            )
        else:
            execute_db(
                "UPDATE users SET name=?,password=? WHERE id=?",
                (name, password_hash, user["id"])
            )
        session["name"] = name
        flash("Profile updated successfully.", "success")
        return redirect(url_for("profile"))

    return render_template("profile.html", user=user)


@app.route("/dashboard")
@login_required
def dashboard():
    role = session["role"]
    if role == "admin":
        return redirect(url_for("admin_dashboard"))
    if role == "faculty":
        return redirect(url_for("faculty_dashboard"))
    return redirect(url_for("student_dashboard"))


# ---------------- ADMIN ----------------
@app.route("/admin/dashboard")
@role_required("admin")
def admin_dashboard():
    counts = {
        "events": query_db("SELECT COUNT(*) c FROM events", one=True)["c"],
        "students": query_db("SELECT COUNT(*) c FROM users WHERE role='student'", one=True)["c"],
        "faculty": query_db("SELECT COUNT(*) c FROM users WHERE role='faculty'", one=True)["c"],
        "pending": query_db("SELECT COUNT(*) c FROM registrations WHERE status='Pending'", one=True)["c"],
        "completed": query_db("SELECT COUNT(*) c FROM events WHERE status='Completed'", one=True)["c"],
        "faculty_departments": len(FACULTIES),
    }
    recent = query_db("""
        SELECT r.*, e.title, u.name AS student_name
        FROM registrations r
        JOIN events e ON e.id=r.event_id
        JOIN users u ON u.id=r.student_id
        ORDER BY r.id DESC LIMIT 8
    """)
    faculty_summary = query_db("""
        SELECT department, COUNT(*) AS coordinator_count
        FROM users
        WHERE role='faculty'
        GROUP BY department
        ORDER BY department
    """)
    return render_template(
        "admin/dashboard.html",
        counts=counts,
        recent=recent,
        faculty_summary=faculty_summary,
        faculties=FACULTIES
    )


@app.route("/admin/notifications", methods=["GET", "POST"])
@role_required("admin")
def admin_notifications():
    if request.method == "POST":
        subject = request.form.get("subject", "").strip()
        message_body = request.form.get("message", "").strip()
        recipient_roles = [
            role for role in ("student", "faculty")
            if request.form.get(f"send_to_{role}") == "on"
        ]

        if not subject or not message_body:
            flash("Enter both a subject and notification message.", "danger")
            return render_template("admin/notifications.html")
        if len(subject) > 200 or len(message_body) > 10000:
            flash("Subject must be 200 characters or fewer and message 10000 or fewer.", "danger")
            return render_template("admin/notifications.html")
        if not recipient_roles:
            flash("Select students, faculty, or both as recipients.", "danger")
            return render_template("admin/notifications.html")

        role_placeholders = ",".join("?" for _ in recipient_roles)
        recipients = query_db(
            f"SELECT id FROM users WHERE role IN ({role_placeholders}) ORDER BY id",
            tuple(recipient_roles)
        )
        recipient_ids = [row["id"] for row in recipients]
        if not recipient_ids:
            flash("No users were found for the selected recipients.", "warning")
            return render_template("admin/notifications.html")

        conn = get_db()
        try:
            conn.executemany(
                "INSERT INTO notifications(user_id, title, message) VALUES (?, ?, ?)",
                [(user_id, subject, message_body) for user_id in recipient_ids]
            )
            conn.commit()
        finally:
            conn.close()

        flash(f"Notification sent to {len(recipient_ids)} user(s).", "success")
        return redirect(url_for("admin_notifications"))

    return render_template("admin/notifications.html")


@app.route("/notifications")
@role_required("student", "faculty")
def user_notifications():
    notifications = query_db(
        "SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC, id DESC",
        (session["user_id"],)
    )
    return render_template("notifications.html", notifications=notifications)


@app.route("/notifications/<int:notification_id>/read", methods=["POST"])
@role_required("student", "faculty")
def mark_notification_read(notification_id):
    conn = get_db()
    try:
        cursor = conn.execute(
            "UPDATE notifications SET read_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND user_id=? AND read_at IS NULL",
            (notification_id, session["user_id"])
        )
        conn.commit()
    finally:
        conn.close()

    if cursor.rowcount == 0:
        notification = query_db(
            "SELECT id FROM notifications WHERE id=? AND user_id=?",
            (notification_id, session["user_id"]),
            one=True
        )
        if not notification:
            abort(404)
    return redirect(url_for("user_notifications"))


@app.route("/admin/users")
@role_required("admin")
def admin_users():
    role = request.args.get("role")
    users = query_db(
        "SELECT * FROM users WHERE role!='admin' AND (? IS NULL OR role=?) ORDER BY role,name",
        (role, role)
    )
    return render_template("admin/users.html", users=users, faculties=FACULTIES)


@app.route("/admin/users/<int:user_id>/reset-password", methods=["GET", "POST"])
@role_required("admin")
def admin_reset_user_password(user_id):
    user = query_db(
        "SELECT id,name,email,role FROM users WHERE id=? AND role IN ('student','faculty')",
        (user_id,),
        one=True
    )
    if not user:
        abort(404)

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "danger")
        elif password != confirm_password:
            flash("Password and confirmation do not match.", "danger")
        else:
            execute_db(
                "UPDATE users SET password=? WHERE id=?",
                (generate_password_hash(password), user["id"])
            )
            flash("User password reset. Share the new password securely.", "success")
            return redirect(url_for("admin_users"))

    return render_template("admin/reset_user_password.html", user=user)


@app.route("/admin/users/add", methods=["GET", "POST"])
@role_required("admin")
def add_user():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "").strip().lower()
        department = request.form.get("department", "").strip()

        if not all([name, email, password, role]):
            flash("Please fill all required fields.", "danger")
            return render_template("admin/add_user.html", faculties=FACULTIES)

        if role not in ("faculty", "student", "admin"):
            flash("Please select a valid role.", "danger")
            return render_template("admin/add_user.html", faculties=FACULTIES)

        if role in ("student", "faculty") and not is_valid_gvp_email(email):
            flash("Student and faculty accounts require an @gujaratvidyapith.org email.", "danger")
            return render_template("admin/add_user.html", faculties=FACULTIES)

        # Every Faculty Coordinator must be assigned to one of the 7 faculties.
        if role == "faculty" and department not in FACULTIES:
            flash("Please select one of the seven faculties for the coordinator.", "danger")
            return render_template("admin/add_user.html", faculties=FACULTIES)

        if role == "admin":
            department = "Administration"

        try:
            execute_db(
                "INSERT INTO users(name,email,password,role,department) VALUES (?,?,?,?,?)",
                (name, email, generate_password_hash(password), role, department)
            )
            flash("User added successfully.", "success")
            return redirect(url_for("admin_users"))
        except sqlite3.IntegrityError:
            flash("Email already exists.", "danger")

    return render_template("admin/add_user.html", faculties=FACULTIES)


@app.route("/admin/users/delete/<int:user_id>")
@role_required("admin")
def delete_user(user_id):
    user = query_db("SELECT role FROM users WHERE id=?", (user_id,), one=True)
    if user and user["role"] != "admin":
        execute_db("DELETE FROM users WHERE id=?", (user_id,))
        flash("User deleted.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/events")
@role_required("admin")
def admin_events():
    events = query_db("""
        SELECT e.*, c.name AS category_name,
               COALESCE(NULLIF(u.name,''),NULLIF(e.coordinator_department,''),'TBA') AS faculty_name
        FROM events e
        LEFT JOIN categories c ON c.id=e.category_id
        LEFT JOIN users u ON u.id=e.faculty_id
        ORDER BY e.event_date ASC, e.event_time ASC
    """)
    duplicate_slots = query_db("""
        SELECT event_date, event_time, venue, COUNT(*) AS event_count,
               GROUP_CONCAT(title, ' | ') AS titles
        FROM events
        GROUP BY event_date, event_time, LOWER(TRIM(venue))
        HAVING COUNT(*) > 1
        ORDER BY event_date, event_time, venue
    """)
    option_rows = query_db(
        "SELECT event_id, name FROM event_registration_options ORDER BY id"
    )
    event_options = {}
    for row in option_rows:
        event_options.setdefault(row["event_id"], []).append(row["name"])
    return render_template(
        "admin/events.html",
        events=events,
        event_options=event_options,
        duplicate_slots=duplicate_slots,
        faculties=FACULTIES,
        faculty_users=query_db(
            "SELECT id,name,department FROM users WHERE role='faculty' ORDER BY department,name"
        )
    )


@app.route("/admin/events/<int:event_id>/assign-faculty", methods=["POST"])
@role_required("admin")
def assign_event_faculty(event_id):
    event = query_db(
        "SELECT id,coordinator_department FROM events WHERE id=?",
        (event_id,),
        one=True
    )
    if not event:
        abort(404)
    coordinator_department = request.form.get("coordinator_department", "").strip()
    if coordinator_department not in FACULTIES:
        flash("Select one of the seven coordinator faculties.", "danger")
        return redirect(url_for("admin_events"))
    try:
        faculty_id = int(request.form.get("faculty_id", ""))
    except ValueError:
        flash("Select a valid faculty coordinator.", "danger")
        return redirect(url_for("admin_events"))

    faculty = query_db(
        "SELECT id,department FROM users WHERE id=? AND role='faculty' AND department=?",
        (faculty_id, coordinator_department),
        one=True
    )
    if not faculty:
        flash("Select a faculty account from the chosen faculty.", "danger")
        return redirect(url_for("admin_events"))

    execute_db(
        "UPDATE events SET faculty_id=?,coordinator_department=? WHERE id=?",
        (faculty["id"], faculty["department"], event_id)
    )
    flash("Faculty coordinator assigned to the event.", "success")
    return redirect(url_for("admin_events"))


@app.route("/admin/events/<int:event_id>/registration-options", methods=["POST"])
@role_required("admin")
def update_event_registration_options(event_id):
    event = query_db("SELECT id FROM events WHERE id=?", (event_id,), one=True)
    if not event:
        abort(404)

    options = parse_registration_options(
        request.form.get("registration_options", "")
    )
    if not options:
        flash("Add at least one category. Use one category per line (maximum 100 characters each).", "danger")
        return redirect(url_for("admin_events"))

    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM event_registration_options WHERE event_id=?",
            (event_id,)
        )
        conn.executemany(
            "INSERT INTO event_registration_options(event_id, name) VALUES (?, ?)",
            [(event_id, option) for option in options]
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        raise
    finally:
        conn.close()

    flash("Registration categories updated for this event.", "success")
    return redirect(url_for("admin_events"))


@app.route("/admin/events/availability")
@role_required("admin")
def event_availability():
    event_date = request.args.get("date", "").strip()
    venue = request.args.get("venue", "").strip()

    if not event_date or not venue:
        return jsonify({"error": "Date and venue are required.", "booked_times": []}), 400

    try:
        datetime.strptime(event_date, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "Invalid date.", "booked_times": []}), 400

    rows = query_db(
        """
        SELECT event_time, title
        FROM events
        WHERE event_date=?
          AND LOWER(TRIM(venue))=LOWER(TRIM(?))
        ORDER BY event_time
        """,
        (event_date, venue)
    )
    booked_times = [{"time": row["event_time"], "title": row["title"]} for row in rows]

    selected_time = request.args.get("time", "").strip()
    available = bool(selected_time) and not any(
        row["event_time"] == selected_time for row in rows
    )
    return jsonify({
        "available": available if selected_time else None,
        "booked_times": booked_times
    })


@app.route("/admin/events/add", methods=["GET", "POST"])
@role_required("admin")
def add_event():
    min_event_date = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")

    def render_add_event():
        return render_template(
            "admin/add_event.html",
            categories=query_db("SELECT * FROM categories ORDER BY name"),
            min_event_date=min_event_date,
            faculties=FACULTIES,
            all_departments=ALL_DEPARTMENTS,
            faculty_users=query_db(
                "SELECT id,name,department FROM users WHERE role='faculty' ORDER BY department,name"
            )
        )

    if request.method == "POST":
        data = [
            request.form.get(k, "").strip()
            for k in ["title", "department", "event_date", "event_time", "venue", "description"]
        ]
        title, department, event_date, event_time, venue, description = data
        category_id = request.form.get("category_id") or None
        custom_category = request.form.get("custom_category", "").strip()
        registration_options = parse_registration_options(
            request.form.get("registration_options", "")
        )
        custom_venue = request.form.get("custom_venue", "").strip()
        coordinator_department = request.form.get("coordinator_department", "").strip()
        assigned_faculty_id = request.form.get("faculty_id", "").strip()

        if not registration_options:
            flash(
                "Add at least one registration category, one per line (maximum 100 characters each).",
                "danger"
            )
            return render_add_event()

        if department not in FACULTIES and department != ALL_DEPARTMENTS:
            flash("Please select a valid faculty or All Departments for this event.", "danger")
            return render_add_event()

        if coordinator_department not in FACULTIES:
            flash("Please select one of the seven faculties as the coordinator faculty.", "danger")
            return render_add_event()
        try:
            assigned_faculty_id = int(assigned_faculty_id)
        except (TypeError, ValueError):
            flash("Assign this event to a faculty coordinator.", "danger")
            return render_add_event()
        assigned_faculty = query_db(
            "SELECT id FROM users WHERE id=? AND role='faculty' AND department=?",
            (assigned_faculty_id, coordinator_department),
            one=True
        )
        if not assigned_faculty:
            flash("Choose a faculty coordinator from the selected coordinator faculty.", "danger")
            return render_add_event()

        if category_id == "other":
            if not custom_category:
                flash("Please enter a new category name.", "danger")
                return render_add_event()
            category_id = None
        else:
            try:
                category_id = int(category_id)
            except (TypeError, ValueError):
                flash("Please select an event category.", "danger")
                return render_add_event()
            if not query_db(
                "SELECT id FROM categories WHERE id=?",
                (category_id,),
                one=True
            ):
                flash("Please select a valid event category.", "danger")
                return render_add_event()

        if venue == "Other":
            venue = custom_venue

        if not all([title, department, event_date, event_time, venue]):
            flash("Title, faculty, date, time and venue are required.", "danger")
            return render_add_event()

        try:
            selected_date = datetime.strptime(event_date, "%Y-%m-%d").date()
        except ValueError:
            flash("Invalid event date.", "danger")
            return render_add_event()

        if selected_date < date.today() + timedelta(days=5):
            flash("Event date must be at least 5 days from today.", "danger")
            return render_add_event()

        try:
            datetime.strptime(event_time, "%H:%M")
        except ValueError:
            flash("Please select a valid event time.", "danger")
            return render_add_event()

        existing_event = find_event_location_conflict(event_date, event_time, venue)
        if existing_event:
            flash(
                f"{venue} already has an event on {event_date} at {event_time} "
                f"({existing_event['title']}). Please select another venue or time.",
                "danger"
            )
            return render_add_event()

        conn = get_db()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conflict_row = conn.execute(
                """
                SELECT id, title
                FROM events
                WHERE event_date=?
                  AND event_time=?
                  AND LOWER(TRIM(venue))=LOWER(TRIM(?))
                LIMIT 1
                """,
                (event_date, event_time, venue)
            ).fetchone()
            if conflict_row:
                conn.rollback()
                flash(
                    f"{venue} already has an event on {event_date} at {event_time} "
                    f"({conflict_row['title']}). Please select another venue or time.",
                    "danger"
                )
                return render_add_event()
            if category_id is None:
                existing = conn.execute(
                    "SELECT id FROM categories WHERE LOWER(name)=LOWER(?)",
                    (custom_category,)
                ).fetchone()
                if existing:
                    category_id = existing["id"]
                else:
                    category_cursor = conn.execute(
                        "INSERT INTO categories(name) VALUES (?)",
                        (custom_category,)
                    )
                    category_id = category_cursor.lastrowid
            event_cursor = conn.execute("""
                INSERT INTO events(
                    title,category_id,department,event_date,event_time,venue,
                    description,registration_type,max_participants,faculty_id,coordinator_department
                )
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (
                title, category_id, department, event_date, event_time, venue,
                description, "Individual", 0, assigned_faculty_id, coordinator_department
            ))
            event_id = event_cursor.lastrowid
            conn.executemany(
                "INSERT INTO event_registration_options(event_id, name) VALUES (?, ?)",
                [(event_id, option) for option in registration_options]
            )
            conn.commit()
        finally:
            conn.close()
        flash("Event created successfully.", "success")
        return redirect(url_for("admin_events"))

    return render_add_event()


@app.route("/admin/events/delete/<int:event_id>")
@role_required("admin")
def delete_event(event_id):
    execute_db("DELETE FROM events WHERE id=?", (event_id,))
    flash("Event deleted.", "success")
    return redirect(url_for("admin_events"))


@app.route("/admin/registrations")
@role_required("admin")
def admin_registrations():
    regs = query_db("""
        SELECT r.*, e.title, e.registration_type, u.name AS student_name, u.email,
               t.team_name
        FROM registrations r
        JOIN events e ON e.id=r.event_id
        JOIN users u ON u.id=r.student_id
        LEFT JOIN teams t ON t.id=r.team_id
        ORDER BY r.id DESC
    """)
    return render_template("admin/registrations.html", registrations=regs)


@app.route("/admin/registrations/<int:reg_id>/<action>")
@role_required("admin")
def registration_action(reg_id, action):
    if action not in ("approve", "reject"):
        abort(404)
    status = "Approved" if action == "approve" else "Rejected"
    execute_db("UPDATE registrations SET status=? WHERE id=?", (status, reg_id))
    flash(f"Registration {status.lower()}.", "success")
    return redirect(url_for("admin_registrations"))


@app.route("/admin/reports")
@role_required("admin")
def admin_reports():
    report = query_db("""
        SELECT e.id,e.title,e.event_date,e.status,
          COUNT(DISTINCT r.id) AS registrations,
          SUM(CASE WHEN r.status='Approved' THEN 1 ELSE 0 END) AS approved,
          COUNT(DISTINCT f.id) AS feedback_count
        FROM events e
        LEFT JOIN registrations r ON r.event_id=e.id
        LEFT JOIN feedback f ON f.event_id=e.id
        GROUP BY e.id ORDER BY e.event_date DESC
    """)
    return render_template("admin/reports.html", report=report, faculties=FACULTIES)


@app.route("/admin/reports/export/<report_type>")
@role_required("admin")
def export_report(report_type):
    reports = {
        "registrations": (
            "registrations",
            """
            SELECT e.title, e.event_date, u.name AS student_name, u.email,
                   r.event_category, r.event_activity, r.registration_mode,
                   r.status, r.registered_at, t.team_name
            FROM registrations r
            JOIN events e ON e.id=r.event_id
            JOIN users u ON u.id=r.student_id
            LEFT JOIN teams t ON t.id=r.team_id
            ORDER BY e.event_date,e.title,r.registered_at
            """,
            ("Event", "Event Date", "Student", "Email", "Category", "Activity",
             "Participation", "Status", "Registered At", "Team"),
            ("title", "event_date", "student_name", "email", "event_category",
             "event_activity", "registration_mode", "status", "registered_at", "team_name"),
        ),
        "attendance": (
            "attendance",
            """
            SELECT e.title, e.event_date, u.name AS student_name, u.email, a.status
            FROM attendance a
            JOIN events e ON e.id=a.event_id
            JOIN users u ON u.id=a.student_id
            ORDER BY e.event_date,e.title,u.name
            """,
            ("Event", "Event Date", "Student", "Email", "Attendance"),
            ("title", "event_date", "student_name", "email", "status"),
        ),
        "results": (
            "results",
            """
            SELECT e.title, e.event_date, r.position, r.remarks,
                   u.name AS student_name, t.team_name
            FROM results r
            JOIN events e ON e.id=r.event_id
            LEFT JOIN users u ON u.id=r.student_id
            LEFT JOIN teams t ON t.id=r.team_id
            ORDER BY e.event_date,e.title,r.id
            """,
            ("Event", "Event Date", "Position", "Remarks", "Student", "Team"),
            ("title", "event_date", "position", "remarks", "student_name", "team_name"),
        ),
    }
    if report_type not in reports:
        abort(404)

    filename, sql, headers, columns = reports[report_type]
    rows = query_db(sql)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in rows:
        values = []
        for column in columns:
            value = row[column] or ""
            if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
                value = "'" + value
            values.append(value)
        writer.writerow(values)
    return Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=ems_{filename}.csv"}
    )


# ---------------- FACULTY ----------------
def faculty_event_for_user(event_id, faculty_id):
    faculty = query_db(
        "SELECT id,department FROM users WHERE id=? AND role='faculty'",
        (faculty_id,),
        one=True
    )
    event = query_db("SELECT * FROM events WHERE id=?", (event_id,), one=True)
    if not faculty or not event:
        return None
    if event["faculty_id"] == faculty_id:
        return event
    if event["coordinator_department"] and event["coordinator_department"] == faculty["department"]:
        return event
    return None


def faculty_events_for_user(faculty_id, department):
    events = []
    for event in query_db("SELECT * FROM events ORDER BY event_date,event_time"):
        if event["faculty_id"] != faculty_id and event["coordinator_department"] != department:
            continue
        counts = query_db("""
            SELECT
              SUM(CASE WHEN status='Pending' THEN 1 ELSE 0 END) AS pending_count,
              SUM(CASE WHEN status='Approved' THEN 1 ELSE 0 END) AS approved_count,
              SUM(CASE WHEN status='Rejected' THEN 1 ELSE 0 END) AS rejected_count
            FROM registrations
            WHERE event_id=?
        """, (event["id"],), one=True)
        event = dict(event)
        event["pending_count"] = counts["pending_count"] or 0
        event["approved_count"] = counts["approved_count"] or 0
        event["rejected_count"] = counts["rejected_count"] or 0
        events.append(event)
    return events


@app.route("/faculty/dashboard")
@role_required("faculty")
def faculty_dashboard():
    fid = session["user_id"]
    coordinator = query_db(
        "SELECT name, email, department FROM users WHERE id=? AND role='faculty'",
        (fid,),
        one=True
    )
    if not coordinator:
        abort(403)

    assigned = faculty_events_for_user(fid, coordinator["department"])
    overview = {
        "events": len(assigned),
        "pending": sum(event["pending_count"] or 0 for event in assigned),
        "approved": sum(event["approved_count"] or 0 for event in assigned),
        "rejected": sum(event["rejected_count"] or 0 for event in assigned),
        "updates": query_db(
            "SELECT COUNT(*) AS count FROM event_updates WHERE faculty_id=?",
            (fid,),
            one=True
        )["count"],
    }

    return render_template(
        "faculty/dashboard.html",
        faculty=coordinator,
        overview=overview,
    )


@app.route("/faculty/events")
@role_required("faculty")
def faculty_assigned_events():
    faculty = query_db(
        "SELECT department FROM users WHERE id=? AND role='faculty'",
        (session["user_id"],),
        one=True
    )
    if not faculty:
        abort(403)
    events = faculty_events_for_user(session["user_id"], faculty["department"])
    return render_template("faculty/events.html", events=events)


@app.route("/faculty/registrations")
@role_required("faculty")
def faculty_review_registrations():
    faculty = query_db(
        "SELECT department FROM users WHERE id=? AND role='faculty'",
        (session["user_id"],),
        one=True
    )
    if not faculty:
        abort(403)

    assigned_events = faculty_events_for_user(
        session["user_id"],
        faculty["department"]
    )
    filters = {
        "event_id": request.args.get("event_id", "").strip(),
        "status": request.args.get("status", "").strip(),
        "start_date": request.args.get("start_date", "").strip(),
        "end_date": request.args.get("end_date", "").strip(),
    }
    if filters["event_id"]:
        try:
            filters["event_id"] = str(int(filters["event_id"]))
        except ValueError:
            abort(400)
        if int(filters["event_id"]) not in {event["id"] for event in assigned_events}:
            abort(400)
    if filters["status"] and filters["status"] not in ("Pending", "Approved", "Rejected"):
        abort(400)
    for date_filter in ("start_date", "end_date"):
        if filters[date_filter]:
            try:
                datetime.strptime(filters[date_filter], "%Y-%m-%d")
            except ValueError:
                abort(400)
    if filters["start_date"] and filters["end_date"]:
        if filters["start_date"] > filters["end_date"]:
            abort(400)

    conditions = [
        "(e.faculty_id=? OR (e.faculty_id IS NULL AND e.coordinator_department=?))"
    ]
    params = [session["user_id"], faculty["department"]]
    if filters["event_id"]:
        conditions.append("e.id=?")
        params.append(int(filters["event_id"]))
    if filters["status"]:
        conditions.append("r.status=?")
        params.append(filters["status"])
    if filters["start_date"]:
        conditions.append("e.event_date>=?")
        params.append(filters["start_date"])
    if filters["end_date"]:
        conditions.append("e.event_date<=?")
        params.append(filters["end_date"])

    registrations = query_db(f"""
        SELECT r.id, r.event_id, r.registered_at, r.registration_mode,
               r.event_category, r.event_activity, r.status, e.title AS event_title,
               e.event_date, e.event_time, u.name AS student_name, u.email,
               t.team_name,
               (SELECT group_concat(m.student_name || ' — ' || m.roll_number, ', ')
                FROM event_registration_members m
                WHERE m.registration_id=r.id) AS member_details
        FROM registrations r
        JOIN events e ON e.id=r.event_id
        JOIN users u ON u.id=r.student_id
        LEFT JOIN teams t ON t.id=r.team_id
        WHERE {" AND ".join(conditions)}
        ORDER BY e.event_date,e.event_time,r.registered_at,r.id
    """, tuple(params))
    return render_template(
        "faculty/registrations.html",
        registrations=registrations,
        pending_count=sum(1 for registration in registrations if registration["status"] == "Pending"),
        events=assigned_events,
        filters=filters
    )


@app.route("/faculty/event/<int:event_id>")
@role_required("faculty")
def faculty_event(event_id):
    event = faculty_event_for_user(event_id, session["user_id"])
    if not event:
        abort(404)

    participants = query_db("""
        SELECT r.*, u.name, u.email, t.team_name,
               (SELECT group_concat(m.student_name || ' — ' || m.roll_number, ', ')
                FROM event_registration_members m
                WHERE m.registration_id=r.id) AS member_details
        FROM registrations r
        JOIN users u ON u.id=r.student_id
        LEFT JOIN teams t ON t.id=r.team_id
        WHERE r.event_id=? AND r.status='Approved'
        ORDER BY t.team_name,u.name
    """, (event_id,))
    pending_registrations = query_db("""
        SELECT r.id, r.registered_at, r.team_id, r.registration_mode,
               r.event_category, r.event_activity,
               u.name AS student_name,
               u.email, t.team_name,
               (SELECT group_concat(m.student_name || ' — ' || m.roll_number, ', ')
                FROM event_registration_members m
                WHERE m.registration_id=r.id) AS member_details
        FROM registrations r
        JOIN users u ON u.id=r.student_id
        LEFT JOIN teams t ON t.id=r.team_id
        WHERE r.event_id=? AND r.status='Pending'
        ORDER BY r.registered_at,r.id
    """, (event_id,))
    updates = query_db("""
        SELECT eu.*, u.name AS faculty_name
        FROM event_updates eu
        JOIN users u ON u.id=eu.faculty_id
        WHERE eu.event_id=? ORDER BY eu.id DESC
    """, (event_id,))
    attendance = query_db("SELECT * FROM attendance WHERE event_id=?", (event_id,))
    teams = query_db("""
        SELECT DISTINCT t.id, t.team_name
        FROM teams t
        JOIN registrations r ON r.team_id=t.id
        WHERE t.event_id=? AND r.status='Approved'
        ORDER BY t.team_name
    """, (event_id,))
    results = query_db("""
        SELECT r.*, u.name AS student_name, t.team_name
        FROM results r
        LEFT JOIN users u ON u.id=r.student_id
        LEFT JOIN teams t ON t.id=r.team_id
        WHERE r.event_id=? ORDER BY r.id DESC
    """, (event_id,))
    return render_template(
        "faculty/event.html",
        event=event,
        participants=participants,
        pending_registrations=pending_registrations,
        updates=updates,
        attendance=attendance,
        teams=teams,
        results=results
    )


@app.route(
    "/faculty/event/<int:event_id>/registration/<int:reg_id>/<action>",
    methods=["POST"]
)
@role_required("faculty")
def faculty_registration_action(event_id, reg_id, action):
    if action not in ("approve", "reject"):
        abort(404)

    event = faculty_event_for_user(event_id, session["user_id"])
    if not event:
        abort(404)

    status = "Approved" if action == "approve" else "Rejected"
    conn = get_db()
    try:
        cursor = conn.execute(
            """
            UPDATE registrations
            SET status=?
            WHERE id=? AND event_id=? AND status='Pending'
            """,
            (status, reg_id, event_id)
        )
        conn.commit()
        updated = cursor.rowcount
    finally:
        conn.close()

    if updated:
        flash(f"Registration {status.lower()}.", "success")
    else:
        flash("This registration is no longer pending.", "warning")
    if request.form.get("return_to") == "review":
        return redirect(url_for("faculty_review_registrations"))
    return redirect(url_for("faculty_event", event_id=event_id))


@app.route("/faculty/event/<int:event_id>/update", methods=["POST"])
@role_required("faculty")
def add_event_update(event_id):
    event = faculty_event_for_user(event_id, session["user_id"])
    if not event:
        abort(404)

    message = request.form.get("message", "").strip()
    if not message:
        flash("Enter an event update.", "danger")
        return redirect(url_for("faculty_event", event_id=event_id))

    execute_db(
        "INSERT INTO event_updates(event_id,faculty_id,message) VALUES (?,?,?)",
        (event_id, session["user_id"], message)
    )
    flash("Event update posted.", "success")
    return redirect(url_for("faculty_event", event_id=event_id))


@app.route("/faculty/event/<int:event_id>/attendance", methods=["POST"])
@role_required("faculty")
def mark_attendance(event_id):
    event = faculty_event_for_user(event_id, session["user_id"])
    if not event:
        abort(404)

    approved_students = query_db(
        "SELECT student_id FROM registrations WHERE event_id=? AND status='Approved'",
        (event_id,)
    )
    conn = get_db()
    try:
        for row in approved_students:
            status = request.form.get(f"attendance_{row['student_id']}", "Absent")
            if status not in ("Present", "Absent"):
                status = "Absent"
            conn.execute("""
                INSERT INTO attendance(event_id,student_id,status)
                VALUES (?,?,?)
                ON CONFLICT(event_id,student_id)
                DO UPDATE SET status=excluded.status
            """, (event_id, row["student_id"], status))
        conn.commit()
    finally:
        conn.close()

    flash("Attendance saved.", "success")
    return redirect(url_for("faculty_event", event_id=event_id))

@app.route("/faculty/event/<int:event_id>/result", methods=["POST"])
@role_required("faculty")
def add_result(event_id):
    event = faculty_event_for_user(event_id, session["user_id"])
    if not event:
        abort(404)

    position = request.form.get("position", "").strip()
    remarks = request.form.get("remarks", "").strip()
    winner = request.form.get("winner", "").strip()
    student_id = None
    team_id = None

    if winner.startswith("student:"):
        try:
            student_id = int(winner.split(":", 1)[1])
        except (TypeError, ValueError):
            student_id = None
    elif winner.startswith("team:"):
        try:
            team_id = int(winner.split(":", 1)[1])
        except (TypeError, ValueError):
            team_id = None

    if not position or not (student_id or team_id):
        flash("Select a winner and enter a position.", "danger")
        return redirect(url_for("faculty_event", event_id=event_id))

    if student_id:
        valid_winner = query_db("""
            SELECT 1 FROM registrations
            WHERE event_id=? AND student_id=? AND status='Approved'
        """, (event_id, student_id), one=True)
    else:
        valid_winner = query_db("""
            SELECT 1 FROM teams
            WHERE id=? AND event_id=? AND EXISTS (
                SELECT 1 FROM registrations
                WHERE event_id=? AND team_id=? AND status='Approved'
            )
        """, (team_id, event_id, event_id, team_id), one=True)

    if not valid_winner:
        flash("Select a valid approved student or team.", "danger")
        return redirect(url_for("faculty_event", event_id=event_id))

    execute_db(
        "INSERT INTO results(event_id,student_id,team_id,position,remarks) VALUES (?,?,?,?,?)",
        (event_id, student_id, team_id, position, remarks)
    )
    flash("Result added.", "success")
    return redirect(url_for("faculty_event", event_id=event_id))


@app.route("/faculty/event/<int:event_id>/status", methods=["POST"])
@role_required("faculty")
def update_event_status(event_id):
    status = request.form.get("status", "")
    if status not in ("Upcoming", "Ongoing", "Completed"):
        abort(400)

    event = faculty_event_for_user(event_id, session["user_id"])
    if not event:
        abort(404)

    execute_db("UPDATE events SET status=? WHERE id=?", (status, event_id))
    flash("Event status updated.", "success")
    return redirect(url_for("faculty_event", event_id=event_id))


# ---------------- STUDENT ----------------
@app.route("/student/dashboard")
@role_required("student")
def student_dashboard():
    sid = session["user_id"]
    upcoming = query_db("""
        SELECT * FROM events
        WHERE status!='Completed'
        ORDER BY event_date,event_time LIMIT 6
    """)
    my_regs = query_db("""
        SELECT r.*, e.title, e.event_date, e.status AS event_status, t.team_name,
               f.id AS feedback_id
        FROM registrations r
        JOIN events e ON e.id=r.event_id
        LEFT JOIN teams t ON t.id=r.team_id
        LEFT JOIN feedback f ON f.event_id=e.id AND f.student_id=r.student_id
        WHERE r.student_id=? ORDER BY r.id DESC LIMIT 8
    """, (sid,))
    return render_template(
        "student/dashboard.html",
        events=upcoming,
        registrations=my_regs,
        registration_closed_event_ids={
            event["id"] for event in upcoming
            if is_registration_closed(event["event_date"])
        }
    )


@app.route("/student/events")
@role_required("student")
def student_events():
    q = request.args.get("q", "").strip()
    events = query_db("""
        SELECT e.*, c.name AS category_name,
               COALESCE(NULLIF(u.name,''),NULLIF(e.coordinator_department,''),'TBA') AS faculty_name
        FROM events e
        LEFT JOIN categories c ON c.id=e.category_id
        LEFT JOIN users u ON u.id=e.faculty_id
        WHERE e.title LIKE ? OR e.department LIKE ? OR c.name LIKE ?
        ORDER BY e.event_date,e.event_time
    """, (f"%{q}%", f"%{q}%", f"%{q}%"))
    return render_template(
        "student/events.html",
        events=events,
        q=q,
        registration_closed_event_ids={
            event["id"] for event in events
            if is_registration_closed(event["event_date"])
        }
    )


@app.route("/student/event/<int:event_id>")
@role_required("student")
def student_event(event_id):
    event = query_db("""
        SELECT e.*, c.name AS category_name,
               COALESCE(NULLIF(u.name,''),NULLIF(e.coordinator_department,''),'TBA') AS faculty_name
        FROM events e
        LEFT JOIN categories c ON c.id=e.category_id
        LEFT JOIN users u ON u.id=e.faculty_id
        WHERE e.id=?
    """, (event_id,), one=True)
    if not event:
        abort(404)

    registrations = query_db("""
        SELECT r.*,t.team_name FROM registrations r
        LEFT JOIN teams t ON t.id=r.team_id
        WHERE r.event_id=? AND r.student_id=?
        ORDER BY r.id DESC
    """, (event_id, session["user_id"]))
    updates = query_db(
        "SELECT * FROM event_updates WHERE event_id=? ORDER BY id DESC",
        (event_id,)
    )
    registration_options = query_db(
        "SELECT name FROM event_registration_options WHERE event_id=? ORDER BY id",
        (event_id,)
    )
    results = query_db("""
        SELECT r.*, u.name AS student_name, t.team_name
        FROM results r
        LEFT JOIN users u ON u.id=r.student_id
        LEFT JOIN teams t ON t.id=r.team_id
        WHERE r.event_id=?
        ORDER BY r.id DESC
    """, (event_id,))
    return render_template(
        "student/event_detail.html",
        event=event,
        registrations=registrations,
        updates=updates,
        registration_options=registration_options,
        results=results,
        registration_closed=is_registration_closed(event["event_date"])
    )


@app.route("/student/register/<int:event_id>", methods=["POST"])
@role_required("student")
def register_event(event_id):
    event = query_db("SELECT * FROM events WHERE id=?", (event_id,), one=True)
    if not event:
        abort(404)
    if event["status"] == "Completed":
        flash("Registration is closed for completed events.", "warning")
        return redirect(url_for("student_event", event_id=event_id))
    if is_registration_closed(event["event_date"]):
        flash("Registration is closed one day before the event.", "warning")
        return redirect(url_for("student_event", event_id=event_id))

    student = query_db(
        "SELECT name FROM users WHERE id=? AND role='student'",
        (session["user_id"],),
        one=True
    )
    if not student:
        abort(403)

    event_category_row = query_db(
        "SELECT name FROM categories WHERE id=?",
        (event["category_id"],),
        one=True
    )
    event_category = event_category_row["name"] if event_category_row else "General"
    event_activity = request.form.get("event_activity", "").strip()
    selected_option = query_db(
        "SELECT 1 FROM event_registration_options WHERE event_id=? AND name=?",
        (event_id, event_activity),
        one=True
    )
    if not selected_option:
        flash("Choose a valid category for this event.", "danger")
        return redirect(url_for("student_event", event_id=event_id))
    registration_mode = "Team" if is_group_activity(event_activity) else "Solo"
    leader_roll = request.form.get("leader_roll_number", "").strip().upper()
    if not leader_roll:
        flash("Enter the team leader's roll number.", "danger")
        return redirect(url_for("student_event", event_id=event_id))

    team_name = ""
    members = [(student["name"], leader_roll)]
    if registration_mode == "Team":
        team_name = request.form.get("team_name", "").strip()
        if not team_name:
            flash("Enter a team name.", "danger")
            return redirect(url_for("student_event", event_id=event_id))

        for index in range(1, 4):
            member_name = request.form.get(f"member_{index}_name", "").strip()
            member_roll = request.form.get(f"member_{index}_roll_number", "").strip().upper()
            if not member_name or not member_roll:
                flash("Enter the name and roll number of every team member.", "danger")
                return redirect(url_for("student_event", event_id=event_id))
            members.append((member_name, member_roll))

    roll_numbers = [roll_number for _, roll_number in members]
    if len(set(roll_numbers)) != len(roll_numbers):
        flash("Each participant must have a different roll number.", "danger")
        return redirect(url_for("student_event", event_id=event_id))

    conn = get_db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if is_registration_closed(event["event_date"]):
            conn.rollback()
            flash("Registration is closed one day before the event.", "warning")
            return redirect(url_for("student_event", event_id=event_id))
        active_categories = conn.execute(
            """
            SELECT DISTINCT event_category
            FROM registrations
            WHERE student_id=? AND status IN ('Pending','Approved')
              AND event_category != ''
            """,
            (session["user_id"],)
        ).fetchall()
        registered_categories = {row["event_category"] for row in active_categories}
        duplicate_activity = conn.execute(
            """
            SELECT 1 FROM registrations
            WHERE event_id=? AND student_id=? AND event_category=?
              AND event_activity=? AND status IN ('Pending','Approved')
            LIMIT 1
            """,
            (event_id, session["user_id"], event_category, event_activity)
        ).fetchone()
        if duplicate_activity:
            conn.rollback()
            flash("You are already registered for this activity.", "warning")
            return redirect(url_for("student_event", event_id=event_id))

        if (
            event_category not in registered_categories
            and len(registered_categories) >= MAX_EVENT_CATEGORIES_PER_STUDENT
        ):
            conn.rollback()
            flash(
                f"You can register in a maximum of {MAX_EVENT_CATEGORIES_PER_STUDENT} "
                "different event categories.",
                "warning"
            )
            return redirect(url_for("student_event", event_id=event_id))

        team_id = None
        if registration_mode == "Team":
            team_cursor = conn.execute(
                "INSERT INTO teams(event_id,team_name,captain_id) VALUES (?,?,?)",
                (event_id, team_name, session["user_id"])
            )
            team_id = team_cursor.lastrowid
            conn.execute(
                "INSERT INTO team_members(team_id,student_id) VALUES (?,?)",
                (team_id, session["user_id"])
            )

        cursor = conn.execute(
            """
            INSERT INTO registrations(
                event_id,student_id,team_id,registration_mode,event_category,event_activity,status
            )
            VALUES (?,?,?,?,?,?,'Pending')
            """,
            (event_id, session["user_id"], team_id, registration_mode,event_category,event_activity)
        )
        registration_id = cursor.lastrowid
        conn.executemany(
            """
            INSERT INTO event_registration_members(
                event_id,registration_id,student_name,roll_number
            ) VALUES (?,?,?,?)
            """,
            [
                (event_id, registration_id, name, roll_number)
                for name, roll_number in members
            ]
        )
        conn.commit()
        flash("Registration submitted for approval.", "success")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash(
            "Registration could not be submitted. Check that you are not already registered, "
            "the team name is available, and every roll number is unique.",
            "warning"
        )
    finally:
        conn.close()
    return redirect(url_for("student_event", event_id=event_id))


@app.route("/student/unregister/<int:registration_id>", methods=["POST"])
@role_required("student")
def unregister_event(registration_id):
    conn = get_db()
    try:
        registration = conn.execute(
                """
                SELECT id,event_id,team_id,status FROM registrations
                WHERE id=? AND student_id=?
                """,
                (registration_id, session["user_id"])
        ).fetchone()
        if not registration:
                abort(404)
        event_id = registration["event_id"]
        if registration["status"] == "Pending":
                conn.execute("DELETE FROM registrations WHERE id=?", (registration_id,))
                if registration["team_id"]:
                    conn.execute("DELETE FROM teams WHERE id=?", (registration["team_id"],))
                conn.commit()
                flash("Your pending registration has been cancelled.", "success")
        elif registration["status"] == "Approved":
                flash("Approved registrations cannot be cancelled here.", "warning")
        else:
                flash("Rejected registrations cannot be cancelled.", "warning")
    finally:
        conn.close()
    return redirect(url_for("student_event", event_id=event_id))


@app.route("/student/teams", methods=["GET", "POST"])
@role_required("student")
def student_teams():
    flash("Team registration is no longer available. Register individually from an event page.", "info")
    return redirect(url_for("student_events"))


@app.route("/student/team/<int:team_id>/join", methods=["POST"])
@role_required("student")
def join_team(team_id):
    flash("Team registration is no longer available. Register individually from an event page.", "info")
    return redirect(url_for("student_events"))


@app.route("/student/my-registrations")
@role_required("student")
def my_registrations():
    regs = query_db("""
        SELECT r.*,e.title,e.event_date,e.status AS event_status,t.team_name,
               f.id AS feedback_id,
               (SELECT group_concat(res.position || CASE WHEN res.remarks<>'' THEN ' - ' || res.remarks ELSE '' END, '; ')
                FROM results res
                WHERE res.event_id=r.event_id) AS result_summary
        FROM registrations r
        JOIN events e ON e.id=r.event_id
        LEFT JOIN teams t ON t.id=r.team_id
        LEFT JOIN feedback f ON f.event_id=e.id AND f.student_id=r.student_id
        WHERE r.student_id=? ORDER BY r.id DESC
    """, (session["user_id"],))
    return render_template("student/registrations.html", registrations=regs)


@app.route("/student/feedback/<int:event_id>", methods=["GET", "POST"])
@role_required("student")
def student_feedback(event_id):
    sid = session["user_id"]
    eligible = query_db(
        "SELECT id,title,status FROM events WHERE id=? AND status='Completed'",
        (event_id,),
        one=True
    )
    reg = query_db("""
        SELECT id FROM registrations
        WHERE event_id=? AND student_id=? AND status='Approved'
    """, (event_id, sid), one=True)

    if not eligible or not reg:
        flash("Feedback is available only for completed approved events.", "warning")
        return redirect(url_for("student_dashboard"))

    if request.method == "POST":
        try:
            rating = int(request.form.get("rating", 5))
        except (TypeError, ValueError):
            rating = 5
        if rating < 1 or rating > 5:
            flash("Rating must be between 1 and 5.", "danger")
            return redirect(url_for("student_feedback", event_id=event_id))

        comment = request.form.get("comment", "").strip()
        conn = get_db()
        try:
            conn.execute("""
                INSERT INTO feedback(event_id,student_id,rating,comment)
                VALUES (?,?,?,?)
                ON CONFLICT(event_id,student_id)
                DO UPDATE SET rating=excluded.rating, comment=excluded.comment
            """, (event_id, sid, rating, comment))
            conn.commit()
        finally:
            conn.close()

        flash("Feedback submitted.", "success")
        return redirect(url_for("student_dashboard"))

    feedback = query_db(
        "SELECT rating,comment FROM feedback WHERE event_id=? AND student_id=?",
        (event_id, sid),
        one=True
    )
    return render_template("student/feedback.html", event=eligible, feedback=feedback)


init_db()
start_event_reminder_scheduler()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
