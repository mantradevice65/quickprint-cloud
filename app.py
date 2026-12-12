import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
import gc
import json
import uuid
import sqlite3
import shutil
import io
import time
import threading
import subprocess
import socket
import hmac
import hashlib
import urllib.request
import urllib.error
import urllib.parse
import re
import base64
import platform
from datetime import datetime, timedelta
from pathlib import Path
from flask import Flask, request, jsonify, render_template, send_from_directory, send_file, session, redirect, url_for, make_response
from werkzeug.utils import secure_filename
from PIL import Image, ImageDraw, ImageOps, ImageEnhance, ImageFilter
try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False

os.environ["PYMUPDF_DISABLE_LAYOUT"] = "1"
import fitz  # PyMuPDF
import qrcode

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pass

if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent

template_dir = BASE_DIR / "templates"
if not template_dir.exists() and (BASE_DIR / "_internal" / "templates").exists():
    template_dir = BASE_DIR / "_internal" / "templates"

static_dir = BASE_DIR / "static"
if not static_dir.exists() and (BASE_DIR / "_internal" / "static").exists():
    static_dir = BASE_DIR / "_internal" / "static"

app = Flask(__name__, template_folder=str(template_dir), static_folder=str(static_dir))
app.secret_key = "quickprint_super_admin_secret_key_2026"
SUPER_ADMIN_PASSWORD = "Admin_1977"

UPLOAD_FOLDER = BASE_DIR / "uploads"
THUMBNAIL_FOLDER = BASE_DIR / "thumbnails"
PREVIEWS_FOLDER = BASE_DIR / "previews"
DB_FILE = BASE_DIR / "jobs.db"
CONFIG_FILE = BASE_DIR / "config.json"

UPLOAD_FOLDER.mkdir(exist_ok=True, parents=True)
THUMBNAIL_FOLDER.mkdir(exist_ok=True, parents=True)
PREVIEWS_FOLDER.mkdir(exist_ok=True, parents=True)

app.config["UPLOAD_FOLDER"] = str(UPLOAD_FOLDER)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # 100 MB max

ALLOWED_EXTENSIONS = {
    "pdf", "png", "jpg", "jpeg", "webp", "bmp", "tiff", "tif",
    "heic", "heif", "cdr", "psd", "txt", "docx", "doc", "xlsx", "xls", "pptx", "ppt", "rtf", "odt"
}

DEFAULT_CONFIG = {
    "shop_name": "Karnataka One",
    "upi_id": "k1afzalpur@ybl",
    "upi_name": "Ameer Solapur",
    "rate_bw": 5.0,
    "rate_color": 10.0,
    "counter_name": "Counter 1",
    "razorpay_enabled": True,
    "razorpay_key_id": "rzp_live_TtMiUNzNPJvQ0W",
    "razorpay_key_secret": "1Ktgu63RiXsb2gGH8iTPaHKK",
    "kiosk_api_key": "k1_quickprint_secret_2026",
    "auto_print": True,
    "enable_cash_payment": True
}

def load_config():
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
                cfg = json.load(f)
                merged = DEFAULT_CONFIG.copy()
                merged.update(cfg)
                return merged
        except Exception:
            pass
    return DEFAULT_CONFIG.copy()

def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=4)
        return True
    except Exception as e:
        print("[-] Error saving config:", e)
        return False

def get_db(timeout=15.0):
    """Returns a concurrency-safe SQLite connection with WAL mode and 15s busy timeout."""
    conn = sqlite3.connect(DB_FILE, timeout=timeout)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
    except Exception:
        pass
    return conn

SHOPS_REGISTRY_FILE = BASE_DIR / "shops_registry.json"

def save_shops_registry():
    """
    Permanent Kiosk Registry & Revenue Ledger Persistence:
    Syncs the active shops, lifetime print orders, and lifetime processed revenue into shops_registry.json.
    Ensures that newly registered kiosks, order counts, and earnings are backed up to disk.
    """
    try:
        conn = get_db()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        try:
            c.execute("ALTER TABLE shops ADD COLUMN lifetime_jobs INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            c.execute("ALTER TABLE shops ADD COLUMN lifetime_revenue REAL DEFAULT 0.0")
        except Exception:
            pass
        try:
            c.execute("ALTER TABLE shops ADD COLUMN num_counters INTEGER DEFAULT 1")
        except Exception:
            pass

        c.execute("SELECT * FROM shops ORDER BY id ASC")
        data = [dict(r) for r in c.fetchall()]
        for s in data:
            slug = s.get("slug")
            c.execute("SELECT COUNT(*), COALESCE(SUM(total_price), 0) FROM jobs WHERE shop_slug = ?", (slug,))
            row = c.fetchone()
            db_jobs = row[0] if row else 0
            db_rev = round(row[1], 2) if row else 0.0
            cur_lifetime_jobs = int(s.get("lifetime_jobs") or 0)
            cur_lifetime_rev = float(s.get("lifetime_revenue") or 0.0)
            s["lifetime_jobs"] = max(db_jobs, cur_lifetime_jobs)
            s["lifetime_revenue"] = max(db_rev, cur_lifetime_rev)
            c.execute("UPDATE shops SET lifetime_jobs = ?, lifetime_revenue = ? WHERE slug = ?", (s["lifetime_jobs"], s["lifetime_revenue"], slug))
        conn.commit()
        conn.close()
        with open(SHOPS_REGISTRY_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        print(f"[🛡️ REGISTRY] Synced {len(data)} kiosks and revenue ledgers to {SHOPS_REGISTRY_FILE.name}")
    except Exception as e:
        print("[-] Error saving shops_registry.json:", e)

def sync_shops_from_registry():
    """
    Auto-Restoration Engine:
    On every server boot, loads all registered shops, lifetime orders, and revenue from shops_registry.json
    so that redeploying, updating software, or adding features NEVER deletes any kiosk or historical ledger.
    """
    if not SHOPS_REGISTRY_FILE.exists():
        return
    try:
        with open(SHOPS_REGISTRY_FILE, "r", encoding="utf-8") as f:
            registry = json.load(f)
            
        conn = get_db()
        c = conn.cursor()
        try:
            c.execute("ALTER TABLE shops ADD COLUMN lifetime_jobs INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            c.execute("ALTER TABLE shops ADD COLUMN lifetime_revenue REAL DEFAULT 0.0")
        except Exception:
            pass
        try:
            c.execute("ALTER TABLE shops ADD COLUMN num_counters INTEGER DEFAULT 1")
        except Exception:
            pass

        restored = 0
        for s in registry:
            slug = (s.get("slug") or "").strip().lower()
            if not slug:
                continue
            c.execute("SELECT id, lifetime_jobs, lifetime_revenue FROM shops WHERE slug = ?", (slug,))
            row = c.fetchone()
            reg_jobs = int(s.get("lifetime_jobs") or 0)
            reg_rev = float(s.get("lifetime_revenue") or 0.0)
            if not row:
                c.execute("""
                    INSERT INTO shops (
                        slug, shop_name, owner_name, phone, upi_id, upi_name,
                        razorpay_enabled, razorpay_key_id, razorpay_key_secret,
                        rate_bw, rate_color, enable_cash_payment, counter_name,
                        kiosk_api_key, plan_type, subscription_expiry, is_active, created_at,
                        lifetime_jobs, lifetime_revenue
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    slug,
                    s.get("shop_name", "Print Kiosk"),
                    s.get("owner_name", ""),
                    s.get("phone", ""),
                    s.get("upi_id", ""),
                    s.get("upi_name", ""),
                    s.get("razorpay_enabled", 1),
                    s.get("razorpay_key_id", ""),
                    s.get("razorpay_key_secret", ""),
                    float(s.get("rate_bw", 5.0)),
                    float(s.get("rate_color", 10.0)),
                    s.get("enable_cash_payment", 1),
                    s.get("counter_name", "Counter 1"),
                    s.get("kiosk_api_key") or f"qp_kiosk_{uuid.uuid4().hex[:12]}",
                    s.get("plan_type", "yearly"),
                    s.get("subscription_expiry", "2099-12-31"),
                    s.get("is_active", 1),
                    s.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    reg_jobs,
                    reg_rev
                ))
                restored += 1
                print(f"[🛡️ AUTO-RESTORE] Restored Kiosk: {slug} ({s.get('shop_name')}) with {reg_jobs} orders, ₹{reg_rev} rev")
            else:
                c.execute("""
                    UPDATE shops 
                    SET lifetime_jobs = MAX(COALESCE(lifetime_jobs,0), ?), 
                        lifetime_revenue = MAX(COALESCE(lifetime_revenue,0), ?),
                        num_counters = COALESCE(?, num_counters),
                        is_demo = COALESCE(?, is_demo)
                    WHERE slug = ?
                """, (reg_jobs, reg_rev, s.get("num_counters"), s.get("is_demo", 0), slug))
        conn.commit()
        conn.close()
        if restored > 0:
            print(f"[🛡️ AUTO-RESTORE] Successfully restored {restored} kiosks from permanent registry.")
    except Exception as ex:
        print("[-] Error syncing from shops_registry.json:", ex)

REGISTRATIONS_REGISTRY_FILE = BASE_DIR / "registrations_registry.json"

def save_registrations_registry():
    """
    Permanent Registration Requests Persistence:
    Dumps all rows in registration_requests table into registrations_registry.json.
    Ensures that new shop registrations submitted online are NEVER lost when Render redeploys.
    """
    try:
        conn = get_db()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("SELECT * FROM registration_requests ORDER BY id ASC")
        data = [dict(r) for r in c.fetchall()]
        conn.close()
        with open(REGISTRATIONS_REGISTRY_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        print(f"[🛡️ REGISTRY] Synced {len(data)} registration requests to {REGISTRATIONS_REGISTRY_FILE.name}")
    except Exception as e:
        print("[-] Error saving registrations_registry.json:", e)

def sync_registrations_from_registry():
    """
    Auto-Restoration Engine for Registration Requests:
    On server boot, restores all registration requests from registrations_registry.json into SQLite.
    """
    if not REGISTRATIONS_REGISTRY_FILE.exists():
        return
    try:
        with open(REGISTRATIONS_REGISTRY_FILE, "r", encoding="utf-8") as f:
            reqs = json.load(f)
        if not reqs:
            return
        conn = get_db()
        c = conn.cursor()
        restored = 0
        for r in reqs:
            phone = (r.get("phone") or "").strip()
            shop_name = (r.get("shop_name") or "").strip()
            c.execute("SELECT id FROM registration_requests WHERE phone = ? AND shop_name = ?", (phone, shop_name))
            if not c.fetchone():
                c.execute("""
                    INSERT INTO registration_requests (
                        shop_name, owner_name, phone, city, shop_address, taluk, district, plan_type, status, kiosk_api_key, notes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    shop_name,
                    r.get("owner_name", ""),
                    phone,
                    r.get("city", ""),
                    r.get("shop_address", ""),
                    r.get("taluk", ""),
                    r.get("district", ""),
                    r.get("plan_type", "1_month"),
                    r.get("status", r.get("status", "pending")),
                    r.get("kiosk_api_key", ""),
                    r.get("notes", ""),
                    r.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                ))
                restored += 1
        conn.commit()
        conn.close()
        if restored > 0:
            print(f"[🛡️ AUTO-RESTORE] Successfully restored {restored} registration requests from {REGISTRATIONS_REGISTRY_FILE.name}")
    except Exception as ex:
        print("[-] Error syncing from registrations_registry.json:", ex)

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            batch_id TEXT,
            customer_name TEXT,
            filename TEXT,
            pdf_path TEXT,
            original_type TEXT,
            page_count INTEGER,
            print_type TEXT,
            copies INTEGER,
            page_range TEXT,
            total_price REAL,
            status TEXT,
            printer_used TEXT,
            utr TEXT,
            created_at TEXT,
            color_pages TEXT,
            is_magic_filtered INTEGER DEFAULT 0,
            shop_slug TEXT DEFAULT 'karnataka-one'
        )
    """)
    
    # Ensure shop_slug column exists in jobs
    try:
        c.execute("ALTER TABLE jobs ADD COLUMN shop_slug TEXT DEFAULT 'karnataka-one'")
    except Exception:
        pass

    # Multi-Tenant SaaS Shops Table
    c.execute("""
        CREATE TABLE IF NOT EXISTS shops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            shop_name TEXT NOT NULL,
            owner_name TEXT,
            phone TEXT,
            upi_id TEXT,
            upi_name TEXT,
            razorpay_enabled INTEGER DEFAULT 1,
            razorpay_key_id TEXT,
            razorpay_key_secret TEXT,
            rate_bw REAL DEFAULT 5.0,
            rate_color REAL DEFAULT 10.0,
            enable_cash_payment INTEGER DEFAULT 1,
            counter_name TEXT DEFAULT 'Counter 1',
            kiosk_api_key TEXT UNIQUE NOT NULL,
            plan_type TEXT DEFAULT 'yearly',
            subscription_expiry TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT
        )
    """)

    # Hardware Device & Multi-Counter Seat Registry
    c.execute("""
        CREATE TABLE IF NOT EXISTS kiosk_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_slug TEXT NOT NULL,
            machine_id TEXT NOT NULL,
            counter_name TEXT DEFAULT 'Counter 1',
            counter_num INTEGER DEFAULT 1,
            last_seen TEXT,
            ip_address TEXT,
            created_at TEXT,
            UNIQUE(shop_slug, machine_id)
        )
    """)
    try:
        c.execute("ALTER TABLE kiosk_devices ADD COLUMN created_at TEXT")
    except Exception:
        pass
    try:
        c.execute("ALTER TABLE shops ADD COLUMN is_demo INTEGER DEFAULT 0")
    except Exception:
        pass

    # Shopkeeper Registration Requests Table
    c.execute("""
        CREATE TABLE IF NOT EXISTS registration_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop_name TEXT NOT NULL,
            owner_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            city TEXT,
            status TEXT DEFAULT 'pending',
            kiosk_api_key TEXT,
            notes TEXT,
            created_at TEXT
        )
    """)

    # Ensure registration_requests has new columns
    for col, col_type in [("shop_address", "TEXT"), ("taluk", "TEXT"), ("district", "TEXT"), ("plan_type", "TEXT")]:
        try:
            c.execute(f"ALTER TABLE registration_requests ADD COLUMN {col} {col_type}")
        except Exception:
            pass

    # Seed default primary shop if missing
    c.execute("SELECT id FROM shops WHERE slug = 'karnataka-one'")
    if not c.fetchone():
        c.execute("""
            INSERT INTO shops (
                slug, shop_name, owner_name, phone, upi_id, upi_name,
                razorpay_enabled, razorpay_key_id, razorpay_key_secret,
                rate_bw, rate_color, enable_cash_payment, counter_name,
                kiosk_api_key, plan_type, subscription_expiry, is_active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            'karnataka-one',
            'Karnataka One',
            'Ameer Solapur',
            '',
            'k1afzalpur@ybl',
            'Ameer Solapur',
            1,
            'rzp_live_TtMiUNzNPJvQ0W',
            '1Ktgu63RiXsb2gGH8iTPaHKK',
            5.0,
            10.0,
            1,
            'Counter 1',
            'k1_quickprint_secret_2026',
            'lifetime',
            '2099-12-31',
            1,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ))
    conn.commit()
    conn.close()

    # Sync all registered kiosks from permanent registry
    sync_shops_from_registry()
    sync_registrations_from_registry()

    # Self-heal: ensure primary shop has 5 counter capacity and clear dummy test machines
    try:
        conn = get_db()
        c = conn.cursor()
        c.execute("UPDATE shops SET num_counters = 5 WHERE slug = 'karnataka-one'")
        c.execute("DELETE FROM kiosk_devices WHERE machine_id LIKE 'TEST_%'")
        conn.commit()
        conn.close()
    except Exception as e:
        pass

init_db()

def get_shop_by_slug(slug):
    slug = (slug or "karnataka-one").strip().lower()
    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM shops WHERE slug = ? LIMIT 1", (slug,))
    row = c.fetchone()
    conn.close()
    if row:
        return dict(row)
    return None

