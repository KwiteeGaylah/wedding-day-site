"""Wedding day site.

Guests (via QR code): follow the program, send blessings and photos.
Admin: mark the current program step, moderate, export, run the TV screen and a live phone camera.

Standard library only. Data lives in SQLite + a photos folder under DATA_DIR.
Run:  WEDDING_ADMIN_PASSWORD=secret python server.py
"""
import base64
import csv
import datetime as dt
import gzip
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape as xml_escape

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, "static")
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(ROOT, "data"))
PHOTO_DIR = os.path.join(DATA_DIR, "photos")
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")
DB_PATH = os.path.join(DATA_DIR, "wedding.db")
CONTENT_PATH = os.path.join(DATA_DIR, "content.json")
DEFAULT_CONTENT = os.path.join(ROOT, "content.default.json")
PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "0.0.0.0")
PASSWORD = os.environ.get("WEDDING_ADMIN_PASSWORD", "")
SECRET = (os.environ.get("WEDDING_SECRET") or hashlib.sha256(("kr-" + PASSWORD).encode()).hexdigest()).encode()
TRUST_PROXY = os.environ.get("TRUST_PROXY", "1") == "1"
SECURE_COOKIE = os.environ.get("SECURE_COOKIE", "1") == "1"
SESSION_HOURS = 24 * 14
# TURN relay (coturn) for the live camera when phone and TV can't connect directly.
TURN_SECRET = os.environ.get("TURN_SECRET", "")
TURN_HOST = os.environ.get("TURN_HOST", "")
MAX_PHOTO_BYTES = 6 * 1024 * 1024        # per photo after decoding
MAX_STORAGE_BYTES = 8 * 1024 ** 3        # stop accepting photos past this

for d in (DATA_DIR, PHOTO_DIR, THUMB_DIR):
    os.makedirs(d, exist_ok=True)

# ---------------------------------------------------------------- database

_local = threading.local()


def db():
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        _local.conn = conn
    return conn


