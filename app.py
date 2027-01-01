"""موقع صور المناسبة: رابط واحد ثابت، وباركود واحد ثابت، ومجلد درايف واحد.

الضيف يفتح الرابط، يرفع سيلفي، ويشوف صوره هو بس.
المصوّر: يرفع الصور على مجلد درايف، ويضغط «فهرسة» من لوحة التحكم.

التشغيل المحلي:   python app.py
على السيرفر:      gunicorn -w 1 -k gthread --threads 8 -t 300 app:app
"""
import base64
import gc
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import tempfile
import time
import urllib.parse
import zipfile

import cv2
import numpy as np
import qrcode
from flask import (Flask, abort, g, jsonify, make_response, redirect,
                   render_template, request, send_file, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import persist
from db import DB
from faceengine import FaceEngine, cosine, decode_image, decode_scaled, image_size
from sources import (SourceError, bridge_trash, bridge_upload, make_source)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
ZIP_DIR = os.path.join(DATA_DIR, "zips")
# سقف حجم ملف التحميل: القرص يتحمّل، لكن نمنع ملفاً ضخماً بلا نهاية
ZIP_MAX_BYTES = int(os.environ.get("ZIP_MAX_BYTES", str(1200 * 1024 * 1024)))
# سقف عدد الصور في ملف واحد، وحدّ معدّل: زبون في ١٠٠ صورة لا يُسقط الصندوق
ZIP_MAX_PHOTOS = int(os.environ.get("ZIP_MAX_PHOTOS", "300"))
ZIP_PER_MIN = int(os.environ.get("ZIP_PER_MIN", "10"))
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")
DEFAULT_THRESHOLD = float(os.environ.get("MATCH_THRESHOLD", "0.28"))
# فوق هذا الحد يُعرض الوجه بثقة («صورك»)، وما بينه وبين DEFAULT_THRESHOLD يُعرض
# تحت «يمكن تكون هذي بعد» حتى لا يظهر وجه مشكوك فيه كأنه مؤكد.
STRONG_THRESHOLD = float(os.environ.get("MATCH_STRONG_THRESHOLD", "0.36"))
MAX_UPLOAD = 12 * 1024 * 1024
GUEST_SESSION_TTL = 6 * 3600
GUEST_COOKIE = "ef_gid"          # معرّف متصفح الضيف: الحد يُحسب عليه لا على IP القاعة
MATCH_PER_BROWSER = int(os.environ.get("MATCH_PER_BROWSER", "12"))
MATCH_PER_IP = int(os.environ.get("MATCH_PER_IP", "180"))
LOGIN_PER_IP = int(os.environ.get("LOGIN_PER_IP", "10"))
# قفل صارم بعد ١٠ محاولات فاشلة: ١٥ دقيقة لكل IP ولكل حساب.
# القفل ينتهي وحده، فلا يقدر مهاجم يقفل صاحب الموقع نهائياً.
LOGIN_MAX_FAILS = int(os.environ.get("LOGIN_MAX_FAILS", "10"))
LOGIN_LOCK_SECONDS = int(os.environ.get("LOGIN_LOCK_SECONDS", str(15 * 60)))
_login_fails = {}
_login_lock = threading.Lock()


def _login_locked_for(key):
    """كم ثانية بقي على القفل لهذا المفتاح، أو صفر."""
    now = time.time()
    with _login_lock:
        rec = _login_fails.get(key)
        if not rec:
            return 0
        left = int(rec.get("until", 0) - now)
        return left if left > 0 else 0


def _login_note_failure(key):
    now = time.time()
    with _login_lock:
        rec = _login_fails.get(key)
        if not rec or now - rec.get("first", now) > LOGIN_LOCK_SECONDS:
            rec = {"count": 0, "first": now, "until": 0}
        rec["count"] += 1
        if rec["count"] >= LOGIN_MAX_FAILS:
            rec["until"] = now + LOGIN_LOCK_SECONDS
            rec["count"] = 0
            rec["first"] = now
        _login_fails[key] = rec


def _login_clear(key):
    with _login_lock:
        _login_fails.pop(key, None)
THUMB_MAX_SIDE = 720
TEASER_MAX_SIDE = 260          # معاينة المعرض: صغيرة ومموّهة، فلا تُعرَّف الوجوه
GALLERY_PREVIEW = 9            # ٣×٣: صفوف كاملة بلا صورة معلّقة
CREDIT_NAME = os.environ.get("CREDIT_NAME", "الاسم هنا")
BRAND = os.environ.get("BRAND_NAME", "EventFace")
ROOT_SITE = "site"        # موقع المالك: الصفحة الرئيسية
# كل مصوّر مستأجر له معرّف خاص، وهو نفسه اسم رابطه: /ali يعني المعرّف "ali".
SITE_NAME = os.environ.get("SITE_NAME", "صور المناسبة")
SUPPORT_PHONE = os.environ.get("SUPPORT_PHONE", "+9647705059149")


def SID():
    """معرّف الموقع الذي يخدمه هذا الطلب: «site» للمالك، أو معرّف المصوّر."""
    try:
        return g.get("site_id") or ROOT_SITE
    except Exception:
        return ROOT_SITE


def _use_site(site_id):
    g.site_id = site_id


RESERVED_SLUGS = {"site", "admin", "join", "qr", "privacy", "healthz", "oauth", "api",
                  "p", "g", "static", "panel", "favicon.ico", "robots.txt", "sitemap.xml",
                  "login", "logout", "dashboard", "new"}
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,28})[a-z0-9]$")
MAX_TENANTS = int(os.environ.get("MAX_TENANTS", "25"))
SIGNUP_PER_IP = int(os.environ.get("SIGNUP_PER_IP", "6"))
# رمز الدعوة: بدونه ما ينفتح التسجيل. من لوحة المالك، وإلا من متغيّر البيئة
JOIN_CODE_ENV = (os.environ.get("JOIN_CODE") or "").strip()
JOIN_CODE_TRIES = int(os.environ.get("JOIN_CODE_TRIES", "10"))


def valid_slug(slug):
    return bool(SLUG_RE.match(slug or "")) and slug not in RESERVED_SLUGS


def tenant_by_slug(slug):
    """المستأجر من اسم الرابط، أو None إذا ما موجود."""
    slug = (slug or "").strip().lower()
    if not slug or not valid_slug(slug):
        return None
    ev = db.get_event(slug)
    if not ev or not ev.get("owner_email"):
        return None
    return ev


def tenant_public_url(slug):
    return public_url().rstrip("/") + "/" + slug

os.makedirs(THUMB_DIR, exist_ok=True)


def _flatten_thumbs():
    """المصغّرات في مجلد واحد مسطّح (معرّف الصورة فريد لكل المواقع).
    النسخة القديمة كانت في مجلد لكل موقع؛ ننقلها مرة واحدة عند الإقلاع."""
    moved = 0
    try:
        for name in os.listdir(THUMB_DIR):
            sub = os.path.join(THUMB_DIR, name)
            if not os.path.isdir(sub):
                continue
            for f in os.listdir(sub):
                if f.endswith(".jpg"):
                    try:
                        os.replace(os.path.join(sub, f), os.path.join(THUMB_DIR, f))
                        moved += 1
                    except OSError:
                        pass
            try:
                os.rmdir(sub)
            except OSError:
                pass
        if moved:
            print("[eventface] moved %d thumbnails to the flat folder" % moved, flush=True)
    except Exception as exc:
        print("[eventface] thumb migration failed: %s" % exc, flush=True)


# على استضافة بلا قرص دائم: أعِد الفهرس المحفوظ قبل فتح قاعدة البيانات
persist.restore(DATA_DIR)
# بعد فكّ الأرشيف: المصغّرات القديمة كانت في مجلد لكل موقع، نوحّدها في مجلد واحد
_flatten_thumbs()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD
app.config["JSON_AS_ASCII"] = False
# كوكي الجلسة: لا تُقرأ من جافاسكربت، ولا تُرسل عبر http، ولا مع طلبات موقع آخر
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "1") != "0"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PREFERRED_URL_SCHEME"] = "https"
# يعمل خلف نفق أو بروكسي HTTPS
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1, x_for=1)


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'",
    )
    return resp


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


def csrf_ok():
    have = session.get("csrf")
    sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token")
    return bool(have and sent and secrets.compare_digest(str(have), str(sent)))

db = DB(os.path.join(DATA_DIR, "eventface.sqlite3"))

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD") or ""

# مفاتيح OAuth قد تكون محفوظة في قاعدة البيانات (تُكتب من مسار /oauth/callback)
for _k in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REFRESH_TOKEN"):
    if not os.environ.get(_k):
        try:
            _v = db.get_setting("oauth_" + _k.lower())
            if _v:
                os.environ[_k] = _v
        except Exception:
            pass


def _deliver_password_to_drive(password):
    """يكتب كلمة السر في ملف نصي في جذر درايف المالك (منفصل عن مجلد الصور)."""
    try:
        from sources import bridge_upload, gas_bridge_config
        url, _tok = gas_bridge_config()
        if not url:
            return False
        folder_id = os.environ.get("NOTES_FOLDER_ID", "root")
        site_url = (os.environ.get("PUBLIC_BASE_URL") or "https://eventface.onrender.com").rstrip("/")
        body = ("كلمة سر لوحة تحكم موقع صور المناسبة\n\n"
                "الرابط: %s\n"
                "كلمة السر: %s\n\n"
                "يمكنك تغييرها من إعدادات الاستضافة.\n" % (site_url, password))
        bridge_upload("كلمة سر الموقع.txt", body.encode("utf-8"),
                      mime="text/plain", folder_ref=folder_id)
        return True
    except Exception as exc:
        print("[eventface] تعذّر حفظ كلمة السر في درايف: %s" % exc, flush=True)
        return False


def _deliver_once(password):
    if _deliver_password_to_drive(password):
        try:
            db.set_setting("password_delivered", "1")
        except Exception:
            pass


def _init_admin_password():
    """كلمة السر: من قاعدة البيانات إن وُجدت، وإلا تُولَّد مرة واحدة وتُسلَّم في درايف."""
    stored = db.get_setting("admin_password")
    if stored and len(stored) == 12 and stored.isdigit():
        if db.get_setting("password_delivered") != "1":
            threading.Thread(target=_deliver_once, args=(stored,), daemon=True).start()
        return stored
    # كلمة سر رقمية من ١٢ رقماً: أسهل كتابةً على الآيباد
    generated = "".join(secrets.choice("0123456789") for _ in range(12))
    db.set_setting("admin_password", generated)
    try:
        persist.save(DATA_DIR)
    except Exception:
        pass
    threading.Thread(target=_deliver_once, args=(generated,), daemon=True).start()
    print("[eventface] وُلّدت كلمة سر جديدة للوحة وسُجّلت", flush=True)
    return generated


ADMIN_PASSWORD = _init_admin_password() or ADMIN_PASSWORD

_engine = None
_engine_lock = threading.Lock()


def engine():
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = FaceEngine()
    return _engine


# --------------------------------------------------------------------------- #
# أدوات
# --------------------------------------------------------------------------- #
def thumb_path(photo_id):
    os.makedirs(THUMB_DIR, exist_ok=True)
    return os.path.join(THUMB_DIR, "%d.jpg" % photo_id)