def get_shop_by_api_key(api_key):
    api_key = (api_key or '').strip()
    if not api_key:
        return None
    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM shops WHERE kiosk_api_key = ? LIMIT 1", (api_key,))
    row = c.fetchone()
    conn.close()
    if row:
        return dict(row)
    if api_key == "k1_quickprint_secret_2026":
        return get_shop_by_slug("karnataka-one")
    return None

# ==================== Core Helpers & Image Processors ====================

def solve_linear_8(A, B):
    """Gaussian elimination to solve 8 linear equations for perspective transform."""
    n = 8
    M = [A[i] + [B[i]] for i in range(n)]
    for i in range(n):
        max_row = i
        for k in range(i+1, n):
            if abs(M[k][i]) > abs(M[max_row][i]):
                max_row = k
        M[i], M[max_row] = M[max_row], M[i]
        pivot = M[i][i]
        if abs(pivot) < 1e-12:
            return None
        for j in range(i, n+1):
            M[i][j] /= pivot
        for k in range(n):
            if k != i:
                factor = M[k][i]
                for j in range(i, n+1):
                    M[k][j] -= factor * M[i][j]
    return [M[i][n] for i in range(n)]

def find_perspective_coeffs(dst_pts, src_pts):
    """Calculates 8 PIL perspective coefficients from destination to source."""
    A = []
    B = []
    for (xd, yd), (xs, ys) in zip(dst_pts, src_pts):
        A.append([xd, yd, 1, 0, 0, 0, -xs*xd, -xs*yd])
        B.append(xs)
        A.append([0, 0, 0, xd, yd, 1, -ys*xd, -ys*yd])
        B.append(ys)
    return solve_linear_8(A, B)

def remove_shadows_and_whiten(im):
    """
    CamScanner-Style Background Whitening & Full Shadow Elimination:
    1. Multi-scale macro illumination surface estimation per RGB channel.
       Downsampling eliminates text stroke interference without halos.
    2. Per-channel division removes both luminance shadows and ambient color casts.
    3. Balanced Paper Whitening with Ink Protection Gamma (1.15):
       Forces paper background to snow-white (255, 255, 255) while keeping
       text ink dark, solid, and completely protected from wash-out.
    """
    if im.mode != "RGB":
        im = im.convert("RGB")
    
    if not HAS_NUMPY:
        gray = im.convert("L")
        enh = ImageEnhance.Contrast(im).enhance(1.25)
        return enh

    w, h = im.size
    im_arr = np.array(im, dtype=np.float32)

    # 1. Macro Illumination Surface Estimation
    scale = max(w, h) / 120.0
    sw, sh = max(30, int(w / scale)), max(30, int(h / scale))

    norm_channels = []
    for c in range(3):
        ch_img = Image.fromarray(im_arr[:, :, c].astype(np.uint8))
        s_ch = ch_img.resize((sw, sh), Image.BILINEAR)
        # MaxFilter wipes out dark text lines
        d_ch = s_ch.filter(ImageFilter.MaxFilter(size=3))
        # Smooth macro lighting plane
        b_ch = d_ch.filter(ImageFilter.GaussianBlur(radius=3))
        bg_full = b_ch.resize((w, h), Image.BICUBIC)
        bg_arr = np.array(bg_full, dtype=np.float32) + 1.0

        # Channel division: (pixel / background) * 255
        div = (im_arr[:, :, c] / bg_arr) * 255.0
        norm_channels.append(div)

    merged = np.stack(norm_channels, axis=2)

    # 2. Balanced Paper Whitening with Ink Protection:
    # Any paper background >= 220 becomes pure 255 white.
    # Gamma 1.15 keeps text ink deep, thick, and rich black without over-brightening.
    norm = np.clip((merged - 25.0) / (220.0 - 25.0), 0.0, 1.0)
    norm = np.power(norm, 1.15)
    cleaned = (norm * 255.0).astype(np.uint8)

    out = Image.fromarray(cleaned)
    out = out.filter(ImageFilter.UnsharpMask(radius=1.2, percent=120, threshold=1))
    return out

def enhance_image(im, preset="original", brightness=1.0, contrast=1.0, sharpness=1.0):
    if im.mode != "RGB":
        im = im.convert("RGB")
    out = im
    if preset == "magic":
        out = remove_shadows_and_whiten(out)
        # Natural balanced contrast - text stays solid dark, paper stays white
        out = ImageEnhance.Contrast(out).enhance(1.08)
    elif preset == "bw":
        out = remove_shadows_and_whiten(out)
        gray = out.convert("L")
        if HAS_NUMPY:
            arr = np.array(gray, dtype=np.float32)
            bw_arr = np.clip((arr - 100.0) / (185.0 - 100.0) * 255.0, 0, 255).astype(np.uint8)
            out = Image.fromarray(bw_arr).convert("RGB")
        else:
            out = ImageEnhance.Contrast(gray).enhance(2.0).convert("RGB")
        out = out.filter(ImageFilter.UnsharpMask(radius=1.2, percent=150, threshold=1))
    elif preset == "color":
        out = remove_shadows_and_whiten(out)
        out = ImageEnhance.Color(out).enhance(1.3)
        out = ImageEnhance.Contrast(out).enhance(1.08)
    elif preset == "original":
        out = im

    if abs(brightness - 1.0) > 0.01:
        out = ImageEnhance.Brightness(out).enhance(brightness)
    if abs(contrast - 1.0) > 0.01:
        out = ImageEnhance.Contrast(out).enhance(contrast)
    if abs(sharpness - 1.0) > 0.01:
        out = ImageEnhance.Sharpness(out).enhance(sharpness)
    return out

