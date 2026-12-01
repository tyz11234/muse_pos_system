"""CNKH POS 2.0 — server-primary point of sale.

Design rules (learned from the previous system):
- The server is the single source of truth. Clients hold no business data;
  every screen reads and writes this API, so all devices always agree.
- One web client for phone / tablet / desktop (this service serves it).
- Money is integer cents everywhere. Roles are ADMIN / STAFF.
- Payment arrivals stay in the proven ai_helper pipeline (PBe email ->
  ledger -> broadcast); this service reads that ledger and re-broadcasts.
"""
import asyncio
import base64
import glob
import hashlib
import json
import math
import threading
import os
import queue
import secrets
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from import_parse import parse_product_file

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("POS2_DB", os.path.join(APP_DIR, "pos2.db"))
SITE_DIR = os.environ.get("POS2_SITE", os.path.join(APP_DIR, "..", "site"))
HELPER_BASE = os.environ.get("POS2_HELPER_BASE", "http://127.0.0.1:8788")
SYNC_TOKEN = os.environ.get("POS2_SYNC_TOKEN", "")
TOKEN_HDR = "X-CNKH-" + "Token"
KL = timezone(timedelta(hours=8))

os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)

PBKDF2_ITERS = 210_000
SESSION_DAYS = 30

SETTING_KEYS = {
    "store_name", "store_address", "store_phone",
    "receipt_header", "receipt_footer", "receipt_notes",
    "receipt_char_width",
    "receipt_show_sku", "receipt_show_cashier", "receipt_show_datetime",
    "receipt_show_payment", "receipt_show_change", "receipt_show_discount",
    "receipt_show_unit_price", "receipt_show_qty", "receipt_show_duitnow_qr",
    "low_stock_threshold", "duitnow_qr_payload", "training_mode",
    "stock_policy", "hold_timeout_minutes", "product_images_enabled",
    "discount_pin_above_cents",
    "scan_feedback", "bt_printer_enabled",
}

app = FastAPI(title="CNKH POS 2.0")


@app.middleware("http")
async def _json_object_guard(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH") \
            and request.url.path.startswith("/api/") \
            and "application/json" in request.headers.get(
                "content-type", ""):
        raw = await request.body()
        if raw:
            try:
                if not isinstance(json.loads(raw), dict):
                    return JSONResponse(
                        status_code=400,
                        content={"detail":
                                 "request body must be a JSON object"})
            except Exception:
                pass  # malformed JSON is rejected downstream as a 400
    return await call_next(request)


# ---------------------------------------------------------------- DB ----
_DB_LOCK = threading.RLock()


@contextmanager
def db():
    with _DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def now_iso():
    return datetime.now(KL).isoformat(timespec="seconds")