def _trim_memory():
    """يعيد الذاكرة المحرّرة إلى النظام. numpy و OpenCV يتركان كتلاً كبيرة محجوزة،
    فيصعد استهلاك العملية صورة بعد صورة حتى يقتل النظام الخدمة."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def write_thumb(photo_id, bgr):
    h, w = bgr.shape[:2]
    scale = min(1.0, float(THUMB_MAX_SIDE) / float(max(h, w)))
    if scale < 1.0:
        bgr = cv2.resize(bgr, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
    if ok:
        with open(thumb_path(photo_id), "wb") as fh:
            fh.write(buf.tobytes())


def teaser_path(photo_id):
    d = os.path.join(DATA_DIR, "teasers")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "%d.jpg" % photo_id)


def write_teaser(photo_id, bgr):
    """معاينة صغيرة مموّهة للمعرض: تُظهر أن الصور موجودة دون كشف أي وجه."""
    h, w = bgr.shape[:2]
    scale = min(1.0, float(TEASER_MAX_SIDE) / float(max(h, w)))
    small = cv2.resize(bgr, (max(1, int(w * scale)), max(1, int(h * scale))),
                       interpolation=cv2.INTER_AREA) if scale < 1.0 else bgr
    k = max(3, (int(min(small.shape[:2]) * 0.10) // 2) * 2 + 1)
    blurred = cv2.GaussianBlur(small, (k, k), 0)
    ok, buf = cv2.imencode(".jpg", blurred, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
    if ok:
        with open(teaser_path(photo_id), "wb") as fh:
            fh.write(buf.tobytes())


_AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def ar_digits(value):
    """أرقام عربية-هندية: الصفحة كلها عربية، فلا تخلط الأرقام."""
    return str(value).translate(_AR_DIGITS)


def gallery_preview_enabled():
    """معاينة المعرض في الصفحة الأولى: مطفأة حتى يشغّلها من لوحة التحكم."""
    try:
        return db.get_setting("gallery_preview") == "1"
    except Exception:
        return False


def gallery_preview(ev, limit=GALLERY_PREVIEW):
    """أول صور المعرض لمعاينة الصفحة الأولى (معرّفات فقط)."""
    try:
        rows = db.latest_photos(SID(), limit)
    except Exception:
        return []
    return [int(r["id"]) for r in rows]


# --------------------------------------------------------------------------- #
# صور محظورة: لا تُفهرس ولا تُخدَم أبداً، وتُحذف من الفهرس إن كانت موجودة.
# صورة في مجلد درايف لا يريد صاحبها ظهورها (مثلاً صورة شخص آخر ليست له).
# --------------------------------------------------------------------------- #
BLOCKED_SOURCES = {"1Wx3Ze4BrOFQc-lDBNP-4LwiWkSWiyd_u"}
BLOCKED_NAMES = {"milad-1.jpg"}


def blocked_sources():
    extra = set()
    try:
        stored = db.get_setting("blocked_sources") or ""
    except Exception:
        stored = ""
    for raw in (os.environ.get("BLOCKED_SOURCES", ""), stored):
        for piece in raw.replace(",", "\n").split("\n"):
            piece = piece.strip()
            if piece:
                extra.add(piece)
    return BLOCKED_SOURCES | extra


def _is_blocked(ref):
    if getattr(ref, "source_id", "") in blocked_sources():
        return True
    return (getattr(ref, "name", "") or "").strip().lower() in BLOCKED_NAMES


def _purge_blocked_photos(site_id=ROOT_SITE):
    """يحذف من الفهرس كل صورة محظورة: الصف، الوجوه، الصورة المصغّرة، المعاينة."""
    blocked = blocked_sources()
    removed = []
    try:
        with db._conn() as c:
            rows = c.execute("SELECT id, source_id, name FROM photos WHERE event_id=?",
                             (site_id,)).fetchall()
        for r in rows:
            name = (r["name"] or "").strip().lower()
            if r["source_id"] in blocked or name in BLOCKED_NAMES:
                for path in (thumb_path(r["id"]), teaser_path(r["id"])):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                with db._conn() as c:
                    c.execute("DELETE FROM faces WHERE photo_id=?", (r["id"],))
                    c.execute("DELETE FROM photos WHERE id=?", (r["id"],))
                removed.append(int(r["id"]))
        if removed:
            print("[eventface] purged blocked photos: %s" % removed, flush=True)
    except Exception as exc:
        print("[eventface] purge blocked failed: %s" % exc, flush=True)
    return removed


# --------------------------------------------------------------------------- #
# لا نُثقل الموقع على الضيف: النسخة الاحتياطية تنتظر هدوء الزيارات.
# على ٠.١٥ معالج كان رفع النسخة يتجمّد بالصفحة دقيقتين.
# --------------------------------------------------------------------------- #
BACKUP_IDLE_SECONDS = int(os.environ.get("BACKUP_IDLE_SECONDS", "90"))
BACKUP_MAX_WAIT = int(os.environ.get("BACKUP_MAX_WAIT", "900"))
_last_request_at = [0.0]


@app.before_request
def _mark_activity():
    _last_request_at[0] = time.time()


def _wait_for_quiet(seconds=None, max_wait=None):
    """ينتظر حتى تمرّ ثوانٍ بلا أي طلب، أو ينتهي السقف."""
    seconds = BACKUP_IDLE_SECONDS if seconds is None else int(seconds)
    deadline = time.time() + (BACKUP_MAX_WAIT if max_wait is None else int(max_wait))
    while time.time() < deadline:
        quiet = time.time() - _last_request_at[0]
        if quiet >= seconds:
            return True
        time.sleep(min(5.0, max(1.0, seconds - quiet)))
    return False


def _persist_soon():
    """يحفظ النسخة الاحتياطية بعد هدوء الزيارات، في خيط منفصل، بلا تعطيل أي طلب."""
    if not persist.enabled():
        return

    def run():
        try:
            # انتظار قصير فقط: صفّ مصوّر جديد لازم ينجو من إعادة النشر
            _wait_for_quiet(seconds=15, max_wait=45)
            persist.save(DATA_DIR)
        except Exception as exc:
            print("[eventface] persist soon failed: %s" % exc, flush=True)

    threading.Thread(target=run, daemon=True).start()


def _prune_orphan_files():
    """يحذف مصغّرات ومعاينات لا يملكها الفهرس: كانت تتجمّع وتضخّم النسخة إلى ١٧ ميجا."""
    removed = 0
    try:
        with db._conn() as c:
            keep = {int(r[0]) for r in c.execute("SELECT id FROM photos")}
        for folder in (THUMB_DIR, os.path.join(DATA_DIR, "teasers")):
            if not os.path.isdir(folder):
                continue
            for name in os.listdir(folder):
                if not name.endswith(".jpg"):
                    continue
                stem = name[:-4]
                if stem.isdigit() and int(stem) not in keep:
                    try:
                        os.remove(os.path.join(folder, name))
                        removed += 1
                    except OSError:
                        pass
        if removed:
            print("[eventface] pruned %d orphan thumbnails" % removed, flush=True)
    except Exception as exc:
        print("[eventface] prune orphans failed: %s" % exc, flush=True)
    return removed


def site():
    return db.get_event(SID())


def source_for_event(ev):
    """مصدر صور هذا الموقع. مجلد المصوّر المستأجر يُقرأ كرابط عام أو عبر الجسر."""
    tenant = bool(ev.get("owner_email")) and ev["id"] != ROOT_SITE
    return make_source(ev["source_kind"], ev["source_ref"], tenant=tenant)


def source_for_site(ev):
    return source_for_event(ev)


def public_url():
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if base:
        return base + "/"
    return url_for("home", _external=True)


_index_lock = threading.Lock()


def _index_signature(site_id):
    """بصمة محتوى الفهرس: تتغيّر فقط حين تدخل صورة أو تخرج أو تتغيّر وجوهها."""
    with db._conn() as c:
        rows = c.execute("SELECT id, source_id, n_faces, status FROM photos WHERE event_id=? ORDER BY id",
                         (site_id,)).fetchall()
        nf = c.execute("SELECT COUNT(*) FROM faces WHERE event_id=?", (site_id,)).fetchone()[0]
    h = hashlib.sha256()
    for r in rows:
        h.update(("%s|%s|%s|%s\n" % (r["id"], r["source_id"], r["n_faces"], r["status"])).encode())
    h.update(("faces=%d" % nf).encode())
    return h.hexdigest()


def index_site(site_id=ROOT_SITE, force=False):
    """يفهرس صور المجلد المضبوط. خيط واحد، وواحد في كل مرة."""
    if not _index_lock.acquire(blocking=False):
        return None
    job_id = None
    try:
        ev = db.get_event(site_id)
        if not ev:
            return None
        job_id = db.create_job(site_id)
        try:
            src = source_for_event(ev)
            refs = [r for r in src.list_photos() if not _is_blocked(r)]
        except SourceError as exc:
            db.finish_job(job_id, "error", str(exc))
            return job_id
        db.update_job(job_id, total=len(refs))
        _purge_blocked_photos(site_id)   # صورة محظورة لا تبقى في الفهرس ولو كانت هناك
        eng = engine()
        done = faces_total = skipped = errors = 0
        seen = set()
        for ref in refs:
            if _is_blocked(ref):         # لا تُضاف إلى seen حتى يحذفها prune_photos
                skipped += 1
                done += 1
                db.update_job(job_id, done=done, skipped=skipped)
                continue
            seen.add(ref.source_id)
            if not force and db.photo_status(site_id, ref.source_id) == "ok":
                skipped += 1
                done += 1
                db.update_job(job_id, done=done, skipped=skipped)
                continue
            try:
                data = src.open_for_index(ref.source_id)
                dims = image_size(data)
                if dims and dims[0] * dims[1] > MAX_PHOTO_PIXELS:
                    raise ValueError("الصورة %d×%d أكبر من الحد" % dims)
                img = decode_scaled(data, max_pixels=INDEX_DECODE_PIXELS)
                if img is None:
                    raise ValueError("صيغة غير مدعومة أو ملف تالف")
                del data
                found = eng.detect(img)
                pairs = [(f, eng.embed(img, f)) for f in found]
                pid = db.upsert_photo(site_id, ref.source_id, ref.name,
                                      img.shape[1], img.shape[0], len(found))
                db.replace_faces(pid, site_id, pairs)
                write_thumb(pid, img)
                if site_id == ROOT_SITE:       # معاينة المعرض للمالك فقط، لا لمجلدات المصورين
                    try:
                        write_teaser(pid, img)
                    except Exception:
                        pass
                faces_total += len(pairs)
                del img, pairs
                gc.collect()               # نحرّر ذاكرة الصورة قبل التالية (الذاكرة ٥١٢ ميجا)
                _trim_memory()
                try:                       # قياس الذاكرة الحقيقي لكل صورة
                    import resource
                    print("[eventface] peak_rss_mb=%.0f after %s (done %d/%d)"
                          % (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0,
                             ref.name, done + 1, len(refs)), flush=True)
                except Exception:
                    pass
            except Exception as exc:  # صورة تالفة واحدة لا توقف الفهرسة
                errors += 1
                db.upsert_photo(site_id, ref.source_id, ref.name, 0, 0, 0,
                                status="error", error=str(exc)[:300])
            done += 1
            db.update_job(job_id, done=done, faces=faces_total, skipped=skipped, errors=errors)
        pruned = db.prune_photos(site_id, seen)
        _prune_orphan_files()
        db.finish_job(job_id, "done")
        # الأرشيف يُبنى ويُرفع (~١٧ ميجا) ويهدر ذاكرة كبيرة: لا نحفظ إلا إذا تغيّر محتوى الفهرس فعلاً.
        # «إعادة فهرسة الكل» على صور لم تتغيّر لا تحتاج رفعاً.
        try:
            sig = _index_signature(site_id)
            _sig_key = "index_sig" if site_id == ROOT_SITE else "index_sig:" + site_id
            if sig != db.get_setting(_sig_key):
                # ننتظر هدوء الزيارات قبل النسخ الاحتياطي: لا نجمّد صفحة ضيف
                _wait_for_quiet()
                persist.save(DATA_DIR)
                db.set_setting(_sig_key, sig)
        except Exception as exc:
            print("[eventface] تعذّر حفظ الأرشيف: %s" % exc, flush=True)
        gc.collect()
        _trim_memory()
        return job_id
    finally:
        _index_lock.release()


AUTO_INDEX_SECONDS = int(os.environ.get("AUTO_INDEX_SECONDS", "60"))


def _auto_index_loop():
    """يفهرس أي صورة جديدة في مجلد درايف من تلقاء نفسه، بلا زر وبلا ضغط."""
    time.sleep(25)
    while True:
        try:
            if site():
                index_site(ROOT_SITE, force=False)
        except Exception as exc:
            print("[auto-index] %s" % exc, flush=True)
        time.sleep(max(30, AUTO_INDEX_SECONDS))


threading.Thread(target=_auto_index_loop, daemon=True).start()

_attempts = {}
_attempts_lock = threading.Lock()


def allow_attempt(ip, limit=60, window=3600, bucket="default"):
    """حدّ محاولات لكل عنوان IP لكل نوع طلب."""
    now = time.time()
    key = (bucket, ip)
    with _attempts_lock:
        hits = [t for t in _attempts.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _attempts[key] = hits
            return False
        hits.append(now)
        _attempts[key] = hits
        if len(_attempts) > 1000:
            # الذاكرة ٥١٢ ميجا فقط: نرمي العناوين التي انتهت نافذتها
            for k, v in list(_attempts.items()):
                if not v or now - max(v) > window:
                    _attempts.pop(k, None)
        return True


def _guest_id():
    """معرّف المتصفح من الكوكي، أو نص فارغ إذا ما موجود."""
    return (request.cookies.get(GUEST_COOKIE) or "").strip()[:64]


def _new_guest_id():
    return secrets.token_urlsafe(12)


def _set_guest_cookie(resp):
    """يضيف كوكي معرّف الضيف إن ما كان موجوداً. يقبل رداً عادياً أو (رد، رمز حالة)."""
    if _guest_id():
        return resp
    out = make_response(resp)
    out.set_cookie(GUEST_COOKIE, _new_guest_id(), max_age=180 * 24 * 3600,
                   secure=True, httponly=True, samesite="Lax")
    return out


# --------------------------------------------------------------------------- #
# صفحات الضيف
# --------------------------------------------------------------------------- #
def _render_guest(ev, brand_name, is_tenant=False):
    """صفحة الضيف: نفس التصميم للمالك وللمصوّر المستأجر، والفرق بالاسم والرابط."""
    photos = db.count_photos(ev["id"])
    preview = gallery_preview(ev) if (not is_tenant and gallery_preview_enabled()) else []
    demo_photos = []
    _tok = (request.args.get("demo") or "").strip()
    if _tok:
        _sess = _session_photos(_tok)
        _allowed = _allowed_photos(_sess)
        for _pid in list(_allowed)[:12]:
            demo_photos.append({"id": _pid,
                                "thumb": url_for("serve_thumb", token=_tok, photo_id=_pid),
                                "download": url_for("serve_download", token=_tok, photo_id=_pid)})
    resp = make_response(render_template(
        "guest.html", event=ev, brand=brand_name, photo_count=photos,
        preview=preview, credit_name=CREDIT_NAME,
        photo_count_ar=ar_digits(photos), demo_photos=demo_photos,
        is_tenant=is_tenant,
        api_url=("/api/e/%s/match" % ev["id"]),
        site_url=(tenant_public_url(ev["id"]) if is_tenant else public_url()),
        theme=(request.args.get("theme") or "").strip()[:12]))
    return _set_guest_cookie(resp)


@app.get("/")
def home():
    ev = site()
    if not ev:
        return _set_guest_cookie(make_response(render_template("setup.html", brand=BRAND)))
    _use_site(ROOT_SITE)
    return _render_guest(ev, BRAND, False)


# --------------------------------------------------------------------------- #
# المصوّر المستأجر: صفحته للزباين، باركوده، ولوحته
# --------------------------------------------------------------------------- #
@app.get("/<slug>")
def tenant_home(slug):
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    if not ev.get("active"):
        return render_template("tenant_off.html", name=ev["name"]), 403
    _use_site(ev["id"])
    try:
        db.bump_visit(ev["id"], _guest_id())
    except Exception:
        pass
    return _render_guest(ev, ev["name"], True)


@app.get("/<slug>/qr")
def tenant_qr_page(slug):
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    return render_template("qr.html", event=ev, brand=ev["name"],
                           url=tenant_public_url(ev["id"]),
                           png_url=url_for("tenant_qr_png", slug=ev["id"]))


@app.get("/<slug>/qr.png")
def tenant_qr_png(slug):
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    img = qrcode.make(tenant_public_url(ev["id"]), box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    if request.args.get("download"):
        return send_file(buf, mimetype="image/png", max_age=0, as_attachment=True,
                         download_name="eventface-%s.png" % ev["id"])
    return send_file(buf, mimetype="image/png", max_age=3600)


def _oauth_setup_key():
    """مفتاح الإعداد: نفس مفتاح الجسر السري، وهو بيد الخادم فقط."""
    return (os.environ.get("GAS_TOKEN") or "").strip()


def _oauth_start_allowed():
    """بدء الإعداد يحتاج جلسة أدمن، أو مفتاح الجسر عبر ?k=."""
    if session.get("admin"):
        return True
    k = (request.args.get("k") or "").strip()
    ref = _oauth_setup_key()
    return bool(k and ref and secrets.compare_digest(k, ref))


@app.get("/oauth/start")
def oauth_start():
    """يبدأ موافقة Google مرة واحدة، ويرجع الرمز إلى هذا الموقع نفسه."""
    if not _oauth_start_allowed():
        return redirect(url_for("admin_login"))
    # مرة واحدة: تمرير المفاتيح عبر رابط إداري لحفظها في قاعدة البيانات (بدون لوحة الاستضافة)
    _cid = (request.args.get("cid") or "").strip()
    _csec = (request.args.get("csec") or "").strip()
    if _cid and _csec:
        db.set_setting("oauth_google_oauth_client_id", _cid)
        db.set_setting("oauth_google_oauth_client_secret", _csec)
        os.environ["GOOGLE_OAUTH_CLIENT_ID"] = _cid
        os.environ["GOOGLE_OAUTH_CLIENT_SECRET"] = _csec
    cid = (os.environ.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    if not cid:
        return _admin_page(error="مفاتيح OAuth غير موجودة على الخادم."), 400
    cb_url = public_url().rstrip("/") + "/oauth/callback"
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state
    params = {
        "client_id": cid,
        "redirect_uri": cb_url,
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/drive.readonly",
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params))


@app.get("/oauth/callback")
def oauth_callback():
    """يستلم الرمز، يستبدله بـ refresh token، ويحفظه في قاعدة البيانات."""
    want = session.pop("oauth_state", None)
    got = (request.args.get("state") or "").strip()
    if not (want and got and secrets.compare_digest(str(want), got)):
        return _admin_page(error="طلب غير صالح: الحالة لا تطابق. ابدأ الإعداد من جديد."), 400
    code = (request.args.get("code") or "").strip()
    err = (request.args.get("error") or "").strip()
    if err:
        return _admin_page(error="رفض Google الطلب: %s" % err), 400
    if not code:
        return _admin_page(error="لم يصل رمز من Google."), 400
    cid = (os.environ.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    csec = (os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    if not (cid and csec):
        return _admin_page(error="مفاتيح OAuth غير موجودة على الخادم."), 400
    import requests as _rq
    try:
        r = _rq.post("https://oauth2.googleapis.com/token", timeout=30, data={
            "code": code, "client_id": cid, "client_secret": csec,
            "redirect_uri": public_url().rstrip("/") + "/oauth/callback",
            "grant_type": "authorization_code"})
        tok = r.json()
    except Exception as exc:
        return _admin_page(error="تعذّر تبديل الرمز: %s" % exc), 502
    rt = (tok.get("refresh_token") or "").strip()
    if not rt:
        return _admin_page(error="لم يصل refresh token من Google. أعد المحاولة."), 502
    db.set_setting("oauth_google_oauth_client_id", cid)
    db.set_setting("oauth_google_oauth_client_secret", csec)
    db.set_setting("oauth_google_oauth_refresh_token", rt)
    os.environ["GOOGLE_OAUTH_CLIENT_ID"] = cid
    os.environ["GOOGLE_OAUTH_CLIENT_SECRET"] = csec
    os.environ["GOOGLE_OAUTH_REFRESH_TOKEN"] = rt
    print("[eventface] oauth refresh token stored; Drive direct read enabled", flush=True)
    return _admin_page(error=None)


@app.get("/privacy")
def privacy_page():
    """صفحة خصوصية بسيطة: مطلوبة لتفعيل تطبيق OAuth، ومفيدة للضيوف أيضاً."""
    html = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>الخصوصية — {{ brand }}</title>
<style>body{font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif;background:#1b1024;color:#f3ecf7;
max-width:760px;margin:0 auto;padding:28px 20px;line-height:1.9}h1{color:#e6c86e;font-size:24px}
h2{color:#e6c86e;font-size:18px;margin-top:26px}a{color:#e6c86e}</style></head><body>
<h1>سياسة الخصوصية</h1>
<p>هذا موقع صور مناسبة. يبحث الضيف بصورة سيلفي عن صوره التي التقطها المصوّر، لا أكثر.</p>
<h2>ما الذي نجمعه</h2>
<ul>
<li>الصورة التي يرفعها الضيف للبحث. تُستخدم لاستخراج بصمة الوجه ومقارنتها بصور المناسبة، ثم تُهمَل ولا تُحفظ.</li>
<li>بصمات الوجوه للصور المرفوعة في مجلد المناسبة، محفوظة على الخادم لغرض المطابقة فقط.</li>
<li>معرّف متصفح عشوائي في كوكي، لتنظيم عدد المحاولات ومنع الإساءة.</li>
</ul>
<h2>ما الذي لا نجمعه</h2>
<p>لا أسماء، لا بريد إلكتروني، لا أرقام هواتف، لا تتبّع إعلاني، ولا بيع لأي بيانات.</p>
<h2>الصور</h2>
<p>الصور تُقرأ من مجلد خاص في درايف يملكه المصوّر، ولا تُشارَك روابطها مع أحد. كل صورة تُقدَّم عبر الموقع
برابط موقّع ينتهي بعد مدة، ويُفحص في كل طلب.</p>
<h2>الحذف</h2>
<p>لطلب حذف صورة أو بصمة وجه، تواصل مع المصوّر عبر زر إنستغرام في صفحة الموقع.</p>
<p style="opacity:.7;margin-top:30px">آخر تحديث: {{ updated }}</p>
</body></html>"""
    return make_response(html, 200, {"Content-Type": "text/html; charset=utf-8"})