def init_db():
    c = db()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS blessings(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          created_at TEXT NOT NULL,
          name TEXT NOT NULL,
          message TEXT NOT NULL,
          hidden INTEGER NOT NULL DEFAULT 0,
          ip TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS photos(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          created_at TEXT NOT NULL,
          name TEXT NOT NULL DEFAULT '',
          file TEXT NOT NULL,
          thumb TEXT NOT NULL,
          width INTEGER NOT NULL DEFAULT 0,
          height INTEGER NOT NULL DEFAULT 0,
          bytes INTEGER NOT NULL DEFAULT 0,
          hidden INTEGER NOT NULL DEFAULT 0,
          ip TEXT NOT NULL DEFAULT ''
        );
        """
    )
    c.commit()
    if not os.path.exists(CONTENT_PATH):
        shutil.copyfile(DEFAULT_CONTENT, CONTENT_PATH)


def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- content

_content_lock = threading.Lock()


def load_content():
    with open(DEFAULT_CONTENT, encoding="utf-8") as f:
        base = json.load(f)
    try:
        with open(CONTENT_PATH, encoding="utf-8") as f:
            base.update(json.load(f))
    except (OSError, ValueError):
        pass
    return base


def save_content(data):
    tmp = CONTENT_PATH + ".tmp"
    with _content_lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONTENT_PATH)


def clean_content(raw):
    """Accept only the known fields, with the right shapes."""
    out = load_content()

    def text(v, n=300):
        return str(v or "").strip()[:n]

    def lines(v, n=80):
        if isinstance(v, str):
            v = v.splitlines()
        return [text(x) for x in (v or []) if text(x)][:n]

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text(raw.get("date"))):
        out["date"] = text(raw["date"])
    if re.fullmatch(r"\d{2}:\d{2}", text(raw.get("time"))):
        out["time"] = text(raw["time"])
    for k in ("groom", "bride", "tagline", "whatsapp", "groom_line", "bride_line", "couple_quote"):
        if k in raw:
            out[k] = text(raw[k])
    for k in ("venue", "ceremony", "bride_party", "groom_party", "patrons", "officiants"):
        if k in raw:
            out[k] = lines(raw[k])
    for k in ("draft", "moderate", "photos_early"):
        if k in raw:
            out[k] = bool(raw[k])
    if raw.get("tv_mode") in ("photos", "live"):
        out["tv_mode"] = raw["tv_mode"]
    if "current" in raw:
        try:
            out["current"] = int(raw["current"])
        except (TypeError, ValueError):
            pass
    out["current"] = max(-1, min(int(out.get("current", -1)), len(out.get("ceremony", []))))
    return out


def photos_open(c=None):
    """Photo sharing opens on the wedding day (the date is compared in UTC), or earlier if the admin switches it on."""
    c = c or load_content()
    return bool(c.get("photos_early")) or dt.datetime.now(dt.timezone.utc).date().isoformat() >= str(c.get("date") or "")


def public_content():
    c = load_content()
    out = {k: c.get(k) for k in ("groom", "bride", "tagline", "date", "time", "venue", "ceremony", "draft",
                                 "current", "moderate", "groom_line", "bride_line", "couple_quote",
                                 "bride_party", "groom_party", "patrons", "officiants")}
    out["photos_open"] = photos_open(c)
    return out


# ---------------------------------------------------------------- static files

_static_cache = {}


def asset_version():
    h = hashlib.sha1()
    for base, _, files in sorted(os.walk(STATIC)):
        for name in sorted(files):
            p = os.path.join(base, name)
            h.update(p.encode())
            h.update(str(os.path.getmtime(p)).encode())
    return h.hexdigest()[:10]


VERSION = asset_version()
COMPRESSIBLE = (".html", ".css", ".js", ".json", ".svg", ".txt", ".webmanifest")


def read_static(rel):
    """Return (body, gzipped_body or None, content_type, etag) for a file under STATIC, cached."""
    path = os.path.normpath(os.path.join(STATIC, rel))
    if not path.startswith(STATIC + os.sep) or not os.path.isfile(path):
        return None
    mtime = os.path.getmtime(path)
    hit = _static_cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    with open(path, "rb") as f:
        body = f.read()
    if path.endswith(".html"):
        body = body.replace(b"{{V}}", VERSION.encode())
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if path.endswith(".woff2"):
        ctype = "font/woff2"
    if path.endswith(".webmanifest"):
        ctype = "application/manifest+json"
    if ctype.startswith("text/") or ctype.endswith(("json", "javascript", "xml")):
        ctype += "; charset=utf-8"
    gz = gzip.compress(body, 9) if path.endswith(COMPRESSIBLE) else None
    etag = '"' + hashlib.md5(body).hexdigest()[:16] + '"'
    entry = (body, gz, ctype, etag)
    _static_cache[path] = (mtime, entry)
    return entry


# ---------------------------------------------------------------- auth & limits

def sign(value):
    return hmac.new(SECRET, value.encode(), hashlib.sha256).hexdigest()


def make_session():
    exp = str(int(time.time()) + SESSION_HOURS * 3600)
    return exp + "." + sign(exp)


def valid_session(token):
    try:
        exp, sig = token.split(".", 1)
        return hmac.compare_digest(sig, sign(exp)) and int(exp) > time.time()
    except (ValueError, AttributeError):
        return False


_hits = {}
_hits_lock = threading.Lock()


def rate_limited(key, limit, window):
    """Sliding window limiter. Limits are generous: the whole venue shares one Starlink IP."""
    now = time.time()
    with _hits_lock:
        q = [t for t in _hits.get(key, []) if now - t < window]
        limited = len(q) >= limit
        if not limited:
            q.append(now)
        _hits[key] = q
        if len(_hits) > 5000:
            for k in list(_hits)[:2500]:
                _hits.pop(k, None)
    return limited


# ---------------------------------------------------------------- photos

def sniff_image(data):
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def decode_b64_image(value):
    if not isinstance(value, str) or not value:
        return None, None
    if value.startswith("data:"):
        value = value.split(",", 1)[-1]
    try:
        data = base64.b64decode(value, validate=False)
    except (ValueError, TypeError):
        return None, None
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError("That photo is too large.")
    return data, sniff_image(data)


def storage_used():
    total = 0
    for d in (PHOTO_DIR, THUMB_DIR):
        for e in os.scandir(d):
            if e.is_file():
                total += e.stat().st_size
    return total


_storage = {"bytes": None}


def remove_photo_files(row):
    for d, f in ((PHOTO_DIR, row["file"]), (THUMB_DIR, row["thumb"])):
        try:
            os.remove(os.path.join(d, f))
        except OSError:
            pass


# ---------------------------------------------------------------- live camera signalling (WebRTC)
# One broadcaster (a phone on /camera), many viewers (TV screens on /tv).
# Video goes directly between the devices; the server only passes the offer/answer text.

_live_lock = threading.Lock()
LIVE = {"session": None, "seen": 0.0, "viewers": {}}


TV = {"seen": 0.0}


def ice_servers():
    servers = [{"urls": "stun:stun.l.google.com:19302"}]
    if TURN_SECRET and TURN_HOST:
        # Time-limited credentials (coturn "use-auth-secret"): user = expiry, pass = HMAC-SHA1(secret, user).
        user = f"{int(time.time()) + 12 * 3600}:kr"
        cred = base64.b64encode(hmac.new(TURN_SECRET.encode(), user.encode(), hashlib.sha1).digest()).decode()
        servers = [{"urls": f"stun:{TURN_HOST}:3478"},
                   {"urls": [f"turn:{TURN_HOST}:3478?transport=udp", f"turn:{TURN_HOST}:3478?transport=tcp"],
                    "username": user, "credential": cred}]
    return servers


def live_on():
    return bool(LIVE["session"]) and time.time() - LIVE["seen"] < 6


def live_cleanup():
    t = time.time()
    for vid in [k for k, v in LIVE["viewers"].items() if t - v["seen"] > 30]:
        LIVE["viewers"].pop(vid, None)


# ---------------------------------------------------------------- exports

BLESS_COLS = [("id", "ID"), ("created_at", "Received (UTC)"), ("name", "Name"), ("message", "Blessing"),
              ("hidden", "Hidden")]
PHOTO_COLS = [("id", "ID"), ("created_at", "Received (UTC)"), ("name", "Shared by"), ("file", "File"),
              ("width", "Width"), ("height", "Height"), ("hidden", "Hidden")]


def rows(table, visible_only=False):
    where = " WHERE hidden=0" if visible_only else ""
    return [dict(r) for r in db().execute(f"SELECT * FROM {table}{where} ORDER BY id DESC")]


def safe_cell(v):
    """Stop spreadsheet formula injection from guest-entered text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def export_rows(table):
    out = []
    for r in rows(table):
        r = {k: safe_cell(v) for k, v in r.items()}
        r["hidden"] = "yes" if r.get("hidden") else ""
        out.append(r)
    return out


def to_csv(data, cols):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in cols])
    for r in data:
        w.writerow([r.get(k, "") for k, _ in cols])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM so Excel reads UTF-8


