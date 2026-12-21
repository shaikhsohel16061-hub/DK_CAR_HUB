from flask import Flask, render_template, request, redirect, url_for, session, jsonify, Response, send_from_directory
from werkzeug.utils import secure_filename
import sqlite3
import os
import time
import json
import hashlib
import hmac
import threading
import urllib.request
import urllib.error
import cloudinary
import cloudinary.uploader

try:
    import psycopg2
except ImportError:
    psycopg2 = None

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "DK_AUTO_HUB_PROD_SECRET_2026")

# Enforce non-permanent session cookie (expires when browser closes)
app.config["SESSION_PERMANENT"] = False
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL and psycopg2 is not None)

DATA_DIR = os.environ.get("DATA_DIR", ".")
if not USE_POSTGRES:
    os.makedirs(DATA_DIR, exist_ok=True)

DB_NAME = os.path.join(DATA_DIR, "dk_auto_hub.db")
UPLOAD_FOLDER = os.path.join("static", "uploads")
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 36 * 1024 * 1024

os.makedirs(UPLOAD_FOLDER, exist_ok=True)


# ==================================
# DATABASE CONNECTION & QUERY ADAPTER
# ==================================

INSERT_ID_TABLES = (
    "INTO users",
    "INTO sell_requests",
    "INTO inventory",
    "INTO vehicle_photos",
    "INTO buyer_inquiries",
)


class DBCursor:
    def __init__(self, cur, is_postgres):
        self._cur = cur
        self._is_postgres = is_postgres
        self.lastrowid = getattr(cur, "lastrowid", None)

    def _adapt_sql(self, sql):
        if self._is_postgres:
            return sql.replace("?", "%s")
        return sql

    def execute(self, sql, params=()):
        adapted = self._adapt_sql(sql)
        upper_sql = adapted.strip().upper()
        if (
            self._is_postgres
            and upper_sql.startswith("INSERT")
            and "RETURNING" not in upper_sql
            and any(tbl in adapted for tbl in INSERT_ID_TABLES)
        ):
            adapted_ret = f"{adapted.rstrip().rstrip(';')} RETURNING id"
            self._cur.execute(adapted_ret, params)
            row = self._cur.fetchone()
            if row:
                self.lastrowid = row[0]
            return self

        self._cur.execute(adapted, params)
        self.lastrowid = getattr(self._cur, "lastrowid", None)
        return self

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()


class DBConnection:
    def __init__(self, conn, is_postgres):
        self._conn = conn
        self._is_postgres = is_postgres

    def cursor(self):
        return DBCursor(self._conn.cursor(), self._is_postgres)

    def execute(self, sql, params=()):
        cur = self.cursor()
        return cur.execute(sql, params)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        if hasattr(self._conn, "rollback"):
            self._conn.rollback()

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass


def _connect_raw():
    if USE_POSTGRES:
        conn_str = DATABASE_URL
        if "sslmode=" not in conn_str:
            sep = "&" if "?" in conn_str else "?"
            conn_str = f"{conn_str}{sep}sslmode=require"
        return psycopg2.connect(conn_str, connect_timeout=10), True
    return sqlite3.connect(DB_NAME), False


def get_db():
    try:
        raw_conn, is_pg = _connect_raw()
        return DBConnection(raw_conn, is_pg)
    except Exception:
        if USE_POSTGRES:
            time.sleep(0.4)
            raw_conn, is_pg = _connect_raw()
            return DBConnection(raw_conn, is_pg)
        raise


# ==================================
# CLOUDINARY CONFIGURATION & HELPER
# ==================================

CLOUDINARY_CLOUD_NAME = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
CLOUDINARY_API_KEY = os.environ.get("CLOUDINARY_API_KEY", "").strip()
CLOUDINARY_API_SECRET = os.environ.get("CLOUDINARY_API_SECRET", "").strip()

CLOUDINARY_ENABLED = bool(CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET)

if CLOUDINARY_ENABLED:
    cloudinary.config(
        cloud_name=CLOUDINARY_CLOUD_NAME,
        api_key=CLOUDINARY_API_KEY,
        api_secret=CLOUDINARY_API_SECRET,
        secure=True,
    )


def save_car_photo(file_storage, prefix="", folder="dk-car-hub/cars"):
    """Uploads car photo to Cloudinary when configured, with local static/uploads fallback."""
    if not file_storage or not file_storage.filename or not file_storage.filename.strip():
        return ""

    clean_name = secure_filename(file_storage.filename) or "car_photo.jpg"
    if not os.path.splitext(clean_name)[1]:
        clean_name = f"{clean_name}.jpg"

    if CLOUDINARY_ENABLED:
        try:
            file_storage.stream.seek(0)
            result = cloudinary.uploader.upload(file_storage, folder=folder)
            secure_url = (result or {}).get("secure_url", "").strip()
            if secure_url:
                return secure_url
        except Exception as exc:
            app.logger.warning(f"Cloudinary upload failed, falling back to local storage: {exc}")

    saved_name = f"{prefix}{clean_name}" if prefix else f"{int(time.time())}_{clean_name}"
    save_path = os.path.join(app.config["UPLOAD_FOLDER"], saved_name)
    file_storage.stream.seek(0)
    file_storage.save(save_path)
    if os.path.exists(save_path) and os.path.getsize(save_path) > 0:
        return saved_name
    return ""