@app.get("/qr")
def qr_page():
    ev = site() or {"name": SITE_NAME, "id": ROOT_SITE}
    return render_template("qr.html", event=ev, brand=BRAND, url=public_url(),
                           png_url=url_for("qr_png", event_id=ev.get("id", ROOT_SITE)))


@app.get("/qr.png")
def qr_png():
    img = qrcode.make(public_url(), box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", max_age=3600)


# --------------------------------------------------------------------------- #
# البحث
# --------------------------------------------------------------------------- #
def _do_match(ev):
    ip = _client_ip()
    gid = _guest_id()
    # سقف عالٍ لعنوان IP واحد: القاعة كلها على واي فاي واحد
    if not allow_attempt(ip, limit=MATCH_PER_IP, window=60, bucket="match_ip:%s" % SID()):
        return jsonify({"ok": False, "error": "rate",
                        "message": "محاولات كثيرة على نفس الشبكة. انتظر نصف دقيقة ثم أعد المحاولة."}), 429
    # حد لكل متصفح مربوط بالـ IP: كوكي جديد لا يصفّر العدّاد
    if not allow_attempt("%s|%s" % (ip, gid or "nocookie"),
                         limit=MATCH_PER_BROWSER, window=60, bucket="match_gid:%s" % SID()):
        return jsonify({"ok": False, "error": "rate",
                        "message": "محاولات كثيرة. انتظر قليلاً ثم أعد المحاولة."}), 429
    # السيلفي يبقى في الذاكرة فقط: نتجنّب multipart لأن الملفات الكبيرة فيه
    # تُخزَّن في ملف مؤقت على القرص أثناء الطلب. الجسم الخام يُقرأ إلى الذاكرة.
    t_start = time.time()
    file = request.files.get("selfie")
    if file is not None:
        data = file.read()
    else:
        data = request.get_data(cache=False)
    if not data:
        return jsonify({"ok": False, "error": "empty", "message": "الصورة فارغة"}), 400
    # الذاكرة: طلبان ثقيلان في وقت واحد كحد أقصى، وفكّ بحجم صغير.
    # كان فكّ السيلفي يصل ١٦ ميغابكسل (٤٨ ميجا للطلب)، وأربعة طلبات متزامنة
    # ترفع الذروة إلى ٤٤٣ ميجا على حاوية سعتها ٥١٢ ميجا، فتُقتل الخدمة.
    # انتظار قصير: الخيط لا يُحتجز طويلاً حتى تبقى صفحة الضيف سريعة تحت الزحمة
    if not _match_slots.acquire(timeout=8):
        return jsonify({"ok": False, "error": "busy",
                        "message": "الموقع مزدحم شوي هاللحظة. اضغط ابدأ مرة ثانية بعد ثوانٍ."}), 503
    try:
        img = decode_image(data, max_pixels=MATCH_DECODE_PIXELS)
        t_decode = time.time()
        if img is None:
            return jsonify({"ok": False, "error": "decode",
                            "message": "تعذر قراءة الصورة. جرّب صورة أصغر أو أوضح."}), 400
        h, w = img.shape[:2]
        if max(h, w) > 1600:
            scale = 1600.0 / float(max(h, w))
            img = cv2.resize(img, (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                             interpolation=cv2.INTER_AREA)

        eng = engine()
        faces = eng.detect(img)
        if not faces:
            return jsonify({"ok": True, "count": 0, "reason": "no_face",
                            "message": "لم نجد وجهاً واضحاً في الصورة. جرّب صورة أقرب وبإضاءة أفضل."})
        t_detect = time.time()
        faces.sort(key=lambda f: f.area, reverse=True)
        n_faces = len(faces)
        query = eng.embed(img, faces[0])
        t_embed = time.time()
    finally:
        img = None
        faces = None
        data = None
        _match_slots.release()
        _trim_memory()          # نعيد الذاكرة المحرّرة إلى النظام فوراً

    pids, mat, _boxes = db.event_embeddings(SID())
    t_db = time.time()
    if len(pids) == 0:
        return jsonify({"ok": True, "count": 0, "reason": "empty",
                        "message": "الصور لسه ما انفهرست. جرّب بعد قليل."})

    sims = cosine(query, mat)
    t_cos = time.time()
    best = {}
    for pid, s in zip(pids, sims):
        s = float(s)
        if s > best.get(pid, -2.0):
            best[pid] = s

    threshold = float(ev["threshold"])
    hits = [(pid, s) for pid, s in best.items() if s >= threshold]
    hits.sort(key=lambda x: -x[1])
    try:                                   # أرقام لوحة المصوّر
        db.bump_search(SID())
        if hits:
            db.bump_match(SID())
    except Exception:
        pass

    photo_ids = [pid for pid, _ in hits]
    photos = db.photos_by_ids(photo_ids)
    token = _make_token([(pid, _pid_hash(photos[pid]["source_id"]))
                         for pid in photo_ids if pid in photos])
    items = []
    for pid, score in hits:
        p = photos.get(pid)
        if not p:
            continue
        items.append({"id": pid,
                      "thumb": url_for("serve_thumb", token=token, photo_id=pid),
                      "download": url_for("serve_download", token=token, photo_id=pid),
                      "score": round(score, 4),
                      # درجة عالية = «صورك»، درجة قريبة من الحد = «يمكن تكون هذي بعد»
                      "group": "strong" if score >= STRONG_THRESHOLD else "maybe"})
    strong_count = sum(1 for i in items if i["group"] == "strong")
    maybe_count = len(items) - strong_count
    note = None
    if n_faces > 1:
        note = ("لقينا %d وجوه بصورتك، فبحثنا بالوجه الأكبر. "
                "إذا ما طلعت صورك، جرّب صورة لك وحدك." % n_faces)
    try:
        print("[eventface] match ms: decode=%.0f detect=%.0f embed=%.0f db=%.0f cos=%.0f total=%.0f rows=%d"
              % ((t_decode - t_start) * 1000, (t_detect - t_decode) * 1000,
                 (t_embed - t_detect) * 1000, (t_db - t_embed) * 1000,
                 (t_cos - t_db) * 1000, (time.time() - t_start) * 1000, len(pids)), flush=True)
    except Exception:
        pass
    return jsonify({"ok": True, "count": len(items), "token": token, "photos": items,
                    "zip": url_for("serve_zip", token=token) if items else None,
                    "faces_in_selfie": n_faces,
                    "strong_count": strong_count, "maybe_count": maybe_count,
                    "note": note, "strong_threshold": STRONG_THRESHOLD,
                    "best_score": round(max(best.values()), 4) if best else None,
                    "threshold": threshold})


@app.post("/api/match")
def api_match():
    ev = site()
    if not ev:
        return jsonify({"ok": False, "error": "not_ready",
                        "message": "الموقع لسه ما تجهّز."}), 503
    return _set_guest_cookie(_do_match(ev))


@app.post("/api/e/<event_id>/match")
def api_match_legacy(event_id):
    """بحث الضيف لموقع معيّن: /api/e/<slug>/match. كل موقع يبحث بمجلد صاحبه فقط."""
    ev = tenant_by_slug(event_id)
    if not ev:
        if (event_id or "") != ROOT_SITE:
            return jsonify({"ok": False, "error": "not_found",
                            "message": "هذا الرابط غير موجود."}), 404
        ev = site()
        if not ev:
            return jsonify({"ok": False, "error": "not_ready",
                            "message": "الموقع لسه ما تجهّز."}), 503
    elif not ev.get("active"):
        return jsonify({"ok": False, "error": "off",
                        "message": "هذا الرابط موقوف حالياً."}), 403
    _use_site(ev["id"])
    return _do_match(ev)


def _sign_key():
    return app.secret_key.encode() if isinstance(app.secret_key, str) else app.secret_key


def _pid_hash(source_id):
    """بصمة قصيرة لمعرّف الملف في درايف: تربط الرمز بالصورة نفسها لا برقم صفّها."""
    return hashlib.sha256(str(source_id).encode()).hexdigest()[:10]


def _make_token(pairs, ttl=GUEST_SESSION_TTL):
    """رمز تحميل بلا حالة: (معرّف الصف، بصمة الملف) + وقت الانتهاء + توقيع."""
    exp = int(time.time()) + int(ttl)
    raw = "%s.%d" % (",".join("%d:%s" % (int(i), h) for i, h in pairs), exp)
    sig = hmac.new(_sign_key(), raw.encode(), hashlib.sha256).digest()
    return (base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=") + "." +
            base64.urlsafe_b64encode(sig).decode().rstrip("="))


def _read_token(token):
    """يتحقق من التوقيع والانتهاء. يعمل بعد إعادة التشغيل والسكون."""
    try:
        p, s_ = token.split(".", 1)
        raw = base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)).decode()
        sig = base64.urlsafe_b64decode(s_ + "=" * (-len(s_) % 4))
        if not hmac.compare_digest(sig, hmac.new(_sign_key(), raw.encode(), hashlib.sha256).digest()):
            return None
        ids_s, exp_s = raw.rsplit(".", 1)
        if int(exp_s) < time.time():
            return None
        pairs = []
        for chunk in ids_s.split(","):
            if not chunk:
                continue
            pid, h = chunk.split(":", 1)
            pairs.append((int(pid), h))
        return {"pairs": pairs, "photo_ids": [i for i, _ in pairs], "expires": int(exp_s)}
    except Exception:
        return None