def _col(i):
    s = ""
    i += 1
    while i:
        i, rem = divmod(i - 1, 26)
        s = chr(65 + rem) + s
    return s


def _sheet_xml(data, cols, widths):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols>']
    for i, w in enumerate(widths):
        out.append(f'<col min="{i+1}" max="{i+1}" width="{w}" customWidth="1"/>')
    out.append("</cols><sheetData>")
    allrows = [[label for _, label in cols]] + [[r.get(k, "") for k, _ in cols] for r in data]
    for ri, row in enumerate(allrows, 1):
        out.append(f'<row r="{ri}">')
        for ci, v in enumerate(row):
            ref = f"{_col(ci)}{ri}"
            style = ' s="1"' if ri == 1 else ' s="2"'
            if isinstance(v, (int, float)) and not isinstance(v, bool) and ri > 1:
                out.append(f'<c r="{ref}"{style}><v>{v}</v></c>')
            else:
                t = xml_escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v)))
                out.append(f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{t}</t></is></c>')
        out.append("</row>")
    last = f"{_col(len(cols)-1)}{len(allrows)}"
    out.append(f'</sheetData><autoFilter ref="A1:{last}"/></worksheet>')
    return "".join(out)


def to_xlsx(sheets):
    """sheets: list of (name, rows, cols, widths). Minimal valid .xlsx built with zipfile."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        n = len(sheets)
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i+1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(n))
                   + "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   "</Relationships>")
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{xml_escape(s[0])}" sheetId="{i+1}" r:id="rId{i+1}"/>' for i, s in enumerate(sheets))
                   + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i+1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i+1}.xml"/>' for i in range(n))
                   + f'<Relationship Id="rId{n+1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                   "</Relationships>")
        z.writestr("xl/styles.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts>'
                   '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
                   '<fill><patternFill patternType="solid"><fgColor rgb="FF0F5C5A"/></patternFill></fill></fills>'
                   '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
                   '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                   '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                   '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>'
                   '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf></cellXfs>'
                   '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
                   "</styleSheet>")
        for i, (_, data, cols, widths) in enumerate(sheets):
            z.writestr(f"xl/worksheets/sheet{i+1}.xml", _sheet_xml(data, cols, widths))
    return buf.getvalue()


def summary():
    c = db()
    b = c.execute("SELECT COUNT(*) n, COALESCE(SUM(hidden=0),0) shown FROM blessings").fetchone()
    p = c.execute("SELECT COUNT(*) n, COALESCE(SUM(hidden=0),0) shown, COALESCE(SUM(bytes),0) bytes FROM photos").fetchone()
    people = c.execute("SELECT COUNT(DISTINCT lower(trim(name))) FROM (SELECT name FROM photos WHERE name<>'' "
                       "UNION ALL SELECT name FROM blessings)").fetchone()[0]
    with _live_lock:
        viewers = sum(1 for v in LIVE["viewers"].values() if v.get("connected"))
        on = live_on()
    return {"blessings": b["n"], "blessings_shown": b["shown"], "photos": p["n"], "photos_shown": p["shown"],
            "photo_mb": round(p["bytes"] / 1048576, 1), "people": people, "live": on, "viewers": viewers,
            "tv_online": time.time() - TV["seen"] < 15, "tv_mode": load_content().get("tv_mode", "photos"),
            "relay": bool(TURN_SECRET and TURN_HOST)}


# ---------------------------------------------------------------- HTTP

CSP = ("default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self' 'unsafe-inline'; font-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")

ADMIN_PAGES = {"/admin": "admin.html", "/tv": "tv.html", "/tv/photos": "tv.html", "/tv/live": "tv.html",
               "/camera": "camera.html"}
# Public: any screen can show the TV pages (they only ever get approved photos and blessings).
PUBLIC_LIVE_GET = {"/api/live/vpoll", "/api/live/ice", "/api/live/status"}
PUBLIC_LIVE_POST = {"/api/live/join", "/api/live/answer", "/api/live/connected", "/api/live/tvdiag"}


class Handler(BaseHTTPRequestHandler):
    server_version = "KR"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ---- helpers
    def log_message(self, fmt, *args):
        line = fmt % args
        if self.path.startswith(("/api/live/", "/api/admin/feed", "/api/feed", "/api/now", "/media/", "/static/")) and " 200 " in f" {line} ":
            return  # skip noisy polling / asset logs
        print(f"{self.ip()} {self.command} {self.path} {line}", flush=True)

    def ip(self):
        if TRUST_PROXY:
            return (self.headers.get("X-Real-IP") or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                    or self.client_address[0])
        return self.client_address[0]

    def cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def is_admin(self):
        return bool(PASSWORD) and valid_session(self.cookie("kr_admin"))

    def send(self, status, body=b"", ctype="text/plain; charset=utf-8", headers=None, cache="no-store"):
        if isinstance(body, str):
            body = body.encode()
        gz = None
        if (len(body) > 800 and "gzip" in self.headers.get("Accept-Encoding", "")
                and ctype.split(";")[0] in ("application/json", "text/html", "text/csv", "text/plain")):
            gz = gzip.compress(body, 6)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        payload = gz if gz else body
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def send_file(self, path, ctype, cache, headers=None):
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        if self.command != "HEAD":
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 256 * 1024)

    def json(self, obj, status=200):
        self.send(status, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def error(self, status, msg):
        self.json({"error": msg}, status)

    def body_json(self, limit=20000):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("That is too large to send.")
        raw = self.rfile.read(n) if n else b""
        self._consumed = True
        data = json.loads(raw or b"{}")
        if not isinstance(data, dict):
            raise ValueError("Bad request")
        return data

    def static(self, rel, cache):
        entry = read_static(rel)
        if not entry:
            return self.not_found()
        body, gz, ctype, etag = entry
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        use_gz = gz is not None and "gzip" in self.headers.get("Accept-Encoding", "")
        payload = gz if use_gz else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header("Permissions-Policy", "camera=(self), microphone=(self), fullscreen=(self)")
        if gz is not None:
            self.send_header("Vary", "Accept-Encoding")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def not_found(self):
        self.send(404, "Not found")

    def redirect(self, to, status=302):
        self.send(status, "", headers={"Location": to})

    # ---- routing
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self.route_get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:  # noqa: BLE001
            print("ERROR", repr(e), flush=True)
            self.error(500, "Something went wrong")

    def do_POST(self):
        self._consumed = False
        try:
            self.route_post()
        except ValueError as e:
            self.error(400, str(e) or "Bad request")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:  # noqa: BLE001
            print("ERROR", repr(e), flush=True)
            self.error(500, "Something went wrong")
        finally:
            # A body nobody read would be taken for the start of the next request on a kept-alive connection.
            if not self._consumed:
                n = int(self.headers.get("Content-Length") or 0)
                if 0 < n <= 1_000_000:
                    try:
                        self.rfile.read(n)
                    except OSError:
                        self.close_connection = True
                elif n:
                    self.close_connection = True

    def route_get(self):
        url = urlsplit(self.path)
        p = url.path
        q = parse_qs(url.query)
        if p in ("/", "/index.html"):
            body = read_static("index.html")[0].replace(
                b"{{CONTENT}}", json.dumps(public_content(), ensure_ascii=False).replace("</", "<\\/").encode())
            return self.send(200, body, "text/html; charset=utf-8", cache="no-cache")
        if p in ("/blessings", "/blessings.html", "/blessing"):
            return self.redirect("/#blessing", 301)
        if p in ("/photos", "/share"):
            return self.redirect("/#photos", 301)
        if p in ("/program", "/rsvp"):
            return self.redirect("/#program", 301)
        if p.startswith("/static/"):
            cache = "public, max-age=31536000, immutable" if "v" in q else "public, max-age=3600"
            return self.static(p[len("/static/"):], cache)
        if p in ("/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            return self.static("img/icon-180.png", "public, max-age=604800")
        if p == "/site.webmanifest":
            return self.static("site.webmanifest", "public, max-age=86400")
        if p == "/robots.txt":
            return self.send(200, "User-agent: *\nDisallow: /\n", cache="public, max-age=86400")
        if p == "/healthz":
            db().execute("SELECT 1")
            return self.send(200, "ok")
        if p == "/api/now":
            c = load_content()
            return self.json({"current": c.get("current", -1), "ceremony": c.get("ceremony", []),
                              "draft": c.get("draft", False), "moderate": bool(c.get("moderate")),
                              "photos_open": photos_open(c), "v": VERSION})
        if p in ADMIN_PAGES:
            return self.static(ADMIN_PAGES[p], "no-store")
        m = re.fullmatch(r"/media/(photos|thumbs)/([A-Za-z0-9_-]+\.(?:jpg|png|webp))", p)
        if m:
            path = os.path.join(PHOTO_DIR if m.group(1) == "photos" else THUMB_DIR, m.group(2))
            if not os.path.isfile(path):
                return self.not_found()
            ctype = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[path.rsplit(".", 1)[1]]
            return self.send_file(path, ctype, "public, max-age=31536000, immutable")
        if p in ("/api/feed", "/api/admin/feed"):
            return self.admin_get("/api/admin/feed", q)
        if p in PUBLIC_LIVE_GET:
            return self.live_get(p, q)
        if p.startswith(("/api/admin/", "/admin/export/", "/api/live/")):
            if not self.is_admin():
                return self.error(401, "Please sign in")
            if p.startswith("/api/live/"):
                return self.live_get(p, q)
            return self.admin_get(p, q)
        return self.not_found()

    def admin_get(self, p, q):
        if p == "/api/admin/ping":
            return self.json({"ok": True})
        if p == "/api/admin/summary":
            return self.json(summary())
        if p == "/api/admin/data":
            return self.json({"summary": summary(), "blessings": rows("blessings"), "photos": rows("photos"),
                              "content": load_content()})
        if p == "/api/admin/feed":
            # Everything the TV screen needs. If nothing changed since the TV's last poll, answer {"same": true}.
            c = load_content()
            TV["seen"] = time.time()
            with _live_lock:
                on = live_on()
            st = db().execute("SELECT (SELECT COALESCE(MAX(id),0)||'.'||COUNT(*)||'.'||COALESCE(SUM(hidden),0) FROM photos),"
                              "(SELECT COALESCE(MAX(id),0)||'.'||COUNT(*)||'.'||COALESCE(SUM(hidden),0) FROM blessings)").fetchone()
            sig = hashlib.md5(json.dumps([st[0], st[1], c.get("current"), c.get("ceremony"), c.get("tv_mode"), on,
                                          c.get("groom"), c.get("bride")]).encode()).hexdigest()[:12]
            if (q.get("sig") or [""])[0] == sig:
                return self.json({"same": True})
            # every approved photo and blessing (no cap), so the TV can rotate through all of them
            photos = [{"id": r[0], "name": r[1], "file": r[2], "w": r[3], "h": r[4]}
                      for r in db().execute("SELECT id,name,file,width,height FROM photos WHERE hidden=0 ORDER BY id DESC")]
            bless = [{"id": r[0], "name": r[1], "message": r[2]}
                     for r in db().execute("SELECT id,name,message FROM blessings WHERE hidden=0 ORDER BY id DESC")]
            return self.json({"photos": photos, "blessings": bless, "current": c.get("current", -1),
                              "ceremony": c.get("ceremony", []), "groom": c.get("groom"), "bride": c.get("bride"),
                              "live": on, "tv_mode": c.get("tv_mode", "photos"), "sig": sig})
        stamp = dt.date.today().isoformat()
        if p == "/admin/export/blessings.csv":
            return self.send(200, to_csv(export_rows("blessings"), BLESS_COLS), "text/csv; charset=utf-8",
                             {"Content-Disposition": f'attachment; filename="blessings-{stamp}.csv"'})
        if p == "/admin/export/wedding.xlsx":
            book = to_xlsx([("Blessings", export_rows("blessings"), BLESS_COLS, [6, 21, 26, 80, 8]),
                            ("Photos", export_rows("photos"), PHOTO_COLS, [6, 21, 26, 30, 8, 8, 8])])
            return self.send(200, book, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             {"Content-Disposition": f'attachment; filename="wedding-{stamp}.xlsx"'})
        if p == "/admin/export/photos.zip":
            fd, tmp = tempfile.mkstemp(suffix=".zip", dir=DATA_DIR)
            os.close(fd)
            try:
                with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
                    for r in reversed(rows("photos")):
                        src = os.path.join(PHOTO_DIR, r["file"])
                        if os.path.isfile(src):
                            who = re.sub(r"[^A-Za-z0-9]+", "-", r["name"]).strip("-")[:40] or "guest"
                            z.write(src, f"{r['id']:04d}-{who}.{r['file'].rsplit('.', 1)[1]}")
                return self.send_file(tmp, "application/zip", "no-store",
                                      {"Content-Disposition": f'attachment; filename="wedding-photos-{stamp}.zip"'})
            finally:
                os.remove(tmp)
        if p == "/admin/export/backup.db":
            fd, tmp = tempfile.mkstemp(suffix=".db", dir=DATA_DIR)
            os.close(fd)
            try:
                dest = sqlite3.connect(tmp)
                db().backup(dest)
                dest.close()
                return self.send_file(tmp, "application/octet-stream", "no-store",
                                      {"Content-Disposition": f'attachment; filename="wedding-backup-{stamp}.db"'})
            finally:
                os.remove(tmp)
        return self.not_found()

    def route_post(self):
        p = urlsplit(self.path).path
        ip = self.ip()
        if p == "/api/blessings":
            if rate_limited("bless:" + ip, 1000, 600):
                return self.error(429, "Too many messages right now. Please try again in a few minutes.")
            d = self.body_json()
            if d.get("website"):  # honeypot
                return self.json({"ok": True})
            name = str(d.get("name", "")).strip()[:120]
            message = str(d.get("message", "")).strip()[:1500]
            if len(name) < 2 or len(message) < 2:
                return self.error(400, "Please add your name and a blessing.")
            c = db()
            c.execute("INSERT INTO blessings(created_at,name,message,hidden,ip) VALUES(?,?,?,?,?)",
                      (now_iso(), name, message, 1 if load_content().get("moderate") else 0, ip))
            c.commit()
            return self.json({"ok": True})
        if p == "/api/photos":
            if not photos_open() and not self.is_admin():
                return self.error(403, "Photo sharing opens on the wedding day.")
            if rate_limited("photo:" + ip, 3000, 600):
                return self.error(429, "Lots of photos are arriving. Please try again in a minute.")
            if self.headers.get("Content-Type", "").startswith("application/octet-stream"):
                # fast path: raw bytes = full JPEG + thumbnail, split at X-Full-Length
                n = int(self.headers.get("Content-Length") or 0)
                if n > 10 * 1024 * 1024:
                    raise ValueError("That photo is too large.")
                raw = self.rfile.read(n)
                self._consumed = True
                cut = max(0, min(n, int(self.headers.get("X-Full-Length") or n)))
                full, thumb = raw[:cut], raw[cut:]
                kind, tkind = sniff_image(full), sniff_image(thumb)
                from urllib.parse import unquote
                size = re.fullmatch(r"(\d+)x(\d+)", self.headers.get("X-Size", "")) or None
                d = {"name": unquote(self.headers.get("X-Name", "")), "w": size and size.group(1), "h": size and size.group(2)}
            else:
                d = self.body_json(limit=10 * 1024 * 1024)
                if d.get("website"):
                    return self.json({"ok": True})
                full, kind = decode_b64_image(d.get("image"))
                thumb, tkind = decode_b64_image(d.get("thumb"))
            if not full or not kind:
                return self.error(400, "That file is not a photo we can use (JPEG, PNG or WebP).")
            if not thumb or not tkind:
                thumb, tkind = full, kind
            if _storage["bytes"] is None:
                _storage["bytes"] = storage_used()
            if _storage["bytes"] > MAX_STORAGE_BYTES:
                return self.error(507, "Photo storage is full. Please try again later.")
            token = secrets.token_urlsafe(12)
            fname, tname = f"{token}.{kind}", f"{token}.{tkind}"
            with open(os.path.join(PHOTO_DIR, fname), "wb") as f:
                f.write(full)
            with open(os.path.join(THUMB_DIR, tname), "wb") as f:
                f.write(thumb)
            _storage["bytes"] += len(full) + len(thumb)
            try:
                w, h = max(0, min(20000, int(d.get("w") or 0))), max(0, min(20000, int(d.get("h") or 0)))
            except (TypeError, ValueError):
                w = h = 0
            c = db()
            c.execute("INSERT INTO photos(created_at,name,file,thumb,width,height,bytes,hidden,ip) VALUES(?,?,?,?,?,?,?,?,?)",
                      (now_iso(), str(d.get("name", "")).strip()[:120], fname, tname, w, h, len(full),
                       1 if load_content().get("moderate") else 0, ip))
            c.commit()
            return self.json({"ok": True})
        if p == "/admin/login":
            d = self.body_json()
            if not PASSWORD:
                return self.error(503, "Admin password is not set on the server.")
            if rate_limited("login:" + ip, 30, 900):
                return self.error(429, "Too many attempts. Wait 15 minutes.")
            if not hmac.compare_digest(str(d.get("password", "")).encode(), PASSWORD.encode()):
                time.sleep(1)
                return self.error(401, "Wrong password.")
            cookie = (f"kr_admin={make_session()}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_HOURS*3600}"
                      + ("; Secure" if SECURE_COOKIE else ""))
            return self.send(200, '{"ok":true}', "application/json", {"Set-Cookie": cookie})
        if p == "/admin/logout":
            return self.send(200, '{"ok":true}', "application/json",
                             {"Set-Cookie": "kr_admin=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"})
        if p in PUBLIC_LIVE_POST:
            return self.live_post(p)
        if p.startswith(("/api/admin/", "/api/live/")):
            if not self.is_admin():
                return self.error(401, "Please sign in")
            if self.headers.get("X-KR") != "1":  # simple CSRF guard on top of SameSite
                return self.error(403, "Forbidden")
            if p.startswith("/api/live/"):
                return self.live_post(p)
            return self.admin_post(p)
        return self.not_found()

    def admin_post(self, p):
        c = db()
        m = re.fullmatch(r"/api/admin/(photos|blessings)/approve-all", p)
        if m:
            # hidden=1: waiting for approval; hidden=2: hidden on purpose by the MC (left alone)
            n = c.execute(f"UPDATE {m.group(1)} SET hidden=0 WHERE hidden=1").rowcount
            c.commit()
            return self.json({"ok": True, "n": n, "summary": summary()})
        m = re.fullmatch(r"/api/admin/(photos|blessings)/(\d+)/(delete|hide|show)", p)
        if m:
            table, rid, action = m.group(1), int(m.group(2)), m.group(3)
            if action == "delete":
                if table == "photos":
                    row = c.execute("SELECT * FROM photos WHERE id=?", (rid,)).fetchone()
                    if row:
                        remove_photo_files(row)
                        _storage["bytes"] = None
                c.execute(f"DELETE FROM {table} WHERE id=?", (rid,))
            else:
                c.execute(f"UPDATE {table} SET hidden=? WHERE id=?", (2 if action == "hide" else 0, rid))
            c.commit()
            return self.json({"ok": True, "summary": summary()})
        if p == "/api/admin/content":
            data = clean_content(self.body_json(100000))
            save_content(data)
            return self.json({"ok": True, "content": data})
        if p == "/api/admin/tv":
            data = clean_content({"tv_mode": self.body_json().get("mode")})
            save_content(data)
            return self.json({"ok": True, "tv_mode": data.get("tv_mode", "photos")})
        if p == "/api/admin/now":
            d = self.body_json()
            data = clean_content({"current": d.get("current", -1)})
            save_content(data)
            return self.json({"ok": True, "current": data["current"]})
        return self.not_found()

    # ---- live camera signalling
    def live_get(self, p, q):
        sid = (q.get("session") or [""])[0]
        vid = (q.get("id") or [""])[0]
        with _live_lock:
            live_cleanup()
            now = time.time()
            if p == "/api/live/bpoll":  # phone asks: which screens want video, and any answers?
                if not sid or sid != LIVE["session"]:
                    return self.json({"stale": True})
                LIVE["seen"] = now
                try:
                    LIVE["rot"] = int((q.get("rot") or ["0"])[0]) % 360 // 90 * 90
                except ValueError:
                    pass
                pending, answers = [], []
                for k, v in LIVE["viewers"].items():
                    if v["session"] == sid and v["offer"] is None and not v.get("asked"):
                        v["asked"] = True
                        pending.append(k)
                    if v["session"] == sid and v.get("answer") and not v.get("answer_sent"):
                        v["answer_sent"] = True
                        answers.append({"id": k, "sdp": v["answer"]})
                gone = [k for k, v in LIVE["viewers"].items() if v["session"] != sid or now - v["seen"] > 12]
                return self.json({"pending": pending, "answers": answers, "gone": gone,
                                  "viewers": sum(1 for v in LIVE["viewers"].values()
                                                 if v["session"] == sid and v.get("connected"))})
            if p == "/api/live/vpoll":  # screen asks: are we live, and is my offer ready?
                v = LIVE["viewers"].get(vid)
                on = live_on()
                if not v:
                    return self.json({"live": on, "rejoin": True})
                v["seen"] = now
                if v["session"] != LIVE["session"] or (on and v["session"] is None):
                    return self.json({"live": on, "rejoin": True})
                return self.json({"live": on, "ended": LIVE["session"] is None, "offer": v["offer"], "rot": LIVE.get("rot", 0)})
            if p == "/api/live/status":
                return self.json({"live": live_on()})
            if p == "/api/live/diag":  # admin: how the video travels (phone's and screens' view)
                return self.json({"phone": LIVE.get("diag"), "screens": {k: {"diag": v.get("diag"), "phone_sent": v.get("offer_c"), "tv_sent": v.get("answer_c")}
                                                             for k, v in LIVE["viewers"].items() if v.get("offer")}})
            if p == "/api/live/ice":
                return self.json({"iceServers": ice_servers()})
        return self.not_found()

    def live_post(self, p):
        d = self.body_json(limit=200000)
        with _live_lock:
            now = time.time()
            if p == "/api/live/start":
                LIVE["session"] = secrets.token_hex(8)
                LIVE["seen"] = now
                LIVE["rot"] = 0
                # screens already waiting join this broadcast straight away (no rejoin round trip)
                for v in LIVE["viewers"].values():
                    if v["session"] is None and now - v["seen"] < 12:
                        v.update(session=LIVE["session"], offer=None, answer=None, asked=False, answer_sent=False, connected=False)
                return self.json({"session": LIVE["session"]})
            if p == "/api/live/stop":
                if d.get("session") == LIVE["session"]:
                    LIVE["session"] = None
                return self.json({"ok": True})
            if p == "/api/live/offer":
                v = LIVE["viewers"].get(str(d.get("id")))
                if v and d.get("session") == LIVE["session"] == v["session"]:
                    v["offer"] = str(d.get("sdp", ""))[:100000]
                    v["offer_c"] = [l for l in v["offer"].splitlines() if l.startswith("a=candidate")][:30]
                return self.json({"ok": True})
            if p == "/api/live/join":
                vid = secrets.token_hex(6)
                LIVE["viewers"][vid] = {"session": LIVE["session"] if live_on() else None, "offer": None,
                                        "answer": None, "seen": now}
                return self.json({"id": vid, "live": live_on()})
            if p == "/api/live/answer":
                v = LIVE["viewers"].get(str(d.get("id")))
                if v:
                    v["answer"] = str(d.get("sdp", ""))[:100000]
                    v["answer_c"] = [l for l in v["answer"].splitlines() if l.startswith("a=candidate")][:30]
                return self.json({"ok": True})
            if p == "/api/live/diag":
                LIVE["diag"] = d.get("diag") if isinstance(d.get("diag"), dict) else None
                return self.json({"ok": True})
            if p == "/api/live/tvdiag":
                v = LIVE["viewers"].get(str(d.get("id")))
                if v and isinstance(d.get("diag"), dict) and len(json.dumps(d["diag"])) < 6000:
                    v["diag"] = d["diag"]
                return self.json({"ok": True})
            if p == "/api/live/connected":
                v = LIVE["viewers"].get(str(d.get("id")))
                if v:
                    v["connected"] = bool(d.get("connected"))
                return self.json({"ok": True})
        return self.not_found()


def main():
    init_db()
    if not PASSWORD:
        print("WARNING: WEDDING_ADMIN_PASSWORD is not set; the admin pages are disabled.", flush=True)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    print(f"Serving on http://{HOST}:{PORT} (data in {DATA_DIR}, assets v{VERSION})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