# ==================================
# TELEGRAM ADMIN NOTIFICATION HELPER
# ==================================

def send_telegram_sell_alert(req_id, seller_name, seller_mobile, brand, model, reg_year,
                             fuel_type, transmission, km_driven, owner_type, location,
                             asking_price, photo_count, photo_url=""):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return

    text = (
        "🚗 New Sell Request - DK CAR HUB\n"
        f"Request ID: #{req_id}\n"
        f"City: {location or 'N/A'}\n"
        f"Car: {reg_year} {brand} {model}\n"
        f"Fuel / Trans: {fuel_type or 'N/A'} / {transmission or 'N/A'}\n"
        f"KM Driven: {km_driven or 'N/A'} | {owner_type or '1st Owner'}\n"
        f"Expected Price: ₹{asking_price or 'N/A'}\n"
        f"Seller: {seller_name} ({seller_mobile})\n"
        f"Photos: {photo_count}"
    )

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            resp.read()
    except (urllib.error.URLError, TimeoutError, Exception) as exc:
        app.logger.warning(f"Telegram notification failed: {exc}")


# ==================================
# STRICT ADMIN AUTHENTICATION & CACHE GUARD
# ==================================

def get_admin_credentials():
    admin_email = os.environ.get("ADMIN_EMAIL", "shaikhsohel16061@gmail.com").strip().lower()
    admin_pass = os.environ.get("ADMIN_PASSWORD", "Tech@46615").strip()
    return admin_email, admin_pass


def compute_admin_signature():
    admin_email, admin_pass = get_admin_credentials()
    raw = f"{admin_email}:{admin_pass}:{app.secret_key}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def is_strict_admin():
    if session.get("role") != "admin" or session.get("admin") is not True:
        return False
    token = session.get("admin_sig", "")
    expected = compute_admin_signature()
    return bool(token) and hmac.compare_digest(str(token), expected)


_TABLES_READY = False
_TABLES_LOCK = threading.Lock()


def ensure_tables():
    global _TABLES_READY
    if _TABLES_READY:
        return
    with _TABLES_LOCK:
        if _TABLES_READY:
            return
        create_tables()
        _TABLES_READY = True


@app.before_request
def enforce_admin_route_guard():
    session.permanent = False
    try:
        ensure_tables()
    except Exception as exc:
        app.logger.warning(f"ensure_tables deferred: {exc}")

    path = request.path or ""
    if path.startswith("/admin") and path != "/admin-login":
        if not is_strict_admin():
            session.clear()
            return redirect(url_for("login", admin=1))