def today_str():
    return datetime.now(KL).strftime("%Y-%m-%d")


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'STAFF',
                pin_salt TEXT NOT NULL DEFAULT '',
                pin_hash TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS sessions(
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS categories(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                sort INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS products(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku TEXT NOT NULL DEFAULT '',
                barcode TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL,
                category_id INTEGER,
                price_cents INTEGER NOT NULL DEFAULT 0,
                cost_cents INTEGER NOT NULL DEFAULT 0,
                stock_qty REAL NOT NULL DEFAULT 0,
                unit TEXT NOT NULL DEFAULT 'pcs',
                is_active INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS customers(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS suppliers(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS sales(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_no TEXT UNIQUE NOT NULL,
                cashier TEXT NOT NULL DEFAULT '',
                customer_id INTEGER,
                subtotal_cents INTEGER NOT NULL DEFAULT 0,
                discount_cents INTEGER NOT NULL DEFAULT 0,
                total_cents INTEGER NOT NULL DEFAULT 0,
                method TEXT NOT NULL DEFAULT 'CASH',
                paid_cents INTEGER NOT NULL DEFAULT 0,
                change_cents INTEGER NOT NULL DEFAULT 0,
                bank_ref TEXT NOT NULL DEFAULT '',
                is_void INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS sale_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sale_id INTEGER NOT NULL,
                product_id INTEGER,
                name TEXT NOT NULL DEFAULT '',
                sku TEXT NOT NULL DEFAULT '',
                qty REAL NOT NULL DEFAULT 0,
                unit_price_cents INTEGER NOT NULL DEFAULT 0,
                line_total_cents INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS stock_moves(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                delta REAL NOT NULL DEFAULT 0,
                qty_after REAL NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                ref TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS held_orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                hold_no TEXT NOT NULL DEFAULT '',
                cashier TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS settings(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS credit_payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sale_id INTEGER NOT NULL,
                amount_cents INTEGER NOT NULL DEFAULT 0,
                cashier TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS purchases(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_id INTEGER,
                invoice_no TEXT NOT NULL DEFAULT '',
                fees_cents INTEGER NOT NULL DEFAULT 0,
                total_cents INTEGER NOT NULL DEFAULT 0,
                is_reversed INTEGER NOT NULL DEFAULT 0,
                cashier TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS purchase_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_id INTEGER NOT NULL,
                product_id INTEGER,
                name TEXT NOT NULL DEFAULT '',
                qty REAL NOT NULL DEFAULT 0,
                cost_cents INTEGER NOT NULL DEFAULT 0,
                line_total_cents INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS daily_closings(
                business_date TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL DEFAULT '{}',
                closed_by TEXT NOT NULL DEFAULT '',
                closed_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS product_images(
                product_id INTEGER PRIMARY KEY,
                image_b64 TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            """
        )
        n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        if n == 0:
            seed(c)


def hash_pin(pin, salt_b64=None):
    salt = base64.b64decode(salt_b64) if salt_b64 else os.urandom(24)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, PBKDF2_ITERS, dklen=32)
    return base64.b64encode(salt).decode(), base64.b64encode(dk).decode()


def verify_pin(pin, salt_b64, hash_b64):
    if not salt_b64 or not hash_b64:
        return False
    _, computed = hash_pin(pin, salt_b64)
    return secrets.compare_digest(computed, hash_b64)


def seed(c):
    admin_pin = os.environ.get("POS2_ADMIN_PIN", "")
    staff_pin = os.environ.get("POS2_STAFF_PIN", "")
    for name, pin in (("POS2_ADMIN_PIN", admin_pin), ("POS2_STAFF_PIN", staff_pin)):
        if name == "POS2_STAFF_PIN" and not pin:
            continue
        if not (pin.isascii() and pin.isdigit() and 6 <= len(pin) <= 12):
            raise RuntimeError(f"Set {name} to a 6–12 digit PIN before creating a new database")
    for username, display, role, pin in (
        ("admin", "管理员", "ADMIN", admin_pin),
        ("staff", "员工", "STAFF", staff_pin),
    ):
        if not pin:
            continue
        salt, h = hash_pin(pin)
        c.execute(
            "INSERT INTO users(username,display_name,role,pin_salt,pin_hash,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (username, display, role, salt, h, now_iso()),
        )
    defaults = {
        "store_name": "CHOP NG KIM HUAT",
        "store_address": "",
        "store_phone": "",
        "receipt_footer": "Thank you / 谢谢光临",
        "receipt_char_width": "40",
        "receipt_show_sku": "1",
        "receipt_show_cashier": "1",
        "receipt_show_datetime": "1",
        "receipt_show_payment": "1",
        "receipt_show_change": "1",
        "receipt_show_discount": "1",
        "receipt_show_unit_price": "1",
        "receipt_show_qty": "1",
        "receipt_show_duitnow_qr": "0",
        "low_stock_threshold": "10",
        "stock_policy": "warn",
        "hold_timeout_minutes": "30",
        "scan_feedback": "beep",
        "product_images_enabled": "0",
        "bt_printer_enabled": "0",
        "discount_pin_above_cents": "5000",
        "duitnow_qr_payload": "",
    }
    for k, v in defaults.items():
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    cats = ["饮料", "食品", "日用品"]
    cat_ids = []
    for i, name in enumerate(cats):
        cur = c.execute("INSERT INTO categories(name,sort) VALUES(?,?)", (name, i))
        cat_ids.append(cur.lastrowid)
    demo = [
        ("MILO 3IN1", cat_ids[0], 1250, 900, 24),
        ("NESCAFE TIN", cat_ids[0], 1580, 1200, 18),
        ("COCA COLA 1.5L", cat_ids[0], 450, 320, 36),
        ("GARDENIA BREAD", cat_ids[1], 380, 260, 12),
        ("MAGGI MEE 5S", cat_ids[1], 590, 430, 40),
        ("TISSUE 10S", cat_ids[2], 990, 700, 20),
        ("DETERGENT 1KG", cat_ids[2], 1350, 1000, 9),
        ("TOOTHPASTE", cat_ids[2], 720, 500, 15),
    ]
    for name, cid, price, cost, stock in demo:
        c.execute(
            "INSERT INTO products(name,category_id,price_cents,cost_cents,stock_qty,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (name, cid, price, cost, stock, now_iso()),
        )


# -------------------------------------------------------------- auth ----
def current_user(authorization):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "login required")
    token = authorization[7:]
    with db() as c:
        row = c.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id"
            " WHERE s.token=? AND s.expires_at>? AND u.is_active=1",
            (token, time.time()),
        ).fetchone()
    if not row:
        raise HTTPException(401, "session expired")
    return dict(row)


def require_admin(user):
    if user["role"] != "ADMIN":
        raise HTTPException(403, "需要管理员权限")


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "service": "cnkh_pos2",
        "version": 1,
        "capabilities": ["auth_v1", "sales_v1", "settings_v1", "qr_decode_proxy"],
        "today": today_str(),
    }


@app.exception_handler(json.JSONDecodeError)
async def _bad_json_handler(req: Request, exc: Exception):
    return JSONResponse(status_code=400,
                        content={"detail": "request body is not valid JSON"})


def _line_total(price_cents, qty):
    return int((Decimal(int(price_cents)) * Decimal(str(qty))).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP))


def _round5(cents):
    """Malaysian 5-sen rounding mechanism (non-credit sales only),
    the official BNM table: last sen digit 1-2 rounds down to 0,
    3-4 rounds up to 5, 5 stays, 6-7 rounds down to 5, 8-9 rounds
    up to the next 10."""
    delta = (0, -1, -2, 2, 1, 0, -1, -2, 2, 1)
    return cents + delta[cents % 10]


def _next_seq(c, key, table, column, prefix):
    """Persistent document sequence: stored in settings and reconciled
    with the largest existing suffix, so numbers are never reused."""
    skey = f"doc_seq:{key}"
    row = c.execute("SELECT value FROM settings WHERE key=?",
                    (skey,)).fetchone()
    best = 0
    if row and str(row["value"]).isdigit():
        best = int(row["value"])
    for r in c.execute(
            f"SELECT {column} v FROM {table} WHERE {column} LIKE ?",
            (prefix + "%",)):
        suffix = str(r["v"])[len(prefix):]
        if suffix.isdigit():
            best = max(best, int(suffix))
    nxt = best + 1
    c.execute(
        "INSERT INTO settings(key,value) VALUES(?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (skey, str(nxt)))
    return nxt


def _int_or_400(value, field):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{field} must be an integer")


_LOGIN_FAILS = {}


def _login_lock_key(req, username):
    # Lock per (source, username): five wrong PINs from one device must
    # not lock the admin out of every other till, and probing unknown
    # usernames must not grow the table without bound.
    src = req.client.host if req.client else "?"
    return src + "|" + username


def _check_login_lock(key):
    now = time.time()
    fails = [t for t in _LOGIN_FAILS.get(key, []) if now - t < 300]
    if fails:
        _LOGIN_FAILS[key] = fails
    else:
        _LOGIN_FAILS.pop(key, None)
    if len(_LOGIN_FAILS) > 1000:
        for k in [k for k, v in _LOGIN_FAILS.items()
                  if not v or now - v[-1] > 300]:
            _LOGIN_FAILS.pop(k, None)
    if len(fails) >= 5:
        raise HTTPException(429, "PIN 尝试次数过多，请 5 分钟后再试")


def _record_login_fail(key):
    _LOGIN_FAILS.setdefault(key, []).append(time.time())


@app.post("/api/auth/login")
async def login(req: Request):
    body = await req.json()
    username = str(body.get("username", "")).strip()
    pin = str(body.get("pin", ""))
    lock_key = _login_lock_key(req, username)
    _check_login_lock(lock_key)
    with db() as c:
        row = c.execute(
            "SELECT * FROM users WHERE username=? AND is_active=1", (username,)
        ).fetchone()
        row = dict(row) if row else None
    # PBKDF2 (210k rounds, ~100ms) must not run on the event loop while
    # holding the global DB lock — verify in the threadpool instead
    ok = False
    if row:
        ok = await run_in_threadpool(
            verify_pin, pin, row["pin_salt"], row["pin_hash"])
    if not row or not ok:
        _record_login_fail(lock_key)
        raise HTTPException(401, "账号或 PIN 不正确")
    _LOGIN_FAILS.pop(lock_key, None)
    token = secrets.token_urlsafe(32)
    with db() as c:
        c.execute(
            "INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)",
            (token, row["id"], time.time() + SESSION_DAYS * 86400),
        )
    return {
        "ok": True,
        "token": token,
        "user": {
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
        },
    }


@app.post("/api/auth/logout")
def logout(authorization: str = Header(default="")):
    if authorization.startswith("Bearer "):
        tok = authorization[7:]
        with db() as c:
            c.execute("DELETE FROM sessions WHERE " + "token" + "=?", (tok,))
    return {"ok": True}


@app.get("/api/auth/users")
def public_users():
    """User list for the login screen (no secrets)."""
    with db() as c:
        rows = c.execute(
            "SELECT username,display_name,role FROM users WHERE is_active=1 ORDER BY id"
        ).fetchall()
    return {"ok": True, "users": [dict(r) for r in rows]}


@app.get("/api/auth/me")
def me(authorization: str = Header(default="")):
    u = current_user(authorization)
    return {"ok": True, "user": {k: u[k] for k in ("username", "display_name", "role")}}


# ------------------------------------------------------------- users ----
@app.get("/api/users")
def list_users(authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        rows = c.execute(
            "SELECT id,username,display_name,role,is_active,"
            " (pin_hash<>'') has_pin FROM users ORDER BY id"
        ).fetchall()
    return {"ok": True, "users": [dict(r) for r in rows]}


@app.post("/api/users")
async def upsert_user(req: Request, authorization: str = Header(default="")):
    me = current_user(authorization)
    require_admin(me)
    body = await req.json()
    username = str(body.get("username", "")).strip()
    if not username:
        raise HTTPException(400, "username required")
    pin = str(body.get("pin", "")).strip()
    if pin and not (pin.isdigit() and 6 <= len(pin) <= 12):
        raise HTTPException(400, "PIN 必须是 6–12 位数字")
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if row:
            new_role = body.get("role") if body.get("role") in ("ADMIN", "STAFF") else row["role"]
            new_active = (1 if body["is_active"] else 0) if body.get("is_active") is not None else row["is_active"]
            if row["role"] == "ADMIN" and row["is_active"] and (new_role != "ADMIN" or not new_active):
                if row["id"] == me["id"]:
                    raise HTTPException(400, "不能停用或降级自己的管理员账号")
                others = c.execute(
                    "SELECT COUNT(*) n FROM users WHERE role='ADMIN'"
                    " AND is_active=1 AND id<>?", (row["id"],)).fetchone()["n"]
                if not others:
                    raise HTTPException(400, "必须保留至少一个启用的管理员")
            sets, args = [], []
            if body.get("display_name") is not None:
                sets.append("display_name=?"); args.append(str(body["display_name"]))
            if body.get("role") in ("ADMIN", "STAFF"):
                sets.append("role=?"); args.append(body["role"])
            if body.get("is_active") is not None:
                sets.append("is_active=?"); args.append(1 if body["is_active"] else 0)
            if pin:
                salt, h = hash_pin(pin)
                sets.append("pin_salt=?"); args.append(salt)
                sets.append("pin_hash=?"); args.append(h)
            if sets:
                args.append(row["id"])
                c.execute(f"UPDATE users SET {','.join(sets)} WHERE id=?", args)
            if pin or (body.get("is_active") is not None
                       and not body["is_active"]):
                # a changed/reset PIN (or a deactivation) must kill every
                # existing session for that user immediately
                c.execute("DELETE FROM sessions WHERE user_id=?",
                          (row["id"],))
        else:
            if not pin:
                raise HTTPException(400, "新用户必须设置 PIN")
            salt, h = hash_pin(pin)
            c.execute(
                "INSERT INTO users(username,display_name,role,pin_salt,pin_hash,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (username, str(body.get("display_name", username)),
                 body.get("role") if body.get("role") in ("ADMIN", "STAFF") else "STAFF",
                 salt, h, now_iso()),
            )
    return {"ok": True}


# --------------------------------------------------------- catalogue ----
@app.get("/api/categories")
def list_categories(authorization: str = Header(default="")):
    current_user(authorization)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM categories WHERE is_active=1 ORDER BY sort,id"
        ).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.post("/api/categories")
async def upsert_category(req: Request, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    with db() as c:
        if body.get("id"):
            cur = c.execute(
                "UPDATE categories SET name=?, sort=? WHERE id=?",
                (name, int(body.get("sort", 0)), int(body["id"])),
            )
            if not cur.rowcount:
                raise HTTPException(404, "category not found")
            cid = int(body["id"])
        else:
            cur = c.execute(
                "INSERT INTO categories(name,sort) VALUES(?,?)",
                (name, int(body.get("sort", 0))),
            )
            cid = cur.lastrowid
    push_event({"type": "catalog"})
    return {"ok": True, "id": cid}


@app.delete("/api/categories/{cid}")
def delete_category(cid: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        cur = c.execute(
            "UPDATE categories SET is_active=0 WHERE id=? AND is_active=1",
            (cid,))
        if not cur.rowcount:
            raise HTTPException(404, "category not found")
        moved = c.execute(
            "UPDATE products SET category_id=NULL WHERE category_id=?",
            (cid,)).rowcount
    push_event({"type": "catalog"})
    return {"ok": True, "products_uncategorized": moved}


def product_dict(r):
    d = dict(r)
    d["low_stock"] = 0  # filled by caller when threshold known
    return d


@app.get("/api/products")
def list_products(authorization: str = Header(default=""), search: str = "",
                  category: int = 0, include_inactive: int = 0):
    user = current_user(authorization)
    sql = "SELECT p.*, cat.name category_name," \
          " (SELECT 1 FROM product_images pi WHERE pi.product_id=p.id) has_image," \
          " (SELECT COALESCE(MAX(id),0) FROM stock_moves WHERE product_id=p.id) stock_revision" \
          " FROM products p" \
          " LEFT JOIN categories cat ON cat.id=p.category_id WHERE 1=1"
    args = []
    if not include_inactive:
        sql += " AND p.is_active=1"
    if category:
        sql += " AND p.category_id=?"; args.append(category)
    if search:
        sql += " AND (p.name LIKE ? OR p.sku LIKE ? OR p.barcode LIKE ?)"
        args += [f"%{search}%"] * 3
    sql += " ORDER BY p.name"
    with db() as c:
        rows = c.execute(sql, args).fetchall()
        thr = c.execute(
            "SELECT value FROM settings WHERE key='low_stock_threshold'"
        ).fetchone()
    try:
        threshold = float(thr["value"]) if thr and thr["value"] else 10.0
    except (TypeError, ValueError):
        threshold = 10.0
    items = []
    for r in rows:
        d = product_dict(r)
        # a product's own reorder level wins over the global threshold
        own_thr = float(d.get("reorder_level") or 0)
        d["low_stock"] = 1 if d["stock_qty"] <= (
            own_thr if own_thr > 0 else threshold) else 0
        if user["role"] != "ADMIN":
            # cost is margin data; tills only need price and stock
            d["cost_cents"] = None
        items.append(d)
    return {"ok": True, "items": items}


@app.post("/api/products")
async def upsert_product(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    for field in ("price_cents", "cost_cents"):
        if field in body and body[field] is not None:
            if _int_or_400(body[field], field) < 0:
                raise HTTPException(400, f"{field} must be >= 0")
    if body.get("stocktake") is not None:
        try:
            count = float(body["stocktake"])
            if not math.isfinite(count) or count < 0:
                raise HTTPException(400, "stocktake must be a finite non-negative number")
        except (TypeError, ValueError):
            raise HTTPException(400, "stocktake must be a number")
    if body.get("reorder_level") is not None:
        try:
            if float(body["reorder_level"]) < 0:
                raise HTTPException(400, "reorder_level must be >= 0")
        except (TypeError, ValueError):
            raise HTTPException(400, "reorder_level must be a number")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        bc_in = str(body.get("barcode", "")).strip()
        if bc_in:
            clash = c.execute(
                "SELECT id, name FROM products WHERE barcode=? AND id<>?",
                (bc_in, int(body.get("id") or 0))).fetchone()
            if clash:
                raise HTTPException(
                    400, "条码已被商品「" + clash["name"] + "」使用"
                    " / barcode already in use")
        if body.get("id"):
            pid = int(body["id"])
            old = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
            if not old:
                raise HTTPException(404, "product not found")
            if body.get("stocktake") is not None:
                _check_stocktake(c, old, body)
            c.execute(
                "UPDATE products SET sku=?,barcode=?,name=?,name_en=?,"
                "category_id=?,price_cents=?,cost_cents=?,unit=?,is_active=?,"
                "reorder_level=?,updated_at=? WHERE id=?",
                (str(body.get("sku", old["sku"])), str(body.get("barcode", old["barcode"])),
                 name, str(body.get("name_en", old["name_en"])),
                 body.get("category_id", old["category_id"]),
                 int(body.get("price_cents", old["price_cents"])),
                 int(body.get("cost_cents", old["cost_cents"])),
                 str(body.get("unit", old["unit"])),
                 1 if body.get("is_active", old["is_active"]) else 0,
                 float(body.get("reorder_level", old["reorder_level"])),
                 now_iso(), pid),
            )
            if body.get("stocktake") is not None:
                new_qty = float(body["stocktake"])
                delta = new_qty - old["stock_qty"]
                c.execute("UPDATE products SET stock_qty=? WHERE id=?", (new_qty, pid))
                c.execute(
                    "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (pid, delta, new_qty, "stocktake", user["username"], now_iso()),
                )
        else:
            cur = c.execute(
                "INSERT INTO products(sku,barcode,name,name_en,category_id,"
                "price_cents,cost_cents,stock_qty,unit,reorder_level,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (str(body.get("sku", "")), str(body.get("barcode", "")), name,
                 str(body.get("name_en", "")), body.get("category_id"),
                 int(body.get("price_cents", 0)),
                 int(body.get("cost_cents", 0)), float(body.get("stock_qty", 0)),
                 str(body.get("unit", "pcs")),
                 float(body.get("reorder_level", 0)), now_iso()),
            )
            pid = cur.lastrowid
            if float(body.get("stock_qty", 0)):
                c.execute(
                    "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (pid, float(body["stock_qty"]), float(body["stock_qty"]),
                     "opening", user["username"], now_iso()),
                )
    push_event({"type": "catalog"})
    return {"ok": True, "id": pid}


def _check_stocktake(c, product, body):
    if "stock_revision" not in body:
        return
    revision = c.execute(
        "SELECT COALESCE(MAX(id),0) FROM stock_moves WHERE product_id=?",
        (product["id"],)).fetchone()[0]
    if revision != body["stock_revision"] or product["stock_qty"] != body.get("expected_stock_qty"):
        raise HTTPException(409, "库存已变动，请刷新并重新盘点")


@app.post("/api/products/{pid}/stocktake")
async def stocktake_product(pid: int, req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    try:
        quantity = float(body["stocktake"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "实盘数量无效")
    if not math.isfinite(quantity) or quantity < 0 or "stock_revision" not in body:
        raise HTTPException(400, "实盘数量或库存版本无效")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        product = c.execute("SELECT * FROM products WHERE id=? AND is_active=1", (pid,)).fetchone()
        if not product:
            raise HTTPException(404, "商品不存在或已停用")
        _check_stocktake(c, product, body)
        c.execute("UPDATE products SET stock_qty=? WHERE id=?", (quantity, pid))
        c.execute("INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                  " VALUES(?,?,?,?,?,?)",
                  (pid, quantity - product["stock_qty"], quantity, "stocktake", user["username"], now_iso()))
    push_event({"type": "catalog"})
    return {"ok": True}


# ------------------------------------------------- product import ----
def _ean13(first12):
    total = sum((1 if i % 2 == 0 else 3) * int(d) for i, d in enumerate(first12))
    return first12 + str((10 - total % 10) % 10)


def _ean13_valid(code):
    return (isinstance(code, str) and len(code) == 13 and code.isdigit()
            and _ean13(code[:12]) == code)


def _gen_barcode(c, taken):
    """Next free in-store EAN-13 (prefix 200) with a correct check digit."""
    seq = int(c.execute("SELECT COUNT(*) AS n FROM products").fetchone()["n"]) + 1
    while True:
        code = _ean13("200" + str(seq).zfill(9))
        if code not in taken and not c.execute(
                "SELECT 1 FROM products WHERE barcode=?", (code,)).fetchone():
            return code
        seq += 1


@app.post("/api/products/import/preview")
async def import_preview(req: Request, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    try:
        data = base64.b64decode(str(body.get("data_b64", "")), validate=True)
    except Exception:
        raise HTTPException(400, "文件数据无效")
    if not data:
        raise HTTPException(400, "文件为空")
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(400, "文件不能超过 10MB")
    try:
        parsed = parse_product_file(data, str(body.get("filename", "")))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(400, "文件解析失败：" + str(e)[:120])
    with db() as c:
        existing = {r["barcode"] for r in c.execute(
            "SELECT barcode FROM products WHERE barcode<>''").fetchall()}
    seen = set()
    for r in parsed["rows"]:
        bc = r.get("barcode", "")
        if not bc:
            r["_status"] = "generate"
        elif bc in seen:
            r["_status"] = "dup_file"
        elif bc in existing:
            r["_status"] = "exists"
        elif len(bc) == 13 and bc.isdigit() and not _ean13_valid(bc):
            r["_status"] = "bad_checksum"
        else:
            r["_status"] = "ok"
        if bc:
            seen.add(bc)
    return {"ok": True, **parsed}


@app.post("/api/products/import/confirm")
async def import_confirm(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    rows = body.get("rows") or []
    if not isinstance(rows, list) or not rows:
        raise HTTPException(400, "没有可导入的商品")
    if len(rows) > 1000:
        raise HTTPException(400, "一次最多导入 1000 条")
    created, skipped = [], []
    with db() as c:
        existing = {r["barcode"]: r["name"] for r in c.execute(
            "SELECT barcode, name FROM products WHERE barcode<>''").fetchall()}
        taken = set(existing)
        cat_cache = {}
        for r in rows:
            name = str(r.get("name", "")).strip()
            if not name:
                skipped.append({"name": "(无名称)", "reason": "缺少名称"})
                continue
            try:
                price = int(r.get("price_cents"))
                cost = int(r.get("cost_cents") or 0)
                stock = float(r.get("stock_qty") or 0)
            except (TypeError, ValueError):
                skipped.append({"name": name, "reason": "价格/库存不是数字"})
                continue
            if price < 0 or cost < 0 or stock < 0:
                skipped.append({"name": name, "reason": "价格/成本/库存不能为负"})
                continue
            bc = str(r.get("barcode", "")).strip()
            generated = False
            if bc:
                if len(bc) == 13 and bc.isdigit() and not _ean13_valid(bc):
                    skipped.append({"name": name, "reason": "条码校验位错误"})
                    continue
                if bc in taken:
                    why = ("文件内条码重复" if existing.get(bc) is None
                           else "条码已被商品「" + str(existing.get(bc)) + "」使用")
                    skipped.append({"name": name, "reason": why})
                    continue
            else:
                dupe = c.execute(
                    "SELECT id FROM products WHERE is_active=1"
                    " AND LOWER(TRIM(name))=LOWER(TRIM(?))",
                    (name,)).fetchone()
                if dupe:
                    skipped.append({
                        "name": name,
                        "reason": "同名商品已存在且本行无条码，未重复创建"})
                    continue
                bc = _gen_barcode(c, taken)
                generated = True
            taken.add(bc)
            cat_id = None
            cat_name = str(r.get("category_name", "")).strip()
            if cat_name:
                if cat_name not in cat_cache:
                    crow = c.execute(
                        "SELECT id FROM categories WHERE name=? AND is_active=1",
                        (cat_name,)).fetchone()
                    if crow:
                        cat_cache[cat_name] = crow["id"]
                    else:
                        cur = c.execute("INSERT INTO categories(name) VALUES(?)",
                                        (cat_name,))
                        cat_cache[cat_name] = cur.lastrowid
                cat_id = cat_cache[cat_name]
            cur = c.execute(
                "INSERT INTO products(sku,barcode,name,name_en,category_id,"
                "price_cents,cost_cents,stock_qty,unit,reorder_level,updated_at,is_active)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(r.get("sku", "")), bc, name, str(r.get("name_en", "")),
                 cat_id, price, cost, stock,
                 str(r.get("unit", "") or "pcs"), 0, now_iso(), int(bool(r.get("is_active", True)))),
            )
            pid = cur.lastrowid
            if stock:
                c.execute(
                    "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (pid, stock, stock, "import", user["username"], now_iso()),
                )
            created.append({"id": pid, "name": name, "barcode": bc,
                            "generated": generated})
    if created:
        push_event({"type": "catalog"})
    return {"ok": True, "created": created, "skipped": skipped,
            "created_count": len(created), "skipped_count": len(skipped)}


@app.post("/api/products/{pid}/barcode")
async def regenerate_barcode(pid: int, req: Request,
                             authorization: str = Header(default="")):
    """Generate a fresh EAN-13 for an existing product, retiring the old
    code. Admin-only AND the admin must re-enter their own PIN, so a
    barcode can never be swapped by accident or by a staff account."""
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    pin = str(body.get("pin", ""))
    with db() as c:
        me = c.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        if not me or not verify_pin(pin, me["pin_salt"], me["pin_hash"]):
            raise HTTPException(403, "管理员 PIN 不正确")
        prod = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if not prod:
            raise HTTPException(404, "product not found")
        old = prod["barcode"] or ""
        taken = {r["barcode"] for r in c.execute(
            "SELECT barcode FROM products WHERE barcode<>'' AND id<>?",
            (pid,)).fetchall()}
        new_code = _gen_barcode(c, taken)
        c.execute("UPDATE products SET barcode=?, updated_at=? WHERE id=?",
                  (new_code, now_iso(), pid))
        c.execute(
            "INSERT INTO audit_logs(occurred_at,username,role,action,module,"
            "product_id,product_name,context,old_value,new_value,reason)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), user["username"], user["role"], "barcode_regenerate",
             "products", pid, prod["name"], "product",
             old, new_code, "管理员确认后生成新条码" if old else "管理员确认后生成条码"))
    return {"ok": True, "barcode": new_code, "old_barcode": old}


# -------------------------------------------------------------- sales ----
@app.post("/api/sales")
async def create_sale(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    body = await req.json()
    items = body.get("items") or []
    if not items:
        raise HTTPException(400, "items required")
    method = str(body.get("method", "CASH")).upper()
    if method not in ("CASH", "CARD", "DUITNOW", "CREDIT"):
        raise HTTPException(400, "付款方式无效")
    discount = _int_or_400(body.get("discount_cents", 0), "discount_cents")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        trow = c.execute(
            "SELECT value FROM settings WHERE key='training_mode'").fetchone()
        training = bool(trow) and trow["value"] == "1"
        # Idempotency: a retried checkout (network blip after the sale was
        # recorded) carries the same client_ref and gets the original sale
        # back instead of double-posting.
        client_ref = str(body.get("client_ref", "")).strip()
        if client_ref:
            ex = c.execute("SELECT * FROM sales WHERE client_ref=?",
                           (client_ref,)).fetchone()
            if ex:
                return {"ok": True, "id": ex["id"],
                        "receipt_no": ex["receipt_no"],
                        "total_cents": ex["total_cents"],
                        "change_cents": ex["change_cents"],
                        "rounding_cents": ex["rounding_cents"],
                        "training": bool(ex["is_training"]),
                        "method": ex["method"], "paid_cents": ex["paid_cents"],
                        "duplicate": True}
        if "is_training" in body and body["is_training"] != training:
            raise HTTPException(409, "训练模式已切换，请重新核对订单")
        bank_ref = "" if training else _bank_reference(body.get("bank_ref"))
        if bank_ref:
            dup = c.execute(
                "SELECT id, receipt_no FROM sales WHERE UPPER(TRIM(bank_ref))=?"
                " AND is_training=0", (bank_ref,)).fetchone()
            if dup:
                raise HTTPException(
                    409, "该到账已入账（" + dup["receipt_no"]
                    + "），请勿重复结账 / bank ref already posted")
        subtotal = 0
        item_discounts = 0
        by_pid = {}
        for it in items:
            pid = _int_or_400(it.get("product_id"), "product_id")
            p = c.execute("SELECT * FROM products WHERE id=? AND is_active=1",
                          (pid,)).fetchone()
            if not p:
                raise HTTPException(400, f"product {pid} not found")
            try:
                qty = float(it["qty"])
            except (TypeError, ValueError):
                raise HTTPException(400, "qty must be a number")
            if not math.isfinite(qty) or qty <= 0 or qty > 1000000:
                raise HTTPException(400, "qty out of range")
            price = int(p["price_cents"])
            if "expected_price_cents" in it and it["expected_price_cents"] != price:
                raise HTTPException(409, "商品售价已变动，请核对金额后重新结账")
            line_total = _line_total(price, qty)
            ld = _int_or_400(it.get("discount_cents", 0), "discount_cents")
            if ld < 0 or ld > line_total:
                raise HTTPException(400, "line discount out of range")
            item_discounts += ld
            subtotal += line_total
            net_line = line_total - ld
            if pid in by_pid:
                prev = by_pid[pid]
                by_pid[pid] = (prev[0], prev[1] + qty, prev[2],
                               prev[3] + net_line, prev[4] + ld)
            else:
                by_pid[pid] = (p, qty, price, net_line, ld)
        lines = list(by_pid.values())
        if discount < 0:
            raise HTTPException(400, "discount out of range")
        net = subtotal - item_discounts
        order_applied = min(discount, net)
        raw_payable = net - order_applied
        if method == "CREDIT":
            total = raw_payable
            rounding = 0
        else:
            total = _round5(raw_payable)
            rounding = total - raw_payable
        if method == "CREDIT" and not body.get("customer_id"):
            raise HTTPException(400, "赊账必须选择客户")
        cust_name = None
        cust_phone = str(body.get("customer_phone") or "").strip() or None
        if body.get("customer_id") is not None:
            cu = c.execute(
                "SELECT id, name, phone FROM customers WHERE id=?"
                " AND is_active=1",
                (_int_or_400(body["customer_id"], "customer_id"),)).fetchone()
            if not cu:
                raise HTTPException(400, "customer not found")
            cust_name = cu["name"]
            cust_phone = cust_phone or cu["phone"] or None
        if "expected_total_cents" in body and body["expected_total_cents"] != total:
            raise HTTPException(409, "应收金额已变动，请重新核对后结账")
        # Large discounts need a supervisor's PIN, verified here on the
        # server (any active ADMIN) — the client-side prompt alone would
        # be theatre. Threshold is a setting; default RM50.
        total_discount = item_discounts + order_applied
        if total_discount > 0:
            thr_row = c.execute(
                "SELECT value FROM settings"
                " WHERE key='discount_pin_above_cents'").fetchone()
            try:
                pin_above = int(thr_row["value"]) if thr_row \
                    and thr_row["value"] else 5000
            except (TypeError, ValueError):
                pin_above = 5000
            if total_discount > pin_above:
                apin = str(body.get("admin_pin", ""))
                pin_ok = False
                if apin:
                    for a in c.execute(
                            "SELECT pin_salt, pin_hash FROM users"
                            " WHERE role='ADMIN' AND is_active=1").fetchall():
                        if verify_pin(apin, a["pin_salt"], a["pin_hash"]):
                            pin_ok = True
                            break
                if not pin_ok:
                    raise HTTPException(
                        403, "本单折扣共 RM"
                        + f"{total_discount / 100:.2f}，超过 RM"
                        + f"{pin_above / 100:.0f} 需要管理员 PIN"
                        + " / admin PIN required for this discount")
        paid = _int_or_400(
            body.get("paid_cents", 0 if method == "CREDIT" else total),
            "paid_cents")
        if paid < 0:
            raise HTTPException(400, "paid_cents must be >= 0")
        if method == "CREDIT":
            if paid > total:
                raise HTTPException(400, "deposit exceeds total")
        elif paid < total:
            raise HTTPException(400, "收款不足")
        elif method in ("CARD", "DUITNOW") and paid != total:
            raise HTTPException(409, "实收与应收金额不一致，请核对付款")
        change = max(0, paid - total) if method == "CASH" else 0
        deposit_method = None
        if method == "CREDIT":
            dm = str(body.get("deposit_method", "")).upper()
            if dm == "DUITNOW_QR":
                dm = "DUITNOW"
            if dm in ("CASH", "CARD", "DUITNOW"):
                deposit_method = dm
            elif paid > 0:
                # clients that predate deposit-method selection paid
                # deposits at the till in cash
                deposit_method = "CASH"
        duitnow_paid = paid > 0 and (method == "DUITNOW" or deposit_method == "DUITNOW")
        if not training and duitnow_paid and not bank_ref:
            raise HTTPException(400, "请输入本单的银行流水号")
        if bank_ref:
            if not duitnow_paid:
                raise HTTPException(400, "只有 DuitNow 实收可以关联银行流水")
            claim = _active_payment_claim(c, bank_ref)
            manual = body.get("bank_manual") is True
            verified = body.get("bank_verified") is True
            owns_claim = claim and claim["session_key"] == _claim_session(authorization)
            if claim and not owns_claim:
                raise HTTPException(409, "此流水正在其他设备处理")
            if verified or body.get("bank_claimed") or (claim and not manual):
                if not verified or not owns_claim:
                    raise HTTPException(409, "到账认领已失效，请重新核对付款")
                if _bank_payment_amount(bank_ref) != paid:
                    raise HTTPException(409, "到账金额与本单应收不一致，请核对付款")
            elif manual:
                known = _bank_payment_amount(bank_ref, allow_unavailable=True)
                if known is not None and known != paid:
                    raise HTTPException(409, "银行已同步，实际到账金额与本单不符")
        if not training:
            prow = c.execute(
                "SELECT value FROM settings WHERE key='stock_policy'"
            ).fetchone()
            if prow and prow["value"] == "block":
                for p, qty, price, net_line, ld in lines:
                    if qty > p["stock_qty"] + 1e-9:
                        raise HTTPException(400, f"库存不足：{p['name']}")
        day = today_str()
        prefix = f"P{day.replace('-', '')}-"
        receipt_no = prefix + (
            f"{_next_seq(c, 'sales:' + prefix, 'sales', 'receipt_no', prefix):04d}")
        cur = c.execute(
            "INSERT INTO sales(receipt_no,cashier,customer_id,subtotal_cents,"
            "discount_cents,total_cents,method,paid_cents,change_cents,"
            "bank_ref,created_at,is_training,deposit_method,customer_name,"
            "customer_phone,rounding_cents,item_discount_cents,"
            "order_discount_cents,client_ref)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (receipt_no, user["username"], body.get("customer_id"), subtotal,
             item_discounts + order_applied, total, method, paid, change,
             bank_ref, now_iso(), int(training),
             deposit_method, cust_name, cust_phone, rounding,
             item_discounts, order_applied, client_ref),
        )
        sale_id = cur.lastrowid
        for p, qty, price, line_total, line_disc in lines:
            if p["cost_cents"]:
                unit_cost = int(p["cost_cents"])
            elif c.execute(
                    "SELECT 1 FROM purchase_items WHERE product_id=?"
                    " LIMIT 1", (p["id"],)).fetchone():
                unit_cost = 0
            else:
                # cost genuinely unknown -> NULL, so margin reports treat
                # the line as uncovered instead of 100%-profit "covered"
                unit_cost = None
            c.execute(
                "INSERT INTO sale_items(sale_id,product_id,name,sku,qty,"
                "unit_price_cents,line_total_cents,discount_cents,"
                "unit_cost_cents)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (sale_id, p["id"], p["name"], p["sku"], qty, price,
                 line_total, line_disc, unit_cost),
            )
            if not training:
                new_qty = p["stock_qty"] - qty
                c.execute("UPDATE products SET stock_qty=? WHERE id=?",
                          (new_qty, p["id"]))
                c.execute(
                    "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (p["id"], -qty, new_qty, "sale", receipt_no, now_iso()),
                )
        if bank_ref:
            c.execute("DELETE FROM payment_claims WHERE UPPER(TRIM(ref_no))=?", (bank_ref,))
        if total_discount > 0:
            # the discount audit trail is written by the server from the
            # posted sale itself, so it cannot be skipped or forged by a
            # client the way a voluntary /api/audit post could
            c.execute(
                "INSERT INTO audit_logs(occurred_at,username,role,action,"
                "module,product_id,product_name,context,old_value,new_value,"
                "reason) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (now_iso(), user["username"], user["role"],
                 "order_discount" if order_applied else "line_discount",
                 "pos", None, None, receipt_no, "",
                 str(total_discount), "结账折扣（服务端记录）"))
    push_event({"type": "sale", "receipt_no": receipt_no})
    return {"ok": True, "id": sale_id, "receipt_no": receipt_no,
            "total_cents": total, "change_cents": change,
            "rounding_cents": rounding, "training": training,
            "method": method, "paid_cents": paid}


@app.get("/api/sales")
def list_sales(authorization: str = Header(default=""), date: str = "",
               q: str = "", date_from: str = "", date_to: str = "",
               limit: int = 50, offset: int = 0):
    current_user(authorization)
    sql = "SELECT * FROM sales WHERE 1=1"
    args = []
    if date:
        sql += " AND substr(created_at,1,10)=?"
        args.append(date)
    else:
        if date_from:
            sql += " AND substr(created_at,1,10)>=?"
            args.append(date_from)
        if date_to:
            sql += " AND substr(created_at,1,10)<=?"
            args.append(date_to)
    if q:
        like = f"%{q}%"
        sql += (" AND (receipt_no LIKE ? OR customer_phone LIKE ?"
                " OR customer_name LIKE ? OR method LIKE ?)")
        args += [like, like, like, like]
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args += [max(1, min(int(limit), 500)), max(0, int(offset))]
    with db() as c:
        rows = c.execute(sql, args).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.get("/api/sales/{sale_id}")
def get_sale(sale_id: int, authorization: str = Header(default="")):
    user = current_user(authorization)
    with db() as c:
        sale = c.execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
        if not sale:
            raise HTTPException(404, "sale not found")
        items = c.execute("SELECT * FROM sale_items WHERE sale_id=?", (sale_id,)).fetchall()
        refund_amounts = {}
        if not sale["is_void"] and not sale["is_training"]:
            if sale["method"] == "CREDIT":
                refund_amounts = {r["method"]: r["total"] for r in c.execute(
                    "SELECT method,SUM(amount_cents) total FROM credit_payments WHERE sale_id=? GROUP BY method",
                    (sale_id,))}
                deposit = sale["paid_cents"] - sum(refund_amounts.values())
                if deposit > 0:
                    method = sale["deposit_method"] or "CASH"
                    refund_amounts[method] = refund_amounts.get(method, 0) + deposit
            elif sale["paid_cents"] > sale["change_cents"]:
                refund_amounts[sale["method"]] = sale["paid_cents"] - sale["change_cents"]
    sale_items = [dict(row) for row in items]
    if user["role"] != "ADMIN":
        for item in sale_items:
            item.pop("unit_cost_cents", None)
    return {"ok": True, "sale": dict(sale), "items": sale_items, "refund_amounts": refund_amounts}


@app.post("/api/sales/{sale_id}/void")
async def void_sale(sale_id: int, req: Request,
                    authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    note = "void"
    refunded = False
    refund_amount = None
    try:
        vbody = await req.json()
        if isinstance(vbody, dict):
            note = str(vbody.get("note") or "void").strip()[:200]
            refunded = vbody.get("refund_confirmed") is True
            refund_amount = vbody.get("refund_cents")
    except Exception:
        pass
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        sale = c.execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
        if not sale:
            raise HTTPException(404, "sale not found")
        if sale["is_void"]:
            raise HTTPException(400, "already void")
        refund_required = not sale["is_training"] and sale["paid_cents"] > sale["change_cents"]
        if refund_required and not refunded:
            raise HTTPException(409, "请确认已按原付款方式退回全部已收金额")
        if refund_required and refund_amount != sale["paid_cents"] - sale["change_cents"]:
            raise HTTPException(409, "已收金额已变化，请重新打开小票核对退款")
        c.execute("UPDATE sales SET is_void=1, void_note=?, void_by=?,"
                  " void_at=?, refund_recorded=? WHERE id=?",
                  (note, user["username"], now_iso(), int(refund_required), sale_id))
        c.execute(
            "INSERT INTO audit_logs(occurred_at,username,role,action,module,"
            "product_id,product_name,context,old_value,new_value,reason)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), user["username"], user["role"], "sale_void", "pos",
             None, None, sale["receipt_no"], "", str(sale["total_cents"]),
             note))
        if sale["is_training"]:
            return {"ok": True}
        for it in c.execute("SELECT * FROM sale_items WHERE sale_id=?", (sale_id,)):
            p = c.execute("SELECT stock_qty FROM products WHERE id=?",
                          (it["product_id"],)).fetchone()
            if p:
                new_qty = p["stock_qty"] + it["qty"]
                c.execute("UPDATE products SET stock_qty=? WHERE id=?",
                          (new_qty, it["product_id"]))
                c.execute(
                    "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (it["product_id"], it["qty"], new_qty, "void",
                     sale["receipt_no"], now_iso()),
                )
    push_event({"type": "sale", "receipt_no": sale["receipt_no"]})
    return {"ok": True}


# ----------------------------------------------------------- settings ----
@app.get("/api/settings")
def get_settings(authorization: str = Header(default="")):
    current_user(authorization)
    with db() as c:
        rows = c.execute("SELECT key,value FROM settings").fetchall()
    return {"ok": True, "settings": {r["key"]: r["value"] for r in rows
                                     if not r["key"].startswith("doc_seq:")}}


@app.post("/api/settings")
async def post_settings(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    incoming = body.get("settings") or {}
    if "low_stock_threshold" in incoming:
        v = _int_or_400(incoming["low_stock_threshold"],
                        "low_stock_threshold")
        if v < 0 or v > 99999:
            raise HTTPException(400, "low_stock_threshold out of range")
        incoming["low_stock_threshold"] = str(v)
    if "training_mode" in incoming:
        incoming["training_mode"] = \
            "1" if str(incoming["training_mode"]) == "1" else "0"
    if "receipt_char_width" in incoming:
        w = _int_or_400(incoming["receipt_char_width"], "receipt_char_width")
        if w < 24 or w > 64:
            raise HTTPException(400, "receipt_char_width must be 24-64")
        incoming["receipt_char_width"] = str(w)
    if "hold_timeout_minutes" in incoming:
        t = _int_or_400(incoming["hold_timeout_minutes"],
                        "hold_timeout_minutes")
        if t < 0 or t > 100000:
            raise HTTPException(400, "hold_timeout_minutes out of range")
        incoming["hold_timeout_minutes"] = str(t)
    if "stock_policy" in incoming:
        incoming["stock_policy"] = \
            "block" if str(incoming["stock_policy"]) == "block" else "warn"
    if "scan_feedback" in incoming:
        incoming["scan_feedback"] = str(incoming["scan_feedback"]) \
            if str(incoming["scan_feedback"]) in ("beep", "vibrate", "mute") \
            else "beep"
    for k in ("receipt_show_sku", "receipt_show_cashier",
              "receipt_show_datetime", "receipt_show_payment",
              "receipt_show_change", "receipt_show_discount",
              "receipt_show_unit_price", "receipt_show_qty",
              "receipt_show_duitnow_qr", "product_images_enabled",
              "bt_printer_enabled"):
        if k in incoming:
            incoming[k] = "1" if str(incoming[k]) in ("1", "true") else "0"
    with db() as c:
        old_settings = {r["key"]: r["value"] for r in
                        c.execute("SELECT key,value FROM settings")}
        if "duitnow_qr_payload" in incoming and \
                str(incoming["duitnow_qr_payload"]) != \
                old_settings.get("duitnow_qr_payload", ""):
            # the QR payload decides where the money lands: changing or
            # clearing it needs the admin's own PIN re-entered, exactly
            # like regenerating a barcode does
            pin = str(body.get("admin_pin", ""))
            if not pin or not verify_pin(pin, user["pin_salt"],
                                         user["pin_hash"]):
                raise HTTPException(
                    403, "更改 DuitNow 收款码需要管理员本人 PIN"
                    " / admin PIN required to change the DuitNow QR")
        for k, v in incoming.items():
            if k in SETTING_KEYS:
                c.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, str(v)),
                )
        if ("training_mode" in incoming
                and incoming["training_mode"] != old_settings.get("training_mode", "0")):
            c.execute("DELETE FROM payment_claims")
        for k in ("duitnow_qr_payload", "training_mode", "stock_policy",
                  "discount_pin_above_cents", "low_stock_threshold"):
            if k in incoming and k in SETTING_KEYS:
                old_v = old_settings.get(k, "")
                new_v = str(incoming[k])
                if old_v != new_v:
                    def _mask(x, key=k):
                        return ("len=" + str(len(x)) + " " + x[:8]) \
                            if key == "duitnow_qr_payload" else x
                    c.execute(
                        "INSERT INTO audit_logs(occurred_at,username,role,"
                        "action,module,product_id,product_name,context,"
                        "old_value,new_value,reason)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (now_iso(), user["username"], user["role"],
                         "setting_change", "settings", None, None, k,
                         _mask(old_v), _mask(new_v), ""))
    push_event({"type": "settings"})
    return {"ok": True}


# --------------------------------------------------------- QR decode ----
async def _proxy_decode(body):
    image_b64 = body.get("image_base64", "")
    if not image_b64:
        raise HTTPException(400, "image_base64 required")
    if not SYNC_TOKEN:
        raise HTTPException(503, "helper token not configured on server")
    try:
        raw = base64.b64decode(image_b64)
    except Exception:
        raise HTTPException(400, "image_base64 is not valid base64")
    if len(raw) > 8 * 1024 * 1024:
        raise HTTPException(400, "image too large (max 8MB)")
    try:
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            resp = await client.post(
                f"{HELPER_BASE}/api/v1/qr/decode",
                files={"file": ("qr.png", raw)},
                headers={TOKEN_HDR: SYNC_TOKEN, "X-LAN-Sync-" + "Token": SYNC_TOKEN},
            )
    except httpx.HTTPError:
        raise HTTPException(502, "helper service unreachable")
    if resp.status_code != 200:
        raise HTTPException(502, f"decode failed ({resp.status_code})")
    return resp.json()


@app.post("/api/qr/decode")
async def qr_decode(req: Request, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    return await _proxy_decode(await req.json())


@app.post("/api/scan/decode")
async def scan_decode(req: Request, authorization: str = Header(default="")):
    """Photo-based barcode/QR decode for the till scan page. Any signed-in
    user may decode (read-only); saving a decoded DuitNow payload into
    settings stays admin-gated."""
    current_user(authorization)
    return await _proxy_decode(await req.json())


def _snapshot_db(tag):
    """Full SQLite snapshot of the POS database (used before destructive
    maintenance). Keeps the newest 10. Returns the path or None."""
    try:
        bdir = os.path.join(APP_DIR, "backups")
        os.makedirs(bdir, mode=0o700, exist_ok=True)
        stamp = datetime.now(KL).strftime("%Y%m%d-%H%M%S-%f")
        dest = os.path.join(bdir, f"pos2-{tag}-{stamp}.db")
        os.close(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        src_conn = sqlite3.connect(DB_PATH)
        dst_conn = sqlite3.connect(dest)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        files = sorted((f for f in glob.glob(os.path.join(bdir, "pos2-*.db")) if f != dest),
                       key=os.path.getmtime, reverse=True)
        for f in files[9:]:
            try:
                os.remove(f)
            except OSError:
                pass
        return dest
    except Exception:
        return None


# ------------------------------------------------- maintenance wipe ----
@app.post("/api/admin/wipe")
async def admin_wipe(req: Request, authorization: str = Header(default="")):
    """Go-live data wipe with checkbox categories + dry-run counts.
    Accounts and settings are never wiped."""
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    cats = [str(x) for x in (body.get("categories") or [])]
    dry = bool(body.get("dry_run"))
    snap_name = None
    if not dry:
        # wiping is irreversible: the admin re-enters their own PIN and
        # the server snapshots the whole database first, every time
        pin = str(body.get("pin", ""))
        if not pin or not verify_pin(pin, user["pin_salt"],
                                     user["pin_hash"]):
            raise HTTPException(
                403, "清零需要管理员本人 PIN / admin PIN required")
        snap = _snapshot_db("pre-wipe")
        if not snap:
            raise HTTPException(
                500, "清零前自动备份失败，已取消 / snapshot failed")
        snap_name = os.path.basename(snap)
    counts = {}

    def _count(c, key, sql):
        if key in cats:
            counts[key] = c.execute(sql).fetchone()["n"]

    with db() as c:
        _count(c, "sales", "SELECT COUNT(*) n FROM sales")
        _count(c, "purchases", "SELECT COUNT(*) n FROM purchases")
        _count(c, "stock_moves", "SELECT COUNT(*) n FROM stock_moves")
        _count(c, "held_orders", "SELECT COUNT(*) n FROM held_orders WHERE picked_at=0")
        _count(c, "daily_closings", "SELECT COUNT(*) n FROM daily_closings")
        _count(c, "audit", "SELECT COUNT(*) n FROM audit_logs")
        _count(c, "products", "SELECT COUNT(*) n FROM products")
        _count(c, "customers", "SELECT COUNT(*) n FROM customers")
        _count(c, "suppliers", "SELECT COUNT(*) n FROM suppliers")
        _count(c, "categories", "SELECT COUNT(*) n FROM categories")
        _count(c, "einvoices", "SELECT COUNT(*) n FROM einvoice_status")
        if "stock_zero" in cats:
            counts["stock_zero"] = c.execute(
                "SELECT COUNT(*) n FROM products").fetchone()["n"]
    if "payments" in cats:
        try:
            counts["payments"] = _payments_read(
                "SELECT COUNT(*) n FROM payments")[0]["n"]
        except Exception:
            counts["payments"] = 0
    if dry:
        return {"ok": True, "dry_run": True, "counts": counts}
    if "payments" in cats:
        if not SYNC_TOKEN:
            raise HTTPException(503, "helper token not configured on server")
        try:
            async with httpx.AsyncClient(timeout=30,
                                         trust_env=False) as client:
                resp = await client.post(
                    f"{HELPER_BASE}/api/v1/admin/wipe-payments",
                    headers={TOKEN_HDR: SYNC_TOKEN,
                             "X-LAN-Sync-" + "Token": SYNC_TOKEN})
        except httpx.HTTPError:
            raise HTTPException(502, "helper service unreachable")
        if resp.status_code != 200:
            raise HTTPException(502, f"payments wipe failed ({resp.status_code})")
    with db() as c:
        if "sales" in cats:
            c.execute("DELETE FROM sale_items")
            c.execute("DELETE FROM credit_payments")
            c.execute("DELETE FROM sales")
        if "sales" in cats or "payments" in cats:
            c.execute("DELETE FROM payment_claims")
        if "payments" in cats:
            _save_payment_cursor(c, 0)
        if "purchases" in cats:
            c.execute("DELETE FROM purchase_draft_lines WHERE draft_id IN"
                      " (SELECT id FROM purchase_drafts WHERE status='committed')")
            c.execute("DELETE FROM purchase_drafts WHERE status='committed'")
            c.execute("DELETE FROM purchase_audit_log WHERE purchase_id IS NOT NULL")
            c.execute("UPDATE stock_moves SET purchase_id=NULL WHERE purchase_id IS NOT NULL")
            c.execute("DELETE FROM purchase_items")
            c.execute("DELETE FROM purchases")
        if "stock_moves" in cats:
            c.execute("DELETE FROM stock_moves")
        if "held_orders" in cats:
            c.execute("DELETE FROM held_orders")
        if "daily_closings" in cats:
            c.execute("DELETE FROM daily_closings")
        if "audit" in cats:
            c.execute("DELETE FROM audit_logs")
            c.execute("DELETE FROM barcode_queue")
        if "products" in cats:
            c.execute("DELETE FROM product_images")
            c.execute("DELETE FROM supplier_product_aliases")
            c.execute("DELETE FROM barcode_queue")
            c.execute(
                "UPDATE purchase_draft_lines SET matched_product_id=NULL")
            c.execute("DELETE FROM products")
        if "customers" in cats:
            c.execute("DELETE FROM customers")
        if "suppliers" in cats:
            c.execute("DELETE FROM suppliers")
        if "categories" in cats:
            c.execute("DELETE FROM categories")
        if "einvoices" in cats:
            c.execute("DELETE FROM einvoice_status")
        if "stock_zero" in cats:
            c.execute(
                "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                " SELECT id,-stock_qty,0,'stock_zero',?,? FROM products WHERE stock_qty<>0",
                (user["username"], now_iso()))
            c.execute("UPDATE products SET stock_qty=0")
    push_event({"type": "sale"})
    push_event({"type": "settings"})
    return {"ok": True, "counts": counts, "backup": snap_name}


# ----------------------------------------------------- barcode queue ----
@app.post("/api/barcode-queue")
async def enqueue_barcode(req: Request,
                          authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    pid = _int_or_400(body.get("product_id"), "product_id")
    copies = _int_or_400(body.get("copies", 1), "copies")
    if copies < 1:
        copies = 1
    if copies > 999:
        raise HTTPException(400, "copies too large")
    with db() as c:
        p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if not p:
            raise HTTPException(404, "product not found")
        if not str(p["barcode"] or "").strip():
            raise HTTPException(400, "商品无条码 / Product has no barcode")
        cur = c.execute(
            "INSERT INTO barcode_queue(product_id,barcode,product_name,sku,"
            "price_cents,copies,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (pid, p["barcode"], p["name"], p["sku"] or "",
             p["price_cents"], copies, "pending", now_iso()))
        qid = cur.lastrowid
    return {"ok": True, "id": qid}


@app.get("/api/barcode-queue")
def list_barcode_queue(authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        rows = c.execute(
            "SELECT * FROM barcode_queue WHERE status='pending' ORDER BY id"
        ).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.delete("/api/barcode-queue/{qid}")
def delete_barcode_queue(qid: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        c.execute("DELETE FROM barcode_queue WHERE id=?", (qid,))
    return {"ok": True}


@app.post("/api/barcode-queue/{qid}/done")
def done_barcode_queue(qid: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        c.execute("UPDATE barcode_queue SET status='done' WHERE id=?", (qid,))
    return {"ok": True}



# ------------------------------------------- purchase drafts (OCR) ------
def _draft_dict(c, d):
    out = dict(d)
    lines = c.execute(
        "SELECT * FROM purchase_draft_lines WHERE draft_id=? ORDER BY sort_order, id",
        (d["id"],)).fetchall()
    out["lines"] = [dict(r) for r in lines]
    return out


def _save_draft_lines(c, draft_id, lines):
    c.execute("DELETE FROM purchase_draft_lines WHERE draft_id=?", (draft_id,))
    for i, ln in enumerate(lines or []):
        c.execute(
            "INSERT INTO purchase_draft_lines(draft_id,sort_order,raw_text,"
            "raw_product_name,matched_product_id,matched_product_name,"
            "match_confidence,quantity,unit,unit_cost_cents,"
            "line_subtotal_cents,orig_quantity,orig_unit_cost_cents,"
            "orig_line_subtotal_cents,conversion_factor,user_modified)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (draft_id, i, str(ln.get("raw_text", "")),
             str(ln.get("raw_product_name", "")),
             ln.get("matched_product_id"), ln.get("matched_product_name"),
             float(ln.get("match_confidence", 0) or 0),
             float(ln.get("quantity", 0) or 0),
             str(ln.get("unit", "pcs") or "pcs"),
             int(ln.get("unit_cost_cents", 0) or 0),
             int(ln.get("line_subtotal_cents", 0) or 0),
             ln.get("orig_quantity"), ln.get("orig_unit_cost_cents"),
             ln.get("orig_line_subtotal_cents"),
             float(ln.get("conversion_factor", 1) or 1),
             1 if ln.get("user_modified") else 0))


@app.post("/api/purchase-drafts")
async def create_draft(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    with db() as c:
        cur = c.execute(
            "INSERT INTO purchase_drafts(supplier_id,supplier_name,invoice_no,"
            "invoice_date,ocr_raw_text,discount_cents,tax_cents,"
            "delivery_fee_cents,other_fee_cents,invoice_total_cents,status,"
            "created_by,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?, 'draft', ?,?,?)",
            (body.get("supplier_id"), str(body.get("supplier_name", "")),
             str(body.get("invoice_no", "")), str(body.get("invoice_date", "")),
             str(body.get("ocr_raw_text", "")),
             int(body.get("discount_cents", 0) or 0),
             int(body.get("tax_cents", 0) or 0),
             int(body.get("delivery_fee_cents", 0) or 0),
             int(body.get("other_fee_cents", 0) or 0),
             body.get("invoice_total_cents"),
             user["username"], now_iso(), now_iso()))
        did = cur.lastrowid
        _save_draft_lines(c, did, body.get("lines"))
    return {"ok": True, "id": did}


@app.get("/api/purchase-drafts")
def list_drafts(authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        rows = c.execute(
            "SELECT d.*, (SELECT COUNT(*) FROM purchase_draft_lines l"
            " WHERE l.draft_id=d.id) line_count FROM purchase_drafts d"
            " WHERE d.status='draft' ORDER BY d.id DESC").fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.get("/api/purchase-drafts/{draft_id}")
def get_draft(draft_id: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        d = c.execute("SELECT * FROM purchase_drafts WHERE id=?",
                      (draft_id,)).fetchone()
        if not d:
            raise HTTPException(404, "draft not found")
        return {"ok": True, "draft": _draft_dict(c, d)}


@app.put("/api/purchase-drafts/{draft_id}")
async def update_draft(draft_id: int, req: Request,
                       authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    with db() as c:
        d = c.execute("SELECT * FROM purchase_drafts WHERE id=?",
                      (draft_id,)).fetchone()
        if not d:
            raise HTTPException(404, "draft not found")
        if d["status"] != "draft":
            raise HTTPException(400, "draft already committed")
        c.execute(
            "UPDATE purchase_drafts SET supplier_id=?, supplier_name=?,"
            " invoice_no=?, invoice_date=?, discount_cents=?, tax_cents=?,"
            " delivery_fee_cents=?, other_fee_cents=?,"
            " invoice_total_cents=?, updated_at=? WHERE id=?",
            (body.get("supplier_id", d["supplier_id"]),
             str(body.get("supplier_name", d["supplier_name"])),
             str(body.get("invoice_no", d["invoice_no"])),
             str(body.get("invoice_date", d["invoice_date"])),
             int(body.get("discount_cents", d["discount_cents"]) or 0),
             int(body.get("tax_cents", d["tax_cents"]) or 0),
             int(body.get("delivery_fee_cents", d["delivery_fee_cents"]) or 0),
             int(body.get("other_fee_cents", d["other_fee_cents"]) or 0),
             body.get("invoice_total_cents", d["invoice_total_cents"]),
             now_iso(), draft_id))
        if "lines" in body:
            _save_draft_lines(c, draft_id, body.get("lines"))
    return {"ok": True}


@app.delete("/api/purchase-drafts/{draft_id}")
def delete_draft(draft_id: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        c.execute("DELETE FROM purchase_draft_lines WHERE draft_id=?",
                  (draft_id,))
        c.execute("DELETE FROM purchase_drafts WHERE id=?", (draft_id,))
    return {"ok": True}


@app.post("/api/purchase-drafts/{draft_id}/commit")
async def commit_draft(draft_id: int, req: Request,
                       authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = {}
    try:
        body = await req.json()
    except Exception:
        pass
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        d = c.execute("SELECT * FROM purchase_drafts WHERE id=?",
                      (draft_id,)).fetchone()
        if not d:
            raise HTTPException(404, "draft not found")
        if d["status"] == "committed" and d["committed_purchase_id"]:
            existing = c.execute("SELECT id,purchase_no,total_cents FROM purchases WHERE id=?",
                                 (d["committed_purchase_id"],)).fetchone()
            if existing:
                return {"ok": True, **dict(existing), "idempotent": True}
            raise HTTPException(409, "此草稿关联的采购单已删除")
        lines = c.execute(
            "SELECT * FROM purchase_draft_lines WHERE draft_id=?"
            " ORDER BY sort_order, id", (draft_id,)).fetchall()
        if not lines:
            raise HTTPException(400, "草稿没有商品行 / Draft has no lines")
        if not d["supplier_id"] and not d["supplier_name"]:
            raise HTTPException(400, "草稿未选供应商 / No supplier on draft")
        for ln in lines:
            if not ln["matched_product_id"]:
                raise HTTPException(400, "有商品行未匹配：" +
                                    (ln["raw_product_name"] or ln["raw_text"]))
            if not math.isfinite(ln["quantity"]) or ln["quantity"] <= 0:
                raise HTTPException(400, "数量无效：" + (ln["raw_product_name"] or ""))
            conv = ln["conversion_factor"]
            if not math.isfinite(conv) or conv <= 0:
                raise HTTPException(400, "换算倍率无效：" + (ln["raw_product_name"] or ""))
            if ln["unit_cost_cents"] < 0:
                raise HTTPException(400, "成本不能为负：" + (ln["raw_product_name"] or ""))
            if ln["line_subtotal_cents"] < 0:
                raise HTTPException(400, "采购行小计不能为负")
        inv = (d["invoice_no"] or "").strip()
        if inv:
            dup = c.execute(
                "SELECT id FROM purchases WHERE is_reversed=0"
                " AND supplier_id IS ? AND LOWER(TRIM(invoice_no))=LOWER(?)",
                (d["supplier_id"], inv)).fetchone()
            if dup:
                reason = str(body.get("override_reason", "")).strip()
                if not (body.get("allow_duplicate") and reason):
                    raise HTTPException(
                        409, "重复进货单号（同一供应商已有此单号）。"
                        "管理员可填原因后强制入库。")
                c.execute(
                    "INSERT INTO purchase_audit_log(purchase_id,draft_id,"
                    "occurred_at,username,action,details) VALUES(?,?,?,?,?,?)",
                    (dup["id"], draft_id, now_iso(), user["username"],
                     "duplicate_invoice_override",
                     "override reason: " + reason))
        calc = sum(ln["line_subtotal_cents"] for ln in lines) \
            - d["discount_cents"] + d["tax_cents"] \
            + d["delivery_fee_cents"] + d["other_fee_cents"]
        # the recorded total is what the lines add up to; the OCR-read
        # invoice total is kept only as a cross-check in the audit log
        total = calc
        if total < 0:
            raise HTTPException(400, "采购总额不能为负")
        purchase_no = (
            f"PO-{_next_seq(c, 'purchases:PO-', 'purchases', 'purchase_no', 'PO-'):04d}")
        cur = c.execute(
            "INSERT INTO purchases(supplier_id,invoice_no,fees_cents,"
            "total_cents,cashier,created_at,purchase_no,invoice_date,"
            "discount_cents,tax_cents,delivery_fee_cents,other_fee_cents,"
            "source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'ocr')",
            (d["supplier_id"], inv,
             d["delivery_fee_cents"] + d["other_fee_cents"], total,
             user["username"], now_iso(), purchase_no, d["invoice_date"],
             d["discount_cents"], d["tax_cents"], d["delivery_fee_cents"],
             d["other_fee_cents"]))
        purchase_id = cur.lastrowid
        move_ref = inv or f"PUR{purchase_id}"
        cost_alerts = []
        for ln in lines:
            p = c.execute("SELECT * FROM products WHERE id=?",
                          (ln["matched_product_id"],)).fetchone()
            if not p or not p["is_active"]:
                raise HTTPException(400, "商品不存在或已下架：" +
                                    (ln["raw_product_name"] or ""))
            conv = ln["conversion_factor"]
            stock_in = ln["quantity"] * conv
            unit_cost = int((Decimal(ln["unit_cost_cents"]) / Decimal(str(conv)))
                            .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            line_total = ln["line_subtotal_cents"]
            c.execute(
                "INSERT INTO purchase_items(purchase_id,product_id,name,qty,"
                "cost_cents,line_total_cents,prev_cost_cents,raw_qty,unit,"
                "conversion_factor) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (purchase_id, p["id"], p["name"], stock_in, unit_cost,
                 line_total, p["cost_cents"], ln["quantity"], ln["unit"], conv))
            _al = _cost_alert(p["name"], p["price_cents"],
                              p["cost_cents"], unit_cost)
            if _al:
                cost_alerts.append(_al)
            new_qty = p["stock_qty"] + stock_in
            c.execute("UPDATE products SET stock_qty=?, cost_cents=? WHERE id=?",
                      (new_qty, unit_cost, p["id"]))
            c.execute(
                "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at,purchase_id)"
                " VALUES(?,?,?,?,?,?,?)",
                (p["id"], stock_in, new_qty, "purchase", move_ref, now_iso(),
                 purchase_id))
            alias = (body.get("aliases") or {}).get(str(ln["id"]))
            if alias and d["supplier_id"]:
                c.execute(
                    "INSERT INTO supplier_product_aliases(supplier_id,raw_name,"
                    "normalized_name,product_id,unit,conversion_factor,"
                    "use_count,last_used_at) VALUES(?,?,?,?,?,?,1,?)"
                    " ON CONFLICT(supplier_id,normalized_name) DO UPDATE SET"
                    " product_id=excluded.product_id, unit=excluded.unit,"
                    " conversion_factor=excluded.conversion_factor,"
                    " use_count=supplier_product_aliases.use_count+1,"
                    " last_used_at=excluded.last_used_at",
                    (d["supplier_id"], str(alias.get("raw_name", "")),
                     str(alias.get("normalized_name", "")),
                     p["id"], str(alias.get("unit", ln["unit"])),
                     float(alias.get("conversion_factor", conv) or conv),
                     now_iso()))
        c.execute(
            "INSERT INTO purchase_audit_log(purchase_id,draft_id,occurred_at,"
            "username,action,details) VALUES(?,?,?,?,?,?)",
            (purchase_id, draft_id, now_iso(), user["username"],
             "ocr_purchase_committed",
             f"invoice {inv} total {total}"
             f" ocr_invoice_total {d['invoice_total_cents']}"))
        c.execute(
            "UPDATE purchase_drafts SET status='committed',"
            " committed_purchase_id=?, updated_at=? WHERE id=?",
            (purchase_id, now_iso(), draft_id))
    push_event({"type": "sale"})
    return {"ok": True, "id": purchase_id, "purchase_no": purchase_no,
            "total_cents": total, "cost_alerts": cost_alerts}


@app.get("/api/supplier-aliases")
def list_aliases(authorization: str = Header(default=""),
                 supplier_id: int = 0):
    require_admin(current_user(authorization))
    with db() as c:
        if supplier_id:
            rows = c.execute(
                "SELECT * FROM supplier_product_aliases WHERE supplier_id=?"
                " ORDER BY last_used_at DESC", (supplier_id,)).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM supplier_product_aliases"
                " ORDER BY last_used_at DESC").fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.put("/api/supplier-aliases/{alias_id}")
async def update_alias(alias_id: int, req: Request,
                       authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    conv = float(body.get("conversion_factor", 1) or 1)
    if not math.isfinite(conv) or conv <= 0:
        raise HTTPException(400, "conversion_factor must be > 0")
    with db() as c:
        c.execute(
            "UPDATE supplier_product_aliases SET product_id=?, unit=?,"
            " conversion_factor=? WHERE id=?",
            (_int_or_400(body.get("product_id"), "product_id"),
             str(body.get("unit", "pcs")) or "pcs", conv, alias_id))
    return {"ok": True}


@app.delete("/api/supplier-aliases/{alias_id}")
def delete_alias(alias_id: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        c.execute("DELETE FROM supplier_product_aliases WHERE id=?",
                  (alias_id,))
    return {"ok": True}


@app.get("/api/products/{product_id}/purchase-history")
def purchase_history(product_id: int,
                     authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        rows = c.execute(
            "SELECT pi.qty, pi.cost_cents, pu.created_at, pu.purchase_no"
            " FROM purchase_items pi JOIN purchases pu ON pu.id=pi.purchase_id"
            " WHERE pi.product_id=? AND pu.is_reversed=0"
            " ORDER BY pi.id DESC LIMIT 20", (product_id,)).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


# ------------------------------------------------------------- audit ----
@app.post("/api/audit")
async def write_audit(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    body = await req.json()
    action = str(body.get("action", "")).strip()
    if action not in ("line_discount", "order_discount"):
        raise HTTPException(400, "unknown audit action")
    with db() as c:
        c.execute(
            "INSERT INTO audit_logs(occurred_at,username,role,action,module,"
            "product_id,product_name,context,old_value,new_value,reason)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), user["username"], user["role"], action, "pos",
             body.get("product_id"), body.get("product_name"),
             str(body.get("context", "cart")),
             str(body.get("old_value", "")), str(body.get("new_value", "")),
             str(body.get("reason", ""))))
    return {"ok": True}


@app.get("/api/audit")
def list_audit(authorization: str = Header(default=""),
               today: int = 1, username: str = "",
               limit: int = 50, offset: int = 0):
    require_admin(current_user(authorization))
    sql = "SELECT * FROM audit_logs WHERE 1=1"
    args = []
    if today:
        sql += " AND substr(occurred_at,1,10)=?"
        args.append(today_str())
    if username:
        sql += " AND username=?"
        args.append(username)
    sql += " ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?"
    args += [max(1, min(int(limit), 500)), max(0, int(offset))]
    with db() as c:
        rows = c.execute(sql, args).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


# ------------------------------------------- held orders / customers ----
@app.get("/api/held")
def list_held(authorization: str = Header(default="")):
    user = current_user(authorization)
    claim_cutoff = time.time() - 600
    with db() as c:
        if user["role"] == "ADMIN":
            rows = c.execute(
                "SELECT * FROM held_orders WHERE picked_at=0 AND (claimed_at<=? OR claimed_by=?) ORDER BY id",
                (claim_cutoff, user["username"])).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM held_orders WHERE cashier=? AND picked_at=0"
                " AND (claimed_at<=? OR claimed_by=?) ORDER BY id",
                (user["username"], claim_cutoff, user["username"])).fetchall()
        thr = c.execute(
            "SELECT value FROM settings WHERE key='hold_timeout_minutes'"
        ).fetchone()
    try:
        timeout_min = int(thr["value"]) if thr and thr["value"] else 30
    except (TypeError, ValueError):
        timeout_min = 30
    cutoff = datetime.now(KL) - timedelta(minutes=timeout_min)
    items = []
    for r in rows:
        d = dict(r)
        d["reserved"] = d.pop("claimed_at") > claim_cutoff
        d.pop("claim_ref")
        d.pop("claimed_by")
        d.pop("picked_at")
        d.pop("client_ref")
        try:
            d["payload"] = json.loads(d.pop("payload_json"))
        except Exception:
            d["payload"] = {}
        try:
            held_at = datetime.fromisoformat(d["created_at"])
            d["overdue"] = 1 if held_at < cutoff else 0
        except Exception:
            d["overdue"] = 0
        items.append(d)
    return {"ok": True, "items": items}


@app.post("/api/held")
async def create_held(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    body = await req.json()
    client_ref = str(body.get("client_ref") or "").strip()
    payload = body.get("payload") or {}
    if not payload.get("items"):
        raise HTTPException(400, "empty cart")
    # Rebuild the payload from typed fields only: a held order is rendered
    # back into other users' pages, so nothing unvalidated may be stored.
    clean_items = []
    for it in payload.get("items") or []:
        if not isinstance(it, dict):
            raise HTTPException(400, "held item invalid")
        try:
            pid = int(it.get("product_id"))
            qty = float(it.get("qty"))
            price = int(it.get("price_cents") or 0)
            idisc = int(it.get("discount_cents") or 0)
        except (TypeError, ValueError):
            raise HTTPException(400, "held item invalid")
        if not math.isfinite(qty) or qty <= 0 or qty > 1000000 \
                or price < 0 or idisc < 0:
            raise HTTPException(400, "held item invalid")
        clean_items.append({
            "product_id": pid, "name": str(it.get("name", ""))[:200],
            "price_cents": price, "qty": qty, "discount_cents": idisc})
    try:
        order_disc = int(payload.get("discount_cents") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "held discount invalid")
    payload = {"items": clean_items,
               "discount_cents": max(0, order_disc)}
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if client_ref:
            existing = c.execute(
                "SELECT id,hold_no FROM held_orders WHERE cashier=? AND client_ref=?",
                (user["username"], client_ref)).fetchone()
            if existing:
                return {"ok": True, **dict(existing), "duplicate": True}
        hold_no = f"H-{_next_seq(c, 'held:H-', 'held_orders', 'hold_no', 'H-'):04d}"
        cur = c.execute(
            "INSERT INTO held_orders(hold_no,cashier,payload_json,created_at,client_ref)"
            " VALUES(?,?,?,?,?)",
            (hold_no, user["username"], json.dumps(payload), now_iso(), client_ref),
        )
        hid = cur.lastrowid
    push_event({"type": "held"})
    return {"ok": True, "id": hid, "hold_no": hold_no}


@app.delete("/api/held/{held_id}")
def delete_held(held_id: int, authorization: str = Header(default="")):
    user = current_user(authorization)
    with db() as c:
        removed = c.execute(
            "DELETE FROM held_orders WHERE id=? AND picked_at=0 AND (cashier=? OR ?) AND claimed_at<=?",
            (held_id, user["username"], user["role"] == "ADMIN", time.time() - 600))
        if not removed.rowcount:
            raise HTTPException(404, "挂单不存在")
    push_event({"type": "held"})
    return {"ok": True}


@app.post("/api/held/{held_id}/consume")
def consume_held(held_id: int, authorization: str = Header(default=""), client_ref: str = ""):
    user = current_user(authorization)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT * FROM held_orders WHERE id=? AND picked_at=0 AND (cashier=? OR ?)",
            (held_id, user["username"], user["role"] == "ADMIN")).fetchone()
        if not row:
            raise HTTPException(404, "挂单不存在（可能已被其他设备取单）")
        if row["claimed_at"] > time.time() - 600 and (
                not client_ref or row["claim_ref"] != client_ref or row["claimed_by"] != user["username"]):
            raise HTTPException(409, "另一台设备正在取回这张挂单")
        if client_ref:
            c.execute("UPDATE held_orders SET claim_ref=?,claimed_by=?,claimed_at=? WHERE id=?",
                      (client_ref, user["username"], time.time(), held_id))
        else:
            c.execute("UPDATE held_orders SET claim_ref='',claimed_by=?,picked_at=?,payload_json='{}' WHERE id=?",
                      (user["username"], time.time(), held_id))
    push_event({"type": "held"})
    d = dict(row)
    for key in ("claim_ref", "claimed_by", "claimed_at", "picked_at", "client_ref"):
        d.pop(key)
    try:
        d["payload"] = json.loads(d.pop("payload_json"))
    except Exception:
        d["payload"] = {}
    return {"ok": True, "item": d}


@app.post("/api/held/{held_id}/ack")
def acknowledge_held(held_id: int, client_ref: str, authorization: str = Header(default="")):
    user = current_user(authorization)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT claim_ref,claimed_by,picked_at FROM held_orders WHERE id=?",
                        (held_id,)).fetchone()
        if row and (row["claim_ref"] != client_ref or row["claimed_by"] != user["username"]):
            raise HTTPException(409, "这张挂单已由其他设备取回")
        if row and not row["picked_at"]:
            c.execute("UPDATE held_orders SET picked_at=?,payload_json='{}' WHERE id=?",
                      (time.time(), held_id))
    push_event({"type": "held"})
    return {"ok": True}


@app.get("/api/customers")
def list_customers(authorization: str = Header(default="")):
    current_user(authorization)
    with db() as c:
        rows = c.execute(
            "SELECT cu.*, COALESCE(SUM(CASE WHEN s.method='CREDIT'"
            " AND s.is_void=0 AND s.is_training=0 THEN s.total_cents - s.paid_cents ELSE 0 END),0)"
            " outstanding_cents FROM customers cu"
            " LEFT JOIN sales s ON s.customer_id=cu.id"
            " WHERE cu.is_active=1 GROUP BY cu.id ORDER BY cu.name"
        ).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.post("/api/customers")
async def upsert_customer(req: Request, authorization: str = Header(default="")):
    current_user(authorization)
    body = await req.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    with db() as c:
        if body.get("id"):
            cur = c.execute(
                "UPDATE customers SET name=?,phone=?,note=?,is_active=? WHERE id=?",
                (name, str(body.get("phone", "")), str(body.get("note", "")),
                 1 if body.get("is_active", 1) else 0, int(body["id"])),
            )
            if not cur.rowcount:
                raise HTTPException(404, "customer not found")
            cid = int(body["id"])
        else:
            cur = c.execute(
                "INSERT INTO customers(name,phone,note) VALUES(?,?,?)",
                (name, str(body.get("phone", "")), str(body.get("note", ""))),
            )
            cid = cur.lastrowid
    return {"ok": True, "id": cid}


@app.get("/api/credit")
def list_credit(authorization: str = Header(default="")):
    current_user(authorization)
    with db() as c:
        rows = c.execute(
            "SELECT s.*, cu.name customer_name FROM sales s"
            " LEFT JOIN customers cu ON cu.id=s.customer_id"
            " WHERE s.method='CREDIT' AND s.is_void=0 AND s.is_training=0"
            " AND s.total_cents > s.paid_cents ORDER BY s.id"
        ).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.post("/api/credit/{sale_id}/repay")
async def repay_credit(sale_id: int, req: Request,
                       authorization: str = Header(default="")):
    user = current_user(authorization)
    body = await req.json()
    amount = _int_or_400(body.get("amount_cents", 0), "amount_cents")
    if amount <= 0:
        raise HTTPException(400, "amount required")
    repay_method = str(body.get("method", "CASH")).upper()
    if repay_method not in ("CASH", "CARD", "DUITNOW"):
        raise HTTPException(400, "还款方式无效 / invalid repay method")
    client_ref = str(body.get("client_ref") or "").strip()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        sale = c.execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
        if not sale or sale["method"] != "CREDIT" or sale["is_void"] \
                or sale["is_training"]:
            raise HTTPException(404, "credit sale not found")
        due = sale["total_cents"] - sale["paid_cents"]
        if client_ref:
            existing = c.execute(
                "SELECT amount_cents, method FROM credit_payments"
                " WHERE sale_id=? AND client_ref=?", (sale_id, client_ref)).fetchone()
            if existing:
                if existing["amount_cents"] != amount or existing["method"] != repay_method:
                    raise HTTPException(409, "还款金额或方式与原请求不一致")
                return {"ok": True, "remaining_cents": due, "duplicate": True}
        if amount > due:
            raise HTTPException(400, "还款金额超过欠款")
        c.execute("UPDATE sales SET paid_cents=? WHERE id=?",
                  (sale["paid_cents"] + amount, sale_id))
        c.execute(
            "INSERT INTO credit_payments(sale_id,amount_cents,cashier,created_at,method,client_ref)"
            " VALUES(?,?,?,?,?,?)",
            (sale_id, amount, user["username"], now_iso(), repay_method, client_ref),
        )
    return {"ok": True, "remaining_cents": due - amount}


# ------------------------------ suppliers / purchases / reports (P3) ----
@app.get("/api/suppliers")
def list_suppliers(authorization: str = Header(default="")):
    current_user(authorization)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM suppliers WHERE is_active=1 ORDER BY name").fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.post("/api/suppliers")
async def upsert_supplier(req: Request, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    with db() as c:
        if body.get("id"):
            cur = c.execute(
                "UPDATE suppliers SET name=?,phone=?,email=?,note=?,is_active=?"
                " WHERE id=?",
                (name, str(body.get("phone", "")), str(body.get("email", "")),
                 str(body.get("note", "")),
                 1 if body.get("is_active", 1) else 0, int(body["id"])),
            )
            if not cur.rowcount:
                raise HTTPException(404, "supplier not found")
            sid = int(body["id"])
        else:
            cur = c.execute(
                "INSERT INTO suppliers(name,phone,email,note) VALUES(?,?,?,?)",
                (name, str(body.get("phone", "")), str(body.get("email", "")),
                 str(body.get("note", ""))),
            )
            sid = cur.lastrowid
    return {"ok": True, "id": sid}


@app.delete("/api/products/{pid}")
def delete_product(pid: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        cur = c.execute(
            "UPDATE products SET is_active=0 WHERE id=? AND is_active=1",
            (pid,))
        if not cur.rowcount:
            raise HTTPException(404, "product not found")
    push_event({"type": "catalog"})
    return {"ok": True}


@app.delete("/api/customers/{cid}")
def delete_customer(cid: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        cur = c.execute(
            "UPDATE customers SET is_active=0 WHERE id=? AND is_active=1",
            (cid,))
        if not cur.rowcount:
            raise HTTPException(404, "customer not found")
    return {"ok": True}


@app.delete("/api/suppliers/{sid}")
def delete_supplier(sid: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        cur = c.execute(
            "UPDATE suppliers SET is_active=0 WHERE id=? AND is_active=1",
            (sid,))
        if not cur.rowcount:
            raise HTTPException(404, "supplier not found")
    return {"ok": True}


def _cost_alert(name, price_cents, old_cost, new_cost):
    """Flag a purchase line whose unit cost jumped vs the previous
    cost: rise >= 10% AND >= 10 sen (the sen floor keeps tiny items
    from crying wolf). Carries the margin squeeze at the current
    selling price so the cashier can decide whether to reprice."""
    if not old_cost or old_cost <= 0 or new_cost <= old_cost:
        return None
    rise = new_cost - old_cost
    pct = rise * 100.0 / old_cost
    if pct < 10 or rise < 10:
        return None

    def margin(cost):
        if not price_cents or price_cents <= 0:
            return None
        return round((price_cents - cost) * 100.0 / price_cents, 1)

    return {"name": name, "price_cents": price_cents or 0,
            "old_cost_cents": old_cost, "new_cost_cents": new_cost,
            "pct": round(pct, 1),
            "old_margin_pct": margin(old_cost),
            "new_margin_pct": margin(new_cost)}


@app.post("/api/purchases")
async def create_purchase(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    client_ref = str(body.get("client_ref") or "").strip()
    items = body.get("items") or []
    if not items:
        raise HTTPException(400, "items required")
    invoice_no = str(body.get("invoice_no", "")).strip()
    supplier_id = body.get("supplier_id")
    def _fee(key):
        v = _int_or_400(body.get(key, 0), key)
        if v < 0:
            raise HTTPException(400, f"{key} must be >= 0")
        return v
    discount_p = _fee("discount_cents")
    tax_p = _fee("tax_cents")
    delivery_p = _fee("delivery_fee_cents")
    other_p = _fee("other_fee_cents")
    if not any(k in body for k in ("discount_cents", "tax_cents",
                                   "delivery_fee_cents", "other_fee_cents")):
        other_p = _fee("fees_cents")  # legacy single-fee callers
    fees = delivery_p + other_p
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if client_ref:
            existing = c.execute("SELECT id,purchase_no,total_cents FROM purchases WHERE client_ref=?",
                                 (client_ref,)).fetchone()
            if existing:
                return {"ok": True, **dict(existing), "duplicate": True}
        if invoice_no and supplier_id:
            dup = c.execute(
                "SELECT id FROM purchases WHERE supplier_id=?"
                " AND LOWER(TRIM(invoice_no))=LOWER(TRIM(?))"
                " AND is_reversed=0",
                (supplier_id, invoice_no),
            ).fetchone()
            if dup:
                raise HTTPException(400, "这个供应商已有相同单号的采购（防重复入账）")
        total = -discount_p + tax_p + delivery_p + other_p
        by_pid = {}
        for it in items:
            p = c.execute("SELECT * FROM products WHERE id=? AND is_active=1",
                          (_int_or_400(it.get("product_id"),
                                       "product_id"),)).fetchone()
            if not p:
                raise HTTPException(400, f"product {it.get('product_id')} not found")
            try:
                qty = float(it["qty"])
            except (TypeError, ValueError):
                raise HTTPException(400, "qty must be a number")
            if not math.isfinite(qty) or qty <= 0 or qty > 1000000:
                raise HTTPException(400, "qty out of range")
            cost = _int_or_400(it.get("cost_cents", p["cost_cents"]),
                               "cost_cents")
            if cost < 0:
                raise HTTPException(400, "cost_cents must be >= 0")
            if cost == 0 and p["cost_cents"] > 0:
                # a blank/zero cost on the form means "unchanged" — it
                # must never wipe a known cost back to zero
                cost = p["cost_cents"]
            line_total = _line_total(cost, qty)
            total += line_total
            pid = p["id"]
            if pid in by_pid:
                prev = by_pid[pid]
                by_pid[pid] = (prev[0], prev[1] + qty,
                               prev[2] + line_total)
            else:
                by_pid[pid] = (p, qty, line_total)
        lines = []
        if total < 0:
            raise HTTPException(400, "采购总额不能为负")
        for p, qsum, asum in by_pid.values():
            # merged duplicate lines take the weighted-average unit cost
            # (previously the LAST line's cost was kept while the totals
            # were summed, which corrupted both figures)
            ucost = int((Decimal(asum) / Decimal(str(qsum))).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP)) if qsum else 0
            lines.append((p, qsum, ucost, asum))
        cost_alerts = [a for a in (
            _cost_alert(p["name"], p["price_cents"], p["cost_cents"], cost)
            for p, _q, cost, _lt in lines) if a]
        if supplier_id is not None:
            sup = c.execute(
                "SELECT id FROM suppliers WHERE id=? AND is_active=1",
                (_int_or_400(supplier_id, "supplier_id"),)).fetchone()
            if not sup:
                raise HTTPException(400, "supplier not found")
        purchase_no = (
            f"PO-{_next_seq(c, 'purchases:PO-', 'purchases', 'purchase_no', 'PO-'):04d}")
        cur = c.execute(
            "INSERT INTO purchases(supplier_id,invoice_no,fees_cents,total_cents,"
            "cashier,created_at,purchase_no,invoice_date,discount_cents,"
            "tax_cents,delivery_fee_cents,other_fee_cents,source,client_ref)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (supplier_id, invoice_no, fees, total, user["username"], now_iso(),
             purchase_no, str(body.get("invoice_date", ""))[:10],
             discount_p, tax_p, delivery_p, other_p,
             str(body.get("source", "manual"))[:20], client_ref),
        )
        purchase_id = cur.lastrowid
        for p, qty, cost, line_total in lines:
            c.execute(
                "INSERT INTO purchase_items(purchase_id,product_id,name,qty,"
                "cost_cents,line_total_cents,prev_cost_cents)"
                " VALUES(?,?,?,?,?,?,?)",
                (purchase_id, p["id"], p["name"], qty, cost, line_total,
                 p["cost_cents"]),
            )
            new_qty = p["stock_qty"] + qty
            c.execute("UPDATE products SET stock_qty=?, cost_cents=? WHERE id=?",
                      (new_qty, cost, p["id"]))
            c.execute(
                "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at,purchase_id)"
                " VALUES(?,?,?,?,?,?,?)",
                (p["id"], qty, new_qty, "purchase",
                 invoice_no or f"PUR{purchase_id}", now_iso(), purchase_id),
            )
    push_event({"type": "sale"})
    return {"ok": True, "id": purchase_id, "purchase_no": purchase_no,
            "total_cents": total, "cost_alerts": cost_alerts}


@app.get("/api/purchases")
def list_purchases(authorization: str = Header(default=""), limit: int = 100):
    require_admin(current_user(authorization))
    with db() as c:
        rows = c.execute(
            "SELECT pu.*, su.name supplier_name FROM purchases pu"
            " LEFT JOIN suppliers su ON su.id=pu.supplier_id"
            " ORDER BY pu.id DESC LIMIT ?",
            (max(1, min(int(limit), 500)),),
        ).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.get("/api/purchases/{purchase_id}")
def get_purchase(purchase_id: int, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        pur = c.execute(
            "SELECT pu.*, su.name supplier_name FROM purchases pu"
            " LEFT JOIN suppliers su ON su.id=pu.supplier_id WHERE pu.id=?",
            (purchase_id,),
        ).fetchone()
        if not pur:
            raise HTTPException(404, "purchase not found")
        items = c.execute(
            "SELECT * FROM purchase_items WHERE purchase_id=?", (purchase_id,)
        ).fetchall()
        audit = c.execute(
            "SELECT * FROM purchase_audit_log WHERE purchase_id=?"
            " ORDER BY id", (purchase_id,)).fetchall()
    return {"ok": True, "purchase": dict(pur),
            "items": [dict(r) for r in items],
            "audit": [dict(r) for r in audit]}


@app.post("/api/purchases/{purchase_id}/reverse")
async def reverse_purchase(purchase_id: int, req: Request,
                           authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    reason = ""
    notes = ""
    try:
        rbody = await req.json()
        if isinstance(rbody, dict):
            reason = str(rbody.get("reason", ""))[:100]
            notes = str(rbody.get("notes", ""))[:500]
    except Exception:
        pass
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        pur = c.execute("SELECT * FROM purchases WHERE id=?", (purchase_id,)).fetchone()
        if not pur:
            raise HTTPException(404, "purchase not found")
        if pur["is_reversed"]:
            raise HTTPException(400, "already reversed")
        # Safety plan (original rule): if any product on this purchase has
        # stock moves after the purchase itself, a blind reversal would
        # corrupt the ledger — refuse and ask for manual handling.
        for it in c.execute(
                "SELECT * FROM purchase_items WHERE purchase_id=?",
                (purchase_id,)):
            last_move = c.execute(
                "SELECT MAX(id) m FROM stock_moves WHERE product_id=?"
                " AND purchase_id=?",
                (it["product_id"], purchase_id)).fetchone()
            if not (last_move and last_move["m"] is not None):
                # moves written before purchase_id existed: fall back to
                # the ref match (an invoice number shared by two
                # suppliers can still confuse this legacy path)
                move_ref = pur["invoice_no"] or f"PUR{purchase_id}"
                last_move = c.execute(
                    "SELECT MAX(id) m FROM stock_moves WHERE product_id=?"
                    " AND reason='purchase' AND purchase_id IS NULL AND ref=?",
                    (it["product_id"], move_ref)).fetchone()
            if not last_move or last_move["m"] is None:
                raise HTTPException(409, "缺少原采购的库存流水，无法安全撤销")
            later = c.execute(
                "SELECT COUNT(*) n FROM stock_moves WHERE product_id=?"
                " AND id>? AND reason<>'purchase_reverse'",
                (it["product_id"], last_move["m"])).fetchone()["n"]
            if later:
                pname = c.execute(
                    "SELECT name FROM products WHERE id=?",
                    (it["product_id"],)).fetchone()
                raise HTTPException(
                    400, "商品「" + (pname["name"] if pname else "?") +
                    "」在此采购后已有库存变动，不能直接撤销，"
                    "请使用库存调整或人工处理")
        c.execute(
            "UPDATE purchases SET is_reversed=1, reversed_at=?,"
            " reversed_by=?, reversal_reason=?, reversal_notes=?"
            " WHERE id=?",
            (now_iso(), user["username"], reason, notes, purchase_id))
        went_negative = []
        for it in c.execute(
                "SELECT * FROM purchase_items WHERE purchase_id=? ORDER BY id DESC", (purchase_id,)):
            p = c.execute("SELECT stock_qty, cost_cents, name FROM products"
                          " WHERE id=?", (it["product_id"],)).fetchone()
            if p:
                new_qty = p["stock_qty"] - it["qty"]
                if new_qty < 0:
                    went_negative.append(p["name"])
                c.execute("UPDATE products SET stock_qty=? WHERE id=?",
                          (new_qty, it["product_id"]))
                c.execute(
                    "INSERT INTO stock_moves(product_id,delta,qty_after,reason,ref,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (it["product_id"], -it["qty"], new_qty, "purchase_reverse",
                     pur["invoice_no"] or f"PUR{purchase_id}", now_iso()),
                )
                if (it["prev_cost_cents"] is not None
                        and p["cost_cents"] == it["cost_cents"]):
                    c.execute(
                        "UPDATE products SET cost_cents=? WHERE id=?",
                        (it["prev_cost_cents"], it["product_id"]))
    push_event({"type": "sale"})
    return {"ok": True,
            "warning": ("反冲后库存变负数：" + "、".join(went_negative))
                       if went_negative else ""}


@app.post("/api/ocr/invoice")
async def ocr_invoice(req: Request, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    image_b64 = body.get("image_base64", "")
    if not image_b64:
        raise HTTPException(400, "image_base64 required")
    if not SYNC_TOKEN:
        raise HTTPException(503, "helper token not configured on server")
    try:
        raw = base64.b64decode(image_b64)
    except Exception:
        raise HTTPException(400, "image_base64 is not valid base64")
    if len(raw) > 8 * 1024 * 1024:
        raise HTTPException(400, "image too large (max 8MB)")
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.post(
                f"{HELPER_BASE}/api/v1/ocr/invoice",
                files={"file": ("invoice.jpg", raw)},
                headers={TOKEN_HDR: SYNC_TOKEN, "X-LAN-Sync-" + "Token": SYNC_TOKEN},
            )
    except httpx.HTTPError:
        raise HTTPException(502, "helper service unreachable")
    if resp.status_code != 200:
        raise HTTPException(502, f"OCR failed ({resp.status_code})")
    return resp.json()


@app.get("/api/einvoice-status")
def einvoice_status(authorization: str = Header(default=""),
                    environment: str = "production"):
    current_user(authorization)
    env = environment if environment in ("production", "sandbox") \
        else "production"
    with db() as c:
        rows = c.execute(
            "SELECT s.id, s.receipt_no, s.total_cents, s.is_void,"
            " COALESCE(e.status,'pending') status, e.updated_at"
            " FROM sales s LEFT JOIN einvoice_status e"
            " ON e.sale_id=s.id AND e.environment=?"
            " WHERE (? <> 'production' OR s.is_training=0)"
            " ORDER BY s.id DESC LIMIT 500", (env, env)).fetchall()
    return {"ok": True, "environment": env,
            "items": [dict(r) for r in rows]}


def _refund_totals(c, day):
    rows = c.execute(
        """WITH refunded AS (
               SELECT * FROM sales WHERE refund_recorded=1 AND substr(void_at,1,10)=?
           ), amounts AS (
               SELECT method, paid_cents-change_cents amount FROM refunded WHERE method<>'CREDIT'
               UNION ALL
               SELECT COALESCE(s.deposit_method,'CASH'),
                      s.paid_cents-COALESCE((SELECT SUM(amount_cents) FROM credit_payments
                                            WHERE sale_id=s.id),0)
               FROM refunded s WHERE s.method='CREDIT'
               UNION ALL
               SELECT r.method,r.amount_cents FROM credit_payments r JOIN refunded s ON s.id=r.sale_id
           )
           SELECT method, SUM(amount) total FROM amounts GROUP BY method""", (day,))
    return {r["method"]: r["total"] for r in rows}


@app.get("/api/dashboard")
def dashboard(authorization: str = Header(default="")):
    current_user(authorization)
    day = today_str()
    with db() as c:
        rows = c.execute(
            "SELECT method, deposit_method, total_cents, paid_cents"
            " FROM sales WHERE is_void=0 AND is_training=0"
            " AND substr(created_at,1,10)=?", (day,)).fetchall()
        sales_total = cash = card = duitnow = credit_today = 0
        for r in rows:
            sales_total += r["total_cents"]
            if r["method"] == "CASH":
                cash += r["total_cents"]
            elif r["method"] == "CARD":
                card += r["total_cents"]
            elif r["method"] == "DUITNOW":
                duitnow += r["total_cents"]
            elif r["method"] == "CREDIT":
                # money buckets for credit are computed below from
                # deposits + repayments; here it only counts toward
                # sales_total (already added above)
                pass
        # Credit money for today must be split by WHEN it arrived:
        # deposits belong to the sale's creation day (paid at the till,
        # i.e. current paid_cents minus every repayment ever made on the
        # sale, bucketed by deposit_method); repayments belong to the day
        # they were received, bucketed by their own method. Counting the
        # current paid_cents on creation day double-counts repayments.
        dep_rows = c.execute(
            "SELECT COALESCE(s.deposit_method,'CASH') dm,"
            " COALESCE(SUM(s.paid_cents - COALESCE(rp.t,0)),0) dep,"
            " COALESCE(SUM(CASE WHEN s.is_void=0 THEN"
            " s.total_cents - (s.paid_cents - COALESCE(rp.t,0)) ELSE 0 END),0) new_credit"
            " FROM sales s LEFT JOIN (SELECT sale_id,"
            " SUM(amount_cents) t FROM credit_payments GROUP BY sale_id) rp"
            " ON rp.sale_id=s.id WHERE (s.is_void=0 OR s.refund_recorded=1) AND s.is_training=0"
            " AND s.method='CREDIT' AND substr(s.created_at,1,10)=?"
            " GROUP BY dm", (day,)).fetchall()
        credit_today = 0
        for r in dep_rows:
            credit_today += r["new_credit"]
            if r["dm"] == "CASH":
                cash += r["dep"]
            elif r["dm"] == "CARD":
                card += r["dep"]
            elif r["dm"] == "DUITNOW":
                duitnow += r["dep"]
        for r in c.execute(
                "SELECT method, COALESCE(SUM(amount_cents),0) t"
                " FROM credit_payments WHERE substr(created_at,1,10)=?"
                " GROUP BY method", (day,)).fetchall():
            if r["method"] == "CASH":
                cash += r["t"]
            elif r["method"] == "CARD":
                card += r["t"]
            elif r["method"] == "DUITNOW":
                duitnow += r["t"]
        receipts = {r["method"]: r["total"] for r in c.execute(
            "SELECT method,SUM(paid_cents-change_cents) total FROM sales"
            " WHERE refund_recorded=1 AND method<>'CREDIT' AND substr(created_at,1,10)=?"
            " GROUP BY method", (day,))}
        refunds = _refund_totals(c, day)
        cash += receipts.get("CASH", 0) - refunds.get("CASH", 0)
        card += receipts.get("CARD", 0) - refunds.get("CARD", 0)
        duitnow += receipts.get("DUITNOW", 0) - refunds.get("DUITNOW", 0)
        credit_open = c.execute(
            "SELECT COALESCE(SUM(total_cents - paid_cents),0) t FROM sales"
            " WHERE is_void=0 AND is_training=0 AND method='CREDIT'"
        ).fetchone()["t"]
    return {"ok": True, "date": day, "sales_total_cents": sales_total,
            "cash_cents": cash, "card_cents": card, "duitnow_cents": duitnow,
            "credit_today_cents": credit_today,
            "credit_open_cents": credit_open, "tickets": len(rows)}


@app.get("/api/reports/summary")
def report_summary(authorization: str = Header(default=""),
                   date_from: str = "", date_to: str = ""):
    require_admin(current_user(authorization))
    d_from = date_from or today_str()
    d_to = date_to or d_from
    with db() as c:
        agg = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) total,"
            " COALESCE(SUM(discount_cents),0) discount FROM sales"
            " WHERE is_void=0 AND is_training=0 AND substr(created_at,1,10) BETWEEN ? AND ?",
            (d_from, d_to),
        ).fetchone()
        methods = c.execute(
            "SELECT method, COUNT(*) n, COALESCE(SUM(total_cents),0) total"
            " FROM sales WHERE is_void=0 AND is_training=0"
            " AND substr(created_at,1,10) BETWEEN ? AND ? GROUP BY method",
            (d_from, d_to),
        ).fetchall()
        top = c.execute(
            "SELECT si.name, SUM(si.qty) qty, SUM(si.line_total_cents) total"
            " FROM sale_items si JOIN sales s ON s.id=si.sale_id"
            " WHERE s.is_void=0 AND s.is_training=0 AND substr(s.created_at,1,10) BETWEEN ? AND ?"
            " GROUP BY si.name ORDER BY total DESC LIMIT 10",
            (d_from, d_to),
        ).fetchall()
        by_day = c.execute(
            "SELECT substr(created_at,1,10) day, COALESCE(SUM(total_cents),0) total"
            " FROM sales WHERE is_void=0 AND is_training=0"
            " AND substr(created_at,1,10) BETWEEN ? AND ? GROUP BY day ORDER BY day",
            (d_from, d_to),
        ).fetchall()
    return {
        "ok": True, "from": d_from, "to": d_to,
        "sales_count": agg["n"], "total_cents": agg["total"],
        "discount_cents": agg["discount"],
        "by_method": [dict(r) for r in methods],
        "top_products": [dict(r) for r in top],
        "by_day": [dict(r) for r in by_day],
    }


@app.get("/api/reports/monthly")
def report_monthly(authorization: str = Header(default=""),
                   month: str = ""):
    """One calendar month, fully organised: totals, per-method split,
    per-day rows, top products, estimated gross profit (from the cost
    snapshot stored on each sale line; older lines without a snapshot
    are reported as uncovered, never guessed), new credit, repayments
    received and purchases for the month."""
    require_admin(current_user(authorization))
    mon = (month or today_str()[:7]).strip()
    try:
        datetime.strptime(mon, "%Y-%m")
    except ValueError:
        raise HTTPException(400, "month must be YYYY-MM")
    d_from, d_to = mon + "-01", mon + "-31"
    with db() as c:
        agg = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) total,"
            " COALESCE(SUM(discount_cents),0) discount FROM sales"
            " WHERE is_void=0 AND is_training=0"
            " AND substr(created_at,1,10) BETWEEN ? AND ?",
            (d_from, d_to)).fetchone()
        methods = c.execute(
            "SELECT method, COUNT(*) n, COALESCE(SUM(total_cents),0) total"
            " FROM sales WHERE is_void=0 AND is_training=0"
            " AND substr(created_at,1,10) BETWEEN ? AND ? GROUP BY method",
            (d_from, d_to)).fetchall()
        day_rows = c.execute(
            "SELECT substr(created_at,1,10) day, method, COUNT(*) n,"
            " COALESCE(SUM(total_cents),0) total FROM sales"
            " WHERE is_void=0 AND is_training=0"
            " AND substr(created_at,1,10) BETWEEN ? AND ?"
            " GROUP BY day, method ORDER BY day",
            (d_from, d_to)).fetchall()
        top = c.execute(
            "SELECT si.name, SUM(si.qty) qty, SUM(si.line_total_cents) total"
            " FROM sale_items si JOIN sales s ON s.id=si.sale_id"
            " WHERE s.is_void=0 AND s.is_training=0"
            " AND substr(s.created_at,1,10) BETWEEN ? AND ?"
            " GROUP BY si.name ORDER BY total DESC LIMIT 10",
            (d_from, d_to)).fetchall()
        margin = c.execute(
            """WITH coverage AS (
                   SELECT s.order_discount_cents, s.rounding_cents,
                          SUM(si.line_total_cents) net,
                          SUM(CASE WHEN si.unit_cost_cents IS NOT NULL THEN si.line_total_cents ELSE 0 END) covered,
                          SUM(CASE WHEN si.unit_cost_cents IS NOT NULL
                                   THEN ROUND(si.qty * si.unit_cost_cents) ELSE 0 END) cost
                   FROM sales s JOIN sale_items si ON si.sale_id=s.id
                   WHERE s.is_void=0 AND s.is_training=0
                     AND substr(s.created_at,1,10) BETWEEN ? AND ?
                   GROUP BY s.id
               )
               SELECT COALESCE(SUM(covered),0) covered,
                      CAST(COALESCE(SUM(covered-cost -
                          CASE WHEN net>0 THEN ROUND((order_discount_cents-rounding_cents)*1.0*covered/net)
                               ELSE 0 END),0) AS INTEGER) profit
               FROM coverage""", (d_from, d_to)).fetchone()
        credit = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) credit_total"
            " FROM sales WHERE is_void=0 AND is_training=0"
            " AND method='CREDIT'"
            " AND substr(created_at,1,10) BETWEEN ? AND ?",
            (d_from, d_to)).fetchone()
        repaid = c.execute(
            "SELECT COALESCE(SUM(amount_cents),0) total FROM credit_payments"
            " WHERE substr(created_at,1,7)=?", (mon,)).fetchone()
        purch = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) total"
            " FROM purchases WHERE is_reversed=0"
            " AND substr(created_at,1,10) BETWEEN ? AND ?",
            (d_from, d_to)).fetchone()
    days = {}
    for r in day_rows:
        d = days.setdefault(r["day"], {"day": r["day"], "n": 0,
                                       "total_cents": 0, "methods": {}})
        d["n"] += r["n"]
        d["total_cents"] += r["total"]
        d["methods"][r["method"]] = r["total"]
    total = agg["total"]
    return {
        "ok": True, "month": mon,
        "sales_count": agg["n"], "total_cents": total,
        "discount_cents": agg["discount"],
        "avg_cents": (total // agg["n"]) if agg["n"] else 0,
        "by_method": [dict(r) for r in methods],
        "by_day": [days[k] for k in sorted(days)],
        "top_products": [dict(r) for r in top],
        "margin": {"profit_cents": margin["profit"],
                   "covered_cents": margin["covered"]},
        "credit": {"sales_count": credit["n"],
                   "total_cents": credit["credit_total"],
                   "repaid_cents": repaid["total"]},
        "purchases": {"count": purch["n"], "total_cents": purch["total"]},
    }


@app.get("/api/closings")
def list_closings(authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        rows = c.execute(
            "SELECT business_date, closed_by, closed_at FROM daily_closings"
            " ORDER BY business_date DESC LIMIT 60"
        ).fetchall()
    return {"ok": True, "items": [dict(r) for r in rows]}


@app.get("/api/closings/{business_date}")
def get_closing(business_date: str, authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        row = c.execute(
            "SELECT * FROM daily_closings WHERE business_date=?", (business_date,)
        ).fetchone()
    if not row:
        raise HTTPException(404, "closing not found")
    d = dict(row)
    d["payload"] = json.loads(d.pop("payload_json"))
    return {"ok": True, "closing": d}


@app.post("/api/closings")
async def create_closing(req: Request, authorization: str = Header(default="")):
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    day = str(body.get("business_date") or today_str())
    try:
        day = datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise HTTPException(400, "business_date must be YYYY-MM-DD")
    counted = body.get("cash_counted_cents")
    if counted is not None:
        counted = _int_or_400(counted, "cash_counted_cents")
        if counted < 0:
            raise HTTPException(400, "实盘现金不能为负")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if counted is None:
            existing = c.execute("SELECT payload_json FROM daily_closings WHERE business_date=?", (day,)).fetchone()
            if existing:
                counted = json.loads(existing["payload_json"]).get("cash_counted_cents")
        methods = c.execute(
            "SELECT method, COUNT(*) n, COALESCE(SUM(total_cents),0) total"
            " FROM sales WHERE is_void=0 AND is_training=0 AND substr(created_at,1,10)=? GROUP BY method",
            (day,),
        ).fetchall()
        grand = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) total FROM sales"
            " WHERE is_void=0 AND is_training=0 AND substr(created_at,1,10)=?",
            (day,),
        ).fetchone()
        cash_sales = c.execute(
            "SELECT COALESCE(SUM(paid_cents-change_cents),0) FROM sales"
            " WHERE method='CASH' AND (is_void=0 OR refund_recorded=1)"
            " AND is_training=0 AND substr(created_at,1,10)=?", (day,)).fetchone()[0]
        # Cash actually received for today's credit sales = what was paid
        # at the till (current paid_cents minus all later repayments on
        # those sales); repayments received today are added separately
        # below, so nothing is counted twice.
        credit_deposits = c.execute(
            "SELECT COALESCE(SUM(s.paid_cents - COALESCE(rp.t,0)),0) t"
            " FROM sales s LEFT JOIN (SELECT sale_id,"
            " SUM(amount_cents) t FROM credit_payments GROUP BY sale_id) rp"
            " ON rp.sale_id=s.id WHERE (s.is_void=0 OR s.refund_recorded=1) AND s.is_training=0"
            " AND s.method='CREDIT'"
            " AND COALESCE(s.deposit_method,'CASH')='CASH'"
            " AND substr(s.created_at,1,10)=?",
            (day,)).fetchone()["t"]
        repay_by_method = {
            r["method"]: r["t"] for r in c.execute(
                "SELECT method, COALESCE(SUM(amount_cents),0) t"
                " FROM credit_payments WHERE substr(created_at,1,10)=?"
                " GROUP BY method", (day,)).fetchall()}
        repayments = sum(repay_by_method.values())
        repayments_cash = repay_by_method.get("CASH", 0)
        refunds = _refund_totals(c, day)
        cash_refunds = refunds.get("CASH", 0)
        cash_expected = cash_sales + credit_deposits + repayments_cash - cash_refunds
        payload = {
            "business_date": day,
            "sales_count": grand["n"],
            "grand_total_cents": grand["total"],
            "by_method": [dict(m) for m in methods],
            "cash_expected_cents": cash_expected,
            "cash_breakdown_cents": {
                "cash_sales": cash_sales,
                "credit_deposits": credit_deposits,
                "repayments": repayments_cash,
                "repayments_by_method": repay_by_method,
                "repayments_all": repayments,
                "refunds_cash": cash_refunds,
                "refunds_by_method": refunds,
            },
            "cash_counted_cents": counted,
            "cash_diff_cents": (counted - cash_expected)
                if counted is not None else None,
        }
        c.execute(
            "INSERT INTO daily_closings(business_date,payload_json,closed_by,closed_at)"
            " VALUES(?,?,?,?) ON CONFLICT(business_date) DO UPDATE SET"
            " payload_json=excluded.payload_json, closed_by=excluded.closed_by,"
            " closed_at=excluded.closed_at",
            (day, json.dumps(payload), user["username"], now_iso()),
        )
        c.execute(
            "INSERT INTO audit_logs(occurred_at,username,role,action,module,"
            "product_id,product_name,context,old_value,new_value,reason)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), user["username"], user["role"], "day_close",
             "reports", None, None, day, "", str(cash_expected), "日结"))
    return {"ok": True, "closing": payload}


@app.post("/api/products/{product_id}/image")
async def set_product_image(product_id: int, req: Request,
                            authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    body = await req.json()
    image_b64 = body.get("image_base64", "")
    with db() as c:
        p = c.execute("SELECT id FROM products WHERE id=?", (product_id,)).fetchone()
        if not p:
            raise HTTPException(404, "product not found")
        if image_b64:
            if len(image_b64) > 11000000:
                raise HTTPException(400, "image too large (max ~8MB)")
            c.execute(
                "INSERT INTO product_images(product_id,image_b64,updated_at)"
                " VALUES(?,?,?) ON CONFLICT(product_id) DO UPDATE SET"
                " image_b64=excluded.image_b64, updated_at=excluded.updated_at",
                (product_id, image_b64, now_iso()),
            )
        else:
            c.execute("DELETE FROM product_images WHERE product_id=?", (product_id,))
    return {"ok": True}


@app.get("/api/products/{product_id}/image")
def get_product_image(product_id: int, token: str = "",
                      authorization: str = Header(default="")):
    # <img> tags cannot send Authorization headers, so a session token in
    # the query string is accepted for this read-only image route.
    current_user(authorization or ("Bearer " + token if token else ""))
    with db() as c:
        row = c.execute(
            "SELECT image_b64 FROM product_images WHERE product_id=?",
            (product_id,),
        ).fetchone()
    if not row or not row["image_b64"]:
        raise HTTPException(404, "no image")
    try:
        raw = base64.b64decode(row["image_b64"])
    except Exception:
        raise HTTPException(500, "image corrupt")
    return Response(content=raw, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


# --------------------------------------------------------- exports ----
def _csv_safe(v):
    s = str(v)
    if s[:1] in ("=", "+", "@", "\t", "\r"):
        return "'" + s
    # "-5.00" is a legitimate negative amount; "-2+3" is a formula
    if s[:1] == "-" and len(s) > 1 and not (s[1].isdigit() or s[1] == "."):
        return "'" + s
    return s


def _csv_response(filename, header, rows):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows([[_csv_safe(v) for v in row] for row in rows])
    return Response(
        content="﻿" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/export/sales.csv")
def export_sales(authorization: str = Header(default=""),
                 date_from: str = "", date_to: str = ""):
    require_admin(current_user(authorization))
    d_from = date_from or "0000-01-01"
    d_to = date_to or "9999-12-31"
    with db() as c:
        rows = c.execute(
            "SELECT s.*, cu.name customer_name, COALESCE(("
            " SELECT SUM(r.amount_cents) FROM credit_payments r WHERE r.sale_id=s.id"
            " ),0) repaid_cents FROM sales s"
            " LEFT JOIN customers cu ON cu.id=s.customer_id"
            " WHERE substr(s.created_at,1,10) BETWEEN ? AND ? ORDER BY s.id",
            (d_from, d_to),
        ).fetchall()
    return _csv_response(
        "sales.csv",
        ["receipt_no", "datetime", "cashier", "customer", "method",
         "subtotal_rm", "discount_rm", "total_rm", "paid_rm", "change_rm",
         "bank_ref", "void", "training", "repaid_to_date_rm", "paid_to_date_rm"],
        [[r["receipt_no"], r["created_at"], r["cashier"],
          r["customer_name"] or "", r["method"],
          f"{r['subtotal_cents']/100:.2f}", f"{r['discount_cents']/100:.2f}",
          f"{r['total_cents']/100:.2f}", f"{(r['paid_cents'] - r['repaid_cents'])/100:.2f}",
          f"{r['change_cents']/100:.2f}", r["bank_ref"], r["is_void"],
          r["is_training"], f"{r['repaid_cents']/100:.2f}", f"{r['paid_cents']/100:.2f}"]
         for r in rows],
    )


@app.get("/api/export/products.csv")
def export_products(authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    with db() as c:
        rows = c.execute(
            "SELECT p.*, cat.name category_name FROM products p"
            " LEFT JOIN categories cat ON cat.id=p.category_id ORDER BY p.id"
        ).fetchall()
    return _csv_response(
        "products.csv",
        ["id", "name", "sku", "barcode", "category", "price_rm", "cost_rm",
         "stock_qty", "unit", "active", "name_en"],
        [[r["id"], r["name"], r["sku"], r["barcode"], r["category_name"] or "",
          f"{r['price_cents']/100:.2f}", f"{r['cost_cents']/100:.2f}",
          r["stock_qty"], r["unit"], r["is_active"], r["name_en"]] for r in rows],
    )


@app.get("/api/export/payments.csv")
def export_payments(authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    if not os.path.exists(PAYMENTS_DB):
        raise HTTPException(404, "payments ledger not available")
    rows = _payments_read(
        "SELECT * FROM payments ORDER BY datetime(recorded_at) ASC, id ASC")
    return _csv_response(
        "payments.csv",
        ["time_kl", "ref_no", "amount_rm"],
        [[_payment_row(r)["time_kl"] or "", r["ref_no"] or "",
          f"{r['amount_cents']/100:.2f}"] for r in rows],
    )


@app.get("/api/export/backup.json")
def export_backup(authorization: str = Header(default="")):
    require_admin(current_user(authorization))
    tables = ["users", "categories", "products", "customers", "suppliers",
              "sales", "sale_items", "stock_moves", "purchases",
              "purchase_items", "held_orders", "daily_closings", "settings",
              "credit_payments", "audit_logs", "barcode_queue",
              "purchase_drafts", "purchase_draft_lines",
              "supplier_product_aliases", "purchase_audit_log",
              "product_images", "einvoice_status"]
    # PIN hashes stay in the backup: without them a restore could not
    # bring the accounts back. The file is admin-only — treat it like a
    # password file.
    dump = {"format": "pos2-backup-v2", "exported_at": now_iso(),
            "tables": {}}
    with db() as c:
        c.execute("BEGIN")
        for t in tables:
            rows = c.execute(f"SELECT * FROM {t}").fetchall()
            dump["tables"][t] = [dict(r) for r in rows]
    return Response(
        content=json.dumps(dump, ensure_ascii=False, indent=1),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="pos2-backup.json"'},
    )


RESTORE_TABLES = [
    "categories", "products", "product_images", "customers", "suppliers",
    "sales", "sale_items", "stock_moves", "credit_payments", "purchases",
    "purchase_items", "purchase_drafts", "purchase_draft_lines",
    "supplier_product_aliases", "purchase_audit_log", "held_orders",
    "daily_closings", "audit_logs", "barcode_queue", "einvoice_status",
    "settings", "users",
]


@app.post("/api/admin/restore")
async def admin_restore(req: Request,
                        authorization: str = Header(default="")):
    """Replace ALL data with a backup.json export. Admin + own PIN; the
    current database is snapshotted first, and every session is killed
    so all devices must log in again with the restored accounts."""
    user = current_user(authorization)
    require_admin(user)
    body = await req.json()
    pin = str(body.get("pin", ""))
    if not pin or not verify_pin(pin, user["pin_salt"], user["pin_hash"]):
        raise HTTPException(403, "还原需要管理员本人 PIN / admin PIN required")
    backup = body.get("backup") or {}
    tables = backup.get("tables") if isinstance(backup, dict) else None
    if (not isinstance(tables, dict) or backup.get("format") != "pos2-backup-v2"
            or any(not isinstance(tables.get(t), list)
                   or any(not isinstance(row, dict) or not row for row in tables[t])
                   for t in RESTORE_TABLES)):
        raise HTTPException(400, "备份无效或不完整，请使用完整的 POS JSON 备份")
    if not any(u.get("role") == "ADMIN" and u.get("is_active") and u.get("pin_salt")
               and u.get("pin_hash") for u in tables["users"]):
        raise HTTPException(400, "备份缺少可登录的管理员")
    snap = _snapshot_db("pre-restore")
    if not snap:
        raise HTTPException(500, "还原前自动备份失败，已取消 / snapshot failed")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        for t in RESTORE_TABLES:
            rows = tables[t]
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({t})")]
            c.execute(f"DELETE FROM {t}")
            for row in rows:
                keys = [k for k in row.keys() if k in cols]
                if not keys:
                    raise HTTPException(400, f"备份表 {t} 数据无效")
                c.execute(
                    f"INSERT INTO {t}({','.join(keys)})"
                    f" VALUES({','.join('?' * len(keys))})",
                    [row[k] for k in keys])
        c.execute("DELETE FROM sessions")
        c.execute("DELETE FROM payment_claims")
        c.execute("UPDATE held_orders SET claim_ref='',claimed_by='',claimed_at=0 WHERE picked_at=0")
    push_event({"type": "settings"})
    push_event({"type": "catalog"})
    return {"ok": True, "backup_snapshot": os.path.basename(snap)}


# ------------------------------------------------- payments / live ----
# Payment arrivals are produced by the ai_helper pipeline (PBe email ->
# SQLite ledger). This service reads that ledger read-only, serves the
# records page, and re-broadcasts new arrivals to every connected client
# over WebSocket for payment announcements at the tills.
PAYMENTS_DB = os.environ.get(
    "POS2_PAYMENTS_DB", "/www/wwwroot/cnkh_ai_helper/payments.db")
_ws_clients = set()
_event_queue = queue.Queue()


def push_event(evt):
    _event_queue.put(evt)


def _payment_row(r):
    try:
        dt = datetime.fromisoformat(r["recorded_at"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_time = dt.astimezone(KL).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError):
        local_time = None
    return {
        "id": r["id"],
        "ref_no": (r["ref_no"] or "").strip(),
        "amount_cents": r["amount_cents"],
        "time_kl": local_time,
    }


def _payments_read(sql, args=()):
    conn = sqlite3.connect(f"file:{PAYMENTS_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _claim_session(authorization):
    return hashlib.sha256(authorization[7:].encode()).hexdigest()


def _bank_reference(value):
    return str(value or "").strip().upper()


def _active_payment_claim(c, ref):
    cutoff = (datetime.now(KL) - timedelta(minutes=10)).isoformat(timespec="seconds")
    return c.execute(
        "SELECT username, session_key FROM payment_claims"
        " WHERE UPPER(TRIM(ref_no))=? AND created_at>?"
        " ORDER BY created_at DESC LIMIT 1", (ref, cutoff)).fetchone()


def _bank_payment_amount(ref, *, allow_unavailable=False):
    try:
        rows = _payments_read(
            "SELECT DISTINCT amount_cents FROM payments WHERE UPPER(TRIM(ref_no))=? LIMIT 2", (ref,))
    except sqlite3.Error:
        if allow_unavailable:
            return None
        raise HTTPException(503, "无法核对银行到账，请稍后重试")
    if len(rows) > 1:
        raise HTTPException(409, "银行账本中此流水号对应多个金额，请核对")
    return rows[0]["amount_cents"] if len(rows) == 1 else None


@app.get("/api/payments")
def list_payments(authorization: str = Header(default=""), limit: int = 300):
    current_user(authorization)
    if not os.path.exists(PAYMENTS_DB):
        return {"ok": True, "available": False, "items": [],
                "summary": {"today_cents": 0, "month_cents": 0,
                            "total_cents": 0, "total_count": 0}}
    rows = _payments_read(
        "SELECT * FROM payments ORDER BY datetime(recorded_at) DESC, id DESC"
        " LIMIT ?", (limit,))
    today = _payments_read(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM payments"
        " WHERE date(datetime(recorded_at,'+8 hours')) = date('now','+8 hours')"
    )[0]["s"]
    month = _payments_read(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM payments"
        " WHERE strftime('%Y-%m', datetime(recorded_at,'+8 hours'))"
        " = strftime('%Y-%m','now','+8 hours')"
    )[0]["s"]
    total = _payments_read(
        "SELECT COALESCE(SUM(amount_cents),0) s, COUNT(*) n FROM payments")[0]
    return {
        "ok": True, "available": True,
        "items": [_payment_row(r) for r in rows],
        "summary": {"today_cents": today, "month_cents": month,
                    "total_cents": total["s"], "total_count": total["n"]},
    }


@app.post("/api/payments/claim")
async def claim_payment(req: Request, authorization: str = Header(default="")):
    """Reserve a verified bank ref while the cashier posts the sale."""
    user = current_user(authorization)
    body = await req.json()
    ref = _bank_reference(body.get("ref_no"))
    if not ref:
        raise HTTPException(400, "ref_no required")
    amount = _int_or_400(body["amount_cents"], "amount_cents") if "amount_cents" in body else None
    session_key = _claim_session(authorization)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        mode = c.execute("SELECT value FROM settings WHERE key='training_mode'").fetchone()
        if mode and mode["value"] == "1":
            return {"ok": True, "claimed": False, "by": "training"}
        sold = c.execute(
            "SELECT id FROM sales WHERE UPPER(TRIM(bank_ref))=?"
            " AND is_training=0", (ref,)).fetchone()
        if sold:
            return {"ok": True, "claimed": False, "by": "posted"}
        row = _active_payment_claim(c, ref)
        if row and row["session_key"] != session_key:
            return {"ok": True, "claimed": False, "by": row["username"]}
        if amount is not None and (amount <= 0 or _bank_payment_amount(ref) != amount):
            raise HTTPException(409, "找不到该流水，或银行到账金额与本单不符")
        c.execute("DELETE FROM payment_claims WHERE UPPER(TRIM(ref_no))=? AND ref_no<>?", (ref, ref))
        c.execute(
            "INSERT INTO payment_claims(ref_no,username,created_at,session_key)"
            " VALUES(?,?,?,?) ON CONFLICT(ref_no) DO UPDATE SET"
            " username=excluded.username, created_at=excluded.created_at,"
            " session_key=excluded.session_key",
            (ref, user["username"], now_iso(), session_key))
    return {"ok": True, "claimed": True}


@app.post("/api/payments/release")
async def release_payment(req: Request,
                          authorization: str = Header(default="")):
    """Give up a claim without posting (cashier said 'not this sale')."""
    current_user(authorization)
    body = await req.json()
    ref = _bank_reference(body.get("ref_no"))
    if not ref:
        raise HTTPException(400, "ref_no required")
    with db() as c:
        c.execute(
            "DELETE FROM payment_claims WHERE UPPER(TRIM(ref_no))=? AND session_key=?",
            (ref, _claim_session(authorization)))
    return {"ok": True}


@app.websocket("/api/ws")
async def ws_live(ws: WebSocket, token: str = ""):
    with db() as c:
        row = c.execute(
            "SELECT u.id FROM sessions s JOIN users u ON u.id=s.user_id"
            " WHERE s.token=? AND s.expires_at>? AND u.is_active=1",
            (token, time.time()),
        ).fetchone()
    if not row:
        await ws.close(code=4401)
        return
    await ws.accept()
    _ws_clients.add(ws)
    try:
        while True:
            try:
                await asyncio.wait_for(ws.receive_text(), timeout=30)
            except asyncio.TimeoutError:
                with db() as c:
                    alive = c.execute(
                        "SELECT u.id FROM sessions s JOIN users u"
                        " ON u.id=s.user_id WHERE s." + "token" + "=?"
                        " AND s.expires_at>? AND u.is_active=1",
                        (token, time.time())).fetchone()
                if not alive:
                    await ws.close(code=4401)
                    break
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(ws)


async def _broadcast(evt):
    dead = []
    delivered = 0
    for client in list(_ws_clients):
        try:
            await asyncio.wait_for(client.send_json(evt), timeout=3)
            delivered += 1
        except Exception:
            dead.append(client)
    for client in dead:
        _ws_clients.discard(client)
    return delivered


def _save_payment_cursor(c, value):
    c.execute("INSERT INTO pos_runtime(key,value) VALUES('payment_cursor',?)"
              " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (value,))


async def _poll_payments():
    if not os.path.exists(PAYMENTS_DB):
        return
    with db() as c:
        state = c.execute("SELECT value FROM pos_runtime WHERE key='payment_cursor'").fetchone()
        if state is None:
            highest = _payments_read("SELECT COALESCE(MAX(id),0) m FROM payments")[0]["m"]
            _save_payment_cursor(c, highest)
            return
    if not _ws_clients:
        return
    rows = _payments_read("SELECT * FROM payments WHERE id>? ORDER BY id LIMIT 100", (state["value"],))
    for row in rows:
        if not await _broadcast({"type": "payment", "payment": _payment_row(row)}):
            break
        with db() as c:
            updated = c.execute("UPDATE pos_runtime SET value=? WHERE key='payment_cursor' AND value=?",
                                (row["id"], state["value"]))
            if not updated.rowcount:
                break
            state = {"value": row["id"]}


async def _poller():
    while True:
        try:
            while True:
                await _broadcast(_event_queue.get_nowait())
        except queue.Empty:
            pass
        try:
            await _poll_payments()
        except (sqlite3.Error, ValueError):
            pass
        await asyncio.sleep(1)


@app.on_event("startup")
async def _startup():
    asyncio.create_task(_poller())


# --------------------------------------------------------------- site ----
@app.get("/")
def index():
    # The HTML shell must never be cached: it references versioned assets,
    # and a stale shell mixed with a fresh app.js breaks the page wiring.
    return FileResponse(
        os.path.join(SITE_DIR, "index.html"),
        headers={"Cache-Control": "no-cache, must-revalidate"})


class _NoCacheHtmlStatic(StaticFiles):
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if path.endswith(".html") or path in ("", "/"):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp


def migrate():
    with db() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(sales)")]
        if "is_training" not in cols:
            c.execute("ALTER TABLE sales ADD COLUMN"
                      " is_training INTEGER NOT NULL DEFAULT 0")
        pcols = [r[1] for r in c.execute("PRAGMA table_info(purchase_items)")]
        if "prev_cost_cents" not in pcols:
            c.execute("ALTER TABLE purchase_items ADD COLUMN"
                      " prev_cost_cents INTEGER")
        scols = [r[1] for r in c.execute("PRAGMA table_info(sales)")]
        for col, ddl in (
            ("deposit_method", "deposit_method TEXT"),
            ("customer_name", "customer_name TEXT"),
            ("customer_phone", "customer_phone TEXT"),
            ("rounding_cents", "rounding_cents INTEGER NOT NULL DEFAULT 0"),
            ("item_discount_cents",
             "item_discount_cents INTEGER NOT NULL DEFAULT 0"),
            ("order_discount_cents",
             "order_discount_cents INTEGER NOT NULL DEFAULT 0"),
            ("void_note", "void_note TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in scols:
                c.execute(f"ALTER TABLE sales ADD COLUMN {ddl}")
        if "client_ref" not in scols:
            c.execute("ALTER TABLE sales ADD COLUMN"
                      " client_ref TEXT NOT NULL DEFAULT ''")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sales_client_ref"
                  " ON sales(client_ref)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sales_created"
                  " ON sales(created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sales_customer"
                  " ON sales(customer_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_sale_items_sale"
                  " ON sale_items(sale_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_stock_moves_product"
                  " ON stock_moves(product_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_credit_payments_sale"
                  " ON credit_payments(sale_id)")
        smcols = [r[1] for r in c.execute("PRAGMA table_info(stock_moves)")]
        if "purchase_id" not in smcols:
            c.execute("ALTER TABLE stock_moves ADD COLUMN purchase_id INTEGER")
        svcols = [r[1] for r in c.execute("PRAGMA table_info(sales)")]
        for col, ddl in (
            ("void_by", "void_by TEXT NOT NULL DEFAULT ''"),
            ("void_at", "void_at TEXT NOT NULL DEFAULT ''"),
                ("refund_recorded", "refund_recorded INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in svcols:
                c.execute(f"ALTER TABLE sales ADD COLUMN {ddl}")
        held_cols = [r[1] for r in c.execute("PRAGMA table_info(held_orders)")]
        for col, ddl in (
                ("claim_ref", "claim_ref TEXT NOT NULL DEFAULT ''"),
                ("claimed_by", "claimed_by TEXT NOT NULL DEFAULT ''"),
                ("claimed_at", "claimed_at REAL NOT NULL DEFAULT 0"),
                ("picked_at", "picked_at REAL NOT NULL DEFAULT 0"),
                ("client_ref", "client_ref TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in held_cols:
                c.execute(f"ALTER TABLE held_orders ADD COLUMN {ddl}")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_held_creation_request"
                  " ON held_orders(cashier,client_ref) WHERE client_ref<>''")
        purchase_cols = [r[1] for r in c.execute("PRAGMA table_info(purchases)")]
        if "client_ref" not in purchase_cols:
            c.execute("ALTER TABLE purchases ADD COLUMN client_ref TEXT NOT NULL DEFAULT ''")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_purchases_client_ref"
                  " ON purchases(client_ref) WHERE client_ref<>''")
        c.execute("CREATE TABLE IF NOT EXISTS pos_runtime(key TEXT PRIMARY KEY,value INTEGER NOT NULL)")
        ei = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='table'"
            " AND name='einvoice_status'").fetchone()
        if ei and "PRIMARY KEY(sale_id, environment)" not in ei[0]:
            c.execute("""CREATE TABLE IF NOT EXISTS einvoice_status_new(
                sale_id INTEGER NOT NULL,
                receipt_no TEXT NOT NULL,
                environment TEXT NOT NULL DEFAULT 'production',
                status TEXT NOT NULL DEFAULT 'pending',
                updated_at TEXT NOT NULL,
                PRIMARY KEY(sale_id, environment))""")
            c.execute(
                "INSERT OR IGNORE INTO einvoice_status_new"
                " SELECT sale_id, receipt_no, environment, status,"
                " updated_at FROM einvoice_status")
            c.execute("DROP TABLE einvoice_status")
            c.execute(
                "ALTER TABLE einvoice_status_new RENAME TO einvoice_status")
        # Settings added after a database was first seeded never arrive
        # via seed(); backfill their defaults here (existing values win).
        for k, v in (("discount_pin_above_cents", "5000"),):
            c.execute("INSERT OR IGNORE INTO settings(key,value)"
                      " VALUES(?,?)", (k, v))
        cpcols = [r[1] for r in c.execute("PRAGMA table_info(credit_payments)")]
        if "method" not in cpcols:
            c.execute("ALTER TABLE credit_payments ADD COLUMN"
                      " method TEXT NOT NULL DEFAULT 'CASH'")
        if "client_ref" not in cpcols:
            c.execute("ALTER TABLE credit_payments ADD COLUMN"
                      " client_ref TEXT NOT NULL DEFAULT ''")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_payments_client_ref"
                  " ON credit_payments(sale_id,client_ref) WHERE client_ref<>''")
        c.execute("""CREATE TABLE IF NOT EXISTS payment_claims(
            ref_no TEXT PRIMARY KEY,
            username TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            sale_id INTEGER)""")
        claim_cols = [r[1] for r in c.execute("PRAGMA table_info(payment_claims)")]
        if "session_key" not in claim_cols:
            c.execute("ALTER TABLE payment_claims ADD COLUMN"
                      " session_key TEXT NOT NULL DEFAULT ''")
            c.execute("DELETE FROM payment_claims")
        icols = [r[1] for r in c.execute("PRAGMA table_info(sale_items)")]
        if "discount_cents" not in icols:
            c.execute("ALTER TABLE sale_items ADD COLUMN"
                      " discount_cents INTEGER NOT NULL DEFAULT 0")
        if "unit_cost_cents" not in icols:
            c.execute("ALTER TABLE sale_items ADD COLUMN"
                      " unit_cost_cents INTEGER")
        prcols = [r[1] for r in c.execute("PRAGMA table_info(products)")]
        if "name_en" not in prcols:
            c.execute("ALTER TABLE products ADD COLUMN"
                      " name_en TEXT NOT NULL DEFAULT ''")
        if "reorder_level" not in prcols:
            c.execute("ALTER TABLE products ADD COLUMN"
                      " reorder_level REAL NOT NULL DEFAULT 0")
        sucols = [r[1] for r in c.execute("PRAGMA table_info(suppliers)")]
        if "email" not in sucols:
            c.execute("ALTER TABLE suppliers ADD COLUMN"
                      " email TEXT NOT NULL DEFAULT ''")
        pucols = [r[1] for r in c.execute("PRAGMA table_info(purchases)")]
        for col, ddl in (
            ("purchase_no", "purchase_no TEXT NOT NULL DEFAULT ''"),
            ("invoice_date", "invoice_date TEXT NOT NULL DEFAULT ''"),
            ("discount_cents", "discount_cents INTEGER NOT NULL DEFAULT 0"),
            ("tax_cents", "tax_cents INTEGER NOT NULL DEFAULT 0"),
            ("delivery_fee_cents",
             "delivery_fee_cents INTEGER NOT NULL DEFAULT 0"),
            ("other_fee_cents", "other_fee_cents INTEGER NOT NULL DEFAULT 0"),
            ("source", "source TEXT NOT NULL DEFAULT 'manual'"),
            ("reversed_at", "reversed_at TEXT"),
            ("reversed_by", "reversed_by TEXT"),
            ("reversal_reason", "reversal_reason TEXT NOT NULL DEFAULT ''"),
            ("reversal_notes", "reversal_notes TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in pucols:
                c.execute(f"ALTER TABLE purchases ADD COLUMN {ddl}")
        c.execute("""CREATE TABLE IF NOT EXISTS audit_logs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at TEXT NOT NULL,
            username TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            module TEXT NOT NULL DEFAULT 'pos',
            product_id INTEGER,
            product_name TEXT,
            context TEXT NOT NULL DEFAULT '',
            old_value TEXT NOT NULL DEFAULT '',
            new_value TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '')""")
        c.execute("""CREATE TABLE IF NOT EXISTS barcode_queue(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            barcode TEXT NOT NULL,
            product_name TEXT NOT NULL,
            sku TEXT NOT NULL DEFAULT '',
            price_cents INTEGER NOT NULL DEFAULT 0,
            copies INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS purchase_drafts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            supplier_id INTEGER,
            supplier_name TEXT NOT NULL DEFAULT '',
            invoice_no TEXT NOT NULL DEFAULT '',
            invoice_date TEXT NOT NULL DEFAULT '',
            ocr_raw_text TEXT NOT NULL DEFAULT '',
            discount_cents INTEGER NOT NULL DEFAULT 0,
            tax_cents INTEGER NOT NULL DEFAULT 0,
            delivery_fee_cents INTEGER NOT NULL DEFAULT 0,
            other_fee_cents INTEGER NOT NULL DEFAULT 0,
            invoice_total_cents INTEGER,
            status TEXT NOT NULL DEFAULT 'draft',
            committed_purchase_id INTEGER,
            created_by TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS purchase_draft_lines(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draft_id INTEGER NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            raw_text TEXT NOT NULL DEFAULT '',
            raw_product_name TEXT NOT NULL DEFAULT '',
            matched_product_id INTEGER,
            matched_product_name TEXT,
            match_confidence REAL NOT NULL DEFAULT 0,
            quantity REAL NOT NULL DEFAULT 0,
            unit TEXT NOT NULL DEFAULT 'pcs',
            unit_cost_cents INTEGER NOT NULL DEFAULT 0,
            line_subtotal_cents INTEGER NOT NULL DEFAULT 0,
            orig_quantity REAL,
            orig_unit_cost_cents INTEGER,
            orig_line_subtotal_cents INTEGER,
            conversion_factor REAL NOT NULL DEFAULT 1,
            user_modified INTEGER NOT NULL DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS supplier_product_aliases(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            supplier_id INTEGER NOT NULL,
            raw_name TEXT NOT NULL DEFAULT '',
            normalized_name TEXT NOT NULL,
            product_id INTEGER NOT NULL,
            unit TEXT NOT NULL DEFAULT 'pcs',
            conversion_factor REAL NOT NULL DEFAULT 1,
            use_count INTEGER NOT NULL DEFAULT 1,
            last_used_at TEXT NOT NULL DEFAULT '',
            UNIQUE(supplier_id, normalized_name))""")
        c.execute("""CREATE TABLE IF NOT EXISTS purchase_audit_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            purchase_id INTEGER,
            draft_id INTEGER,
            occurred_at TEXT NOT NULL,
            username TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            field_name TEXT NOT NULL DEFAULT '',
            original_value TEXT NOT NULL DEFAULT '',
            final_value TEXT NOT NULL DEFAULT '',
            details TEXT NOT NULL DEFAULT '')""")
        picols = [r[1] for r in c.execute("PRAGMA table_info(purchase_items)")]
        for col, ddl in (
            ("raw_qty", "raw_qty REAL"),
            ("unit", "unit TEXT NOT NULL DEFAULT 'pcs'"),
            ("conversion_factor", "conversion_factor REAL NOT NULL DEFAULT 1"),
        ):
            if col not in picols:
                c.execute(f"ALTER TABLE purchase_items ADD COLUMN {ddl}")
        c.execute("""CREATE TABLE IF NOT EXISTS einvoice_status(
            sale_id INTEGER PRIMARY KEY,
            receipt_no TEXT NOT NULL,
            environment TEXT NOT NULL DEFAULT 'production',
            status TEXT NOT NULL DEFAULT 'pending',
            updated_at TEXT NOT NULL)""")


init_db()
migrate()
app.mount("/", _NoCacheHtmlStatic(directory=SITE_DIR, html=True), name="site")