def _allowed_photos(sess):
    """الصور المسموحة لهذا الرمز فقط: يجب أن تطابق بصمة الملف أيضاً."""
    rows = db.photos_by_ids(sess["photo_ids"])
    out = {}
    for pid, h in sess.get("pairs", []):
        row = rows.get(pid)
        if row and _pid_hash(row["source_id"]) == h:
            out[pid] = row
    return out


def _session_photos(token):
    sess = _read_token(token)
    if not sess:
        abort(410)
    return sess


@app.post("/api/share/<token>/<int:photo_id>")
def api_share(token, photo_id):
    """يرجع رابطاً لصورة واحدة فقط، حتى لا تشارك الصورةُ كل صور الضيف."""
    sess = _session_photos(token)
    allowed = _allowed_photos(sess)
    if photo_id not in allowed:
        abort(403)
    p = allowed[photo_id]
    one = _make_token([(photo_id, _pid_hash(p["source_id"]))])
    return jsonify({"ok": True,
                    "url": url_for("serve_download", token=one, photo_id=photo_id, _external=True)})


@app.get("/g/<int:photo_id>")
def serve_teaser(photo_id):
    """معاينة مموّهة عامة: بلا رمز، وبلا كشف وجه."""
    # معاينة المعرض مطفأة افتراضياً: لا تُخدَم أي معاينة ما دامت مطفأة.
    if not gallery_preview_enabled():
        abort(404)
    if photo_id <= 0 or photo_id >= 2 ** 63:      # معرّف خارج المدى: ٤٠٤ لا ٥٠٠
        abort(404)
    if not allow_attempt(_client_ip(), limit=120, window=60, bucket="teaser"):
        abort(429)
    path = teaser_path(photo_id)
    p = db.photo(photo_id)
    if not p or p.get("event_id") != ROOT_SITE:      # صور المصورين ما تنعرض في معاينة المالك
        abort(404)
    if not os.path.exists(path):
        ev = site()
        if not ev or p.get("status") != "ok":
            abort(404)
        try:
            img = decode_image(source_for_site(ev).open_for_index(p["source_id"]))
        except Exception:
            abort(502)
        if img is None:
            abort(502)
        write_teaser(photo_id, img)
    return send_file(path, mimetype="image/jpeg", max_age=86400)