@app.after_request
def prevent_sensitive_caching(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# ==================================
# CREATE & MIGRATE TABLES
# ==================================

def create_tables():
    conn = get_db()
    cursor = conn.cursor()
    pk = "SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"

    try:
        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS users (
            id {pk},
            name TEXT,
            mobile TEXT,
            email TEXT DEFAULT '',
            city TEXT DEFAULT '',
            address TEXT DEFAULT '',
            preferred_budget TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS sell_requests (
            id {pk},
            seller_name TEXT,
            seller_mobile TEXT,
            brand TEXT,
            model TEXT,
            reg_year TEXT,
            fuel_type TEXT,
            transmission TEXT,
            km_driven TEXT,
            owner_type TEXT,
            location TEXT,
            description TEXT,
            asking_price TEXT,
            final_price TEXT,
            photo_name TEXT,
            status TEXT DEFAULT 'Pending'
        )
        """)

        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS inventory (
            id {pk},
            source TEXT,
            seller_name TEXT,
            seller_mobile TEXT,
            brand TEXT,
            model TEXT,
            reg_year TEXT,
            fuel_type TEXT,
            transmission TEXT,
            km_driven TEXT,
            owner_type TEXT,
            location TEXT,
            description TEXT,
            selling_price TEXT,
            photo_name TEXT,
            status TEXT DEFAULT 'Published',
            request_id INTEGER
        )
        """)

        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS vehicle_photos (
            id {pk},
            request_id INTEGER,
            file_name TEXT,
            inventory_id INTEGER
        )
        """)

        cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS buyer_inquiries (
            id {pk},
            buyer_name TEXT,
            buyer_mobile TEXT,
            car_name TEXT,
            buyer_location TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.commit()

        if USE_POSTGRES:
            alter_stmts = [
                "ALTER TABLE inventory ADD COLUMN IF NOT EXISTS request_id INTEGER",
                "ALTER TABLE vehicle_photos ADD COLUMN IF NOT EXISTS inventory_id INTEGER",
                "ALTER TABLE buyer_inquiries ADD COLUMN IF NOT EXISTS buyer_location TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS city TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS address TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS preferred_budget TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS notes TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            ]
        else:
            alter_stmts = [
                "ALTER TABLE inventory ADD COLUMN request_id INTEGER",
                "ALTER TABLE vehicle_photos ADD COLUMN inventory_id INTEGER",
                "ALTER TABLE buyer_inquiries ADD COLUMN buyer_location TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN email TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN city TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN address TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN preferred_budget TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN notes TEXT DEFAULT ''",
                "ALTER TABLE users ADD COLUMN updated_at TIMESTAMP",
            ]

        for stmt in alter_stmts:
            try:
                cursor.execute(stmt)
                conn.commit()
            except Exception:
                conn.rollback()
    finally:
        conn.close()


try:
    ensure_tables()
except Exception as exc:
    app.logger.warning(f"Initial table setup deferred: {exc}")


# ==================================
# HELPERS: FORM FIELDS & BUYER LEAD RECORDING
# ==================================

def pick_form_value(form, *keys, default=""):
    for key in keys:
        val = form.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default


def clean_description(raw_value):
    text = ("" if raw_value is None else str(raw_value)).strip()
    if text.lower() in ("none", "null"):
        return ""
    return text


def record_buyer_lead(conn, buyer_name, buyer_mobile, car_name, buyer_location):
    buyer_name = (buyer_name or "").strip() or "Registered Buyer"
    buyer_mobile = (buyer_mobile or "").strip()
    car_name = (car_name or "").strip() or "Browsing Buy Cars"
    buyer_location = (buyer_location or "").strip() or "All Cities"

    if not buyer_mobile:
        return

    if car_name != "Browsing Buy Cars":
        generic_row = conn.execute(
            "SELECT id FROM buyer_inquiries WHERE buyer_mobile=? AND car_name='Browsing Buy Cars'",
            (buyer_mobile,)
        ).fetchone()
        if generic_row:
            conn.execute(
                """
                UPDATE buyer_inquiries
                SET buyer_name=?, car_name=?, buyer_location=?, created_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (buyer_name, car_name, buyer_location, generic_row[0])
            )
            return

    existing = conn.execute(
        "SELECT id FROM buyer_inquiries WHERE buyer_mobile=? AND car_name=?",
        (buyer_mobile, car_name)
    ).fetchone()

    if existing:
        conn.execute(
            """
            UPDATE buyer_inquiries
            SET buyer_name=?, buyer_location=?, created_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (buyer_name, buyer_location, existing[0])
        )
    else:
        conn.execute(
            """
            INSERT INTO buyer_inquiries (buyer_name, buyer_mobile, car_name, buyer_location)
            VALUES (?, ?, ?, ?)
            """,
            (buyer_name, buyer_mobile, car_name, buyer_location)
        )


# ==================================
# HELPER: BUILD PHOTOS MAP (UP TO 6 PHOTOS)
# ==================================

def get_extra_photos_map(conn, vehicles):
    extra_rows = conn.execute(
        "SELECT request_id, inventory_id, file_name FROM vehicle_photos ORDER BY id ASC"
    ).fetchall()

    photos_by_req = {}
    photos_by_inv = {}
    for req_id, inv_id, fname in extra_rows:
        if req_id:
            photos_by_req.setdefault(req_id, []).append(fname)
        if inv_id:
            photos_by_inv.setdefault(inv_id, []).append(fname)

    extra_photos_map = {}
    for car in vehicles:
        inv_id_int = car[0]
        inv_id = str(inv_id_int)
        linked_req_id = car[16] if len(car) > 16 and car[16] else None

        combined_extra = []
        if linked_req_id:
            for p in photos_by_req.get(linked_req_id, []):
                if p not in combined_extra:
                    combined_extra.append(p)
        for p in photos_by_inv.get(inv_id_int, []):
            if p not in combined_extra:
                combined_extra.append(p)

        extra_photos_map[inv_id] = combined_extra[:5]

    return extra_photos_map


def get_all_photos_map(conn, vehicles):
    extra_map = get_extra_photos_map(conn, vehicles)
    all_map = {}
    for car in vehicles:
        inv_id = str(car[0])
        primary = car[14]
        combined = []
        if primary:
            combined.append(primary)
        for p in extra_map.get(inv_id, []):
            if p not in combined and len(combined) < 6:
                combined.append(p)
        all_map[inv_id] = combined
    return all_map


# ==================================
# PWA MANIFEST, SERVICE WORKER & ASSETLINKS
# ==================================

@app.route("/.well-known/assetlinks.json")
def assetlinks():
    return send_from_directory("static", "assetlinks.json", mimetype="application/json")


@app.route("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json", mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    response = send_from_directory("static", "sw.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    return response


# ==================================
# 1. LOGIN & HOME
# ==================================

@app.route("/", methods=["GET", "POST"])
def login():
    admin_error = None
    show_admin = request.args.get("admin") == "1"

    if request.method == "POST":
        login_role = request.form.get("login_role", "user")

        if login_role == "admin":
            show_admin = True
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "").strip()

            admin_email, admin_pass = get_admin_credentials()

            if hmac.compare_digest(email, admin_email) and hmac.compare_digest(password, admin_pass):
                session.clear()
                session.permanent = False
                session["admin"] = True
                session["role"] = "admin"
                session["admin_sig"] = compute_admin_signature()
                return redirect(url_for("admin"))
            else:
                session.clear()
                admin_error = "Invalid admin credentials"
        else:
            name = request.form.get("name", "").strip()
            mobile = request.form.get("mobile", "").strip()

            conn = get_db()
            try:
                existing = conn.execute("SELECT id FROM users WHERE mobile=?", (mobile,)).fetchone()
                if existing:
                    try:
                        conn.execute(
                            "UPDATE users SET name=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                            (name, existing[0])
                        )
                    except Exception:
                        conn.rollback()
                        conn.execute("UPDATE users SET name=? WHERE id=?", (name, existing[0]))
                else:
                    conn.execute("INSERT INTO users (name, mobile) VALUES (?, ?)", (name, mobile))
                conn.commit()
            except Exception as exc:
                conn.rollback()
                app.logger.error(f"Login user upsert failed: {exc}")
                return render_template("login.html", admin_error="Service temporarily unavailable. Please try again.", show_admin=False), 500
            finally:
                conn.close()

            session.clear()
            session.permanent = False
            session["role"] = "user"
            session["name"] = name
            session["mobile"] = mobile

            return redirect(url_for("home"))

    return render_template("login.html", admin_error=admin_error, show_admin=show_admin)


@app.route("/home")
def home():
    if not session.get("mobile") and not is_strict_admin():
        return redirect(url_for("login"))

    return render_template(
        "home.html",
        user_name=session.get("name", ""),
        user_mobile=session.get("mobile", ""),
        is_admin=is_strict_admin()
    )


@app.route("/api/profile", methods=["GET", "POST"])
def user_profile_api():
    mobile = (session.get("mobile") or "").strip()
    if not mobile:
        return jsonify({"error": "Not logged in as a user"}), 401

    conn = get_db()
    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            name = (data.get("name") or session.get("name") or "").strip()
            email = (data.get("email") or "").strip()
            city = (data.get("city") or "").strip()
            address = (data.get("address") or "").strip()
            preferred_budget = (data.get("preferred_budget") or "").strip()
            notes = (data.get("notes") or "").strip()

            existing = conn.execute("SELECT id FROM users WHERE mobile=?", (mobile,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE users
                    SET name=?, email=?, city=?, address=?, preferred_budget=?, notes=?, updated_at=CURRENT_TIMESTAMP
                    WHERE mobile=?
                    """,
                    (name, email, city, address, preferred_budget, notes, mobile)
                )
            else:
                conn.execute(
                    """
                    INSERT INTO users (name, mobile, email, city, address, preferred_budget, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (name, mobile, email, city, address, preferred_budget, notes)
                )
            conn.commit()
            session["name"] = name
            return jsonify({"status": "ok"})

        row = conn.execute(
            """
            SELECT id, name, mobile, email, city, address, preferred_budget, notes, updated_at
            FROM users
            WHERE mobile=?
            ORDER BY id DESC LIMIT 1
            """,
            (mobile,)
        ).fetchone()

        profile = {
            "id": row[0] if row else None,
            "name": (row[1] if row and row[1] else session.get("name", "")),
            "mobile": mobile,
            "email": row[3] if row and row[3] else "",
            "city": row[4] if row and row[4] else "",
            "address": row[5] if row and row[5] else "",
            "preferred_budget": row[6] if row and row[6] else "",
            "notes": row[7] if row and row[7] else "",
            "updated_at": str(row[8]) if row and row[8] else "",
        }
        return jsonify({"profile": profile})
    finally:
        conn.close()


@app.route("/admin/user-profile")
def admin_user_profile():
    if not is_strict_admin():
        return jsonify({"error": "Unauthorized"}), 403

    mobile = (request.args.get("mobile") or "").strip()
    digits = "".join(ch for ch in mobile if ch.isdigit())
    tail10 = digits[-10:] if len(digits) >= 10 else digits

    conn = get_db()
    try:
        row = conn.execute(
            """
            SELECT id, name, mobile, email, city, address, preferred_budget, notes, updated_at
            FROM users
            WHERE mobile=? OR mobile LIKE ?
            ORDER BY id DESC LIMIT 1
            """,
            (mobile, f"%{tail10}" if tail10 else mobile)
        ).fetchone()

        if not row:
            return jsonify({
                "profile": {
                    "name": (request.args.get("name") or "User"),
                    "mobile": mobile,
                    "email": "",
                    "city": "",
                    "address": "",
                    "preferred_budget": "",
                    "notes": "",
                    "updated_at": "",
                }
            })

        return jsonify({
            "profile": {
                "id": row[0],
                "name": row[1] or "",
                "mobile": row[2] or mobile,
                "email": row[3] or "",
                "city": row[4] or "",
                "address": row[5] or "",
                "preferred_budget": row[6] or "",
                "notes": row[7] or "",
                "updated_at": str(row[8]) if row[8] else "",
            }
        })
    finally:
        conn.close()


# ==================================
# 2. BUY DISCOVERY HUB (/buy) & FULL CATALOG (/cars)
# ==================================

@app.route("/buy")
def buy():
    if not session.get("mobile") and not is_strict_admin():
        return redirect(url_for("login"))

    admin_flag = is_strict_admin()
    conn = get_db()
    try:
        if not admin_flag and session.get("mobile"):
            record_buyer_lead(
                conn,
                session.get("name", ""),
                session.get("mobile", ""),
                "Browsing Buy Cars",
                request.args.get("city", "All Cities")
            )
            conn.commit()

        vehicles = conn.execute(
            "SELECT * FROM inventory WHERE status IN ('Published', 'Sold') ORDER BY id DESC"
        ).fetchall()

        extra_photos_map = get_extra_photos_map(conn, vehicles)
        all_photos_map = get_all_photos_map(conn, vehicles)
    finally:
        conn.close()

    return render_template(
        "buy.html",
        vehicles=vehicles,
        extra_photos_map=extra_photos_map,
        all_photos_map=all_photos_map,
        is_admin=admin_flag
    )


@app.route("/cars")
def cars():
    if not session.get("mobile") and not is_strict_admin():
        return redirect(url_for("login"))

    admin_flag = is_strict_admin()
    conn = get_db()
    try:
        if not admin_flag and session.get("mobile"):
            selected_city = request.args.get("city") or request.args.get("location") or "All Cities"
            record_buyer_lead(
                conn,
                session.get("name", ""),
                session.get("mobile", ""),
                "Browsing Buy Cars",
                selected_city
            )
            conn.commit()

        vehicles = conn.execute(
            "SELECT * FROM inventory WHERE status IN ('Published', 'Sold') ORDER BY id DESC"
        ).fetchall()

        brands = conn.execute("""
            SELECT DISTINCT brand
            FROM inventory
            WHERE status IN ('Published', 'Sold') AND brand IS NOT NULL AND brand != ''
            ORDER BY brand
        """).fetchall()

        locations = conn.execute("""
            SELECT DISTINCT location
            FROM inventory
            WHERE status IN ('Published', 'Sold') AND location IS NOT NULL AND location != ''
            ORDER BY location
        """).fetchall()

        extra_photos_map = get_extra_photos_map(conn, vehicles)
        all_photos_map = get_all_photos_map(conn, vehicles)
    finally:
        conn.close()

    return render_template(
        "cars.html",
        vehicles=vehicles,
        locations=locations,
        brands=brands,
        extra_photos_map=extra_photos_map,
        all_photos_map=all_photos_map,
        is_admin=admin_flag
    )


# ==================================
# ADMIN-ONLY ACTIONS ON BUY / CATALOG PAGE
# ==================================

@app.route("/admin/inventory/edit/<int:vehicle_id>", methods=["POST"])
def admin_edit_inventory(vehicle_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    next_page = request.form.get("next_page", "/cars")
    description = clean_description(request.form.get("description", ""))

    conn = get_db()
    try:
        conn.execute(
            """
            UPDATE inventory
            SET
                brand=?,
                model=?,
                reg_year=?,
                fuel_type=?,
                transmission=?,
                km_driven=?,
                owner_type=?,
                location=?,
                selling_price=?,
                description=?
            WHERE id=?
            """,
            (
                request.form.get("brand", "").strip(),
                request.form.get("model", "").strip(),
                request.form.get("reg_year", "").strip(),
                request.form.get("fuel_type", "").strip(),
                request.form.get("transmission", "").strip(),
                request.form.get("km_driven", "").strip(),
                request.form.get("owner_type", "1st Owner").strip(),
                request.form.get("location", "").strip(),
                request.form.get("selling_price", "").strip(),
                description,
                vehicle_id
            )
        )
        conn.commit()
    finally:
        conn.close()
    return redirect(next_page)


@app.route("/admin/inventory/upload-photos/<int:vehicle_id>", methods=["POST"])
def admin_upload_inventory_photos(vehicle_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    next_page = request.form.get("next_page", "/cars")
    files = [f for f in request.files.getlist("extra_photos") if f and f.filename]
    conn = get_db()
    try:
        car = conn.execute("SELECT photo_name, request_id FROM inventory WHERE id=?", (vehicle_id,)).fetchone()
        if car:
            primary_photo, req_id = car[0], car[1]
            existing_rows = conn.execute(
                "SELECT DISTINCT file_name FROM vehicle_photos WHERE inventory_id=? OR (request_id IS NOT NULL AND request_id=?)",
                (vehicle_id, req_id)
            ).fetchall()
            current_count = (1 if primary_photo else 0) + len(existing_rows)
            remaining_slots = max(0, 6 - current_count)
            base_ts = int(time.time())

            for idx, photo in enumerate(files[:remaining_slots]):
                saved_ref = save_car_photo(photo, prefix=f"{base_ts}_{idx}_", folder="dk-car-hub/inventory")
                if not saved_ref:
                    continue

                if not primary_photo and idx == 0:
                    conn.execute("UPDATE inventory SET photo_name=? WHERE id=?", (saved_ref, vehicle_id))
                    primary_photo = saved_ref
                else:
                    conn.execute(
                        "INSERT INTO vehicle_photos (request_id, file_name, inventory_id) VALUES (?, ?, ?)",
                        (req_id, saved_ref, vehicle_id)
                    )

        conn.commit()
    finally:
        conn.close()
    return redirect(next_page)


@app.route("/admin/inventory/toggle-sold/<int:vehicle_id>")
def admin_toggle_sold(vehicle_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    next_page = request.args.get("next", "/cars")
    conn = get_db()
    try:
        row = conn.execute("SELECT status FROM inventory WHERE id=?", (vehicle_id,)).fetchone()
        if row:
            new_status = "Published" if row[0] == "Sold" else "Sold"
            conn.execute("UPDATE inventory SET status=? WHERE id=?", (new_status, vehicle_id))
            conn.commit()
    finally:
        conn.close()
    return redirect(next_page)


@app.route("/admin/inventory/delete/<int:vehicle_id>")
def admin_delete_inventory(vehicle_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    next_page = request.args.get("next", "/cars")
    conn = get_db()
    try:
        conn.execute("DELETE FROM inventory WHERE id=?", (vehicle_id,))
        conn.commit()
    finally:
        conn.close()
    return redirect(next_page)


@app.route("/track-buyer", methods=["POST"])
def track_buyer():
    if is_strict_admin():
        return jsonify({"status": "skipped_admin"})

    data = request.get_json(silent=True)
    if not data:
        try:
            raw_body = request.get_data(as_text=True)
            data = json.loads(raw_body) if raw_body else {}
        except Exception:
            data = {}

    car_name = (data.get("car") or "Browsing Buy Cars").strip()
    buyer_location = (data.get("location") or "All Cities").strip()
    buyer_name = (session.get("name") or "").strip()
    buyer_mobile = (session.get("mobile") or "").strip()

    if not buyer_mobile:
        return jsonify({"status": "no_mobile"})

    conn = get_db()
    try:
        record_buyer_lead(conn, buyer_name, buyer_mobile, car_name, buyer_location)
        conn.commit()
    finally:
        conn.close()
    return jsonify({"status": "ok"})


# ==================================
# 3. SELL CAR PAGE (/sell) — MOBILE-SAFE UPLOAD & FIELDS
# ==================================

@app.route("/sell", methods=["GET", "POST"])
def sell():
    if not session.get("mobile") and not is_strict_admin():
        return redirect(url_for("login"))

    if request.method == "POST":
        uploaded_files = []
        for field_key in ("photos", "photos[]", "photo", "images", "image"):
            for f in request.files.getlist(field_key):
                if f and f.filename and f.filename.strip():
                    uploaded_files.append(f)

        saved_names = []
        base_ts = int(time.time())
        for idx, photo in enumerate(uploaded_files[:6]):
            saved_ref = save_car_photo(photo, prefix=f"{base_ts}_{idx}_", folder="dk-car-hub/sell-requests")
            if saved_ref:
                saved_names.append(saved_ref)

        photo_name = saved_names[0] if saved_names else ""
        extra_names = saved_names[1:6]

        seller_name = (
            pick_form_value(request.form, "seller_name", "name", "owner_name")
            or session.get("name", "")
            or "Mobile Seller"
        )
        seller_mobile = (
            pick_form_value(request.form, "seller_mobile", "mobile", "phone", "contact")
            or session.get("mobile", "")
        )
        brand = pick_form_value(request.form, "brand", "car_brand", "make")
        model = pick_form_value(request.form, "model", "car_model", "variant")
        reg_year = pick_form_value(request.form, "reg_year", "year", "mfg_year")
        fuel_type = pick_form_value(request.form, "fuel_type", "fuel")
        transmission = pick_form_value(request.form, "transmission", "gearbox")
        km_driven = pick_form_value(request.form, "km_driven", "kms", "km")
        owner_type = pick_form_value(request.form, "owner_type", "owners", "owner", default="1st Owner")
        location = pick_form_value(request.form, "location", "city")
        description = clean_description(pick_form_value(request.form, "description", "notes", "remarks"))
        asking_price = pick_form_value(request.form, "asking_price", "price", "expected_price")
        final_price = pick_form_value(request.form, "final_price", default=asking_price)

        conn = get_db()
        try:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO sell_requests (
                    seller_name, seller_mobile,
                    brand, model, reg_year,
                    fuel_type, transmission,
                    km_driven, owner_type,
                    location, description,
                    asking_price, final_price,
                    photo_name, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending')
                """,
                (
                    seller_name,
                    seller_mobile,
                    brand,
                    model,
                    reg_year,
                    fuel_type,
                    transmission,
                    km_driven,
                    owner_type,
                    location,
                    description,
                    asking_price,
                    final_price,
                    photo_name
                )
            )
            new_req_id = cursor.lastrowid

            for extra_file in extra_names:
                cursor.execute(
                    "INSERT INTO vehicle_photos (request_id, file_name) VALUES (?, ?)",
                    (new_req_id, extra_file)
                )

            conn.commit()
        finally:
            conn.close()

        send_telegram_sell_alert(
            req_id=new_req_id,
            seller_name=seller_name,
            seller_mobile=seller_mobile,
            brand=brand,
            model=model,
            reg_year=reg_year,
            fuel_type=fuel_type,
            transmission=transmission,
            km_driven=km_driven,
            owner_type=owner_type,
            location=location,
            asking_price=asking_price,
            photo_count=len(saved_names),
            photo_url=photo_name,
        )

        return render_template("sell.html", success=True, photo_count=len(saved_names))

    return render_template("sell.html", success=False, photo_count=0)


