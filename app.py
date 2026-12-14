from flask import Flask, render_template, request, redirect, url_for, session, jsonify, Response
from werkzeug.utils import secure_filename
import psycopg2
from psycopg2.extras import RealDictCursor
import os
import time
import json
import hashlib
import hmac

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "DK_AUTO_HUB_PROD_SECRET_2026")

# Enforce non-permanent session cookie (expires when browser closes)
app.config["SESSION_PERMANENT"] = False
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

DATA_DIR = os.environ.get("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
UPLOAD_FOLDER = os.path.join("static", "uploads")
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 36 * 1024 * 1024

os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def get_db_connection(dict_cursor=False):
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    conn = psycopg2.connect(DATABASE_URL, sslmode="require")
    if dict_cursor:
        conn.cursor_factory = RealDictCursor
    return conn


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


@app.before_request
def enforce_admin_route_guard():
    session.permanent = False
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
# CREATE & MIGRATE TABLES (NEON POSTGRES)
# ==================================

def create_tables():
    if not DATABASE_URL:
        return

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS contacts (
        id SERIAL PRIMARY KEY,
        full_name VARCHAR(150) NOT NULL,
        mobile VARCHAR(20) NOT NULL,
        source VARCHAR(50) DEFAULT 'login',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        name TEXT,
        mobile TEXT
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS sell_requests (
        id SERIAL PRIMARY KEY,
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

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS inventory (
        id SERIAL PRIMARY KEY,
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

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS vehicle_photos (
        id SERIAL PRIMARY KEY,
        request_id INTEGER,
        file_name TEXT,
        inventory_id INTEGER
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS buyer_inquiries (
        id SERIAL PRIMARY KEY,
        buyer_name TEXT,
        buyer_mobile TEXT,
        car_name TEXT,
        buyer_location TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    for stmt in [
        "ALTER TABLE inventory ADD COLUMN IF NOT EXISTS request_id INTEGER",
        "ALTER TABLE vehicle_photos ADD COLUMN IF NOT EXISTS inventory_id INTEGER",
        "ALTER TABLE buyer_inquiries ADD COLUMN IF NOT EXISTS buyer_location TEXT DEFAULT ''"
    ]:
        cursor.execute(stmt)

    conn.commit()
    cursor.close()
    conn.close()


create_tables()


def upsert_login_contact(conn, name, mobile, source="login"):
    clean_name = (name or "").strip()
    clean_mobile = (mobile or "").strip()
    if not clean_name or not clean_mobile:
        return

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO contacts (full_name, mobile, source)
            VALUES (%s, %s, %s)
            """,
            (clean_name, clean_mobile, source)
        )

        cur.execute("SELECT id FROM users WHERE mobile=%s LIMIT 1", (clean_mobile,))
        existing_user = cur.fetchone()
        if existing_user:
            cur.execute("UPDATE users SET name=%s WHERE id=%s", (clean_name, existing_user[0]))
        else:
            cur.execute("INSERT INTO users (name, mobile) VALUES (%s, %s)", (clean_name, clean_mobile))


# ==================================
# HELPERS: FORM FIELDS & BUYER LEAD RECORDING
# ==================================

def pick_form_value(form, *keys, default=""):
    for key in keys:
        val = form.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default


def record_buyer_lead(conn, buyer_name, buyer_mobile, car_name, buyer_location):
    buyer_name = (buyer_name or "").strip() or "Registered Buyer"
    buyer_mobile = (buyer_mobile or "").strip()
    car_name = (car_name or "").strip() or "Browsing Buy Cars"
    buyer_location = (buyer_location or "").strip() or "All Cities"

    if not buyer_mobile:
        return

    with conn.cursor() as cur:
        if car_name != "Browsing Buy Cars":
            cur.execute(
                "SELECT id FROM buyer_inquiries WHERE buyer_mobile=%s AND car_name='Browsing Buy Cars'",
                (buyer_mobile,)
            )
            generic_row = cur.fetchone()
            if generic_row:
                cur.execute(
                    """
                    UPDATE buyer_inquiries
                    SET buyer_name=%s, car_name=%s, buyer_location=%s, created_at=CURRENT_TIMESTAMP
                    WHERE id=%s
                    """,
                    (buyer_name, car_name, buyer_location, generic_row[0])
                )
                return

        cur.execute(
            "SELECT id FROM buyer_inquiries WHERE buyer_mobile=%s AND car_name=%s",
            (buyer_mobile, car_name)
        )
        existing = cur.fetchone()

        if existing:
            cur.execute(
                """
                UPDATE buyer_inquiries
                SET buyer_name=%s, buyer_location=%s, created_at=CURRENT_TIMESTAMP
                WHERE id=%s
                """,
                (buyer_name, buyer_location, existing[0])
            )
        else:
            cur.execute(
                """
                INSERT INTO buyer_inquiries (buyer_name, buyer_mobile, car_name, buyer_location)
                VALUES (%s, %s, %s, %s)
                """,
                (buyer_name, buyer_mobile, car_name, buyer_location)
            )


# ==================================
# HELPER: BUILD PHOTOS MAP (UP TO 6 PHOTOS)
# ==================================

def get_extra_photos_map(conn, vehicles):
    with conn.cursor() as cur:
        cur.execute("SELECT request_id, inventory_id, file_name FROM vehicle_photos ORDER BY id ASC")
        extra_rows = cur.fetchall()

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
# PWA MANIFEST & SERVICE WORKER
# ==================================

@app.route("/manifest.json")
def manifest():
    manifest_data = {
        "name": "DK CAR HUB",
        "short_name": "DK Car Hub",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#2E054E",
        "theme_color": "#4F1D7A",
        "description": "Buy and Sell Verified Pre-Owned Cars at DK Car Hub",
        "icons": [
            {"src": "/static/logo.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/logo.png", "sizes": "512x512", "type": "image/png"}
        ]
    }
    return Response(json.dumps(manifest_data), mimetype="application/manifest+json")


@app.route("/service-worker.js")
def service_worker():
    sw_code = """
    self.addEventListener('install', (event) => {
        self.skipWaiting();
    });
    self.addEventListener('activate', (event) => {
        event.waitUntil(clients.claim());
    });
    self.addEventListener('fetch', (event) => {
        event.respondWith(fetch(event.request).catch(() => new Response('Offline')));
    });
    """
    return Response(sw_code, mimetype="application/javascript")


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

            conn = get_db_connection()
            try:
                upsert_login_contact(conn, name, mobile, source="login")
                conn.commit()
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


# ==================================
# 2. BUY DISCOVERY HUB (/buy) & FULL CATALOG (/cars)
# ==================================

@app.route("/buy")
def buy():
    if not session.get("mobile") and not is_strict_admin():
        return redirect(url_for("login"))

    admin_flag = is_strict_admin()
    conn = get_db_connection()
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

        with conn.cursor() as cur:
            cur.execute("SELECT * FROM inventory WHERE status IN ('Published', 'Sold') ORDER BY id DESC")
            vehicles = cur.fetchall()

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
    conn = get_db_connection()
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

        with conn.cursor() as cur:
            cur.execute("SELECT * FROM inventory WHERE status IN ('Published', 'Sold') ORDER BY id DESC")
            vehicles = cur.fetchall()

            cur.execute("""
                SELECT DISTINCT brand
                FROM inventory
                WHERE status IN ('Published', 'Sold') AND brand IS NOT NULL AND brand != ''
                ORDER BY brand
            """)
            brands = cur.fetchall()

            cur.execute("""
                SELECT DISTINCT location
                FROM inventory
                WHERE status IN ('Published', 'Sold') AND location IS NOT NULL AND location != ''
                ORDER BY location
            """)
            locations = cur.fetchall()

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
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE inventory
                SET
                    brand=%s,
                    model=%s,
                    reg_year=%s,
                    fuel_type=%s,
                    transmission=%s,
                    km_driven=%s,
                    owner_type=%s,
                    location=%s,
                    selling_price=%s,
                    description=%s
                WHERE id=%s
                """,
                (
                    request.form.get("brand", ""),
                    request.form.get("model", ""),
                    request.form.get("reg_year", ""),
                    request.form.get("fuel_type", ""),
                    request.form.get("transmission", ""),
                    request.form.get("km_driven", ""),
                    request.form.get("owner_type", "1st Owner"),
                    request.form.get("location", ""),
                    request.form.get("selling_price", ""),
                    request.form.get("description", ""),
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
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT photo_name, request_id FROM inventory WHERE id=%s", (vehicle_id,))
            car = cur.fetchone()
            if car:
                primary_photo, req_id = car[0], car[1]
                cur.execute(
                    "SELECT DISTINCT file_name FROM vehicle_photos WHERE inventory_id=%s OR (request_id IS NOT NULL AND request_id=%s)",
                    (vehicle_id, req_id)
                )
                existing_rows = cur.fetchall()
                current_count = (1 if primary_photo else 0) + len(existing_rows)
                remaining_slots = max(0, 6 - current_count)

                for idx, photo in enumerate(files[:remaining_slots]):
                    clean_name = secure_filename(photo.filename)
                    saved_name = f"{int(time.time())}_{idx}_{clean_name}"
                    photo.save(os.path.join(app.config["UPLOAD_FOLDER"], saved_name))

                    if not primary_photo and idx == 0:
                        cur.execute("UPDATE inventory SET photo_name=%s WHERE id=%s", (saved_name, vehicle_id))
                        primary_photo = saved_name
                    else:
                        cur.execute(
                            "INSERT INTO vehicle_photos (request_id, file_name, inventory_id) VALUES (%s, %s, %s)",
                            (req_id, saved_name, vehicle_id)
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
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM inventory WHERE id=%s", (vehicle_id,))
            row = cur.fetchone()
            if row:
                new_status = "Published" if row[0] == "Sold" else "Sold"
                cur.execute("UPDATE inventory SET status=%s WHERE id=%s", (new_status, vehicle_id))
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
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM inventory WHERE id=%s", (vehicle_id,))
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

    conn = get_db_connection()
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
            clean_name = secure_filename(photo.filename) or f"mobile_car_{idx}.jpg"
            if not os.path.splitext(clean_name)[1]:
                clean_name = f"{clean_name}.jpg"
            saved_name = f"{base_ts}_{idx}_{clean_name}"
            save_path = os.path.join(app.config["UPLOAD_FOLDER"], saved_name)
            photo.save(save_path)
            if os.path.exists(save_path) and os.path.getsize(save_path) > 0:
                saved_names.append(saved_name)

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
        description = pick_form_value(request.form, "description", "notes", "remarks")
        asking_price = pick_form_value(request.form, "asking_price", "price", "expected_price")
        final_price = pick_form_value(request.form, "final_price", default=asking_price)

        conn = get_db_connection()
        try:
            with conn.cursor() as cursor:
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
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Pending')
                    RETURNING id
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
                new_req_id = cursor.fetchone()[0]

                for extra_file in extra_names:
                    cursor.execute(
                        "INSERT INTO vehicle_photos (request_id, file_name) VALUES (%s, %s)",
                        (new_req_id, extra_file)
                    )
            conn.commit()
        finally:
            conn.close()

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
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT MIN(id) as id, MAX(name) as name, mobile
                FROM users
                WHERE mobile IS NOT NULL AND mobile != ''
                GROUP BY mobile
                ORDER BY id DESC
            """)
            users = cur.fetchall()

            cur.execute("SELECT * FROM sell_requests WHERE status != 'Listed' ORDER BY id DESC")
            active_sell_requests = cur.fetchall()

            cur.execute("SELECT * FROM sell_requests ORDER BY id DESC")
            all_sell_requests = cur.fetchall()

            cur.execute("""
                SELECT MIN(id) as id, MAX(seller_name) as seller_name, seller_mobile,
                       STRING_AGG(brand || ' ' || model, ', ') as cars
                FROM sell_requests
                WHERE seller_mobile IS NOT NULL AND seller_mobile != ''
                GROUP BY seller_mobile
                ORDER BY id DESC
            """)
            unique_sellers = cur.fetchall()

            cur.execute("""
                SELECT MIN(id) as id, MAX(buyer_name) as buyer_name, buyer_mobile,
                       STRING_AGG(car_name, ', ') as cars
                FROM buyer_inquiries
                WHERE buyer_mobile IS NOT NULL AND buyer_mobile != ''
                GROUP BY buyer_mobile
                ORDER BY id DESC
            """)
            unique_buyers = cur.fetchall()

            cur.execute("""
                SELECT MAX(id) as id, MAX(buyer_name) as buyer_name, buyer_mobile,
                       car_name, MAX(buyer_location) as buyer_location, MAX(created_at) as created_at
                FROM buyer_inquiries
                WHERE buyer_mobile IS NOT NULL AND buyer_mobile != ''
                GROUP BY buyer_mobile, car_name
                ORDER BY id DESC
            """)
            interested_buyers = cur.fetchall()

            cur.execute("SELECT COUNT(*) FROM inventory WHERE status='Published'")
            inventory_count = cur.fetchone()[0]

            cur.execute("SELECT request_id, file_name FROM vehicle_photos ORDER BY id ASC")
            extra_rows = cur.fetchall()
    finally:
        conn.close()

    photos_by_req = {}
    for req_id, fname in extra_rows:
        if req_id:
            photos_by_req.setdefault(req_id, []).append(fname)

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

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE sell_requests SET status='Approved' WHERE id=%s", (req_id,))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("admin") + f"#req-{req_id}")


@app.route("/admin/reject/<int:req_id>")
def admin_reject(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE sell_requests SET status='Rejected' WHERE id=%s", (req_id,))
        conn.commit()
    finally:
        conn.close()
    return redirect(url_for("admin"))


@app.route("/admin/edit/<int:req_id>", methods=["POST"])
def admin_edit(req_id):
    if not is_strict_admin():
        session.clear()
        return redirect(url_for("login", admin=1))

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE sell_requests
                SET
                    brand=%s,
                    model=%s,
                    reg_year=%s,
                    fuel_type=%s,
                    transmission=%s,
                    km_driven=%s,
                    location=%s,
                    final_price=%s,
                    description=%s
                WHERE id=%s
                """,
                (
                    request.form.get("brand", ""),
                    request.form.get("model", ""),
                    request.form.get("reg_year", ""),
                    request.form.get("fuel_type", ""),
                    request.form.get("transmission", ""),
                    request.form.get("km_driven", ""),
                    request.form.get("location", ""),
                    request.form.get("final_price", ""),
                    request.form.get("description", ""),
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
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT photo_name FROM sell_requests WHERE id=%s", (req_id,))
            req = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM vehicle_photos WHERE request_id=%s", (req_id,))
            existing_extra = cur.fetchone()[0]
            current_count = (1 if (req and req[0]) else 0) + existing_extra
            remaining_slots = max(0, 6 - current_count)

            for idx, photo in enumerate(files[:remaining_slots]):
                clean_name = secure_filename(photo.filename)
                saved_name = f"{int(time.time())}_{idx}_{clean_name}"
                photo.save(os.path.join(app.config["UPLOAD_FOLDER"], saved_name))
                if not (req and req[0]) and idx == 0:
                    cur.execute("UPDATE sell_requests SET photo_name=%s WHERE id=%s", (saved_name, req_id))
                else:
                    cur.execute(
                        "INSERT INTO vehicle_photos (request_id, file_name) VALUES (%s, %s)",
                        (req_id, saved_name)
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

    conn = get_db_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM sell_requests WHERE id=%s", (req_id,))
            vehicle = cursor.fetchone()

            if vehicle:
                cursor.execute("SELECT id FROM inventory WHERE request_id=%s", (req_id,))
                already_listed = cursor.fetchone()
                if not already_listed:
                    final_selling_price = vehicle[13] if vehicle[13] else vehicle[12]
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
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Published', %s)
                        RETURNING id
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
                            vehicle[11],
                            final_selling_price,
                            vehicle[14],
                            req_id
                        )
                    )
                    new_inv_id = cursor.fetchone()[0]
                    cursor.execute(
                        "UPDATE vehicle_photos SET inventory_id=%s WHERE request_id=%s",
                        (new_inv_id, req_id)
                    )

                cursor.execute("UPDATE sell_requests SET status='Listed' WHERE id=%s", (req_id,))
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