@app.get("/p/<token>/<int:photo_id>")
def serve_thumb(token, photo_id):
    sess = _session_photos(token)
    allowed = _allowed_photos(sess)
    if photo_id not in allowed:
        abort(403)
    p = allowed[photo_id]
    ev = db.get_event(p["event_id"]) if p else None
    if not ev or not p:
        abort(404)
    path = thumb_path(photo_id)
    if not os.path.exists(path):
        img = decode_image(source_for_site(ev).open_for_index(p["source_id"]))
        if img is None:
            abort(502)
        write_thumb(photo_id, img)
    return send_file(path, mimetype="image/jpeg", max_age=86400)


@app.get("/p/<token>/<int:photo_id>/download")
def serve_download(token, photo_id):
    sess = _session_photos(token)
    allowed = _allowed_photos(sess)
    if photo_id not in allowed:
        abort(403)
    p = allowed[photo_id]
    ev = db.get_event(p["event_id"]) if p else None
    if not ev or not p:
        abort(404)
    data = source_for_site(ev).open(p["source_id"])
    return send_file(io.BytesIO(data), mimetype="application/octet-stream",
                     as_attachment=True, download_name="photo-%d.jpg" % photo_id,
                     max_age=0)


@app.get("/p/<token>/zip")
def serve_zip(token):
    """ملف واحد فيه كل صور الضيف.

    يُبنى على القرص لا في الذاكرة: خمسون صورة كاملة الحجم تعني مئات الميغابايت،
    والذاكرة ٥١٢ ميجا فقط. نكتب الملف في DATA_DIR ثم نرسله بالتدريج ونحذفه بعد الإرسال.
    """
    sess = _session_photos(token)
    photos = _allowed_photos(sess)
    ev = None
    for _p in photos.values():
        ev = db.get_event(_p["event_id"])
        break
    if not ev:
        abort(404)
    if not allow_attempt(_client_ip(), limit=ZIP_PER_MIN, window=60, bucket="zip"):
        abort(429)
    src = source_for_site(ev)
    zdir = ZIP_DIR
    try:
        os.makedirs(zdir, exist_ok=True)
    except Exception:
        zdir = tempfile.gettempdir()
    # نظّف ملفات قديمة من محاولات سابقة
    try:
        for name in os.listdir(zdir):
            fp = os.path.join(zdir, name)
            if name.startswith("zip-") and os.path.exists(fp) and (time.time() - os.path.getmtime(fp)) > 3600:
                os.remove(fp)
    except Exception:
        pass
    path = os.path.join(zdir, "zip-%d-%s.zip" % (int(time.time()), secrets.token_hex(6)))
    used = set()
    total = 0
    written = 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for pid in sess["photo_ids"]:
            if written >= ZIP_MAX_PHOTOS:
                break
            p = photos.get(pid)
            if not p:
                continue
            try:
                data = src.open(p["source_id"])
            except SourceError:
                continue
            if total + len(data) > ZIP_MAX_BYTES:
                break
            name = "photo-%d.jpg" % pid
            base, ext = os.path.splitext(name)
            candidate, i = name, 1
            while candidate in used:
                candidate = "%s-%d%s" % (base, i, ext)
                i += 1
            used.add(candidate)
            zf.writestr(candidate, data)
            total += len(data)
            written += 1
            del data
    try:
        import resource
        print("[eventface] zip built: %d photos, %.1f MB, peak_rss_mb=%.0f"
              % (written, total / 1048576.0,
                 resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0), flush=True)
    except Exception:
        pass
    resp = send_file(path, mimetype="application/zip", as_attachment=True,
                     download_name="my-photos.zip", max_age=0)

    @resp.call_on_close
    def _cleanup():
        try:
            os.remove(path)
        except Exception:
            pass

    return resp


# --------------------------------------------------------------------------- #
# لوحة التحكم
# --------------------------------------------------------------------------- #
@app.get("/admin/login")
def admin_login():
    return render_template("login.html", brand=BRAND, error=None,
                           has_passkey=db.count_passkeys() > 0)