# ==================================
# 4. ADMIN LOGIN & 4-PAGE ADMIN CONTROL CENTER
# ==================================

@app.route("/admin-login", methods=["GET", "POST"])
def admin_login():
    session.clear()
    return redirect(url_for("login", admin=1))


def render_admin_tab(active_tab):
    conn = get_db()
    try:
        users = conn.execute("""
            SELECT MIN(id) as id, MAX(name) as name, mobile
            FROM users
            WHERE mobile IS NOT NULL AND mobile != ''
            GROUP BY mobile
            ORDER BY id DESC
        """).fetchall()

        active_sell_requests = conn.execute(
            "SELECT * FROM sell_requests WHERE status != 'Listed' ORDER BY id DESC"
        ).fetchall()

        all_sell_requests = conn.execute("SELECT * FROM sell_requests ORDER BY id DESC").fetchall()

        unique_sellers = conn.execute("""
            SELECT MIN(id) as id, MAX(seller_name) as seller_name, seller_mobile,
                   STRING_AGG(brand || ' ' || model, ', ') as cars
            FROM sell_requests
            WHERE seller_mobile IS NOT NULL AND seller_mobile != ''
            GROUP BY seller_mobile
            ORDER BY id DESC
        """ if USE_POSTGRES else """
            SELECT MIN(id) as id, MAX(seller_name) as seller_name, seller_mobile,
                   GROUP_CONCAT(brand || ' ' || model, ', ') as cars
            FROM sell_requests
            WHERE seller_mobile IS NOT NULL AND seller_mobile != ''
            GROUP BY seller_mobile
            ORDER BY id DESC
        """).fetchall()

        unique_buyers = conn.execute("""
            SELECT MIN(id) as id, MAX(buyer_name) as buyer_name, buyer_mobile,
                   STRING_AGG(car_name, ', ') as cars
            FROM buyer_inquiries
            WHERE buyer_mobile IS NOT NULL AND buyer_mobile != ''
            GROUP BY buyer_mobile
            ORDER BY id DESC
        """ if USE_POSTGRES else """
            SELECT MIN(id) as id, MAX(buyer_name) as buyer_name, buyer_mobile,
                   GROUP_CONCAT(car_name, ', ') as cars
            FROM buyer_inquiries
            WHERE buyer_mobile IS NOT NULL AND buyer_mobile != ''
            GROUP BY buyer_mobile
            ORDER BY id DESC
        """).fetchall()

        interested_buyers = conn.execute("""
            SELECT MAX(id) as id, MAX(buyer_name) as buyer_name, buyer_mobile,
                   car_name, MAX(buyer_location) as buyer_location, MAX(created_at) as created_at
            FROM buyer_inquiries
            WHERE buyer_mobile IS NOT NULL AND buyer_mobile != ''
            GROUP BY buyer_mobile, car_name
            ORDER BY id DESC
        """).fetchall()

        inventory_count = conn.execute("SELECT COUNT(*) FROM inventory WHERE status='Published'").fetchone()[0]

        extra_rows = conn.execute("SELECT request_id, file_name FROM vehicle_photos ORDER BY id ASC").fetchall()
        photos_by_req = {}
        for req_id, fname in extra_rows:
            if req_id:
                photos_by_req.setdefault(req_id, []).append(fname)
    finally:
        conn.close()

    return render_template(
        "admin_dashboard.html",
        active_tab=active_tab,
        users=users,
        sell_requests=active_sell_requests,
        all_sell_requests=all_sell_requests,
        unique_sellers=unique_sellers,
        unique_buyers=unique_buyers,
        buyers=interested_buyers,
        inventory_count=inventory_count,
        photos_by_req=photos_by_req
    )