def analyze_pdf_color(pdf_path):
    """High-speed color vs black/white detection for PDF pages."""
    try:
        doc = fitz.open(str(pdf_path))
        bw_count = 0
        color_count = 0
        color_pages = []
        total = len(doc)
        
        step = 1 if total <= 20 else max(1, total // 20)
        for i in range(0, total, step):
            page = doc[i]
            pix = page.get_pixmap(dpi=25)
            samples = pix.samples
            has_color = False
            # Quick check every 4th pixel for fast detection
            for j in range(0, len(samples), 12):
                r, g, b = samples[j], samples[j+1], samples[j+2]
                if abs(r - g) > 22 or abs(r - b) > 22 or abs(g - b) > 22:
                    has_color = True
                    break
            block_size = min(step, total - i)
            if has_color:
                color_count += block_size
                for k in range(block_size):
                    color_pages.append(i + k + 1)
            else:
                bw_count += block_size
        doc.close()
        return (color_count > 0), bw_count, color_count, color_pages
    except Exception as e:
        print("[-] Fast color detection fallback:", e)
        return False, 1, 0, []

def make_pdf_grayscale(pdf_path):
    """
    True Grayscale Monochrome Enforcement:
    Converts all pages of a PDF into 8-bit DeviceGray monochrome (CS_GRAY).
    Physically strips all RGB & CMYK color channels so color printers CANNOT print color.
    Exports each page via Pillow mode="L" so the PDF stream uses clean fixed-decimal
    coordinates (never PyMuPDF float32 scientific notation like 3.05176e-05 that prints blank).
    """
    try:
        pdf_path = Path(pdf_path)
        if not pdf_path.exists():
            return False
        doc = fitz.open(str(pdf_path))
        new_doc = fitz.open()
        for page in doc:
            max_dim = max(float(page.rect.width), float(page.rect.height), 1.0)
            render_dpi = 300 if max_dim <= 900.0 else max(150, int(3508.0 * 72.0 / max_dim))
            pix = page.get_pixmap(dpi=render_dpi, colorspace=fitz.csGRAY, alpha=False)
            im = Image.frombytes("L", [pix.width, pix.height], pix.samples)
            pix = None
            buf = io.BytesIO()
            im.save(buf, "PDF", resolution=float(render_dpi), quality=95)
            im.close()
            single_doc = fitz.open("pdf", buf.getvalue())
            new_doc.insert_pdf(single_doc)
            single_doc.close()
            buf.close()
        temp_path = pdf_path.parent / f"{pdf_path.stem}_temp_gray.pdf"
        new_doc.save(str(temp_path), garbage=4, deflate=True)
        new_doc.close()
        doc.close()
        shutil.move(str(temp_path), str(pdf_path))
        return True
    except Exception as e:
        print("[-] Error converting PDF to grayscale:", e)
        return False

def process_uploaded_document(raw_path, final_pdf_path, thumbnail_path, ext):
    """Converts uploaded file into a standard printable PDF and generates thumbnail with high performance."""
    page_count = 1
    is_locked = False
    is_image = False
    bw_count = 1
    color_count = 0
    color_pages = []

    ext = ext.lower()

    if ext == "pdf":
        shutil.copy(str(raw_path), str(final_pdf_path))
        try:
            doc = fitz.open(str(final_pdf_path))
            if doc.needs_pass or doc.is_encrypted:
                is_locked = True
                page_count = 0
                doc.close()
            else:
                page_count = len(doc)
                if page_count > 0:
                    pix = doc[0].get_pixmap(dpi=150)
                    pix.save(str(thumbnail_path))
                doc.close()
                _, bw_count, color_count, color_pages = analyze_pdf_color(final_pdf_path)
        except Exception as e:
            print("Error processing PDF:", e)
        return page_count, is_locked, False, bw_count, color_count, color_pages

    # Image formats: Perfectly fit onto standard A4 canvas (2480x3508 at 300 DPI)
    if ext in ["png", "jpg", "jpeg", "webp", "bmp", "tiff", "tif", "heic", "heif"]:
        is_image = True
        try:
            im = Image.open(str(raw_path))
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
            if im.mode != "RGB":
                im = im.convert("RGB")
            
            # Select A4 Landscape or Portrait based on image aspect ratio
            if im.width > im.height:
                a4_w, a4_h = 3508, 2480  # A4 Landscape
            else:
                a4_w, a4_h = 2480, 3508  # A4 Portrait

            # 10mm printable margins (approx 80-100 pixels at 300 DPI)
            margin = 80
            avail_w = a4_w - (2 * margin)
            avail_h = a4_h - (2 * margin)

            # Proportional scale without distortion or clipping
            scale = min(avail_w / max(1, im.width), avail_h / max(1, im.height))
            target_w = max(1, int(im.width * scale))
            target_h = max(1, int(im.height * scale))

            resample_filter = getattr(Image, "Resampling", Image).LANCZOS
            resized_im = im.resize((target_w, target_h), resample=resample_filter)

            # Create standard white A4 canvas and center image
            a4_page = Image.new("RGB", (a4_w, a4_h), (255, 255, 255))
            paste_x = (a4_w - target_w) // 2
            paste_y = (a4_h - target_h) // 2
            a4_page.paste(resized_im, (paste_x, paste_y))

            # Save as standard A4 PDF (595.2 x 841.9 pt) at 300 DPI
            a4_page.save(str(final_pdf_path), "PDF", resolution=300.0, quality=100)
            
            thumb_im = a4_page.copy()
            thumb_im.thumbnail((800, 800))
            thumb_im.save(str(thumbnail_path), "PNG")
            
            # Fast color check on image
            im_small = im.resize((100, 100))
            rgb_img = im_small.convert("HSV")
            if rgb_img.split()[1].getextrema()[1] > 30:
                color_count = 1
                bw_count = 0
                color_pages = [1]
            else:
                color_count = 0
                bw_count = 1
                color_pages = []
        except Exception as ex:
            print("Image conversion error:", ex)
        return 1, False, True, bw_count, color_count, color_pages

    # CorelDRAW (.cdr) thumbnail preview extraction
    if ext == "cdr":
        try:
            import zipfile
            with zipfile.ZipFile(str(raw_path), "r") as z:
                for cand in ["previews/page1.png", "previews/thumbnail.png", "metadata/thumbnail.png"]:
                    if cand in z.namelist():
                        cim = Image.open(io.BytesIO(z.read(cand)))
                        if cim.mode != "RGB":
                            cim = cim.convert("RGB")
                        cim.save(str(final_pdf_path), "PDF", resolution=300.0, quality=100)
                        cim.thumbnail((400, 400))
                        cim.save(str(thumbnail_path), "PNG")
                        return 1, False, True, 1, 0, []
        except Exception as zex:
            print("CDR zip extract warning:", zex)

    # Fallback copy
    try:
        shutil.copy(str(raw_path), str(final_pdf_path))
    except Exception:
        pass
    return 1, False, False, 1, 0, []

def parse_page_selection(page_range_str, total_pages):
    """Parses page range e.g. '1,3,5-7' into list of page numbers."""
    if not page_range_str or page_range_str.strip().lower() in ("all", "*"):
        return list(range(1, total_pages + 1))
    selected = set()
    for part in page_range_str.split(","):
        part = part.strip()
        if "-" in part:
            try:
                start_p, end_p = part.split("-", 1)
                s = max(1, int(start_p))
                e = min(total_pages, int(end_p))
                if s <= e:
                    selected.update(range(s, e + 1))
            except Exception:
                pass
        elif part.isdigit():
            p = int(part)
            if 1 <= p <= total_pages:
                selected.add(p)
    res = sorted(list(selected))
    return res if res else list(range(1, total_pages + 1))

def compute_print_cost(print_type, selected_pages, color_pages_str, rate_bw, rate_color, copies):
    """Computes accurate total print price supporting 'bw', 'color', and 'mixed' modes."""
    ptype = (print_type or "bw").strip().lower()
    if ptype == "bw":
        return round(len(selected_pages) * rate_bw * copies, 2)
    if ptype == "mixed":
        color_set = set()
        for tok in str(color_pages_str or "").split(","):
            tok = tok.strip()
            if tok.isdigit():
                color_set.add(int(tok))
        col_cnt = sum(1 for p in selected_pages if p in color_set)
        bw_cnt = len(selected_pages) - col_cnt
        return round(((bw_cnt * rate_bw) + (col_cnt * rate_color)) * copies, 2)
    return round(len(selected_pages) * rate_color * copies, 2)

def generate_id_card_a4(front_img_path, back_img_path, output_pdf_path):
    """Merges Front and Back ID cards onto a single A4 page with enlarged size and cutting borders."""
    A4_W, A4_H = 2480, 3508
    page = Image.new("RGB", (A4_W, A4_H), "white")
    draw = ImageDraw.Draw(page)

    front = Image.open(front_img_path).convert("RGB")
    back = Image.open(back_img_path).convert("RGB")

    target_w = 1550
    max_h_per_card = 1250

    f_w, f_h = front.size
    f_target_h = int(target_w * (f_h / f_w))
    f_target_w = target_w
    if f_target_h > max_h_per_card:
        f_target_w = int(max_h_per_card * (f_w / f_h))
        f_target_h = max_h_per_card
    front_resized = front.resize((f_target_w, f_target_h), Image.Resampling.LANCZOS)

    b_w, b_h = back.size
    b_target_h = int(target_w * (b_h / b_w))
    b_target_w = target_w
    if b_target_h > max_h_per_card:
        b_target_w = int(max_h_per_card * (b_w / b_h))
        b_target_h = max_h_per_card
    back_resized = back.resize((b_target_w, b_target_h), Image.Resampling.LANCZOS)

    gap = 160
    total_content_h = f_target_h + b_target_h + gap
    y_front = max(100, (A4_H - total_content_h) // 2)
    y_back = y_front + f_target_h + gap

    x_front = (A4_W - f_target_w) // 2
    x_back = (A4_W - b_target_w) // 2

    page.paste(front_resized, (x_front, y_front))
    page.paste(back_resized, (x_back, y_back))

    # Border lines for clean cutting
    draw.rectangle([x_front - 2, y_front - 2, x_front + f_target_w + 1, y_front + f_target_h + 1], outline="#94a3b8", width=3)
    draw.rectangle([x_back - 2, y_back - 2, x_back + b_target_w + 1, y_back + b_target_h + 1], outline="#94a3b8", width=3)

    page.save(str(output_pdf_path), "PDF", resolution=300.0)
    return page

def load_doc_as_image(path):
    """Loads PDF (first page) or Image as PIL Image."""
    ext = str(path).split(".")[-1].lower()
    if ext == "pdf":
        doc = fitz.open(str(path))
        pix = doc[0].get_pixmap(dpi=200)
        im = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
        doc.close()
        return im
    else:
        return Image.open(str(path)).convert("RGB")

def process_half_image(im, target_w=2200, target_h=1550):
    """Processes an image or document page so it fits half of an A4 sheet with clean margins."""
    if im.height > im.width * 1.12:
        im = im.rotate(270, expand=True)

    im_w, im_h = im.size
    im_ar = im_w / im_h

    if 1.15 <= im_ar <= 1.80:
        return im.resize((target_w, target_h), Image.Resampling.LANCZOS)

    scale = max(target_w / im_w, target_h / im_h)
    new_w = int(im_w * scale)
    new_h = int(im_h * scale)
    resized = im.resize((new_w, new_h), Image.Resampling.LANCZOS)

    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return resized.crop((left, top, left + target_w, top + target_h))

def generate_2in1_a4(doc1_path, doc2_path, output_pdf_path):
    """Places two documents on a single A4 sheet: Top Half and Bottom Half (2-in-1 Print)."""
    A4_W, A4_H = 2480, 3508
    page = Image.new("RGB", (A4_W, A4_H), "white")
    draw = ImageDraw.Draw(page)

    im1 = load_doc_as_image(doc1_path)
    im2 = load_doc_as_image(doc2_path)

    target_w = 2200
    target_h = 1550

    top_im = process_half_image(im1, target_w, target_h)
    bot_im = process_half_image(im2, target_w, target_h)

    x1 = (A4_W - target_w) // 2
    y1 = (A4_H // 2 - target_h) // 2
    page.paste(top_im, (x1, y1))

    x2 = x1
    y2 = (A4_H // 2) + y1
    page.paste(bot_im, (x2, y2))

    draw.rectangle([x1 - 2, y1 - 2, x1 + target_w + 1, y1 + target_h + 1], outline="#cbd5e1", width=2)
    draw.rectangle([x2 - 2, y2 - 2, x2 + target_w + 1, y2 + target_h + 1], outline="#cbd5e1", width=2)

    for x in range(80, A4_W - 80, 40):
        draw.line([(x, A4_H // 2), (x + 20, A4_H // 2)], fill="#94a3b8", width=3)

    page.save(str(output_pdf_path), "PDF", resolution=300.0)
    return page

def apply_camscanner_filter(input_image_path, output_image_path):
    """CamScanner Magic Filter with OpenCV or PIL fallback."""
    try:
        import cv2
        import numpy as np

        img = cv2.imread(str(input_image_path))
        if img is not None:
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            ksize = max(15, min(img.shape[:2]) // 35)
            if ksize % 2 == 0:
                ksize += 1
            dilated = cv2.dilate(gray, np.ones((ksize, ksize), np.uint8))
            bg_blur = cv2.medianBlur(dilated, ksize)
            diff = 255 - cv2.absdiff(gray, bg_blur)
            norm = cv2.normalize(diff, None, alpha=0, beta=255, norm_type=cv2.NORM_MINMAX, dtype=cv2.CV_8UC1)
            _, thresh = cv2.threshold(norm, 215, 255, cv2.THRESH_TRUNC)
            result = cv2.normalize(thresh, None, alpha=0, beta=255, norm_type=cv2.NORM_MINMAX)
            cv2.imwrite(str(output_image_path), result, [cv2.IMWRITE_JPEG_QUALITY, 95])
            return True
    except Exception:
        pass

    # Pure PIL high-speed fallback
    try:
        im = Image.open(str(input_image_path)).convert("L")
        im = ImageOps.autocontrast(im, cutoff=2)
        enhancer = ImageEnhance.Contrast(im)
        im = enhancer.enhance(1.8)
        im = im.point(lambda p: 255 if p > 210 else (0 if p < 45 else p))
        im.save(str(output_image_path), "JPEG", quality=95)
        return True
    except Exception as ex:
        print("PIL filter error:", ex)
        return False


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def get_system_printers():
    printers = []
    try:
        import win32print
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        for p in win32print.EnumPrinters(flags):
            printers.append(p[2])
    except Exception:
        pass
    if not printers:
        printers = ["Default Printer"]
    return printers

def print_pdf_file(pdf_path, printer_name=None, copies=1):
    """Silently prints a PDF using SumatraPDF."""
    try:
        sumatra_exe = None
        candidates = [
            BASE_DIR / "SumatraPDF.exe",
            Path(sys.executable).parent / "SumatraPDF.exe",
            Path(sys.executable).parent / "_internal" / "SumatraPDF.exe",
            Path(r"C:\Users\ADMIN\AppData\Local\Programs\QuickPrint\resources\server\SumatraPDF.exe"),
            Path(r"D:\QR Code Print\SumatraPDF.exe")
        ]
        for c in candidates:
            if c.exists():
                sumatra_exe = str(c)
                break
                
        if not sumatra_exe:
            sumatra_exe = "SumatraPDF.exe"
            
        cmd = [sumatra_exe, "-silent"]
        if printer_name and printer_name != "Default Printer":
            cmd.extend(["-print-to", printer_name])
        else:
            cmd.append("-print-to-default")
            
        if copies > 1:
            cmd.extend(["-print-settings", f"{copies}x"])
            
        cmd.append(str(pdf_path))
        subprocess.Popen(cmd)
        print(f"[+] SumatraPDF print initiated: {pdf_path} on {printer_name} ({copies} copies)")
        return True
    except Exception as e:
        print("[-] Silent print error:", e)
        return False

# ==================== Shopkeeper Dashboard Routes ====================

@app.route("/dashboard")
def dashboard_view():
    """Shopkeeper administrative dashboard and real-time print queue."""
    cfg = load_config()
    printers = get_system_printers()
    local_ip = get_local_ip()
    port = cfg.get("port", 5000)
    server_url = f"http://{local_ip}:{port}"
    return render_template("dashboard.html", config=cfg, printers=printers, local_ip=local_ip, server_url=server_url)

@app.route("/api/job/<job_id>/print", methods=["POST"])
def api_job_print(job_id):
    """Shopkeeper manual print trigger for a specific job."""
    data = request.get_json(silent=True) or {}
    printer_name = data.get("printer_name")
    
    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
    job = c.fetchone()
    if not job:
        conn.close()
        return jsonify({"success": False, "error": "Job not found"}), 404
        
    pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
    if not pdf_path.exists() and job["pdf_path"] and os.path.exists(job["pdf_path"]):
        pdf_path = Path(job["pdf_path"])
        
    copies = int(job["copies"] or 1)
    if pdf_path.exists():
        print_pdf_file(pdf_path, printer_name, copies)
        
    c.execute("UPDATE jobs SET status = 'printed', printer_used = ? WHERE id = ?", (printer_name or "Default", job_id))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/job/<job_id>/cancel", methods=["POST"])
def api_job_cancel(job_id):
    """Shopkeeper rejects or cancels an order."""
    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE jobs SET status = 'cancelled' WHERE id = ?", (job_id,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/batch/<batch_id>/print", methods=["POST"])
def api_batch_print(batch_id):
    """Shopkeeper approves and prints all documents in a batch order."""
    data = request.get_json(silent=True) or {}
    printer_name = data.get("printer_name")
    
    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM jobs WHERE batch_id = ?", (batch_id,))
    jobs = c.fetchall()
    
    for job in jobs:
        job_id = job["id"]
        pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
        if not pdf_path.exists() and job["pdf_path"] and os.path.exists(job["pdf_path"]):
            pdf_path = Path(job["pdf_path"])
        copies = int(job["copies"] or 1)
        if pdf_path.exists():
            print_pdf_file(pdf_path, printer_name, copies)
        c.execute("UPDATE jobs SET status = 'printed', printer_used = ? WHERE id = ?", (printer_name or "Default", job_id))
        
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/batch/<batch_id>/cancel", methods=["POST"])
def api_batch_cancel(batch_id):
    """Shopkeeper rejects an entire batch order."""
    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE jobs SET status = 'cancelled' WHERE batch_id = ?", (batch_id,))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/open-edge", methods=["POST"])
def api_open_edge():
    """Opens Dashboard in Microsoft Edge."""
    import webbrowser
    cfg = load_config()
    port = cfg.get("port", 5000)
    webbrowser.open(f"http://localhost:{port}/dashboard")
    return jsonify({"success": True})

# ==================== Background Cloud Kiosk Sync ====================

def cloud_kiosk_sync_worker():
    """Background polling thread: fetches pending orders from cloud server and prints on local printer."""
    while True:
        try:
            cfg = load_config()
            cloud_url = cfg.get("cloud_server_url", "https://print.fruitsgenerator.co.in").rstrip("/")
            api_key = cfg.get("cloud_api_key", "").strip()
            sync_enabled = bool(cfg.get("cloud_sync_enabled", True))
            interval = int(cfg.get("cloud_sync_interval", 3))
            
            if sync_enabled and api_key and cloud_url:
                req_url = f"{cloud_url}/api/kiosk/pending_jobs?api_key={api_key}"
                req = urllib.request.Request(req_url, headers={"User-Agent": "QuickPrint-Kiosk-Client/1.0"})
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        if resp.status == 200:
                            data = json.loads(resp.read().decode("utf-8"))
                            pending = data.get("pending_jobs", [])
                            for pjob in pending:
                                p_id = pjob.get("id")
                                dl_url = f"{cloud_url}/api/kiosk/download/{p_id}?api_key={api_key}"
                                local_pdf = UPLOAD_FOLDER / f"{p_id}.pdf"
                                if not local_pdf.exists():
                                    try:
                                        dl_req = urllib.request.Request(dl_url, headers={"User-Agent": "QuickPrint-Kiosk-Client/1.0"})
                                        with urllib.request.urlopen(dl_req, timeout=20) as dl_resp:
                                            with open(local_pdf, "wb") as pf:
                                                pf.write(dl_resp.read())
                                    except Exception as dl_err:
                                        print(f"[-] Error downloading PDF for {p_id}:", dl_err)
                                
                                # Distinguish between Auto-Printed Online Orders vs Counter Cash Orders
                                p_status = pjob.get("status", "")
                                p_utr = str(pjob.get("utr", "") or "")
                                is_online_paid = (p_status in ("paid", "pending_kiosk_sync") or p_utr.startswith("RZP:")) and p_status != "pending_cash"
                                
                                local_status = p_status
                                printer_used = pjob.get("printer_used", "")

                                if is_online_paid and cfg.get("auto_print", True):
                                    # 1. Direct auto-print to printer immediately
                                    ptype = pjob.get("print_type", "bw")
                                    printer = cfg.get("default_color_printer") if ptype in ("color", "mixed") else cfg.get("default_bw_printer")
                                    print_pdf_file(local_pdf, printer, int(pjob.get("copies", 1)))
                                    local_status = "printed"
                                    printer_used = printer or "Default"
                                    
                                    # 2. Acknowledge cloud immediately that it was printed
                                    try:
                                        ack_url = f"{cloud_url}/api/kiosk/ack_job/{p_id}?api_key={api_key}"
                                        ack_req = urllib.request.Request(
                                            ack_url,
                                            data=json.dumps({"status": "printed"}).encode("utf-8"),
                                            headers={"Content-Type": "application/json"}
                                        )
                                        urllib.request.urlopen(ack_req, timeout=5)
                                    except Exception:
                                        pass
                                elif is_online_paid:
                                    local_status = "paid"
                                else:
                                    local_status = "pending_cash"

                                # 3. Save to local DB with final accurate status
                                conn = get_db()
                                c = conn.cursor()
                                c.execute("""
                                    INSERT OR REPLACE INTO jobs (
                                        id, batch_id, customer_name, filename, pdf_path, original_type,
                                        page_count, print_type, copies, page_range, total_price, status,
                                        printer_used, utr, created_at, color_pages
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """, (
                                    pjob.get("id"), pjob.get("batch_id"), pjob.get("customer_name"),
                                    pjob.get("filename"), str(local_pdf), pjob.get("original_type"),
                                    pjob.get("page_count"), pjob.get("print_type"), pjob.get("copies", 1),
                                    pjob.get("page_range", "all"), pjob.get("total_price", 0.0),
                                    local_status, printer_used, pjob.get("utr"),
                                    pjob.get("created_at"), pjob.get("color_pages")
                                ))
                                conn.commit()
                                conn.close()
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(3)

def render_keep_alive_worker():
    """
    Prevents Render Free Tier from spinning down to sleep.
    Pings the public health check every 8 minutes (Render sleeps after 15 minutes of inactivity).
    """
    time.sleep(30)
    while True:
        try:
            url = "https://print.fruitsgenerator.co.in/api/health"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "QuickPrint-24-7-KeepAlive/1.0"}
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                pass
        except Exception:
            pass
        time.sleep(480) # 8 minutes

# quickprint_cloud/app.py is always the cloud server; never run local kiosk polling inside cloud workers.
# Only run Render keep-alive ping if explicitly hosted on Render (RENDER env var set).
if os.environ.get("RENDER"):
    threading.Thread(target=render_keep_alive_worker, daemon=True).start()


# ==================== Customer Routes ====================

@app.route("/")
@app.route("/customer")
@app.route("/s/<shop_slug>")
def customer_page(shop_slug=None):
    if not shop_slug:
        shop_slug = "karnataka-one"
    
    shop = get_shop_by_slug(shop_slug)
    if not shop:
        return render_template("shop_error.html", error_type="not_found", shop_slug=shop_slug), 404
        
    if not shop.get("is_active"):
        return render_template("shop_error.html", error_type="suspended", shop=shop), 403
        
    expiry_str = shop.get("subscription_expiry")
    if expiry_str and expiry_str != "2099-12-31":
        try:
            exp_date = datetime.strptime(expiry_str, "%Y-%m-%d").date()
            if datetime.now().date() > exp_date:
                return render_template("shop_error.html", error_type="expired", shop=shop), 403
        except Exception:
            pass
            
    has_rzp_keys = bool((shop.get("razorpay_key_id") or "").strip() and (shop.get("razorpay_key_secret") or "").strip())
    rzp_enabled = bool(shop.get("razorpay_enabled", 1)) and has_rzp_keys
    
    counter_param = request.args.get("counter")
    if counter_param:
        c_clean = "".join(filter(str.isalnum, str(counter_param)))
        counter_display = f"Counter {c_clean}" if c_clean.isdigit() else f"Counter {c_clean}"
    else:
        counter_display = shop.get("counter_name", "Counter 1")

    cfg = {
        "shop_slug": shop["slug"],
        "shop_name": shop["shop_name"],
        "upi_id": shop.get("upi_id", ""),
        "upi_name": shop.get("upi_name", ""),
        "rate_bw": float(shop.get("rate_bw", 5.0)),
        "rate_color": float(shop.get("rate_color", 10.0)),
        "counter_name": counter_display,
        "razorpay_enabled": rzp_enabled,
        "razorpay_key_id": shop.get("razorpay_key_id", "").strip() if rzp_enabled else "",
        "enable_cash_payment": bool(shop.get("enable_cash_payment", 1))
    }
    return render_template("customer.html", config=cfg)

@app.route("/s/<shop_slug>/qr")
@app.route("/s/<shop_slug>/qr/<int:counter_num>")
def get_shop_qr(shop_slug, counter_num=None):
    shop = get_shop_by_slug(shop_slug)
    if not shop:
        return jsonify({"error": "Shop not found"}), 404
    base_url = request.host_url.rstrip("/")
    if counter_num and counter_num > 1:
        target_url = f"{base_url}/s/{shop['slug']}?counter={counter_num}"
    else:
        target_url = f"{base_url}/s/{shop['slug']}"
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(target_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")

@app.route("/s/<shop_slug>/poster")
@app.route("/s/<shop_slug>/poster/<int:counter_num>")
def view_shop_poster(shop_slug, counter_num=None):
    shop = get_shop_by_slug(shop_slug)
    if not shop:
        return render_template("shop_error.html", error_type="not_found", shop_slug=shop_slug), 404
    base_url = request.host_url.rstrip("/")
    shop_copy = dict(shop)
    if counter_num and counter_num >= 1:
        shop_copy["counter_name"] = f"Counter {counter_num}"
        portal_url = f"{base_url}/s/{shop['slug']}?counter={counter_num}"
    else:
        portal_url = f"{base_url}/s/{shop['slug']}"
    return render_template("counter_poster.html", shop=shop_copy, portal_url=portal_url)

@app.route("/sales-poster")
def view_sales_poster():
    return render_template("sales_poster_kannada.html")

@app.route("/api/config", methods=["GET", "POST"])
def api_get_config():
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        cfg = load_config()
        cfg.update(data)
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=4)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({"success": True, "config": cfg})

    shop_slug = request.args.get("shop_slug")
    shop = get_shop_by_slug(shop_slug) if shop_slug else None
    if not shop:
        cfg = load_config()
        return jsonify(cfg)
        
    has_rzp_keys = bool((shop.get("razorpay_key_id") or "").strip() and (shop.get("razorpay_key_secret") or "").strip())
    rzp_enabled = bool(shop.get("razorpay_enabled", 1)) and has_rzp_keys
    
    return jsonify({
        "shop_slug": shop["slug"],
        "shop_name": shop["shop_name"],
        "upi_id": shop.get("upi_id", ""),
        "upi_name": shop.get("upi_name", ""),
        "rate_bw": float(shop.get("rate_bw", 5.0)),
        "rate_color": float(shop.get("rate_color", 10.0)),
        "counter_name": shop.get("counter_name", "Counter 1"),
        "razorpay_enabled": rzp_enabled,
        "razorpay_key_id": shop.get("razorpay_key_id", "").strip() if rzp_enabled else "",
        "enable_cash_payment": bool(shop.get("enable_cash_payment", 1))
    })

@app.route("/api/qr")
def get_qr():
    url = request.host_url
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")

# --- Tab 1: Normal Multi-Document Upload ---
@app.route("/api/upload", methods=["POST"])
def upload_file():
    file_list = []
    if "files" in request.files:
        file_list = request.files.getlist("files")
    elif "file" in request.files:
        file_list = request.files.getlist("file")
        
    if not file_list or len(file_list) == 0:
        return jsonify({"error": "No file uploaded"}), 400
        
    shop_slug = request.form.get("shop_slug") or request.args.get("shop_slug") or "karnataka-one"
    shop = get_shop_by_slug(shop_slug)
    if shop:
        rate_bw = float(shop.get("rate_bw", 5.0))
        rate_color = float(shop.get("rate_color", 10.0))
    else:
        cfg = load_config()
        rate_bw = float(cfg.get("rate_bw", 5.0))
        rate_color = float(cfg.get("rate_color", 10.0))
    
    conn = get_db()
    c = conn.cursor()
    
    results = []
    for f in file_list:
        if not f or f.filename == "":
            continue
        ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
        if ext not in ALLOWED_EXTENSIONS:
            # Accept all standard images/documents gracefully
            ext = "png" if "image" in str(f.content_type).lower() else "pdf"
            
        job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
        safe_name = secure_filename(f.filename) or f"{job_id}.{ext}"
        
        raw_path = UPLOAD_FOLDER / f"{job_id}_raw.{ext}"
        f.save(str(raw_path))
        
        final_pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
        thumbnail_path = THUMBNAIL_FOLDER / f"{job_id}.png"

        try:
            page_count, is_locked, is_image, bw_count, color_count, color_pages = process_uploaded_document(
                raw_path, final_pdf_path, thumbnail_path, ext
            )
        except Exception as proc_ex:
            print(f"Error processing {safe_name}:", proc_ex)
            continue

        color_pages_str = ",".join(map(str, color_pages)) if color_pages else ""
        initial_status = "locked" if is_locked else "awaiting_payment"

        c.execute("""
            INSERT INTO jobs (id, batch_id, customer_name, filename, pdf_path, original_type, page_count, print_type, copies, page_range, total_price, status, printer_used, utr, created_at, color_pages, shop_slug)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            job_id,
            None,
            "Customer",
            safe_name,
            str(final_pdf_path),
            ext,
            page_count,
            "bw",
            1,
            "all",
            round(page_count * rate_bw, 2),
            initial_status,
            "",
            "",
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            color_pages_str,
            shop_slug
        ))
        
        results.append({
            "job_id": job_id,
            "filename": safe_name,
            "original_type": ext,
            "page_count": page_count,
            "is_locked": is_locked,
            "is_image": is_image,
            "bw_count": bw_count,
            "color_count": color_count,
            "color_pages": color_pages,
            "rate_bw": rate_bw,
            "rate_color": rate_color,
            "thumbnail_url": f"/thumbnails/{job_id}.png" if not is_locked else "/static/locked_pdf.png",
            "raw_url": f"/uploads/{job_id}_raw.{ext}" if is_image else "",
            "pdf_url": f"/uploads/{job_id}.pdf"
        })
        
    conn.commit()
    conn.close()
    
    if not results:
        return jsonify({"error": "No valid files could be processed."}), 400
        
    resp = {
        "success": True,
        "job_id": results[0]["job_id"],
        "filename": results[0]["filename"],
        "page_count": results[0]["page_count"],
        "is_locked": results[0].get("is_locked", False),
        "is_image": results[0].get("is_image", False),
        "bw_count": results[0].get("bw_count", 1),
        "color_count": results[0].get("color_count", 0),
        "color_pages": results[0].get("color_pages", []),
        "rate_bw": rate_bw,
        "rate_color": rate_color,
        "thumbnail_url": results[0]["thumbnail_url"],
        "raw_url": results[0]["raw_url"],
        "pdf_url": results[0]["pdf_url"],
        "files": results
    }
    return jsonify(resp)

# --- Tab 2: ID Card Upload (Front & Back Enlarged) ---
@app.route("/api/upload_id_card", methods=["POST"])
def upload_id_card():
    if "front" not in request.files or "back" not in request.files:
        return jsonify({"error": "Both Front and Back photos are required"}), 400
        
    front_file = request.files["front"]
    back_file = request.files["back"]
    
    if front_file.filename == "" or back_file.filename == "":
        return jsonify({"error": "Please select both Front and Back photos"}), 400
        
    job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
    front_path = UPLOAD_FOLDER / f"{job_id}_front.png"
    back_path = UPLOAD_FOLDER / f"{job_id}_back.png"
    
    front_file.save(str(front_path))
    back_file.save(str(back_path))
    
    final_pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
    thumbnail_path = THUMBNAIL_FOLDER / f"{job_id}.png"
    
    try:
        a4_im = generate_id_card_a4(front_path, back_path, final_pdf_path)
        thumb = a4_im.copy()
        thumb.thumbnail((400, 600))
        thumb.save(str(thumbnail_path), "PNG")
    except Exception as e:
        return jsonify({"error": f"Failed to generate ID card layout: {str(e)}"}), 500

    shop_slug = request.form.get("shop_slug") or request.args.get("shop_slug") or "karnataka-one"
    shop = get_shop_by_slug(shop_slug)
    if shop:
        rate_bw = float(shop.get("rate_bw", 5.0))
        rate_color = float(shop.get("rate_color", 10.0))
    else:
        cfg = load_config()
        rate_bw = float(cfg.get("rate_bw", 5.0))
        rate_color = float(cfg.get("rate_color", 10.0))

    conn = get_db()
    c = conn.cursor()
    c.execute("""
        INSERT INTO jobs (id, batch_id, customer_name, filename, pdf_path, original_type, page_count, print_type, copies, page_range, total_price, status, printer_used, utr, created_at, color_pages, shop_slug)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        job_id,
        None,
        "Customer",
        "ID Card (Front & Back)",
        str(final_pdf_path),
        "id_card",
        1,
        "bw",
        1,
        "all",
        rate_bw,
        "awaiting_payment",
        "",
        "",
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "",
        shop_slug
    ))
    conn.commit()
    conn.close()

    return jsonify({
        "success": True,
        "job_id": job_id,
        "filename": "ID Card (Front & Back)",
        "page_count": 1,
        "rate_bw": rate_bw,
        "rate_color": rate_color,
        "thumbnail_url": f"/thumbnails/{job_id}.png"
    })

# --- Tab 3: 2-in-1 Upload (Top & Bottom Half) ---
@app.route("/api/upload_2in1", methods=["POST"])
def upload_2in1():
    if "doc1" not in request.files or "doc2" not in request.files:
        return jsonify({"error": "Both Top and Bottom documents are required"}), 400
        
    f1 = request.files["doc1"]
    f2 = request.files["doc2"]
    
    if f1.filename == "" or f2.filename == "":
        return jsonify({"error": "Please select both documents"}), 400
        
    job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
    ext1 = f1.filename.split(".")[-1].lower() if "." in f1.filename else "png"
    ext2 = f2.filename.split(".")[-1].lower() if "." in f2.filename else "png"
    
    p1 = UPLOAD_FOLDER / f"{job_id}_doc1.{ext1}"
    p2 = UPLOAD_FOLDER / f"{job_id}_doc2.{ext2}"
    
    f1.save(str(p1))
    f2.save(str(p2))
    
    final_pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
    thumbnail_path = THUMBNAIL_FOLDER / f"{job_id}.png"
    
    try:
        a4_im = generate_2in1_a4(p1, p2, final_pdf_path)
        thumb = a4_im.copy()
        thumb.thumbnail((400, 600))
        thumb.save(str(thumbnail_path), "PNG")
    except Exception as e:
        return jsonify({"error": f"Failed to generate 2-in-1 layout: {str(e)}"}), 500

    shop_slug = request.form.get("shop_slug") or request.args.get("shop_slug") or "karnataka-one"
    shop = get_shop_by_slug(shop_slug)
    if shop:
        rate_bw = float(shop.get("rate_bw", 5.0))
        rate_color = float(shop.get("rate_color", 10.0))
    else:
        cfg = load_config()
        rate_bw = float(cfg.get("rate_bw", 5.0))
        rate_color = float(cfg.get("rate_color", 10.0))

    conn = get_db()
    c = conn.cursor()
    c.execute("""
        INSERT INTO jobs (id, batch_id, customer_name, filename, pdf_path, original_type, page_count, print_type, copies, page_range, total_price, status, printer_used, utr, created_at, color_pages, shop_slug)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        job_id,
        None,
        "Customer",
        "2-in-1 Print",
        str(final_pdf_path),
        "2in1",
        1,
        "bw",
        1,
        "all",
        rate_bw,
        "awaiting_payment",
        "",
        "",
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "",
        shop_slug
    ))
    conn.commit()
    conn.close()

    return jsonify({
        "success": True,
        "job_id": job_id,
        "filename": "2-in-1 Print",
        "page_count": 1,
        "rate_bw": rate_bw,
        "rate_color": rate_color,
        "thumbnail_url": f"/thumbnails/{job_id}.png"
    })

# --- PDF Page Rendering for Mobile Cropping ---
@app.route("/api/render_pdf_page", methods=["POST"])
def render_pdf_page():
    job_id = request.form.get("job_id", "").strip()
    page_num = int(request.form.get("page", 0))
    doc = None
    if job_id:
        pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
        if not pdf_path.exists():
            return jsonify({"error": "Document not found"}), 404
        doc = fitz.open(str(pdf_path))
    elif "file" in request.files:
        file = request.files["file"]
        doc = fitz.open(stream=file.read(), filetype="pdf")
    else:
        return jsonify({"error": "No file or job_id provided"}), 400
    
    try:
        total_pages = len(doc)
        if total_pages == 0:
            doc.close()
            return jsonify({"error": "Empty PDF"}), 400
        page_idx = min(page_num, total_pages - 1)
        pix = doc[page_idx].get_pixmap(dpi=200)
        png_bytes = pix.tobytes("png")
        data_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        doc.close()
        return jsonify({
            "success": True,
            "data_url": data_uri,
            "total_pages": total_pages
        })
    except Exception as e:
        if doc:
            try:
                doc.close()
            except Exception:
                pass
        return jsonify({"error": f"Failed to render PDF: {str(e)}"}), 500

# --- CamScanner Magic Filter ---
@app.route("/api/image/magic_filter", methods=["POST"])
def api_magic_filter():
    data = request.json or {}
    job_id = data.get("job_id", "").strip()
    apply_filter = bool(data.get("apply", True))

    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT original_type FROM jobs WHERE id = ?", (job_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        return jsonify({"success": False, "error": "Job not found"}), 404

    orig_ext = row[0]
    raw_path = UPLOAD_FOLDER / f"{job_id}_raw.{orig_ext}"
    final_pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
    thumbnail_path = THUMBNAIL_FOLDER / f"{job_id}.png"

    if not raw_path.exists():
        return jsonify({"success": False, "error": "Original file not found"}), 404

    try:
        if apply_filter:
            filtered_img_path = UPLOAD_FOLDER / f"{job_id}_filtered.jpg"
            success = apply_camscanner_filter(raw_path, filtered_img_path)
            if not success:
                return jsonify({"success": False, "error": "Filter failed"}), 500
            
            im = Image.open(filtered_img_path).convert("RGB")
            thumb_im = im.copy()
            thumb_im.thumbnail((800, 800))
            thumb_im.save(str(thumbnail_path), "PNG")
            im.save(str(final_pdf_path), "PDF", resolution=300.0, quality=100)
            is_filtered = 1
        else:
            im = Image.open(raw_path).convert("RGB")
            thumb_im = im.copy()
            thumb_im.thumbnail((800, 800))
            thumb_im.save(str(thumbnail_path), "PNG")
            im.save(str(final_pdf_path), "PDF", resolution=300.0, quality=100)
            is_filtered = 0

        conn = get_db()
        c = conn.cursor()
        c.execute("UPDATE jobs SET is_magic_filtered = ? WHERE id = ?", (is_filtered, job_id))
        conn.commit()
        conn.close()

        return jsonify({
            "success": True,
            "job_id": job_id,
            "is_magic_filtered": is_filtered == 1,
            "thumbnail_url": f"/thumbnails/{job_id}.png?t={int(time.time())}"
        })
    except Exception as ex:
        return jsonify({"success": False, "error": str(ex)}), 500

# --- Image Cropping & 8-Point Perspective Warp ---
@app.route("/api/image/crop", methods=["POST"])
def api_crop_image():
    job_id = request.form.get("job_id", "").strip()
    if not job_id:
        return jsonify({"success": False, "error": "No job_id provided"}), 400

    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT original_type FROM jobs WHERE id = ?", (job_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        return jsonify({"success": False, "error": "Job not found"}), 404

    orig_ext = row[0]
    raw_path = UPLOAD_FOLDER / f"{job_id}_raw.{orig_ext}"
    final_pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
    thumbnail_path = THUMBNAIL_FOLDER / f"{job_id}.png"

    try:
        pts_json = request.form.get("points")
        im = None

        if pts_json:
            pts = json.loads(pts_json) # 4 normalized points: TL, TR, BR, BL
            raw_im = None
            if orig_ext.lower() == "pdf" and final_pdf_path.exists():
                doc = fitz.open(str(final_pdf_path))
                if len(doc) > 0:
                    pix = doc[0].get_pixmap(dpi=200)
                    raw_im = Image.open(io.BytesIO(pix.tobytes("png")))
                doc.close()
            elif raw_path.exists():
                raw_im = Image.open(str(raw_path))

            if raw_im:
                if raw_im.mode != "RGB":
                    raw_im = raw_im.convert("RGB")
                iw, ih = raw_im.size
                src_pts = [(p["x"] * iw, p["y"] * ih) for p in pts]
                
                w_top = ((src_pts[1][0] - src_pts[0][0])**2 + (src_pts[1][1] - src_pts[0][1])**2)**0.5
                w_bot = ((src_pts[2][0] - src_pts[3][0])**2 + (src_pts[2][1] - src_pts[3][1])**2)**0.5
                h_left = ((src_pts[3][0] - src_pts[0][0])**2 + (src_pts[3][1] - src_pts[0][1])**2)**0.5
                h_right = ((src_pts[2][0] - src_pts[1][0])**2 + (src_pts[2][1] - src_pts[1][1])**2)**0.5
                
                out_w = max(100, int(max(w_top, w_bot)))
                out_h = max(100, int(max(h_left, h_right)))
                dst_pts = [(0, 0), (out_w, 0), (out_w, out_h), (0, out_h)]
                
                coeffs = find_perspective_coeffs(dst_pts, src_pts)
                if coeffs:
                    im = raw_im.transform((out_w, out_h), Image.PERSPECTIVE, coeffs, Image.BICUBIC)
                else:
                    im = raw_im
                
                # Apply Document Enhancement & Shadow Removal
                preset = request.form.get("preset", "original")
                try:
                    bri = float(request.form.get("brightness", 1.0))
                    con = float(request.form.get("contrast", 1.0))
                    sha = float(request.form.get("sharpness", 1.0))
                except Exception:
                    bri, con, sha = 1.0, 1.0, 1.0
                im = enhance_image(im, preset=preset, brightness=bri, contrast=con, sharpness=sha)

        if im is None and "image" in request.files:
            cropped_file = request.files["image"]
            im = Image.open(cropped_file.stream)

        if im is None:
            return jsonify({"success": False, "error": "No image or perspective points provided"}), 400

        thumb_im = im.copy()
        thumb_im.thumbnail((800, 800))
        thumb_im.save(str(thumbnail_path), "PNG")

        save_im = im.copy()
        raw_ext = "png" if orig_ext.lower() == "pdf" else orig_ext
        effective_raw_path = UPLOAD_FOLDER / f"{job_id}_raw.{raw_ext}"
        if raw_ext.lower() in ("jpg", "jpeg") and save_im.mode in ("RGBA", "P"):
            save_im = save_im.convert("RGB")
        save_im.save(str(effective_raw_path))

        pdf_im = im.copy()
        if pdf_im.mode != "RGB":
            pdf_im = pdf_im.convert("RGB")
        pdf_im.save(str(final_pdf_path), "PDF", resolution=300.0, quality=100)

        ts = int(time.time())
        return jsonify({
            "success": True,
            "job_id": job_id,
            "thumbnail_url": f"/thumbnails/{job_id}.png?t={ts}",
            "raw_url": f"/uploads/{job_id}_raw.{raw_ext}?t={ts}"
        })
    except Exception as ex:
        print("[-] Perspective Crop Error:", ex)
        return jsonify({"success": False, "error": str(ex)}), 500

# --- Standalone High-Precision Perspective Cropper (for ID Card & 2-in-1) ---
@app.route("/api/image/perspective_crop", methods=["POST"])
def api_perspective_crop():
    pts_json = request.form.get("points")
    if not pts_json:
        return jsonify({"success": False, "error": "No points provided"}), 400

    try:
        pts = json.loads(pts_json) # 4 points: TL, TR, BR, BL in [0..1]
    except Exception as ex:
        return jsonify({"success": False, "error": f"Invalid points: {str(ex)}"}), 400

    raw_im = None
    job_id = request.form.get("job_id", "").strip()
    if job_id:
        for ext in ["png", "jpg", "jpeg", "webp"]:
            p = UPLOAD_FOLDER / f"{job_id}_raw.{ext}"
            if p.exists():
                raw_im = Image.open(str(p))
                break
        if not raw_im:
            pdf_p = UPLOAD_FOLDER / f"{job_id}.pdf"
            if pdf_p.exists():
                doc = fitz.open(str(pdf_p))
                if len(doc) > 0:
                    pix = doc[0].get_pixmap(dpi=200)
                    raw_im = Image.open(io.BytesIO(pix.tobytes("png")))
                doc.close()
    elif "file" in request.files:
        file = request.files["file"]
        ext = file.filename.split(".")[-1].lower() if "." in file.filename else ""
        if ext == "pdf":
            doc = fitz.open(stream=file.read(), filetype="pdf")
            if len(doc) > 0:
                pix = doc[0].get_pixmap(dpi=200)
                raw_im = Image.open(io.BytesIO(pix.tobytes("png")))
            doc.close()
        else:
            raw_im = Image.open(file.stream)
    elif "image_data" in request.form:
        data_str = request.form["image_data"]
        if "," in data_str:
            data_str = data_str.split(",", 1)[1]
        raw_im = Image.open(io.BytesIO(base64.b64decode(data_str)))

    if not raw_im:
        return jsonify({"success": False, "error": "No source image available"}), 400

    if raw_im.mode != "RGB":
        raw_im = raw_im.convert("RGB")

    iw, ih = raw_im.size
    src_pts = [(p["x"] * iw, p["y"] * ih) for p in pts]

    target_type = request.form.get("target_type", "")
    if target_type.startswith("id_"):
        out_w, out_h = 1550, 980
    elif target_type.startswith("2in1_"):
        out_w, out_h = 2200, 1550
    else:
        w_top = ((src_pts[1][0] - src_pts[0][0])**2 + (src_pts[1][1] - src_pts[0][1])**2)**0.5
        w_bot = ((src_pts[2][0] - src_pts[3][0])**2 + (src_pts[2][1] - src_pts[3][1])**2)**0.5
        h_left = ((src_pts[3][0] - src_pts[0][0])**2 + (src_pts[3][1] - src_pts[0][1])**2)**0.5
        h_right = ((src_pts[2][0] - src_pts[1][0])**2 + (src_pts[2][1] - src_pts[1][1])**2)**0.5
        out_w = max(100, int(max(w_top, w_bot)))
        out_h = max(100, int(max(h_left, h_right)))

    dst_pts = [(0, 0), (out_w, 0), (out_w, out_h), (0, out_h)]
    coeffs = find_perspective_coeffs(dst_pts, src_pts)

    if coeffs:
        cropped_im = raw_im.transform((out_w, out_h), Image.PERSPECTIVE, coeffs, Image.BICUBIC)
    else:
        cropped_im = raw_im

    preset = request.form.get("preset", "original")
    try:
        bri = float(request.form.get("brightness", 1.0))
        con = float(request.form.get("contrast", 1.0))
        sha = float(request.form.get("sharpness", 1.0))
    except Exception:
        bri, con, sha = 1.0, 1.0, 1.0
    cropped_im = enhance_image(cropped_im, preset=preset, brightness=bri, contrast=con, sharpness=sha)

    buf = io.BytesIO()
    cropped_im.save(buf, format="PNG")
    buf.seek(0)
    b64_out = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    return jsonify({
        "success": True,
        "data_url": b64_out,
        "width": out_w,
        "height": out_h
    })

# --- Password-Protected PDF Unlock ---
@app.route("/api/pdf/unlock", methods=["POST"])
def api_unlock_pdf():
    data = request.json or {}
    job_id = data.get("job_id", "").strip()
    password = data.get("password", "").strip()
    if not job_id or not password:
        return jsonify({"success": False, "error": "Job ID and Password are required"}), 400

    pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
    thumbnail_path = THUMBNAIL_FOLDER / f"{job_id}.png"
    if not pdf_path.exists():
        return jsonify({"success": False, "error": "Document not found"}), 404

    try:
        doc = fitz.open(str(pdf_path))
        if not (doc.needs_pass or doc.is_encrypted):
            page_count = len(doc)
            doc.close()
            return jsonify({"success": True, "message": "Already unlocked", "page_count": page_count})

        auth_res = doc.authenticate(password)
        if auth_res <= 0:
            doc.close()
            return jsonify({"success": False, "error": "Incorrect password! Please try again. (Aadhaar example: First 4 uppercase letters of name + Birth year, e.g. AMER1992)"})

        unlocked_tmp = UPLOAD_FOLDER / f"{job_id}_unlocked.pdf"
        doc.save(str(unlocked_tmp))
        page_count = len(doc)
        if page_count > 0:
            pix = doc[0].get_pixmap(dpi=130)
            pix.save(str(thumbnail_path))
        doc.close()

        shutil.move(str(unlocked_tmp), str(pdf_path))
        _, bw_count, color_count, color_pages = analyze_pdf_color(pdf_path)
        color_pages_str = ",".join(map(str, color_pages)) if color_pages else ""

        cfg = load_config()
        rate_bw = float(cfg.get("rate_bw", 5.0))
        total_price = round(page_count * rate_bw, 2)

        conn = get_db()
        c = conn.cursor()
        c.execute("""
            UPDATE jobs
            SET page_count = ?, status = 'awaiting_payment', total_price = ?, color_pages = ?
            WHERE id = ?
        """, (page_count, total_price, color_pages_str, job_id))
        conn.commit()
        conn.close()

        return jsonify({
            "success": True,
            "job_id": job_id,
            "page_count": page_count,
            "bw_count": bw_count,
            "color_count": color_count,
            "color_pages": color_pages,
            "total_price": total_price,
            "thumbnail_url": f"/thumbnails/{job_id}.png?t={int(time.time())}"
        })
    except Exception as ex:
        return jsonify({"success": False, "error": f"Unlock error: {str(ex)}"}), 500

# --- Jobs list for status polling ---
@app.route("/api/jobs", methods=["GET"])
def api_get_jobs():
    shop_slug = request.args.get("shop_slug")
    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    if shop_slug:
        c.execute("""
            SELECT id, batch_id, customer_name, filename, original_type, page_count, print_type, copies, page_range, total_price, status, utr, created_at, color_pages, printer_used
            FROM jobs
            WHERE shop_slug = ?
            ORDER BY created_at DESC LIMIT 100
        """, (shop_slug,))
    else:
        c.execute("""
            SELECT id, batch_id, customer_name, filename, original_type, page_count, print_type, copies, page_range, total_price, status, utr, created_at, color_pages, printer_used
            FROM jobs
            ORDER BY created_at DESC LIMIT 100
        """)
    rows = [dict(r) for r in c.fetchall()]
    conn.close()
    return jsonify({"jobs": rows})

# ==================== Order Submission ====================

@app.route("/api/order/submit", methods=["POST"])
def submit_order():
    data = request.json or {}
    job_id = data.get("job_id")
    customer_name = data.get("customer_name", "Customer").strip() or "Customer"
    print_type = data.get("print_type", "bw")
    copies = int(data.get("copies", 1))
    page_range = data.get("page_range", "all").strip() or "all"
    utr = data.get("utr", "").strip()
    shop_slug = data.get("shop_slug") or "karnataka-one"
    
    shop = get_shop_by_slug(shop_slug)
    if shop:
        rate_bw = float(shop.get("rate_bw", 5.0))
        rate_color = float(shop.get("rate_color", 10.0))
    else:
        cfg = load_config()
        rate_bw = float(cfg.get("rate_bw", 5.0))
        rate_color = float(cfg.get("rate_color", 10.0))
    
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT page_count, pdf_path, color_pages FROM jobs WHERE id = ?", (job_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "Job not found"}), 404
        
    page_count, pdf_path, cp_str = row
    selected_pages = parse_page_selection(page_range, page_count)
    total_price = compute_print_cost(print_type, selected_pages, cp_str, rate_bw, rate_color, copies)
    
    payment_mode = data.get("payment_mode", "upi")
    if payment_mode == "cash" or utr == "CASH AT COUNTER":
        order_status = "pending_cash"
        utr = "CASH AT COUNTER"
    else:
        order_status = "pending_kiosk_sync"
    
    # Update job with customer details and appropriate status
    c.execute("""
        UPDATE jobs
        SET customer_name = ?, print_type = ?, copies = ?, page_range = ?, total_price = ?, status = ?, utr = ?, shop_slug = ?
        WHERE id = ?
    """, (customer_name, print_type, copies, page_range, total_price, order_status, utr, shop_slug, job_id))
    conn.commit()
    conn.close()

    if print_type == "bw" and pdf_path:
        make_pdf_grayscale(pdf_path)
    
    tracking_id = f"QP-{job_id.replace('JOB-', '')}"
    return jsonify({
        "success": True,
        "job_id": job_id,
        "tracking_id": tracking_id,
        "total_price": total_price,
        "status": order_status
    })

@app.route("/api/order/submit_batch", methods=["POST"])
def submit_batch_order():
    data = request.json or {}
    items = data.get("items", [])
    customer_name = data.get("customer_name", "Customer").strip() or "Customer"
    print_type = data.get("print_type", "bw")
    copies = int(data.get("copies", 1))
    utr = data.get("utr", "").strip()
    shop_slug = data.get("shop_slug") or "karnataka-one"
    
    shop = get_shop_by_slug(shop_slug)
    if shop:
        rate_bw = float(shop.get("rate_bw", 5.0))
        rate_color = float(shop.get("rate_color", 10.0))
    else:
        cfg = load_config()
        rate_bw = float(cfg.get("rate_bw", 5.0))
        rate_color = float(cfg.get("rate_color", 10.0))
    
    payment_mode = data.get("payment_mode", "upi")
    if payment_mode == "cash" or utr == "CASH AT COUNTER":
        batch_status = "pending_cash"
        utr = "CASH AT COUNTER"
    else:
        batch_status = "pending_kiosk_sync"

    batch_id = f"BATCH-{uuid.uuid4().hex[:6].upper()}"
    conn = get_db()
    c = conn.cursor()
    
    total_price = 0.0
    for item in items:
        job_id = item.get("job_id")
        page_range = item.get("page_range", "all")
        c.execute("SELECT page_count, pdf_path, color_pages FROM jobs WHERE id = ?", (job_id,))
        row = c.fetchone()
        if not row:
            continue
        p_cnt, item_pdf_path, cp_str = row
        sel_pages = parse_page_selection(page_range, p_cnt)
        item_cost = compute_print_cost(print_type, sel_pages, cp_str, rate_bw, rate_color, copies)
        total_price += item_cost
        
        c.execute("""
            UPDATE jobs
            SET batch_id = ?, customer_name = ?, print_type = ?, copies = ?, page_range = ?, total_price = ?, status = ?, utr = ?, shop_slug = ?
            WHERE id = ?
        """, (batch_id, customer_name, print_type, copies, page_range, item_cost, batch_status, utr, shop_slug, job_id))

        if print_type == "bw" and item_pdf_path:
            make_pdf_grayscale(item_pdf_path)
        
    conn.commit()
    conn.close()
    tracking_id = f"QP-{batch_id.replace('BATCH-', '')}"
    return jsonify({
        "success": True,
        "batch_id": batch_id,
        "tracking_id": tracking_id,
        "total_price": round(total_price, 2),
        "status": batch_status
    })

# ==================== Razorpay Routes ====================

@app.route("/api/razorpay/create_order", methods=["POST"])
def api_razorpay_create_order():
    data = request.json or {}
    amount_inr = float(data.get("amount", 0.0))
    job_id = data.get("job_id", "")
    customer_name = data.get("customer_name", "Customer").strip()
    shop_slug = data.get("shop_slug") or "karnataka-one"
    
    if amount_inr <= 0:
        return jsonify({"error": "Invalid payment amount"}), 400
        
    shop = get_shop_by_slug(shop_slug)
    if not shop:
        return jsonify({"error": "Shop not found"}), 404
        
    key_id = (shop.get("razorpay_key_id") or "").strip()
    key_secret = (shop.get("razorpay_key_secret") or "").strip()
    
    if not key_id or not key_secret:
        return jsonify({"error": "Online payment is not configured for this shop. Please choose Pay Cash at Counter."}), 400
        
    shop_title = shop.get("shop_name", "QuickPrint Kiosk")
    
    amount_paise = int(round(amount_inr * 100))
    receipt_id = f"rcpt_{job_id[:14]}" if job_id else f"rcpt_{uuid.uuid4().hex[:10]}"
    
    payload = {
        "amount": amount_paise,
        "currency": "INR",
        "receipt": receipt_id,
        "notes": {
            "shop_slug": shop_slug,
            "job_id": job_id,
            "customer_name": customer_name,
            "shop": shop_title
        }
    }
    
    auth_str = base64.b64encode(f"{key_id}:{key_secret}".encode("utf-8")).decode("utf-8")
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Basic {auth_str}"
        },
        method="POST"
    )
    
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
            return jsonify({
                "success": True,
                "order_id": resp_data.get("id"),
                "amount": amount_paise,
                "currency": "INR",
                "key_id": key_id,
                "shop_name": shop_title
            })
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8")
        print("[-] Razorpay Create Order HTTPError:", err_msg)
        return jsonify({"error": f"Razorpay API Error: {err_msg}"}), 500
    except Exception as ex:
        print("[-] Razorpay Create Order Exception:", ex)
        return jsonify({"error": str(ex)}), 500

@app.route("/api/razorpay/verify_payment", methods=["POST"])
def api_razorpay_verify_payment():
    data = request.json or {}
    order_id = data.get("razorpay_order_id", "").strip()
    payment_id = data.get("razorpay_payment_id", "").strip()
    signature = data.get("razorpay_signature", "").strip()
    order_type = data.get("order_type", "single")
    customer_name = data.get("customer_name", "Customer").strip() or "Customer"
    print_type = data.get("print_type", "bw")
    copies = int(data.get("copies", 1))
    shop_slug = data.get("shop_slug") or "karnataka-one"
    
    if not order_id or not payment_id or not signature:
        return jsonify({"error": "Missing Razorpay verification parameters"}), 400
        
    shop = get_shop_by_slug(shop_slug)
    if not shop:
        return jsonify({"error": "Shop not found"}), 404
        
    key_secret = (shop.get("razorpay_key_secret") or "").strip()
    if not key_secret:
        return jsonify({"error": "Online payment credentials not configured for this shop"}), 400
        
    rate_bw = float(shop.get("rate_bw", 5.0))
    rate_color = float(shop.get("rate_color", 10.0))
    
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    expected = hmac.new(key_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return jsonify({"error": "Invalid signature verification failed"}), 400
        
    utr_string = f"RZP:{payment_id}"
    
    conn = get_db()
    c = conn.cursor()
    
    total_cost = 0.0
    batch_id = None
    target_job_id = None
    if order_type == "batch":
        items = data.get("items", [])
        batch_id = f"BATCH-{uuid.uuid4().hex[:6].upper()}"
        for it in items:
            job_id = it.get("job_id")
            page_range = str(it.get("page_range", "all")).strip() or "all"
            c.execute("SELECT page_count, pdf_path, color_pages FROM jobs WHERE id = ?", (job_id,))
            row = c.fetchone()
            if not row:
                continue
            orig_p_cnt, pdf_path, cp_str = row
            sel_pages = parse_page_selection(page_range, orig_p_cnt)
            cost = compute_print_cost(print_type, sel_pages, cp_str, rate_bw, rate_color, copies)
            total_cost += cost
            c.execute("""
                UPDATE jobs
                SET batch_id = ?, customer_name = ?, print_type = ?, copies = ?, page_range = ?, total_price = ?, status = 'paid', utr = ?, shop_slug = ?
                WHERE id = ?
            """, (batch_id, customer_name, print_type, copies, page_range, cost, utr_string, shop_slug, job_id))
            if print_type == "bw" and pdf_path:
                make_pdf_grayscale(pdf_path)
    else:
        target_job_id = data.get("job_id")
        page_range = str(data.get("page_range", "all")).strip() or "all"
        c.execute("SELECT page_count, pdf_path, color_pages FROM jobs WHERE id = ?", (target_job_id,))
        row = c.fetchone()
        if row:
            orig_p_cnt, pdf_path, cp_str = row
            sel_pages = parse_page_selection(page_range, orig_p_cnt)
            cost = compute_print_cost(print_type, sel_pages, cp_str, rate_bw, rate_color, copies)
            total_cost = cost
            c.execute("""
                UPDATE jobs
                SET customer_name = ?, print_type = ?, copies = ?, page_range = ?, total_price = ?, status = 'paid', utr = ?, shop_slug = ?
                WHERE id = ?
            """, (customer_name, print_type, copies, page_range, cost, utr_string, shop_slug, target_job_id))
            if print_type == "bw" and pdf_path:
                make_pdf_grayscale(pdf_path)
            
    conn.commit()
    conn.close()
    
    tracking_id = f"QP-{batch_id.replace('BATCH-', '')}" if order_type == "batch" else f"QP-{target_job_id.replace('JOB-', '')}"
    return jsonify({
        "success": True,
        "payment_id": payment_id,
        "batch_id": batch_id,
        "job_id": target_job_id,
        "tracking_id": tracking_id,
        "total_price": round(total_cost, 2),
        "status": "paid",
        "message": "Payment verified! Your order is queued and will print at the counter."
    })

# ==================== Live Order Tracking API ====================

@app.route("/api/order/track/<path:query_id>", methods=["GET"])
def api_track_order(query_id):
    query_id = query_id.strip()
    clean_id = query_id.upper()
    if clean_id.startswith("QP-"):
        clean_suffix = clean_id[3:]
    elif clean_id.startswith("JOB-"):
        clean_suffix = clean_id[4:]
    elif clean_id.startswith("BATCH-"):
        clean_suffix = clean_id[6:]
    else:
        clean_suffix = clean_id

    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("""
        SELECT id, batch_id, customer_name, filename, original_type, page_count, print_type, copies, page_range, total_price, status, utr, created_at, shop_slug
        FROM jobs
        WHERE id = ? 
           OR id LIKE ?
           OR batch_id = ?
           OR batch_id LIKE ?
           OR utr = ?
           OR utr LIKE ?
        ORDER BY created_at DESC LIMIT 1
    """, (
        query_id, f"%{clean_suffix}%",
        query_id, f"%{clean_suffix}%",
        query_id, f"%{clean_suffix}%"
    ))
    row = c.fetchone()
    conn.close()
    
    if not row:
        return jsonify({"found": False, "error": "Order not found. Please verify your Tracking ID."}), 404
        
    data = dict(row)
    tracking_id = f"QP-{data['batch_id'].replace('BATCH-', '')}" if data.get('batch_id') else f"QP-{data['id'].replace('JOB-', '')}"
    data["tracking_id"] = tracking_id
    data["found"] = True
    return jsonify(data)

# ==================== Super Admin SaaS Routes ====================

@app.route("/super-admin")
def super_admin_page():
    is_auth = bool(session.get("super_admin_auth"))
    return render_template("super_admin.html", is_authenticated=is_auth)

@app.route("/api/super/login", methods=["POST"])
def api_super_login():
    data = request.get_json(silent=True) or {}
    pwd = (data.get("password") or "").strip()
    if pwd == SUPER_ADMIN_PASSWORD:
        session["super_admin_auth"] = True
        return jsonify({"success": True})
    return jsonify({"success": False, "error": "Invalid Master Password"}), 401

@app.route("/api/super/logout", methods=["POST"])
def api_super_logout():
    session.pop("super_admin_auth", None)
    return jsonify({"success": True})

def require_super_admin(f):
    def wrapper(*args, **kwargs):
        if not session.get("super_admin_auth"):
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    wrapper.__name__ = f.__name__
    return wrapper

@app.route("/api/super/shops", methods=["GET"])
@require_super_admin
def api_super_get_shops():
    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM shops ORDER BY id ASC")
    shops = [dict(r) for r in c.fetchall()]
    
    today = datetime.now().date()
    for s in shops:
        slug = s["slug"]
        c.execute("SELECT COUNT(*), COALESCE(SUM(total_price), 0) FROM jobs WHERE shop_slug = ?", (slug,))
        row = c.fetchone()
        db_jobs = row[0] if row else 0
        db_rev = round(row[1], 2) if row else 0.0
        s["total_jobs"] = max(db_jobs, int(s.get("lifetime_jobs") or 0))
        s["total_revenue"] = max(db_rev, float(s.get("lifetime_revenue") or 0.0))
        
        exp_str = s.get("subscription_expiry")
        if exp_str and exp_str != "2099-12-31":
            try:
                exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
                days_left = (exp_date - today).days
                s["days_remaining"] = days_left
                s["is_expired"] = bool(days_left < 0)
            except Exception:
                s["days_remaining"] = 9999
                s["is_expired"] = False
        else:
            s["days_remaining"] = 99999
            s["is_expired"] = False

        # Query bound devices count
        try:
            c.execute("SELECT COUNT(*) FROM kiosk_devices WHERE shop_slug = ?", (slug,))
            dev_row = c.fetchone()
            s["devices_count"] = dev_row[0] if dev_row else 0
        except Exception:
            s["devices_count"] = 0
            
    conn.close()
    return jsonify({"success": True, "shops": shops})

@app.route("/api/super/shops/<slug>/reset_devices", methods=["POST"])
@require_super_admin
def api_super_reset_devices(slug):
    """Releases all hardware/machine ID locks for a shop (e.g. if shop changes their PC)."""
    conn = get_db()
    c = conn.cursor()
    c.execute("DELETE FROM kiosk_devices WHERE shop_slug = ?", (slug,))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": f"Bound devices for shop '{slug}' have been successfully reset."})

@app.route("/api/super/shops/create", methods=["POST"])
@require_super_admin
def api_super_create_shop():
    data = request.get_json(silent=True) or {}
    shop_name = (data.get("shop_name") or "").strip()
    raw_slug = (data.get("slug") or "").strip()
    if not shop_name:
        return jsonify({"success": False, "error": "Shop name is required"}), 400
        
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in (raw_slug or shop_name).lower()).strip("-")
    if not slug:
        slug = f"shop-{uuid.uuid4().hex[:6]}"
        
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT id FROM shops WHERE slug = ?", (slug,))
    if c.fetchone():
        conn.close()
        return jsonify({"success": False, "error": f"Shop slug '{slug}' already exists. Choose a different one."}), 400

    owner_name = (data.get("owner_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    upi_id = (data.get("upi_id") or "").strip()
    upi_name = (data.get("upi_name") or "").strip()
    rate_bw = float(data.get("rate_bw") or 5.0)
    rate_color = float(data.get("rate_color") or 10.0)
    enable_cash = 1 if data.get("enable_cash_payment", True) else 0
    razorpay_enabled = 1 if data.get("razorpay_enabled", True) else 0
    razorpay_key_id = (data.get("razorpay_key_id") or "").strip()
    razorpay_key_secret = (data.get("razorpay_key_secret") or "").strip()
    plan_type = data.get("plan_type") or "yearly"
    validity_days = int(data.get("validity_days") or 365)
    
    if plan_type == "lifetime":
        expiry_date = "2099-12-31"
    else:
        expiry_date = (datetime.now() + timedelta(days=validity_days)).strftime("%Y-%m-%d")
        
    kiosk_api_key = f"qp_kiosk_{uuid.uuid4().hex[:12]}"
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    num_counters = max(1, min(10, int(data.get("num_counters") or 1)))

    c.execute("""
        INSERT INTO shops (
            slug, shop_name, owner_name, phone, upi_id, upi_name,
            razorpay_enabled, razorpay_key_id, razorpay_key_secret,
            rate_bw, rate_color, enable_cash_payment, counter_name,
            kiosk_api_key, plan_type, subscription_expiry, is_active, created_at, num_counters
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        slug, shop_name, owner_name, phone, upi_id, upi_name,
        razorpay_enabled, razorpay_key_id, razorpay_key_secret,
        rate_bw, rate_color, enable_cash, "Counter 1",
        kiosk_api_key, plan_type, expiry_date, 1, created_at, num_counters
    ))
    conn.commit()
    conn.close()
    save_shops_registry()
    return jsonify({"success": True, "slug": slug, "kiosk_api_key": kiosk_api_key})

@app.route("/api/super/shops/<slug>/renew", methods=["POST"])
@require_super_admin
def api_super_renew_shop(slug):
    data = request.get_json(silent=True) or {}
    duration = data.get("duration", "365")
    
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT subscription_expiry FROM shops WHERE slug = ?", (slug,))
    row = c.fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "Shop not found"}), 404
        
    current_exp = row[0]
    today = datetime.now().date()
    
    if duration == "lifetime":
        new_expiry = "2099-12-31"
    else:
        days = int(duration)
        base_date = today
        if current_exp and current_exp != "2099-12-31":
            try:
                c_date = datetime.strptime(current_exp, "%Y-%m-%d").date()
                if c_date > today:
                    base_date = c_date
            except Exception:
                pass
        new_expiry = (base_date + timedelta(days=days)).strftime("%Y-%m-%d")
        
    c.execute("UPDATE shops SET subscription_expiry = ?, is_active = 1 WHERE slug = ?", (new_expiry, slug))
    conn.commit()
    conn.close()
    save_shops_registry()
    return jsonify({"success": True, "new_expiry": new_expiry})

@app.route("/api/super/shops/<slug>/toggle", methods=["POST"])
@require_super_admin
def api_super_toggle_shop(slug):
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT is_active FROM shops WHERE slug = ?", (slug,))
    row = c.fetchone()
    if not row:
        conn.close()
        return jsonify({"success": False, "error": "Shop not found"}), 404
    new_state = 0 if row[0] else 1
    c.execute("UPDATE shops SET is_active = ? WHERE slug = ?", (new_state, slug))
    conn.commit()
    conn.close()
    save_shops_registry()
    return jsonify({"success": True, "is_active": new_state})

@app.route("/api/super/shops/<slug>/update", methods=["POST"])
@require_super_admin
def api_super_update_shop(slug):
    data = request.get_json(silent=True) or {}
    shop_name = (data.get("shop_name") or "").strip()
    if not shop_name:
        return jsonify({"success": False, "error": "Shop name is required"}), 400
        
    owner_name = (data.get("owner_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    upi_id = (data.get("upi_id") or "").strip()
    upi_name = (data.get("upi_name") or "").strip()
    rate_bw = float(data.get("rate_bw") or 5.0)
    rate_color = float(data.get("rate_color") or 10.0)
    enable_cash = 1 if data.get("enable_cash_payment", True) else 0
    razorpay_enabled = 1 if data.get("razorpay_enabled", True) else 0
    razorpay_key_id = (data.get("razorpay_key_id") or "").strip()
    razorpay_key_secret = (data.get("razorpay_key_secret") or "").strip()
    num_counters = max(1, min(10, int(data.get("num_counters") or 1)))
    
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT id FROM shops WHERE slug = ?", (slug,))
    if not c.fetchone():
        conn.close()
        return jsonify({"success": False, "error": "Shop not found"}), 404

    c.execute("""
        UPDATE shops
        SET shop_name = ?, owner_name = ?, phone = ?, upi_id = ?, upi_name = ?,
            rate_bw = ?, rate_color = ?, enable_cash_payment = ?,
            razorpay_enabled = ?, razorpay_key_id = ?, razorpay_key_secret = ?,
            num_counters = ?
        WHERE slug = ?
    """, (shop_name, owner_name, phone, upi_id, upi_name, rate_bw, rate_color, enable_cash, razorpay_enabled, razorpay_key_id, razorpay_key_secret, num_counters, slug))
    conn.commit()
    conn.close()
    save_shops_registry()
    return jsonify({"success": True, "message": "Shop and Razorpay credentials updated successfully"})

@app.route("/api/super/shops/<slug>", methods=["DELETE"])
@require_super_admin
def api_super_delete_shop(slug):
    if slug == "karnataka-one":
        return jsonify({"success": False, "error": "Cannot delete primary kiosk 'karnataka-one'"}), 400
    conn = get_db()
    c = conn.cursor()
    c.execute("DELETE FROM shops WHERE slug = ?", (slug,))
    conn.commit()
    conn.close()
    save_shops_registry()
    return jsonify({"success": True})

@app.route("/api/super/shops/sync_vault", methods=["POST"])
@require_super_admin
def api_super_sync_vault():
    """
    Browser Vault Auto-Healing:
    Accepts list of shops cached in Super Admin's browser.
    If any shop is missing from the database, it gets automatically restored!
    """
    data = request.get_json(silent=True) or {}
    vault_shops = data.get("shops") or []
    if not isinstance(vault_shops, list):
        return jsonify({"success": False, "error": "Invalid payload"}), 400

    conn = get_db()
    c = conn.cursor()
    restored = 0
    for s in vault_shops:
        slug = (s.get("slug") or "").strip().lower()
        if not slug:
            continue
        c.execute("SELECT id FROM shops WHERE slug = ?", (slug,))
        if not c.fetchone():
            c.execute("""
                INSERT INTO shops (
                    slug, shop_name, owner_name, phone, upi_id, upi_name,
                    razorpay_enabled, razorpay_key_id, razorpay_key_secret,
                    rate_bw, rate_color, enable_cash_payment, counter_name,
                    kiosk_api_key, plan_type, subscription_expiry, is_active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                slug,
                s.get("shop_name", "Print Kiosk"),
                s.get("owner_name", ""),
                s.get("phone", ""),
                s.get("upi_id", ""),
                s.get("upi_name", ""),
                s.get("razorpay_enabled", 1),
                s.get("razorpay_key_id", ""),
                s.get("razorpay_key_secret", ""),
                float(s.get("rate_bw", 5.0)),
                float(s.get("rate_color", 10.0)),
                s.get("enable_cash_payment", 1),
                s.get("counter_name", "Counter 1"),
                s.get("kiosk_api_key") or f"qp_kiosk_{uuid.uuid4().hex[:12]}",
                s.get("plan_type", "yearly"),
                s.get("subscription_expiry", "2099-12-31"),
                s.get("is_active", 1),
                s.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            restored += 1
    conn.commit()
    conn.close()

    if restored > 0:
        save_shops_registry()
        print(f"[🛡️ VAULT HEAL] Successfully auto-healed {restored} kiosks from browser vault.")

    return jsonify({"success": True, "restored": restored})

@app.route("/api/super/shops/backup", methods=["GET"])
@require_super_admin
def api_super_backup_shops():
    """
    1-Click Offline Backup:
    Streams all active kiosks as a JSON download so the admin can keep an offline copy.
    """
    save_shops_registry()
    if SHOPS_REGISTRY_FILE.exists():
        with open(SHOPS_REGISTRY_FILE, "r", encoding="utf-8") as f:
            registry_data = json.load(f)
    else:
        conn = get_db()
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("SELECT * FROM shops ORDER BY id ASC")
        registry_data = [dict(r) for r in c.fetchall()]
        conn.close()

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    response = jsonify(registry_data)
    response.headers["Content-Disposition"] = f"attachment; filename=QuickPrint_Kiosks_Backup_{timestamp}.json"
    return response

# ==================== Shopkeeper Registration & Onboarding ====================

@app.route("/register")
def register_page():
    return render_template("register.html")

@app.route("/api/register", methods=["POST"])
def api_submit_registration():
    data = request.get_json(silent=True) or {}
    shop_name = (data.get("shop_name") or "").strip()
    owner_name = (data.get("owner_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    shop_address = (data.get("shop_address") or "").strip()
    taluk = (data.get("taluk") or "").strip()
    district = (data.get("district") or "").strip()
    plan_type = (data.get("plan_type") or "1_month").strip()
    
    # Combined address string for backward compatibility
    city = f"{shop_address}, {taluk}, {district}".strip(", ")

    if not shop_name:
        return jsonify({"success": False, "error": "Shop Name is required"}), 400
    if not owner_name:
        return jsonify({"success": False, "error": "Owner Name is required"}), 400
    if not phone or len(re.sub(r'\D', '', phone)) < 10:
        return jsonify({"success": False, "error": "Valid 10-digit Mobile / WhatsApp Number is required"}), 400
    if not shop_address:
        return jsonify({"success": False, "error": "Shop Address is required"}), 400
    if not taluk:
        return jsonify({"success": False, "error": "Taluka is required"}), 400
    if not district:
        return jsonify({"success": False, "error": "District is required"}), 400

    clean_phone = re.sub(r'\D', '', phone)[-10:]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = get_db()
    c = conn.cursor()
    c.execute("""
        INSERT INTO registration_requests (shop_name, owner_name, phone, city, shop_address, taluk, district, plan_type, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
    """, (shop_name, owner_name, clean_phone, city, shop_address, taluk, district, plan_type, now_str))
    req_id = c.lastrowid
    conn.commit()
    conn.close()

    save_registrations_registry()

    return jsonify({
        "success": True,
        "message": "Registration submitted successfully! Our Administrator will review your shop and issue your Kiosk License Key on WhatsApp.",
        "request_id": req_id
    })

@app.route("/api/super/registration_requests", methods=["GET"])
@require_super_admin
def api_super_get_registration_requests():
    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM registration_requests ORDER BY id DESC LIMIT 100")
    requests_list = [dict(r) for r in c.fetchall()]
    conn.close()
    return jsonify({"success": True, "requests": requests_list})

@app.route("/api/super/registrations/sync_vault", methods=["POST"])
@require_super_admin
def api_super_sync_registrations_vault():
    """
    Self-Healing Browser Vault Sync:
    Receives registration requests cached in Admin's browser localStorage and restores any missing entries.
    """
    data = request.get_json(silent=True) or {}
    vault_requests = data.get("requests") or []
    if not vault_requests:
        return jsonify({"success": True, "restored": 0})

    conn = get_db()
    c = conn.cursor()
    restored = 0
    for r in vault_requests:
        phone = (r.get("phone") or "").strip()
        shop_name = (r.get("shop_name") or "").strip()
        if not phone or not shop_name:
            continue
        c.execute("SELECT id FROM registration_requests WHERE phone = ? AND shop_name = ?", (phone, shop_name))
        if not c.fetchone():
            c.execute("""
                INSERT INTO registration_requests (
                    shop_name, owner_name, phone, city, shop_address, taluk, district, plan_type, status, kiosk_api_key, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                shop_name,
                r.get("owner_name", ""),
                phone,
                r.get("city", ""),
                r.get("shop_address", ""),
                r.get("taluk", ""),
                r.get("district", ""),
                r.get("plan_type", "1_month"),
                r.get("status", "pending"),
                r.get("kiosk_api_key", ""),
                r.get("notes", ""),
                r.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            restored += 1
    conn.commit()
    conn.close()

    if restored > 0:
        save_registrations_registry()

    return jsonify({"success": True, "restored": restored})

@app.route("/api/super/shops/quick_add", methods=["POST"])
@require_super_admin
def api_super_quick_add_shop():
    """
    1-Click Shopkeeper Restore / Onboarding:
    Instantly creates and activates a shopkeeper with a 1-Month Free License, Kiosk Key, and WhatsApp Poster link.
    """
    data = request.get_json(silent=True) or {}
    shop_name = (data.get("shop_name") or "").strip()
    owner_name = (data.get("owner_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    months = int(data.get("months") or 1)
    plan_type = f"{months}_month" if months == 1 else f"{months}_months"

    if not shop_name:
        return jsonify({"success": False, "error": "Shop Name is required"}), 400
    if not owner_name:
        return jsonify({"success": False, "error": "Owner Name is required"}), 400
    if not phone or len(re.sub(r'\D', '', phone)) < 10:
        return jsonify({"success": False, "error": "Valid 10-digit Phone number is required"}), 400

    clean_phone = re.sub(r'\D', '', phone)[-10:]

    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    # Generate unique slug
    raw_slug = re.sub(r'[^a-z0-9]+', '-', shop_name.lower()).strip('-')
    if not raw_slug:
        raw_slug = f"shop-{uuid.uuid4().hex[:6]}"
    slug = raw_slug
    counter = 1
    while True:
        c.execute("SELECT id FROM shops WHERE slug = ?", (slug,))
        if not c.fetchone():
            break
        counter += 1
        slug = f"{raw_slug}-{counter}"

    kiosk_key = f"qp_kiosk_{uuid.uuid4().hex[:12]}"
    now = datetime.now()
    exp_date = (now + timedelta(days=months * 30)).strftime("%Y-%m-%d")
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    c.execute("""
        INSERT INTO shops (
            slug, shop_name, owner_name, phone, upi_id, upi_name,
            rate_bw, rate_color, enable_cash_payment, counter_name, num_counters,
            kiosk_api_key, plan_type, subscription_expiry, is_active, created_at
        ) VALUES (?, ?, ?, ?, '', ?, 5.0, 10.0, 1, 'Counter 1', 1, ?, ?, ?, 1, ?)
    """, (
        slug, shop_name, owner_name, clean_phone, shop_name, kiosk_key, plan_type, exp_date, now_str
    ))

    # Also record in registration_requests for persistent history
    c.execute("""
        INSERT INTO registration_requests (
            shop_name, owner_name, phone, city, shop_address, taluk, district, plan_type, status, kiosk_api_key, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'approved', ?, ?)
    """, (shop_name, owner_name, clean_phone, "", "", "", "", plan_type, kiosk_key, now_str))

    conn.commit()
    conn.close()

    save_shops_registry()
    save_registrations_registry()

    validity_label = "1 Month Free Trial" if months == 1 else f"{months} Months"

    whatsapp_text = (
        f"Hello {owner_name}! 👋\n\n"
        f"Your QuickPrint Kiosk Software registration for *{shop_name}* has been APPROVED! ✅\n\n"
        f"🔑 *Your Shop Kiosk API Key:*\n`{kiosk_key}`\n\n"
        f"📄 *Shop Counter QR Code Poster (Print & Stick on Counter):*\nhttps://print.fruitsgenerator.co.in/s/{slug}/poster\n\n"
        f"🌐 *Customer Print Portal:*\nhttps://print.fruitsgenerator.co.in/s/{slug}\n\n"
        f"📅 *License Validity:* {validity_label} (Expires: {exp_date})\n\n"
        f"To activate, open QuickPrint on your computer and enter your Kiosk API Key.\n"
        f"Print the Counter QR Poster in color and display it on your Xerox counter so customers can scan and print directly!\n\n"
        f"Need help? Call/WhatsApp: 7760606262"
    )

    return jsonify({
        "success": True,
        "kiosk_api_key": kiosk_key,
        "shop_slug": slug,
        "poster_url": f"https://print.fruitsgenerator.co.in/s/{slug}/poster",
        "phone": clean_phone,
        "whatsapp_url": f"https://wa.me/91{clean_phone}?text={urllib.parse.quote(whatsapp_text)}"
    })

@app.route("/api/super/registration_requests/<int:req_id>/approve", methods=["POST"])
@require_super_admin
def api_super_approve_registration(req_id):
    data = request.get_json(silent=True) or {}
    months = int(data.get("months", 1))
    plan_type = f"{months}_month" if months == 1 else f"{months}_months"

    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM registration_requests WHERE id = ?", (req_id,))
    req_row = c.fetchone()
    if not req_row:
        conn.close()
        return jsonify({"success": False, "error": "Registration request not found"}), 404

    # Generate slug from shop_name
    raw_slug = re.sub(r'[^a-z0-9]+', '-', req_row["shop_name"].lower()).strip('-')
    if not raw_slug:
        raw_slug = f"shop-{uuid.uuid4().hex[:6]}"
    slug = raw_slug
    # Ensure slug uniqueness
    counter = 1
    while True:
        c.execute("SELECT id FROM shops WHERE slug = ?", (slug,))
        if not c.fetchone():
            break
        counter += 1
        slug = f"{raw_slug}-{counter}"

    kiosk_key = f"qp_kiosk_{uuid.uuid4().hex[:12]}"
    now = datetime.now()
    exp_date = (now + timedelta(days=months * 30)).strftime("%Y-%m-%d")
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")

    c.execute("""
        INSERT INTO shops (
            slug, shop_name, owner_name, phone, upi_id, upi_name,
            rate_bw, rate_color, enable_cash_payment, counter_name,
            kiosk_api_key, plan_type, subscription_expiry, is_active, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
    """, (
        slug,
        req_row["shop_name"],
        req_row["owner_name"],
        req_row["phone"],
        "",
        req_row["shop_name"],
        5.0,
        10.0,
        1,
        "Counter 1",
        kiosk_key,
        plan_type,
        exp_date,
        now_str
    ))

    c.execute("UPDATE registration_requests SET status = 'approved', kiosk_api_key = ? WHERE id = ?", (kiosk_key, req_id))
    conn.commit()
    conn.close()

    save_shops_registry()
    save_registrations_registry()

    validity_label = "1 Month Free Trial" if months == 1 else f"{months} Months"

    # Pre-formatted WhatsApp message for Admin to send with 1 click
    whatsapp_text = (
        f"Hello {req_row['owner_name']}! 👋\n\n"
        f"Your QuickPrint Kiosk Software registration for *{req_row['shop_name']}* has been APPROVED! ✅\n\n"
        f"🔑 *Your Shop Kiosk API Key:*\n`{kiosk_key}`\n\n"
        f"📄 *Shop Counter QR Code Poster (Print & Stick on Counter):*\nhttps://print.fruitsgenerator.co.in/s/{slug}/poster\n\n"
        f"🌐 *Customer Print Portal:*\nhttps://print.fruitsgenerator.co.in/s/{slug}\n\n"
        f"📅 *License Validity:* {validity_label} (Expires: {exp_date})\n\n"
        f"To activate, open QuickPrint on your computer and enter your Kiosk API Key.\n"
        f"Print the Counter QR Poster in color and display it on your Xerox counter so customers can scan and print directly!\n\n"
        f"Need help? Call/WhatsApp: 7760606262"
    )

    return jsonify({
        "success": True,
        "kiosk_api_key": kiosk_key,
        "shop_slug": slug,
        "poster_url": f"https://print.fruitsgenerator.co.in/s/{slug}/poster",
        "phone": req_row["phone"],
        "whatsapp_url": f"https://wa.me/91{req_row['phone']}?text={urllib.parse.quote(whatsapp_text)}"
    })

@app.route("/api/super/registration_requests/<int:req_id>/reject", methods=["POST"])
@require_super_admin
def api_super_reject_registration(req_id):
    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE registration_requests SET status = 'rejected' WHERE id = ?", (req_id,))
    conn.commit()
    conn.close()
    save_registrations_registry()
    return jsonify({"success": True})

# ==================== Kiosk Sync & Activation API (For Shop PC) ====================

@app.route("/api/kiosk/activate", methods=["GET", "POST"])
def api_kiosk_activate():
    """
    Kiosk Terminal Activation Endpoint:
    Allows a desktop software client to connect via Shop Kiosk API Key.
    Returns the complete shop configuration (name, owner, UPI, rates, counter, QR url).
    """
    if request.method == "POST":
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        api_key = (data.get("kiosk_api_key") or data.get("api_key") or "").strip()
    else:
        api_key = request.args.get("api_key", "").strip() or request.args.get("kiosk_api_key", "").strip()

    if not api_key:
        return jsonify({"success": False, "error": "Kiosk API Key is required"}), 400

    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM shops WHERE kiosk_api_key = ? LIMIT 1", (api_key,))
    shop = c.fetchone()
    conn.close()

    if not shop:
        return jsonify({"success": False, "error": "Invalid Kiosk API Key. Please check with your administrator."}), 404

    s = dict(shop)
    if not s.get("is_active"):
        return jsonify({"success": False, "error": "This Kiosk is currently paused by Administrator."}), 403

    slug = s.get("slug", "")
    cloud_base = "https://print.fruitsgenerator.co.in"

    return jsonify({
        "success": True,
        "shop": {
            "shop_name": s.get("shop_name", "Print Kiosk"),
            "owner_name": s.get("owner_name", ""),
            "phone": s.get("phone", ""),
            "slug": slug,
            "upi_id": s.get("upi_id", ""),
            "upi_name": s.get("upi_name", ""),
            "rate_bw": float(s.get("rate_bw", 5.0)),
            "rate_color": float(s.get("rate_color", 10.0)),
            "counter_name": s.get("counter_name", "Counter 1"),
            "num_counters": int(s.get("num_counters") or 1),
            "counters": [f"Counter {i}" for i in range(1, int(s.get("num_counters") or 1) + 1)],
            "razorpay_enabled": bool(s.get("razorpay_enabled", 1)),
            "razorpay_key_id": s.get("razorpay_key_id", ""),
            "razorpay_key_secret": s.get("razorpay_key_secret", ""),
            "enable_cash_payment": bool(s.get("enable_cash_payment", 1)),
            "kiosk_api_key": api_key,
            "public_url": f"{cloud_base}/s/{slug}",
            "locked_url": f"{cloud_base}/s/{slug}"
        }
    })

@app.route("/api/kiosk/activate_local", methods=["POST"])
def api_kiosk_activate_local():
    """Local client endpoint: activates this PC terminal using cloud API key."""
    data = request.get_json(silent=True) or request.form.to_dict() or {}
    api_key = (data.get("kiosk_api_key") or data.get("api_key") or "").strip()
    if not api_key:
        return jsonify({"success": False, "error": "Kiosk API Key is required"}), 400

    cfg = load_config()
    cloud_server = cfg.get("cloud_server_url", "https://print.fruitsgenerator.co.in").rstrip("/")

    try:
        activate_url = f"{cloud_server}/api/kiosk/activate"
        req_data = json.dumps({"kiosk_api_key": api_key}).encode("utf-8")
        req = urllib.request.Request(
            activate_url,
            data=req_data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "QuickPrint-Desktop-Kiosk/1.0"
            }
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            res_json = json.loads(resp.read().decode("utf-8"))
            if not res_json.get("success"):
                return jsonify({"success": False, "error": res_json.get("error", "Activation failed")}), 400

            shop = res_json.get("shop", {})
            cfg["shop_name"] = shop.get("shop_name", "Print Kiosk")
            cfg["owner_name"] = shop.get("owner_name", "")
            cfg["phone"] = shop.get("phone", "")
            cfg["upi_id"] = shop.get("upi_id", "")
            cfg["upi_name"] = shop.get("upi_name", "")
            cfg["rate_bw"] = float(shop.get("rate_bw", 5.0))
            cfg["rate_color"] = float(shop.get("rate_color", 10.0))
            chosen_counter = (data.get("counter_name") or shop.get("counter_name", "Counter 1")).strip()
            cfg["counter_name"] = chosen_counter
            cfg["razorpay_enabled"] = bool(shop.get("razorpay_enabled"))
            cfg["razorpay_key_id"] = shop.get("razorpay_key_id", "")
            cfg["razorpay_key_secret"] = shop.get("razorpay_key_secret", "")
            cfg["enable_cash_payment"] = bool(shop.get("enable_cash_payment", 1))
            cfg["cloud_api_key"] = api_key
            cfg["public_url"] = shop.get("public_url", "")
            cfg["locked_url"] = shop.get("locked_url", "")
            cfg["is_activated"] = True
            save_config(cfg)

            return jsonify({
                "success": True,
                "message": f"Successfully activated for {cfg['shop_name']}!",
                "shop_name": cfg["shop_name"],
                "slug": shop.get("slug")
            })
    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read().decode("utf-8"))
            return jsonify({"success": False, "error": err_body.get("error", f"HTTP Error {e.code}")}), e.code
        except Exception:
            return jsonify({"success": False, "error": f"Cloud rejected key (HTTP {e.code})"}), e.code
    except Exception as e:
        return jsonify({"success": False, "error": f"Could not connect to cloud server: {str(e)}"}), 500

@app.route("/api/kiosk/deactivate_local", methods=["POST"])
def api_kiosk_deactivate_local():
    """Unpairs this local terminal so it can be re-activated or sold to a new client."""
    cfg = load_config()
    cfg["is_activated"] = False
    cfg["cloud_api_key"] = ""
    cfg["shop_name"] = ""
    cfg["upi_id"] = ""
    cfg["upi_name"] = ""
    cfg["public_url"] = ""
    cfg["locked_url"] = ""
    save_config(cfg)
    return jsonify({"success": True, "message": "Terminal reset successfully."})

@app.route("/api/kiosk/pending_jobs", methods=["GET"])
def kiosk_pending_jobs():
    """Returns list of pending orders specifically for the calling shop."""
    req_key = request.headers.get("x-api-key") or request.args.get("api_key")
    if not req_key:
        return jsonify({"error": "Unauthorized"}), 401

    shop = get_shop_by_api_key(req_key)
    if not shop:
        return jsonify({"error": "Unauthorized: Invalid kiosk key"}), 401

    if not shop.get("is_active"):
        return jsonify({"error": "Shop license suspended", "suspended": True, "pending_jobs": []}), 403

    exp_str = shop.get("subscription_expiry")
    if exp_str and exp_str != "2099-12-31":
        try:
            exp_date = datetime.strptime(exp_str, "%Y-%m-%d").date()
            if datetime.now().date() > exp_date:
                return jsonify({
                    "error": "⛔ Shop license expired! To renew your 3-Month or 6-Month subscription, please contact Administrator: 7760606262",
                    "expired": True,
                    "support_phone": "7760606262",
                    "pending_jobs": []
                }), 403
        except Exception:
            pass

    machine_id = (request.headers.get("x-machine-id") or request.args.get("machine_id") or "").strip()
    counter_name = (request.headers.get("x-counter-name") or request.args.get("counter_name") or "Counter 1").strip()
    
    import re
    m_num = re.search(r'\d+', counter_name)
    counter_num = int(m_num.group(0)) if m_num else 1

    conn = get_db()
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    # Self-heal stale devices (> 3 days old or null last_seen or test machines)
    try:
        stale_cutoff = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        c.execute("DELETE FROM kiosk_devices WHERE shop_slug = ? AND (last_seen < ? OR last_seen IS NULL OR machine_id LIKE 'TEST_%')", (shop["slug"], stale_cutoff))
        if request.args.get("reset_devices") == "1" or request.args.get("reset_seats") == "1":
            c.execute("DELETE FROM kiosk_devices WHERE shop_slug = ?", (shop["slug"],))
        conn.commit()
    except Exception:
        pass

    # Hardware Machine ID & Seat Enforcement
    if machine_id:
        c.execute("SELECT * FROM kiosk_devices WHERE shop_slug = ? AND machine_id = ?", (shop["slug"], machine_id))
        dev = c.fetchone()
        max_allowed = int(shop.get("num_counters") or (5 if shop.get("slug") == "karnataka-one" else 2))

        if not dev:
            c.execute("SELECT COUNT(*) FROM kiosk_devices WHERE shop_slug = ?", (shop["slug"],))
            dev_count = c.fetchone()[0]
            if dev_count >= max_allowed:
                # Self-heal inactive device (> 15 minutes) if shop changed PC
                inactive_cutoff = (datetime.now() - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
                c.execute("SELECT id FROM kiosk_devices WHERE shop_slug = ? AND last_seen < ? ORDER BY last_seen ASC LIMIT 1", (shop["slug"], inactive_cutoff))
                inactive_seat = c.fetchone()
                if inactive_seat:
                    c.execute("DELETE FROM kiosk_devices WHERE id = ?", (inactive_seat[0],))
                    conn.commit()
                    dev_count -= 1

            if dev_count >= max_allowed:
                conn.close()
                return jsonify({
                    "error": f"⛔ License Limit Reached! Max {max_allowed} System(s) Allowed. To upgrade or add more counters, contact Administrator: 7760606262",
                    "license_limit_reached": True,
                    "max_allowed": max_allowed,
                    "registered_count": dev_count,
                    "support_phone": "7760606262",
                    "pending_jobs": []
                }), 403

            # Register new hardware seat with created_at timestamp
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            c.execute("""
                INSERT INTO kiosk_devices (shop_slug, machine_id, counter_name, counter_num, last_seen, ip_address, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (shop["slug"], machine_id, counter_name, counter_num, now_str, request.remote_addr, now_str))
            conn.commit()

        # Update heartbeat and counter seamlessly without artificial 409 conflicts
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c.execute("""
            UPDATE kiosk_devices
            SET last_seen = ?, counter_name = ?, counter_num = ?, ip_address = ?
            WHERE shop_slug = ? AND machine_id = ?
        """, (now_str, counter_name, counter_num, request.remote_addr, shop["slug"], machine_id))
        conn.commit()

    c.execute("""
        SELECT id, batch_id, customer_name, filename, original_type, page_count, print_type, copies, page_range, total_price, status, utr, created_at, color_pages
        FROM jobs
        WHERE status IN ('pending_kiosk_sync', 'pending_cash', 'paid') AND shop_slug = ?
        ORDER BY created_at ASC
    """, (shop["slug"],))
    raw_rows = [dict(r) for r in c.fetchall()]
    conn.close()

    rows = []
    for r in raw_rows:
        # Guarantee online paid jobs are delivered as 'paid' so kiosk client auto-print triggers
        u = str(r.get("utr", "") or "")
        st = r.get("status", "")
        if (st == "pending_kiosk_sync" or u.startswith("RZP:")) and st != "pending_cash":
            r["status"] = "paid"
        rows.append(r)
    return jsonify({
        "pending_jobs": rows,
        "count": len(rows),
        "shop_slug": shop["slug"],
        "shop_name": shop["shop_name"],
        "machine_id": machine_id,
        "counter_name": counter_name
    })

@app.route("/api/kiosk/download/<job_id>", methods=["GET"])
def kiosk_download_job(job_id):
    """Allows the shop PC to download the PDF for printing."""
    req_key = request.headers.get("x-api-key") or request.args.get("api_key")
    if not req_key:
        return jsonify({"error": "Unauthorized"}), 401

    shop = get_shop_by_api_key(req_key)
    if not shop:
        return jsonify({"error": "Unauthorized: Invalid kiosk key"}), 401
        
    fpath = UPLOAD_FOLDER / f"{job_id}.pdf"
    if not fpath.exists():
        conn = get_db()
        c = conn.cursor()
        c.execute("SELECT pdf_path, filename, shop_slug FROM jobs WHERE id = ?", (job_id,))
        row = c.fetchone()
        conn.close()
        if row and row[0] and os.path.exists(row[0]):
            return send_file(row[0], as_attachment=True, download_name=f"{job_id}.pdf")
        return jsonify({"error": "PDF file not found"}), 404
        
    return send_file(str(fpath), as_attachment=True, download_name=f"{job_id}.pdf")

def purge_job_document_files(job_id, delay_seconds=1):
    """
    Zero-Data Customer Privacy Shredder (Cloud):
    Permanently deletes all customer files (original files, rendered PDFs, slices, thumbnails)
    immediately after the job is printed or cancelled. Anonymizes the file path in database
    while retaining count and revenue metrics for 1-month store accounting.
    """
    def _shred():
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        try:
            # Delete all matching files from UPLOAD_FOLDER
            for p in UPLOAD_FOLDER.glob(f"*{job_id}*"):
                try:
                    p.unlink(missing_ok=True)
                except Exception as ex:
                    print(f"[-] Cloud purge upload error for {p}:", ex)
                    
            # Delete all matching thumbnails & cached page previews
            for p in THUMBNAIL_FOLDER.glob(f"*{job_id}*"):
                try:
                    p.unlink(missing_ok=True)
                except Exception as ex:
                    print(f"[-] Cloud purge thumbnail error for {p}:", ex)

            for p in PREVIEWS_FOLDER.glob(f"*{job_id}*"):
                try:
                    p.unlink(missing_ok=True)
                except Exception as ex:
                    print(f"[-] Cloud purge preview error for {p}:", ex)

            # Clear pdf_path in database to prevent unauthorized retrieval
            conn = get_db()
            c = conn.cursor()
            c.execute("UPDATE jobs SET pdf_path = '' WHERE id = ?", (job_id,))
            conn.commit()
            conn.close()
            print(f"[🔒 PRIVACY SHREDDER] Cloud customer files permanently deleted for {job_id}")
        except Exception as e:
            print(f"[-] Error purging cloud files for {job_id}:", e)

    threading.Thread(target=_shred, daemon=True).start()

def cleanup_old_jobs(days=30):
    """
    1-Month (30 Days) Accounting Ledger Retention:
    Purges print records and any orphaned files older than 30 days so dashboard keeps exactly 1 month of stats.
    """
    try:
        cutoff = datetime.now() - timedelta(days=days)
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")
        abandoned_cutoff = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")

        conn = get_db()
        c = conn.cursor()
        c.execute("""
            SELECT id, pdf_path FROM jobs
            WHERE created_at < ?
               OR (status IN ('awaiting_payment', 'locked') AND created_at < ?)
        """, (cutoff_str, abandoned_cutoff))
        old_jobs = c.fetchall()

        for job_id, pdf_path in old_jobs:
            try:
                if pdf_path and os.path.exists(pdf_path):
                    os.remove(pdf_path)
            except Exception:
                pass
            for folder in (UPLOAD_FOLDER, THUMBNAIL_FOLDER, PREVIEWS_FOLDER):
                for p in folder.glob(f"*{job_id}*"):
                    try:
                        p.unlink(missing_ok=True)
                    except Exception:
                        pass

        c.execute("""
            DELETE FROM jobs
            WHERE created_at < ?
               OR (status IN ('awaiting_payment', 'locked') AND created_at < ?)
        """, (cutoff_str, abandoned_cutoff))
        conn.commit()
        conn.close()
        if old_jobs:
            print(f"[+] Purged {len(old_jobs)} accounting ledger records older than {days} days on cloud.")
    except Exception as e:
        print("[-] Error during cloud 30-day cleanup:", e)

def cleanup_worker():
    """Background thread that runs cleanup_old_jobs(days=30) every 6 hours."""
    while True:
        cleanup_old_jobs(days=30)
        time.sleep(6 * 3600)

threading.Thread(target=cleanup_worker, daemon=True).start()

@app.route("/api/kiosk/ack_job/<job_id>", methods=["POST"])
def kiosk_ack_job(job_id):
    """Shop PC acknowledges receipt and printing of the job."""
    req_key = request.headers.get("x-api-key") or request.args.get("api_key")
    if not req_key:
        return jsonify({"error": "Unauthorized"}), 401

    shop = get_shop_by_api_key(req_key)
    if not shop:
        return jsonify({"error": "Unauthorized: Invalid kiosk key"}), 401
        
    data = request.json or {}
    new_status = data.get("status", "printed")
    if new_status == "completed":
        new_status = "printed"
    
    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE jobs SET status = ? WHERE id = ?", (new_status, job_id))
    conn.commit()
    conn.close()

    if new_status in ("printed", "completed", "cancelled"):
        purge_job_document_files(job_id, delay_seconds=1)

    return jsonify({"success": True, "job_id": job_id, "status": new_status})

@app.route("/api/health")
def health_check():
    return jsonify({"status": "ok", "service": "QuickPrint 24/7 Cloud Queue", "time": datetime.now().isoformat()})

@app.route("/uploads/<path:filename>")
def serve_upload(filename):
    resp = send_from_directory(str(UPLOAD_FOLDER), filename)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp

@app.route("/thumbnails/<path:filename>")
def serve_thumbnail(filename):
    resp = send_from_directory(str(THUMBNAIL_FOLDER), filename)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/api/preview/<job_id>/<int:page_num>")
def api_document_page_preview(job_id, page_num):
    """Renders a specific page of an uploaded PDF or image with lightning-fast on-disk caching."""
    try:
        # 1. Fast Cache Check: If page is already rendered to disk, send immediately (<5ms)
        cached_file = PREVIEWS_FOLDER / f"{job_id}_p{page_num}.jpg"
        if cached_file.exists():
            resp = send_file(str(cached_file), mimetype="image/jpeg")
            resp.headers["Cache-Control"] = "public, max-age=86400"
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp

        # 2. Check PDF
        pdf_path = UPLOAD_FOLDER / f"{job_id}.pdf"
        if pdf_path.exists():
            doc = fitz.open(str(pdf_path))
            total = len(doc)
            if total == 0:
                doc.close()
                return jsonify({"error": "Empty PDF"}), 404
            
            idx = max(0, min(page_num - 1, total - 1))
            page = doc[idx]
            pix = page.get_pixmap(dpi=140)
            doc.close()

            # Save to disk cache for instantaneous future requests
            try:
                pix.save(str(cached_file), "JPEG")
                resp = send_file(str(cached_file), mimetype="image/jpeg")
            except Exception:
                resp = make_response(pix.tobytes("jpeg"))
                resp.headers["Content-Type"] = "image/jpeg"

            resp.headers["Cache-Control"] = "public, max-age=86400"
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp

        # 3. Fallback to raw image
        for ext in ["png", "jpg", "jpeg", "webp", "bmp"]:
            raw_path = UPLOAD_FOLDER / f"{job_id}_raw.{ext}"
            if raw_path.exists():
                resp = send_file(str(raw_path), mimetype=f"image/{ext}")
                resp.headers["Cache-Control"] = "public, max-age=86400"
                resp.headers["Access-Control-Allow-Origin"] = "*"
                return resp

        # 4. Fallback to thumbnail
        thumb_path = THUMBNAIL_FOLDER / f"{job_id}.png"
        if thumb_path.exists():
            resp = send_file(str(thumb_path), mimetype="image/png")
            resp.headers["Cache-Control"] = "public, max-age=86400"
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp

        return jsonify({"error": "Document not found"}), 404
    except Exception as ex:
        print(f"[-] Fast preview render error for {job_id} pg {page_num}:", ex)
        return jsonify({"error": str(ex)}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