@app.post("/admin/login")
def admin_login_post():
    ip = _client_ip()
    keys = ("ip:%s" % ip, "acct:admin")
    locked = max(_login_locked_for(k) for k in keys)
    if locked:
        return render_template("login.html", brand=BRAND, has_passkey=db.count_passkeys() > 0,
                               error="تم إيقاف المحاولات مؤقتاً بعد ١٠ كلمات سر خاطئة. "
                                     "جرّب بعد %d دقيقة، أو ادخل بالبصمة." % max(1, locked // 60)), 429
    if not allow_attempt(ip, limit=LOGIN_PER_IP, window=60, bucket="login"):
        return render_template("login.html", brand=BRAND, has_passkey=db.count_passkeys() > 0,
                               error="محاولات كثيرة. انتظر دقيقة ثم أعد المحاولة."), 429
    if not csrf_ok():
        return render_template("login.html", brand=BRAND, has_passkey=db.count_passkeys() > 0,
                               error="انتهت الصفحة، أعد تحميلها وحاول مرة ثانية."), 400
    if secrets.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
        for k in keys:
            _login_clear(k)
        session["admin"] = True
        session.pop("csrf", None)
        return redirect(url_for("admin_home"))
    for k in keys:
        _login_note_failure(k)
    left = LOGIN_MAX_FAILS - (_login_fails.get("acct:admin", {}).get("count") or 0)
    return render_template("login.html", brand=BRAND, has_passkey=db.count_passkeys() > 0,
                           error="كلمة السر غير صحيحة. بقي %d محاولات قبل الإيقاف المؤقت." % max(1, left)), 401


@app.post("/admin/logout")
def admin_logout():
    if not csrf_ok():
        abort(400)
    session.pop("admin", None)
    return redirect(url_for("admin_login"))


def admin_required(fn):
    def wrapper(*a, **kw):
        if not session.get("admin"):
            return redirect(url_for("admin_login"))
        return fn(*a, **kw)
    wrapper.__name__ = fn.__name__
    return wrapper


def _passkey_rows():
    """قائمة المفاتيح المسجّلة: متى أُنشئت، آخر استخدام، والجهاز الذي سجّلها."""
    out = []
    try:
        for r in db.list_passkeys():
            created = r.get("created_at")
            used = r.get("last_used")
            out.append({
                "cred_id": r["cred_id"],
                "label": (r.get("label") or "").strip(),
                "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(created)) if created else "",
                "last_used": time.strftime("%Y-%m-%d %H:%M", time.localtime(used)) if used else "لم يُستخدم بعد",
            })
    except Exception as exc:
        print("[eventface] passkey list failed: %s" % exc, flush=True)
    return out


def _admin_page(error=None):
    ev = site()
    return render_template("admin.html", brand=BRAND, event=ev, url=public_url(),
                           job=db.latest_job(SID()), default_threshold=DEFAULT_THRESHOLD,
                           site_name=SITE_NAME, error=error,
                           photo_count=(db.count_photos(SID()) if ev else 0),
                           face_count=(db.count_faces(SID()) if ev else 0),
                           passkeys=_passkey_rows())


@app.get("/admin")
@admin_required
def admin_home():
    return _admin_page()


@app.post("/admin/folder")
@admin_required
def admin_set_folder():
    """يحفظ رابط المجلد. لا يغيّر رابط الضيف ولا الباركود أبداً."""
    if not csrf_ok():
        abort(400)
    ref = (request.form.get("ref") or "").strip()
    kind = (request.form.get("kind") or "drive").strip()
    name = (request.form.get("name") or SITE_NAME).strip() or SITE_NAME
    try:
        threshold = float(request.form.get("threshold") or DEFAULT_THRESHOLD)
    except ValueError:
        threshold = DEFAULT_THRESHOLD
    if not ref:
        return _admin_page(error="حط رابط مجلد درايف أول."), 400
    try:
        src = make_source(kind, ref)
        src.list_photos()          # تحقق فوري: هل المجلد مقروء وفيه صور؟
    except SourceError as exc:
        return _admin_page(error=str(exc)), 400
    ev = site()
    if ev:
        db.update_site(SID(), name, kind, ref, threshold)
    else:
        db.create_event(SID(), name, kind, ref, threshold)
    # الإعدادات جزء من قاعدة البيانات: بدون هذا تُفقد الحساسية عند أول إعادة نشر
    _persist_soon()
    return redirect(url_for("admin_home"))


@app.post("/admin/index")
@admin_required
def admin_index():
    if not csrf_ok():
        abort(400)
    ev = site()
    if not ev:
        return jsonify({"ok": False, "error": "no_folder",
                        "message": "حط رابط المجلد أول."}), 400
    if _index_lock.locked():
        return jsonify({"ok": False, "error": "busy", "message": "هناك فهرسة تعمل الآن"}), 409
    force = request.form.get("force") == "1"
    threading.Thread(target=index_site, args=(SID(), force), daemon=True).start()
    return jsonify({"ok": True})


@app.get("/api/progress")
def api_progress():
    """حالة الفهرسة: للمشرف فقط. كانت عامة وتكشف عدد الصور وحالة الفهرسة لأي زائر."""
    if not session.get("admin"):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    ev = site()
    if not ev:
        return jsonify({"ok": True, "indexed": 0, "total": 0, "indexing": False})
    job = db.latest_job(SID()) or {}
    indexed = db.count_photos(SID())
    total = int(job.get("total") or 0)
    if total < indexed:
        total = indexed
    return jsonify({"ok": True, "indexed": indexed, "total": total,
                    "indexing": job.get("state") == "running"})


@app.get("/api/admin/status")
@admin_required
def admin_status():
    rss = None
    rss_now = None
    try:
        import resource
        rss = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0)
    except Exception:
        pass
    try:
        with open("/proc/self/statm") as fh:
            rss_now = round(int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576.0)
    except Exception:
        pass
    try:
        from sources import oauth_credentials, service_account_info
        if oauth_credentials() is not None:
            drive_mode = "oauth"
        elif service_account_info():
            drive_mode = "service_account"
        elif os.environ.get("GAS_URL"):
            drive_mode = "bridge"
        else:
            drive_mode = "public"
    except Exception:
        drive_mode = "unknown"
    return jsonify({"job": db.latest_job(SID()), "event": site(),
                    "photos": db.count_photos(SID()), "faces": db.count_faces(SID()),
                    "peak_rss_mb": rss, "rss_mb": rss_now, "drive_mode": drive_mode})


@app.post("/admin/gallery-preview")
@admin_required
def admin_gallery_preview():
    """تشغيل/إطفاء معاينة المعرض في صفحة الضيف."""
    if not csrf_ok():
        abort(400)
    db.set_setting("gallery_preview", "1" if request.form.get("on") == "1" else "0")
    return redirect(url_for("admin_home"))


@app.post("/admin/threshold")
@admin_required
def admin_threshold():
    if not csrf_ok():
        abort(400)
    ev = site()
    if ev:
        try:
            db.set_threshold(SID(), float(request.form.get("threshold")))
            _persist_soon()
        except (TypeError, ValueError):
            pass
    return redirect(url_for("admin_home"))


# --------------------------------------------------------------------------- #
# لوحة المصوّر: رابطه، باركوده، مجلده، وأرقامه
# --------------------------------------------------------------------------- #
def _panel_ok(ev):
    return session.get("tenant") == ev["id"]


def _render_panel(ev, error=None, notice=None):
    return render_template("panel.html", event=ev, error=error, notice=notice,
                           url=tenant_public_url(ev["id"]),
                           job=db.latest_job(ev["id"]),
                           photo_count=db.count_photos(ev["id"]),
                           face_count=db.count_faces(ev["id"]),
                           stats=db.stats_for(ev["id"]),
                           default_threshold=DEFAULT_THRESHOLD,
                           support_phone=SUPPORT_PHONE)


@app.get("/<slug>/panel")
def tenant_panel(slug):
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    if not _panel_ok(ev):
        return render_template("panel_login.html", event=ev, error=None)
    return _render_panel(ev)


@app.post("/<slug>/panel/login")
def tenant_panel_login(slug):
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    ip = _client_ip()
    keys = ("ip:%s" % ip, "tenant:%s" % ev["id"])
    locked = max(_login_locked_for(k) for k in keys)
    if locked:
        return render_template("panel_login.html", event=ev,
                               error="تم إيقاف المحاولات مؤقتاً. جرّب بعد %d دقيقة."
                                     % max(1, locked // 60)), 429
    if not allow_attempt(ip, limit=LOGIN_PER_IP, window=60, bucket="tenant_login"):
        return render_template("panel_login.html", event=ev,
                               error="محاولات كثيرة. انتظر دقيقة ثم أعد المحاولة."), 429
    if not csrf_ok():
        return render_template("panel_login.html", event=ev,
                               error="انتهت الصفحة، أعد تحميلها وحاول مرة ثانية."), 400
    pw = request.form.get("password", "")
    if ev.get("pass_hash") and check_password_hash(ev["pass_hash"], pw):
        for k in keys:
            _login_clear(k)
        session["tenant"] = ev["id"]
        session.pop("csrf", None)
        return redirect(url_for("tenant_panel", slug=ev["id"]))
    for k in keys:
        _login_note_failure(k)
    return render_template("panel_login.html", event=ev, error="كلمة السر غير صحيحة"), 401


@app.post("/<slug>/panel/logout")
def tenant_panel_logout(slug):
    if not csrf_ok():
        abort(400)
    session.pop("tenant", None)
    return redirect(url_for("tenant_panel", slug=slug))


@app.post("/<slug>/panel/folder")
def tenant_panel_folder(slug):
    """يحفظ رابط مجلد المصوّر واسمه. لا يغيّر رابطه ولا باركوده."""
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    if not _panel_ok(ev):
        abort(403)
    if not csrf_ok():
        abort(400)
    ref = (request.form.get("ref") or "").strip()
    name = (request.form.get("name") or ev["name"]).strip()[:60] or ev["name"]
    try:
        threshold = float(request.form.get("threshold") or ev["threshold"])
    except (TypeError, ValueError):
        threshold = float(ev["threshold"])
    threshold = min(0.8, max(0.2, threshold))
    if not ref:
        return _render_panel(ev, error="حط رابط مجلد درايف أول."), 400
    try:
        make_source("drive", ref, tenant=True).list_photos()
    except SourceError as exc:
        return _render_panel(ev, error=str(exc)), 400
    db.set_tenant_folder(ev["id"], "drive", ref, name=name, threshold=threshold)
    _persist_soon()
    return _render_panel(ev, notice="انحفظ المجلد. اضغط «فهرسة الجديد» ليدخل الفهرس.")


@app.post("/<slug>/panel/index")
def tenant_panel_index(slug):
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    if not _panel_ok(ev):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    if not csrf_ok():
        abort(400)
    if not ev.get("source_ref"):
        return jsonify({"ok": False, "message": "حط رابط المجلد أول."}), 400
    if _index_lock.locked():
        return jsonify({"ok": False, "error": "busy",
                        "message": "هناك فهرسة تعمل الآن، جرّب بعد قليل."}), 409
    force = request.form.get("force") == "1"
    threading.Thread(target=index_site, args=(ev["id"], force), daemon=True).start()
    return jsonify({"ok": True})


@app.get("/<slug>/panel/status")
def tenant_panel_status(slug):
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    if not _panel_ok(ev):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    job = db.latest_job(ev["id"]) or {}
    indexed = db.count_photos(ev["id"])
    total = max(int(job.get("total") or 0), indexed)
    return jsonify({"ok": True, "indexed": indexed, "total": total,
                    "faces": db.count_faces(ev["id"]),
                    "indexing": job.get("state") == "running",
                    "state": job.get("state") or "", "message": job.get("message") or "",
                    "stats": db.stats_for(ev["id"]),
                    "active": int(ev.get("active") or 0)})


# --------------------------------------------------------------------------- #
# تسجيل مصوّر جديد: يلصق مجلده، يختار رابطه، ويستلم باركوده
# --------------------------------------------------------------------------- #
def join_code():
    """رمز الدعوة المعتمد: ما يحفظه المالك في لوحته، وإلا متغيّر البيئة JOIN_CODE."""
    try:
        stored = (db.get_setting("join_code") or "").strip()
    except Exception:
        stored = ""
    return stored or JOIN_CODE_ENV


def join_code_source():
    """يرجّع panel إذا الرمز محفوظ من اللوحة، وenv إذا جاي من إعدادات السيرفر."""
    try:
        if (db.get_setting("join_code") or "").strip():
            return "panel"
    except Exception:
        pass
    return "env" if JOIN_CODE_ENV else ""


def signup_open():
    """التسجيل مفتوح بس لمن عنده رمز دعوة. بلا رمز يبقى مقفول."""
    return bool(join_code())


def join_code_ok(sent):
    want = join_code()
    if not want:
        return False
    return secrets.compare_digest(want.lower(), (sent or "").strip().lower())


def _join_page(error=None, form=None):
    return render_template("join.html", brand=BRAND, error=error, form=form or {},
                           max_tenants=MAX_TENANTS,
                           tenant_count=len(db.list_tenants()),
                           signup_open=signup_open(),
                           support_phone=SUPPORT_PHONE)


@app.get("/join")
def join_page():
    return _join_page()


@app.post("/join")
def join_post():
    ip = _client_ip()
    if not allow_attempt(ip, limit=SIGNUP_PER_IP, window=3600, bucket="join"):
        return _join_page(error="محاولات كثيرة من هذا الجهاز. جرّب بعد ساعة."), 429
    if not csrf_ok():
        return _join_page(error="انتهت الصفحة، أعد تحميلها وحاول مرة ثانية."), 400
    form = {k: (request.form.get(k) or "").strip() for k in ("name", "email", "ref", "slug")}
    password = request.form.get("password") or ""
    if not signup_open():
        return _join_page(error="التسجيل مقفول حالياً. اطلب رمز الدعوة من صاحب الموقع."), 403
    if not allow_attempt(ip, limit=JOIN_CODE_TRIES, window=3600, bucket="join_code"):
        return _join_page(error="محاولات كثيرة على رمز الدعوة. جرّب بعد ساعة.", form=form), 429
    if not join_code_ok(request.form.get("code")):
        return _join_page(error="رمز الدعوة غلط. تأكد من الرمز اللي وصلك من صاحب الموقع.", form=form), 403

    def fail(msg):
        return _join_page(error=msg, form=form), 400

    name = form["name"][:60]
    email = form["email"][:120]
    ref = form["ref"]
    slug = form["slug"].lower()
    if len(name) < 2:
        return fail("اكتب اسمك كما تريد أن يظهر للزباين.")
    if "@" not in email or "." not in email.split("@")[-1]:
        return fail("اكتب بريدك الإلكتروني بشكل صحيح.")
    if not ref:
        return fail("الصق رابط مجلد درايف مال صورك.")
    if len(password) < 8:
        return fail("كلمة السر لازم ٨ حروف على الأقل.")
    if len(db.list_tenants()) >= MAX_TENANTS:
        return fail("وصلنا الحد الأقصى من المصورين حالياً. تواصل معنا على الواتساب.")
    if not slug:
        slug = re.sub(r"[^a-z0-9]+", "-", email.split("@")[0].lower()).strip("-")[:20]
    if not valid_slug(slug):
        return fail("اسم الرابط: حروف إنكليزية صغيرة وأرقام وشرطات، من ٣ إلى ٣٠ حرف.")
    if db.get_event(slug):
        return fail("هذا الرابط محجوز، اختر اسماً ثانياً.")
    try:
        make_source("drive", ref, tenant=True).list_photos()
    except SourceError as exc:
        return fail(str(exc))
    db.create_tenant(slug, name, email,
                     generate_password_hash(password, method="pbkdf2:sha256"),
                     "drive", ref, DEFAULT_THRESHOLD)
    session["tenant"] = slug
    session.pop("csrf", None)
    threading.Thread(target=index_site, args=(slug, False), daemon=True).start()
    _persist_soon()
    return redirect(url_for("tenant_welcome", slug=slug))


@app.get("/<slug>/welcome")
def tenant_welcome(slug):
    """صفحة التأكيد بعد التسجيل: رابطه وباركوده جاهزين للنسخ والتحميل."""
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    if not _panel_ok(ev):
        return redirect(url_for("tenant_panel", slug=slug))
    return render_template("joined.html", event=ev, brand=BRAND,
                           url=tenant_public_url(ev["id"]),
                           qr_png_url=url_for("tenant_qr_png", slug=ev["id"]),
                           support_phone=SUPPORT_PHONE)


@app.post("/<slug>/panel/password")
def tenant_panel_password(slug):
    """المصوّر يبدّل كلمة سر لوحته بنفسه."""
    ev = tenant_by_slug(slug)
    if not ev:
        abort(404)
    if not _panel_ok(ev):
        abort(403)
    if not csrf_ok():
        abort(400)
    if not allow_attempt(_client_ip(), limit=LOGIN_PER_IP, window=300, bucket="tenant_pass"):
        return _render_panel(ev, error="محاولات كثيرة. انتظر دقيقة ثم أعد المحاولة."), 429
    current = request.form.get("current") or ""
    new = request.form.get("new") or ""
    confirm = request.form.get("confirm") or ""
    if ev.get("pass_hash") and not check_password_hash(ev["pass_hash"], current):
        return _render_panel(ev, error="كلمة السر الحالية غلط."), 400
    if len(new) < 8:
        return _render_panel(ev, error="كلمة السر الجديدة لازم ٨ حروف على الأقل."), 400
    if new != confirm:
        return _render_panel(ev, error="كلمة السر الجديدة ما تتطابق مع اللي أعدت كتابته."), 400
    db.set_tenant_password(ev["id"], generate_password_hash(new, method="pbkdf2:sha256"))
    _persist_soon()
    return _render_panel(ev, notice="انبدّلت كلمة السر. استخدمها من المرة الجاية.")


# --------------------------------------------------------------------------- #
# لوحة المالك: المصورون بالأرقام فقط، بلا صور أحد
# --------------------------------------------------------------------------- #
def _tenant_numbers(days=7):
    rows = db.list_tenants()
    stats = db.stats_all(days)
    for r in rows:
        try:
            r["created"] = time.strftime("%Y-%m-%d", time.localtime(float(r.get("created_at") or 0)))
        except Exception:
            r["created"] = ""
        st = stats.get(r["id"]) or {}
        r["visits"] = int(st.get("visits") or 0)
        r["searches"] = int(st.get("searches") or 0)
        r["matches"] = int(st.get("matches") or 0)
    return rows


@app.get("/admin/tenants")
@admin_required
def admin_tenants():
    return render_template("tenants.html", brand=BRAND, tenants=_tenant_numbers(),
                           base=public_url().rstrip("/"), error=request.args.get("error"),
                           notice=request.args.get("notice"), max_tenants=MAX_TENANTS,
                           join_code=join_code(), join_code_source=join_code_source(),
                           default_threshold=DEFAULT_THRESHOLD)


@app.post("/admin/join-code")
@admin_required
def admin_join_code():
    """رمز الدعوة اللي بيه ينفتح تسجيل المصورين. المالك يولّده أو يكتبه أو يقفله."""
    if not csrf_ok():
        abort(400)
    action = (request.form.get("action") or "save").strip()
    if action == "clear":
        db.set_setting("join_code", "")
        _persist_soon()
        return redirect(url_for("admin_tenants", notice="تقفل التسجيل. ما يقدر أحد يسجّل بلا رمز."))
    if action == "generate":
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    else:
        code = re.sub(r"[^A-Za-z0-9_-]", "", (request.form.get("code") or "").strip())[:40]
        if len(code) < 6:
            return redirect(url_for("admin_tenants",
                                    error="رمز الدعوة لازم ٦ حروف أو أرقام على الأقل."))
    db.set_setting("join_code", code)
    _persist_soon()
    return redirect(url_for("admin_tenants", notice="انحفظ رمز الدعوة. أرسله للمصورين اللي تبيع لهم."))


@app.post("/admin/tenants/new")
@admin_required
def admin_tenant_new():
    if not csrf_ok():
        abort(400)
    name = (request.form.get("name") or "").strip()[:60]
    email = (request.form.get("email") or "").strip()[:120]
    ref = (request.form.get("ref") or "").strip()
    slug = (request.form.get("slug") or "").strip().lower()
    password = request.form.get("password") or ""
    if not name or not ref or not valid_slug(slug) or db.get_event(slug):
        return redirect(url_for("admin_tenants", error="تحقق من الاسم والرابط والمجلد."))
    try:
        make_source("drive", ref, tenant=True).list_photos()
    except SourceError as exc:
        return redirect(url_for("admin_tenants", error=str(exc)))
    db.create_tenant(slug, name, email,
                     generate_password_hash(password, method="pbkdf2:sha256") if password else None,
                     "drive", ref, DEFAULT_THRESHOLD)
    threading.Thread(target=index_site, args=(slug, False), daemon=True).start()
    _persist_soon()
    return redirect(url_for("admin_tenants", notice="أضفنا المصوّر وفهرسنا مجلده."))


@app.post("/admin/tenants/<slug>/toggle")
@admin_required
def admin_tenant_toggle(slug):
    if not csrf_ok():
        abort(400)
    ev = db.get_event(slug)
    if not ev or not ev.get("owner_email"):
        abort(404)
    db.set_tenant_active(slug, not int(ev.get("active") or 0))
    _persist_soon()
    return redirect(url_for("admin_tenants"))


@app.post("/admin/tenants/<slug>/rename")
@admin_required
def admin_tenant_rename(slug):
    if not csrf_ok():
        abort(400)
    ev = db.get_event(slug)
    if not ev or not ev.get("owner_email"):
        abort(404)
    new = (request.form.get("slug") or "").strip().lower()
    if not valid_slug(new):
        return redirect(url_for("admin_tenants", error="اسم الرابط غير صالح."))
    if new != slug and db.get_event(new):
        return redirect(url_for("admin_tenants", error="الاسم الجديد محجوز."))
    if new != slug:
        db.rename_tenant(slug, new)
        if session.get("tenant") == slug:
            session["tenant"] = new
        _persist_soon()
    return redirect(url_for("admin_tenants", notice="تغيّر الرابط. الباركود القديم صار لا يعمل، اطبع الجديد."))


@app.post("/admin/tenants/<slug>/delete")
@admin_required
def admin_tenant_delete(slug):
    if not csrf_ok():
        abort(400)
    ev = db.get_event(slug)
    if not ev or not ev.get("owner_email"):
        abort(404)
    try:
        with db._conn() as c:
            pids = [int(r[0]) for r in c.execute("SELECT id FROM photos WHERE event_id=?", (slug,))]
    except Exception:
        pids = []
    for pid in pids:
        for path in (thumb_path(pid), teaser_path(pid)):
            try:
                os.remove(path)
            except OSError:
                pass
    db.delete_tenant(slug)
    _persist_soon()
    return redirect(url_for("admin_tenants", notice="انحذف المصوّر من الموقع."))


@app.get("/healthz")
def healthz():
    # عام: لا يكشف عدد الصور أو الوجوه أو أي تفاصيل عن الموقع
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# رفع المصوّر: قفل الوجه، رفع الصور إلى درايف، وفهرسة فورية
# --------------------------------------------------------------------------- #
OWNER_GATE_THRESHOLD = float(os.environ.get("OWNER_GATE_THRESHOLD", "0.45"))
GATE_TTL = 45 * 60                     # دقائق بقاء القفل مفتوحاً بعد التحقق
UPLOAD_PER_MIN = int(os.environ.get("UPLOAD_PER_MIN", "240"))
MAX_PHOTO_PIXELS = int(os.environ.get("MAX_PHOTO_PIXELS", str(80 * 1000 * 1000)))
# سيلفي الضيف: الكشف يقلّص الصورة إلى 1024 بكسل على الأكثر، ففكّ ١.٥ ميغابكسل يكفي.
# فكّ ١٦ ميغابكسل كان يكلّف ٤٨ ميجا لكل طلب، وأربعة طلبات معاً تبلغ ذروة ٤٤٣ ميجا.
MATCH_DECODE_PIXELS = int(os.environ.get("MATCH_DECODE_PIXELS", str(1500 * 1000)))
# سقف الطلبات المتزامنة الثقيلة: يحمي الذاكرة من انفجار الحفلات
MATCH_CONCURRENCY = int(os.environ.get("MATCH_CONCURRENCY", "3"))
_match_slots = threading.BoundedSemaphore(MATCH_CONCURRENCY)
# سقف الفكّ للفهرسة: الكشف يشتغل على 1024 بكسل، فصورتان كبيرتان في الذاكرة بلا داعي
INDEX_DECODE_PIXELS = int(os.environ.get("INDEX_DECODE_PIXELS", str(4 * 1000 * 1000)))  # سقف صلب للصور الكبيرة
_upload_lock = threading.Lock()   # صورة واحدة في كل مرة: الذاكرة ٥١٢ ميغابايت فقط


def _gate_open():
    ts = session.get("photo_gate")
    if not ts:
        return False
    return (time.time() - float(ts)) < GATE_TTL


def _client_ip():
    """عنوان الطالب الحقيقي.

    ProxyFix مضبوط بـ x_for=1 فيعيد كتابة remote_addr من X-Forwarded-For
    الذي أضافه Render. لا نقرأ الهيدر بأنفسنا: الطالب يقدر يزوّره ويغيّره كل طلب.
    """
    return _client_ip_from_headers()


def _is_private_ip(value):
    try:
        import ipaddress
        ip = ipaddress.ip_address(value)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except Exception:
        return True


def _client_ip_from_headers():
    """عنوان الزائر الحقيقي من سلسلة X-Forwarded-For.

    Render يضيف عنوان الوسيط الداخلي (10.x) في آخر السلسلة، و remote_addr
    كان يعطينا عنواناً داخلياً يتغيّر كل طلب، فصار كل حدّ محاولات بلا أثر.
    نأخذ آخر عنوان عام في السلسلة: هو الذي أضافه الوسيط، ولا يقدر الزائر تزويره.
    """
    raw = (request.headers.get("X-Forwarded-For") or "").strip()
    if raw:
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        # أول عنوان عام في السلسلة هو الزائر نفسه؛ ما بعده عناوين وسائط
        # (Cloudflare و Render) تتغيّر كل طلب فتُبطل أي حدّ محاولات.
        for value in parts:
            if not _is_private_ip(value):
                return value
        if parts:
            return parts[0]
    return (request.remote_addr or "?").strip()


@app.get("/admin/upload")
@admin_required
def admin_upload_page():
    ev = site()
    return render_template("upload.html", brand=BRAND, event=ev,
                           gate_open=_gate_open(), has_owner=db.get_owner_face() is not None,
                           has_passkey=db.count_passkeys() > 0,
                           photo_count=(db.count_photos(SID()) if ev else 0))


@app.post("/admin/upload/gate")
@admin_required
def admin_upload_gate():
    """يتحقق من وجه المالك بسيلفي. أول مرة يسجّل البصمة، وبعدها يقارن بها."""
    if not csrf_ok():
        abort(400)
    if not allow_attempt(_client_ip(), limit=20, window=60, bucket="gate"):
        return jsonify({"ok": False, "reason": "rate",
                        "message": "محاولات كثيرة. انتظر دقيقة."}), 429
    f = request.files.get("selfie")
    if f is None:
        return jsonify({"ok": False, "reason": "no_file", "message": "لم تصل صورة"}), 400
    data = f.read()
    img = decode_image(data)
    if img is None:
        return jsonify({"ok": False, "reason": "decode",
                        "message": "تعذر قراءة الصورة. جرّب صورة أوضح."}), 400
    h, w = img.shape[:2]
    if max(h, w) > 1600:
        sc = 1600.0 / float(max(h, w))
        img = cv2.resize(img, (max(1, int(round(w * sc))), max(1, int(round(h * sc)))),
                         interpolation=cv2.INTER_AREA)
    eng = engine()
    faces = eng.detect(img)
    if not faces:
        return jsonify({"ok": False, "reason": "no_face",
                        "message": "لم نجد وجهاً واضحاً. قرّب الكاميرا وأضئ وجهك."})
    faces.sort(key=lambda x: x.area, reverse=True)
    emb = eng.embed(img, faces[0])
    owner = db.get_owner_face()
    if owner is None:
        db.set_owner_face(emb)
        session["photo_gate"] = time.time()
        return jsonify({"ok": True, "registered": True, "score": 1.0,
                        "message": "سجّلنا وجهك. صار الرفع مفتوحاً لك."})
    score = float(cosine(emb, owner.reshape(1, -1))[0])
    if score >= OWNER_GATE_THRESHOLD:
        session["photo_gate"] = time.time()
        return jsonify({"ok": True, "score": round(score, 3),
                        "message": "تم التحقق. الرفع مفتوح."})
    return jsonify({"ok": False, "reason": "not_owner", "score": round(score, 3),
                    "message": "هذا الوجه ما يطابق وجه صاحب الموقع."})


@app.post("/admin/upload/face/reset")
@admin_required
def admin_upload_face_reset():
    """يمسح بصمة الوجه المسجّلة ليُعاد تسجيلها من جديد."""
    if not csrf_ok():
        abort(400)
    db.clear_owner_face()
    session.pop("photo_gate", None)
    return jsonify({"ok": True})


def _safe_name(name, fallback="photo.jpg"):
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '\r\n\t')
    if not base:
        base = fallback
    if len(base) > 120:
        stem, ext = os.path.splitext(base)
        base = stem[:100] + ext[:10]
    return base


@app.post("/admin/upload/photo")
@admin_required
def admin_upload_photo():
    """يستقبل صورة واحدة: يتحقق، يرفعها إلى درايف كما هي، ويفهرسها فوراً."""
    if not csrf_ok():
        abort(400)
    if not _gate_open():
        return jsonify({"ok": False, "error": "gate",
                        "message": "قفل الوجه مقفل. تحقق بوجهك أولاً."}), 403
    if not allow_attempt(_client_ip(), limit=UPLOAD_PER_MIN, window=60, bucket="upload"):
        return jsonify({"ok": False, "error": "rate",
                        "message": "رفع كثير في وقت قصير. انتظر قليلاً."}), 429
    ev = site()
    if not ev:
        return jsonify({"ok": False, "error": "no_folder",
                        "message": "اضبط مجلد الصور في اللوحة أولاً."}), 400
    f = request.files.get("photo")
    if f is None:
        return jsonify({"ok": False, "error": "no_file", "message": "لم تصل صورة"}), 400
    data = f.read()
    if not data:
        return jsonify({"ok": False, "error": "empty", "message": "الملف فارغ"}), 400
    if len(data) > MAX_UPLOAD:
        return jsonify({"ok": False, "error": "too_big",
                        "message": "الملف أكبر من %d ميغابايت" % (MAX_UPLOAD // (1024 * 1024))}), 413
    t0 = time.time()
    dims = image_size(data)
    if dims is None:
        return jsonify({"ok": False, "error": "decode",
                        "message": "الملف ليس صورة مقروءة (JPG أو PNG أو WebP أو BMP أو TIFF)"}), 400
    w0, h0 = dims
    if w0 <= 0 or h0 <= 0 or (w0 * h0) > MAX_PHOTO_PIXELS:
        return jsonify({"ok": False, "error": "too_many_pixels",
                        "message": "الصورة %d×%d أكبر من الحد (%d ميغابكسل). صغّرها أو صدّرها بجودة أقل."
                                   % (w0, h0, MAX_PHOTO_PIXELS // 1000000)}), 400
    # فكّ مقياسي: الصور الكبيرة تُقلَّص أثناء الفكّ بدل تحميلها كاملة في الذاكرة
    if not _upload_lock.acquire(timeout=180):
        return jsonify({"ok": False, "error": "busy",
                        "message": "في صورة تُعالج الآن. أعد المحاولة بعد لحظات."}), 429
    try:
        img = decode_scaled(data)
        if img is None:
            _upload_lock.release()
            return jsonify({"ok": False, "error": "decode",
                            "message": "تعذّر فكّ الصورة. جرّب تصديرها JPG."}), 400
    except Exception:
        _upload_lock.release()
        raise
    h, w = img.shape[:2]
    name = _safe_name(f.filename)
    mime = f.mimetype if (f.mimetype or "").startswith("image/") else "image/jpeg"
    try:
        ref = bridge_upload(name, data, mime=mime, folder_ref=ev["source_ref"])
    except SourceError as exc:
        _upload_lock.release()
        return jsonify({"ok": False, "error": "drive", "message": str(exc)}), 502
    faces = 0
    pid = None
    try:
        eng = engine()
        found = eng.detect(img)
        pairs = [(fc, eng.embed(img, fc)) for fc in found]
        pid = db.upsert_photo(SID(), ref["id"], ref.get("name") or name, w, h, len(found))
        db.replace_faces(pid, SID(), pairs)
        write_thumb(pid, img)
        faces = len(pairs)
        try:
            persist.save(DATA_DIR)      # نسخة الفهرس خارج الجهاز: تبقى بعد إعادة التشغيل
        except Exception:
            pass
    except Exception as exc:
        _upload_lock.release()
        return jsonify({"ok": True, "indexed": False, "drive_id": ref["id"], "name": ref.get("name"),
                        "message": "انرفعت لدرايف بس تعذّرت فهرستها: %s" % str(exc)[:120]}), 200
    _upload_lock.release()
    return jsonify({"ok": True, "indexed": True, "drive_id": ref["id"], "photo_id": pid,
                    "name": ref.get("name") or name, "bytes": len(data), "faces": faces,
                    "ms": int((time.time() - t0) * 1000),
                    "message": "جاهزة للضيوف" if faces else "انرفعت، بس ما بيه وجه واضح"})


# --------------------------------------------------------------------------- #
# مفاتيح المرور (WebAuthn / Face ID)
# --------------------------------------------------------------------------- #
def _rp_and_origin():
    base = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not base:
        base = request.url_root.rstrip("/")
    if "://" not in base:
        base = "https://" + base
    host = base.split("://", 1)[1].split("/")[0]
    rp_id = host.split(":")[0]
    return rp_id, base


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64u(txt):
    pad = "=" * (-len(txt) % 4)
    return base64.urlsafe_b64decode(txt + pad)


@app.post("/admin/passkey/register/options")
@admin_required
def passkey_register_options():
    if not csrf_ok():
        abort(400)
    try:
        from webauthn import generate_registration_options, options_to_json
        from webauthn.helpers.structs import (AuthenticatorSelectionCriteria,
                                              ResidentKeyRequirement,
                                              UserVerificationRequirement)
    except Exception as exc:
        return jsonify({"ok": False, "error": "no_lib",
                        "message": "مكتبة مفاتيح المرور غير متوفرة على الخادم: %s" % exc}), 501
    rp_id, _origin = _rp_and_origin()
    try:
        opts = generate_registration_options(
            rp_id=rp_id, rp_name="EventFace", user_id=b"eventface-admin",
            user_name="admin", user_display_name=BRAND,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED),
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": "options", "message": str(exc)}), 500
    session["pk_reg_challenge"] = _b64u(opts.challenge)
    return jsonify({"ok": True, "options": json.loads(options_to_json(opts))})


@app.post("/admin/passkey/register/verify")
@admin_required
def passkey_register_verify():
    if not csrf_ok():
        abort(400)
    challenge = session.pop("pk_reg_challenge", None)
    if not challenge:
        return jsonify({"ok": False, "message": "انتهت المحاولة، أعد التحميل."}), 400
    body = request.get_json(silent=True) or {}
    rp_id, origin = _rp_and_origin()
    try:
        from webauthn import verify_registration_response
        v = verify_registration_response(credential=body,
                                         expected_challenge=_unb64u(challenge),
                                         expected_rp_id=rp_id, expected_origin=origin,
                                         require_user_verification=True)
    except Exception as exc:
        return jsonify({"ok": False, "error": "verify", "message": str(exc)[:200]}), 400
    cred_id = _b64u(v.credential_id)
    try:
        db.add_passkey(cred_id, v.credential_public_key, getattr(v, "sign_count", 0),
                       label=(request.headers.get("User-Agent") or "")[:80])
    except Exception as exc:
        return jsonify({"ok": False, "error": "store", "message": str(exc)[:200]}), 500
    return jsonify({"ok": True, "message": "تم تسجيل Face ID على هذا الجهاز."})


@app.post("/admin/passkey/login/options")
def passkey_login_options():
    ip = _client_ip()
    if not allow_attempt(ip, limit=LOGIN_PER_IP, window=60, bucket="login"):
        return jsonify({"ok": False, "error": "rate", "message": "محاولات كثيرة. انتظر دقيقة."}), 429
    rows = db.list_passkeys()
    if not rows:
        return jsonify({"ok": False, "error": "no_passkey",
                        "message": "ما فيه مفتاح مسجّل بعد. ادخل بكلمة السر وسجّل Face ID."}), 404
    try:
        from webauthn import generate_authentication_options, options_to_json
        from webauthn.helpers.structs import (PublicKeyCredentialDescriptor,
                                              UserVerificationRequirement)
    except Exception as exc:
        return jsonify({"ok": False, "error": "no_lib", "message": str(exc)[:200]}), 501
    rp_id, _origin = _rp_and_origin()
    try:
        # بلا قائمة معرّفات: المتصفح يعرض مفاتيح هذا النطاق بنفسه،
        # فلا يتسرّب عدد المفاتيح ولا معرّفاتها لأي زائر.
        opts = generate_authentication_options(
            rp_id=rp_id, allow_credentials=[],
            user_verification=UserVerificationRequirement.REQUIRED)
    except Exception as exc:
        return jsonify({"ok": False, "error": "options", "message": str(exc)[:200]}), 500
    session["pk_auth_challenge"] = _b64u(opts.challenge)
    return jsonify({"ok": True, "options": json.loads(options_to_json(opts))})


@app.post("/admin/passkey/login/verify")
def passkey_login_verify():
    ip = _client_ip()
    if not allow_attempt(ip, limit=LOGIN_PER_IP, window=60, bucket="login"):
        return jsonify({"ok": False, "error": "rate", "message": "محاولات كثيرة. انتظر دقيقة."}), 429
    challenge = session.pop("pk_auth_challenge", None)
    if not challenge:
        return jsonify({"ok": False, "message": "انتهت المحاولة، أعد التحميل."}), 400
    body = request.get_json(silent=True) or {}
    cred_id = body.get("id") or ""
    row = db.get_passkey(cred_id)
    if not row:
        return jsonify({"ok": False, "error": "unknown", "message": "مفتاح غير معروف."}), 401
    rp_id, origin = _rp_and_origin()
    try:
        from webauthn import verify_authentication_response
        v = verify_authentication_response(
            credential=body, expected_challenge=_unb64u(challenge),
            expected_rp_id=rp_id, expected_origin=origin,
            credential_public_key=bytes(row["pubkey"]),
            credential_current_sign_count=int(row["sign_count"] or 0),
            require_user_verification=True)
    except Exception as exc:
        return jsonify({"ok": False, "error": "verify", "message": str(exc)[:200]}), 401
    try:
        db.update_passkey_sign(cred_id, getattr(v, "new_sign_count", 0))
    except Exception:
        pass
    session["admin"] = True
    session.pop("csrf", None)
    return jsonify({"ok": True, "redirect": url_for("admin_home")})


@app.post("/admin/passkey/delete")
@admin_required
def passkey_delete():
    if not csrf_ok():
        abort(400)
    cred_id = (request.form.get("cred_id") or "").strip()
    if cred_id:
        db.delete_passkey(cred_id)
    return redirect(url_for("admin_home"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