@app.route("/admin")
def admin():
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))
    return render_admin_tab("requests")


@app.route("/admin/users")
def admin_users():
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))
    return render_admin_tab("users")


@app.route("/admin/overview")
def admin_overview():
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))
    return render_admin_tab("dashboard")


@app.route("/admin/buyers")
def admin_buyers():
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))
    return render_admin_tab("buyers")


@app.route("/admin/approve/<int:req_id>")
def admin_approve(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    conn = get_db()
    try:
        conn.execute("UPDATE sell_requests SET status='Approved' WHERE id=?", (req_id,))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("admin") + f"#req-{req_id}")


@app.route("/admin/reject/<int:req_id>")
def admin_reject(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    conn = get_db()
    try:
        conn.execute("UPDATE sell_requests SET status='Rejected' WHERE id=?", (req_id,))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("admin") + f"#req-{req_id}")


@app.route("/admin/delete/<int:req_id>", methods=["POST"])
def admin_delete(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    next_tab = (request.form.get("next_tab") or "requests").strip()

    conn = get_db()
    try:
        row = conn.execute("SELECT status, photo_name FROM sell_requests WHERE id=?", (req_id,)).fetchone()
        if row and row[0] == "Rejected":
            extra_photos = conn.execute(
                "SELECT file_name FROM vehicle_photos WHERE request_id=?",
                (req_id,)
            ).fetchall()

            conn.execute("DELETE FROM vehicle_photos WHERE request_id=?", (req_id,))
            conn.execute("DELETE FROM sell_requests WHERE id=?", (req_id,))
            conn.commit()

            candidates = ([row[1]] if row[1] else []) + [p[0] for p in extra_photos if p and p[0]]
            for fname in candidates:
                if not fname.startswith(("http://", "https://", "/")):
                    local_path = os.path.join(app.config["UPLOAD_FOLDER"], os.path.basename(fname))
                    if os.path.exists(local_path):
                        try:
                            os.remove(local_path)
                        except OSError:
                            pass
    finally:
        conn.close()

    if next_tab == "dashboard":
        return redirect(url_for("admin_overview") + "#sellRequestsDrilldown")
    return redirect(url_for("admin"))


@app.route("/admin/edit/<int:req_id>", methods=["POST"])
def admin_edit(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    description = clean_description(request.form.get("description", ""))

    conn = get_db()
    try:
        conn.execute(
            """
            UPDATE sell_requests
            SET
                brand=?,
                model=?,
                reg_year=?,
                fuel_type=?,
                transmission=?,
                km_driven=?,
                location=?,
                final_price=?,
                description=?
            WHERE id=?
            """,
            (
                request.form.get("brand", "").strip(),
                request.form.get("model", "").strip(),
                request.form.get("reg_year", "").strip(),
                request.form.get("fuel_type", "").strip(),
                request.form.get("transmission", "").strip(),
                request.form.get("km_driven", "").strip(),
                request.form.get("location", "").strip(),
                request.form.get("final_price", "").strip(),
                description,
                req_id
            )
        )
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("admin") + f"#req-{req_id}")


@app.route("/admin/upload-photos/<int:req_id>", methods=["POST"])
def admin_upload_photos(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    files = [f for f in request.files.getlist("extra_photos") if f and f.filename]
    conn = get_db()
    try:
        req = conn.execute("SELECT photo_name FROM sell_requests WHERE id=?", (req_id,)).fetchone()
        existing_extra = conn.execute("SELECT COUNT(*) FROM vehicle_photos WHERE request_id=?", (req_id,)).fetchone()[0]
        current_count = (1 if (req and req[0]) else 0) + existing_extra
        remaining_slots = max(0, 6 - current_count)
        base_ts = int(time.time())

        for idx, photo in enumerate(files[:remaining_slots]):
            saved_ref = save_car_photo(photo, prefix=f"{base_ts}_{idx}_", folder="dk-car-hub/sell-requests")
            if not saved_ref:
                continue

            if not (req and req[0]) and idx == 0:
                conn.execute("UPDATE sell_requests SET photo_name=? WHERE id=?", (saved_ref, req_id))
                req = (saved_ref,)
            else:
                conn.execute(
                    "INSERT INTO vehicle_photos (request_id, file_name) VALUES (?, ?)",
                    (req_id, saved_ref)
                )

        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("admin") + f"#req-{req_id}")


@app.route("/admin/publish/<int:req_id>")
def admin_publish(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    conn = get_db()
    try:
        vehicle = conn.execute("SELECT * FROM sell_requests WHERE id=?", (req_id,)).fetchone()

        if vehicle:
            already_listed = conn.execute("SELECT id FROM inventory WHERE request_id=?", (req_id,)).fetchone()
            if not already_listed:
                final_selling_price = vehicle[13] if vehicle[13] else vehicle[12]
                cursor = conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO inventory (
                        source, seller_name, seller_mobile,
                        brand, model, reg_year,
                        fuel_type, transmission,
                        km_driven, owner_type,
                        location, description,
                        selling_price, photo_name, status, request_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Published', ?)
                    """,
                    (
                        "Seller",
                        vehicle[1],
                        vehicle[2],
                        vehicle[3],
                        vehicle[4],
                        vehicle[5],
                        vehicle[6],
                        vehicle[7],
                        vehicle[8],
                        vehicle[9],
                        vehicle[10],
                        clean_description(vehicle[11]),
                        final_selling_price,
                        vehicle[14],
                        req_id
                    )
                )
                new_inv_id = cursor.lastrowid
                conn.execute(
                    "UPDATE vehicle_photos SET inventory_id=? WHERE request_id=?",
                    (new_inv_id, req_id)
                )

            conn.execute("UPDATE sell_requests SET status='Listed' WHERE id=?", (req_id,))
            conn.commit()
    finally:
        conn.close()
    return redirect(url_for("admin"))


# ==================================
# 5. EMI & LOGOUT
# ==================================

@app.route("/emi", methods=["GET", "POST"])
def emi():
    emi_value = None
    vehicle_price = request.args.get("price", "")

    if request.method == "POST":
        P = float(request.form["loan_amount"])
        annual_rate = float(request.form["interest_rate"])
        n = int(request.form["months"])

        r = annual_rate / (12 * 100)
        emi_value = round((P * r * ((1 + r) ** n)) / (((1 + r) ** n) - 1), 2)
        vehicle_price = request.form["vehicle_price"]

    return render_template("emi.html", emi=emi_value, vehicle_price=vehicle_price)


@app.route("/logout")
def logout():
    was_admin = is_strict_admin()
    session.clear()
    resp = redirect(url_for("login", admin=1) if was_admin else url_for("login"))
    resp.delete_cookie(app.config.get("SESSION_COOKIE_NAME", "session"))
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
