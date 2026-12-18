#!/usr/bin/env python3
"""Dance King & Dance Queen 扫码投票服务

零第三方 Web 框架依赖（仅用 Python 标准库 + qrcode 生成二维码）。

启动:
    python3 server.py            # 默认 8000 端口
    python3 server.py --port 9000

功能:
    /            投票页（手机端）
    /results     实时排行榜
    /admin       管理后台（候选人管理 / 数据统计 / 二维码海报）
"""

import argparse
import base64
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import qrcode

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "data.db")
STATIC_DIR = os.path.join(ROOT, "static")
TEMPLATE_DIR = os.path.join(ROOT, "templates")
UPLOAD_DIR = os.path.join(ROOT, "uploads")

MAX_BODY = 8 * 1024 * 1024  # 8MB，允许上传 dataURL 图片
RATE_LIMIT = 40              # 单 IP 每小时最多尝试次数

_db_lock = threading.Lock()
_sessions = {}               # admin token -> expire ts
_ip_attempts = {}            # ip -> [timestamps]
SYNC_ACTIVE = False          # 是否已启用 GitHub 私有仓库自动备份

SEED_QUEEN = [
    ("赵灵儿", "爵士编舞师"),
    ("林小满", "K-pop 领舞"),
    ("苏 禾", "现代舞者"),
    ("陈 悦", "街舞 Breaking"),
    ("何一诺", "拉丁舞选手"),
    ("叶清欢", "国风舞者"),
]
SEED_KING = [
    ("陆知行", "Hip-hop 舞者"),
    ("沈 昱", "Popping 大神"),
    ("周斯年", "Locking 舞者"),
    ("顾南舟", "Breaking 飞人"),
    ("许一川", "Waacking 舞者"),
    ("江 野", "Urban 编舞"),
]


# ---------------------------------------------------------------- database --

def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(seed_if_empty=True):
    with _db_lock, db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS candidates(
                id     INTEGER PRIMARY KEY AUTOINCREMENT,
                gender TEXT NOT NULL CHECK(gender IN ('king','queen')),
                name   TEXT NOT NULL,
                title  TEXT NOT NULL DEFAULT '',
                photo  TEXT NOT NULL DEFAULT '',
                sort   INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS votes(
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                voter        TEXT NOT NULL UNIQUE,
                king_id      INTEGER NOT NULL,
                queen_id     INTEGER NOT NULL,
                ip           TEXT NOT NULL DEFAULT '',
                created_at   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings(
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pairs(
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                device     TEXT NOT NULL UNIQUE,   -- 一台设备只能提交一次
                name       TEXT NOT NULL UNIQUE,   -- 同一个人只能出现一次
                partner    TEXT NOT NULL UNIQUE,   -- 舞伴确定后不能再被选
                ip         TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS couples(
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                a_name  TEXT NOT NULL,
                b_name  TEXT NOT NULL,
                a_gender TEXT NOT NULL DEFAULT '',
                b_gender TEXT NOT NULL DEFAULT '',
                sort    INTEGER NOT NULL DEFAULT 0,
                active  INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS couple_votes(
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                device     TEXT NOT NULL UNIQUE,   -- 一台设备只能投一次
                couple_id  INTEGER NOT NULL,
                ip         TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )
        if conn.execute("SELECT 1 FROM settings WHERE key='secret'").fetchone() is None:
            conn.execute("INSERT INTO settings(key,value) VALUES('secret',?)",
                         (secrets.token_hex(32),))
        if conn.execute("SELECT 1 FROM settings WHERE key='admin_pass'").fetchone() is None:
            conn.execute("INSERT INTO settings(key,value) VALUES('admin_pass','admin123')")
        if conn.execute("SELECT 1 FROM settings WHERE key='pairs_open'").fetchone() is None:
            # 默认关闭，管理员在后台「舞伴」页手动开放
            conn.execute("INSERT INTO settings(key,value) VALUES('pairs_open','0')")
        if conn.execute("SELECT COUNT(*) c FROM candidates").fetchone()["c"] == 0 and seed_if_empty:
            for i, (n, t) in enumerate(SEED_KING):
                conn.execute(
                    "INSERT INTO candidates(gender,name,title,photo,sort) VALUES(?,?,?,?,?)",
                    ("king", n, t, "", i))
            for i, (n, t) in enumerate(SEED_QUEEN):
                conn.execute(
                    "INSERT INTO candidates(gender,name,title,photo,sort) VALUES(?,?,?,?,?)",
                    ("queen", n, t, "", i))
            # 以上为占位示例名单，拿到老师正式名单后在后台删除并重新导入
        conn.commit()


def get_setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


# ----------------------------------------------------------------- helpers --

def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def public_url():
    """读取公网隧道地址（由 启动-公网版.command 写入 public_url.txt）。"""
    try:
        with open(os.path.join(ROOT, "public_url.txt"), encoding="utf-8") as f:
            return f.read().strip().rstrip("/")
    except Exception:
        return ""


SERVER_PORT = 8000


def lan_ip():
    """探测本机局域网 IP，用于生成手机可访问的二维码地址。"""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.4)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = ""
    finally:
        s.close()
    if not ip or ip.startswith("127."):
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = ""
    return ip


def sha(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def read_json(handler):
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length <= 0 or length > MAX_BODY:
        return None
    raw = handler.rfile.read(length)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def client_ip(handler):
    fwd = handler.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return handler.client_address[0]


def rate_limited(ip):
    now = time.time()
    hits = [t for t in _ip_attempts.get(ip, []) if now - t < 3600]
    hits.append(now)
    _ip_attempts[ip] = hits
    return len(hits) > RATE_LIMIT


def save_data_url(data_url, folder=UPLOAD_DIR):
    """把前端 FileReader 读出的 dataURL 落盘，返回可访问路径。"""
    m = re.match(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.*)$", data_url, re.S)
    if not m:
        return None
    ext = {"jpeg": "jpg", "jpg": "jpg", "png": "png", "webp": "webp",
           "gif": "gif", "svg+xml": "svg"}.get(m.group(1).lower())
    if not ext:
        return None
    try:
        blob = base64.b64decode(m.group(2))
    except Exception:
        return None
    if len(blob) > 4 * 1024 * 1024:
        return None
    os.makedirs(folder, exist_ok=True)
    name = f"{uuid.uuid4().hex}.{ext}"
    with open(os.path.join(folder, name), "wb") as f:
        f.write(blob)
    return f"/uploads/{name}"


# ----------------------------------------------------------------- handler --

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DanceVote/1.0"

    # ---- plumbing ----
    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body, ctype, status=200, cache=False):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if not cache:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype=None, cache=True):
        if not os.path.isfile(path):
            return self.send_json({"error": "not found"}, 404)
        with open(path, "rb") as f:
            body = f.read()
        ctype = ctype or mimetypes_guess(path)
        self.send_bytes(body, ctype, cache=cache)

    @property
    def base_url(self):
        host = self.headers.get("Host", "localhost")
        return f"http://{host}"

    def session_token(self):
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        morsel = c.get("dv_admin")
        return morsel.value if morsel else None

    def is_admin(self):
        tok = self.session_token()
        if not tok:
            return False
        exp = _sessions.get(tok)
        if not exp or exp < time.time():
            _sessions.pop(tok, None)
            return False
        return True

    # ---- routes ----
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        q = parse_qs(u.query)

        if path == "/":
            return self.send_file(os.path.join(TEMPLATE_DIR, "vote.html"), "text/html; charset=utf-8", cache=False)
        if path == "/results":
            return self.send_file(os.path.join(TEMPLATE_DIR, "results.html"), "text/html; charset=utf-8", cache=False)
        if path == "/pairs":
            return self.send_file(os.path.join(TEMPLATE_DIR, "pairs.html"), "text/html; charset=utf-8", cache=False)
        if path == "/couples":
            return self.send_file(os.path.join(TEMPLATE_DIR, "couples.html"), "text/html; charset=utf-8", cache=False)
        if path == "/admin":
            return self.send_file(os.path.join(TEMPLATE_DIR, "admin.html"), "text/html; charset=utf-8", cache=False)

        if path == "/api/candidates":
            with db() as conn:
                rows = conn.execute(
                    "SELECT * FROM candidates WHERE active=1 ORDER BY gender, sort, id").fetchall()
            return self.send_json({"candidates": [dict(r) for r in rows]})

        if path == "/api/results":
            return self.send_json(self.results_payload())

        if path == "/api/pairs":
            return self.send_json(self.pairs_payload())

        if path == "/api/couples":
            return self.send_json(self.couples_payload())

        if path in ("/healthz", "/health"):
            return self.send_json({"ok": True, "service": "dance-vote",
                                   "sync": SYNC_ACTIVE})

        if path == "/api/lan":
            return self.send_json({"lan_ip": lan_ip(), "port": SERVER_PORT,
                                   "host": self.headers.get("Host", ""),
                                   "public_url": public_url()})

        if path == "/api/admin/me":
            if not self.is_admin():
                return self.send_json({"ok": False, "error": "未登录"}, 401)
            return self.send_json({"ok": True})

        if path == "/qr":
            data = q.get("data", [""])[0]
            size = int(q.get("size", ["512"])[0] or 512)
            if not data:
                return self.send_json({"error": "missing data"}, 400)
            qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                               box_size=8, border=2)
            qr.add_data(data[:1800])
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            img = img.resize((size, size))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return self.send_bytes(buf.getvalue(), "image/png", cache=True)

        if path.startswith("/uploads/"):
            safe = os.path.normpath(path[len("/uploads/"):])
            if safe.startswith(".."):
                return self.send_json({"error": "bad path"}, 400)
            return self.send_file(os.path.join(UPLOAD_DIR, safe))

        if path.startswith("/static/"):
            safe = os.path.normpath(path[len("/static/"):])
            if safe.startswith(".."):
                return self.send_json({"error": "bad path"}, 400)
            return self.send_file(os.path.join(STATIC_DIR, safe))

        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path

        if path == "/api/vote":
            return self.handle_vote()

        if path == "/api/status":
            body = read_json(self) or {}
            fp = str(body.get("fp") or "")[:512]
            if not fp:
                return self.send_json({"voted": False})
            with db() as conn:
                voter = sha(get_setting(conn, "secret") + fp)
            return self.send_json(self.vote_status(voter))

        if path == "/api/pairs/status":
            body = read_json(self) or {}
            fp = str(body.get("fp") or "")[:512]
            if not fp:
                return self.send_json({"joined": False})
            with db() as conn:
                voter = sha(get_setting(conn, "secret") + "pairs:" + fp)
                row = conn.execute(
                    "SELECT name, partner, created_at FROM pairs WHERE device=?",
                    (voter,)).fetchone()
            return self.send_json({"joined": bool(row), **(dict(row) if row else {})})

        if path == "/api/pairs":
            return self.handle_pair()

        if path == "/api/couples/status":
            body = read_json(self) or {}
            fp = str(body.get("fp") or "")[:512]
            if not fp:
                return self.send_json({"voted": False})
            with db() as conn:
                voter = sha(get_setting(conn, "secret") + "couples:" + fp)
                row = conn.execute(
                    """SELECT cv.created_at, cv.couple_id, c.a_name, c.b_name
                       FROM couple_votes cv JOIN couples c ON c.id=cv.couple_id
                       WHERE cv.device=?""", (voter,)).fetchone()
            return self.send_json({"voted": bool(row), **(dict(row) if row else {})})

        if path == "/api/couples":
            return self.handle_couple_vote()

        # ---- admin ----
        if path == "/api/admin/login":
            return self.handle_login()

        if path == "/api/admin/logout":
            tok = self.session_token()
            if tok:
                _sessions.pop(tok, None)
            payload = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Set-Cookie", "dv_admin=; Path=/; Max-Age=0")
            self.end_headers()
            self.wfile.write(payload)
            return

        if not self.is_admin():
            return self.send_json({"error": "未登录或登录已过期"}, 401)

        if path == "/api/admin/candidates":
            return self.handle_create_candidate()
        if path == "/api/admin/reset":
            with _db_lock, db() as conn:
                conn.execute("DELETE FROM votes")
                conn.commit()
            return self.send_json({"ok": True, "msg": "已清空全部投票"})
        if path == "/api/admin/pairs/reset":
            with _db_lock, db() as conn:
                conn.execute("DELETE FROM pairs")
                conn.commit()
            return self.send_json({"ok": True, "msg": "已清空舞伴名单"})

        if path == "/api/admin/pairs/open":
            body = read_json(self) or {}
            open_ = bool(body.get("open"))
            with _db_lock, db() as conn:
                conn.execute(
                    """INSERT INTO settings(key,value) VALUES('pairs_open',?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    ("1" if open_ else "0",))
                conn.commit()
            return self.send_json({"ok": True,
                                   "msg": "舞伴登记已开放" if open_ else "舞伴登记已关闭"})

        if path == "/api/admin/couples/reset":
            with _db_lock, db() as conn:
                conn.execute("DELETE FROM couple_votes")
                conn.execute("DELETE FROM couples")
                conn.commit()
            return self.send_json({"ok": True, "msg": "已清空组队名单和全部投票"})

        if path == "/api/admin/couples/votes/reset":
            with _db_lock, db() as conn:
                conn.execute("DELETE FROM couple_votes")
                conn.commit()
            return self.send_json({"ok": True, "msg": "已清空投票，名单保留"})

        if path == "/api/admin/couples":
            return self.handle_couple_import()

        if path == "/api/admin/password":
            body = read_json(self) or {}
            pw = (body.get("password") or "").strip()
            if len(pw) < 4:
                return self.send_json({"error": "新密码至少 4 位"}, 400)
            with _db_lock, db() as conn:
                conn.execute("UPDATE settings SET value=? WHERE key='admin_pass'", (pw,))
                conn.commit()
            return self.send_json({"ok": True, "msg": "密码已更新"})

        return self.send_json({"error": "not found"}, 404)

    def do_PUT(self):
        u = urlparse(self.path)
        if not self.is_admin():
            return self.send_json({"error": "未登录或登录已过期"}, 401)
        m = re.match(r"^/api/admin/candidates/(\d+)$", u.path)
        if not m:
            return self.send_json({"error": "not found"}, 404)
        return self.handle_update_candidate(int(m.group(1)))

    def do_DELETE(self):
        u = urlparse(self.path)
        if not self.is_admin():
            return self.send_json({"error": "未登录或登录已过期"}, 401)

        m = re.match(r"^/api/admin/pairs/(\d+)$", u.path)
        if m:
            with _db_lock, db() as conn:
                conn.execute("DELETE FROM pairs WHERE id=?", (int(m.group(1)),))
                conn.commit()
            return self.send_json({"ok": True})

        m = re.match(r"^/api/admin/couples/(\d+)$", u.path)
        if m:
            cid = int(m.group(1))
            with _db_lock, db() as conn:
                used = conn.execute("SELECT COUNT(*) c FROM couple_votes WHERE couple_id=?",
                                    (cid,)).fetchone()["c"]
                if used:
                    return self.send_json({"error": f"该组已有 {used} 票，不能删除（可先清空投票）"}, 409)
                conn.execute("DELETE FROM couples WHERE id=?", (cid,))
                conn.commit()
            return self.send_json({"ok": True})

        m = re.match(r"^/api/admin/candidates/(\d+)$", u.path)
        if not m:
            return self.send_json({"error": "not found"}, 404)
        cid = int(m.group(1))
        with _db_lock, db() as conn:
            used = conn.execute("SELECT COUNT(*) c FROM votes WHERE king_id=? OR queen_id=?",
                                (cid, cid)).fetchone()["c"]
            if used:
                return self.send_json({"error": f"该候选人已有 {used} 票，不能删除（可设为隐藏）"}, 409)
            conn.execute("DELETE FROM candidates WHERE id=?", (cid,))
            conn.commit()
        return self.send_json({"ok": True})

    # ---- logic ----
    def vote_status(self, voter):
        """根据设备指纹查询该设备的投票记录。"""
        if not voter:
            return {"voted": False}
        with db() as conn:
            row = conn.execute(
                """SELECT v.created_at AS time, k.name AS king, q.name AS queen
                   FROM votes v
                   LEFT JOIN candidates k ON k.id=v.king_id
                   LEFT JOIN candidates q ON q.id=v.queen_id
                   WHERE v.voter=?""", (voter,)).fetchone()
        if not row:
            return {"voted": False}
        return {"voted": True, **dict(row)}

    def handle_vote(self):
        body = read_json(self)
        if not body:
            return self.send_json({"error": "请求格式错误"}, 400)
        ip = client_ip(self)
        if rate_limited(ip):
            return self.send_json({"error": "操作过于频繁，请稍后再试"}, 429)

        fp = str(body.get("fp") or "")[:512]
        king_id = body.get("king_id")
        queen_id = body.get("queen_id")
        if not fp or len(fp) < 10:
            return self.send_json({"error": "设备标识缺失，请刷新页面重试"}, 400)
        try:
            king_id, queen_id = int(king_id), int(queen_id)
        except (TypeError, ValueError):
            return self.send_json({"error": "请同时选择 Dance King 和 Dance Queen"}, 400)

        with _db_lock, db() as conn:
            secret = get_setting(conn, "secret")
            voter = sha(secret + fp)

            if conn.execute("SELECT 1 FROM votes WHERE voter=?", (voter,)).fetchone():
                return self.send_json({"error": "该设备已经投过票了，一人只能投一次"}, 409)

            k = conn.execute("SELECT id FROM candidates WHERE id=? AND gender='king' AND active=1",
                             (king_id,)).fetchone()
            q = conn.execute("SELECT id FROM candidates WHERE id=? AND gender='queen' AND active=1",
                             (queen_id,)).fetchone()
            if not k or not q:
                return self.send_json({"error": "候选人不存在或已下架，请刷新页面"}, 400)

            try:
                conn.execute(
                    "INSERT INTO votes(voter,king_id,queen_id,ip,created_at) VALUES(?,?,?,?,?)",
                    (voter, king_id, queen_id, ip, now_iso()))
                conn.commit()
            except sqlite3.IntegrityError:
                return self.send_json({"error": "该设备已经投过票了，一人只能投一次"}, 409)

            name_k = conn.execute("SELECT name FROM candidates WHERE id=?", (king_id,)).fetchone()["name"]
            name_q = conn.execute("SELECT name FROM candidates WHERE id=?", (queen_id,)).fetchone()["name"]

        print(f"[vote] {now_iso()}  {name_k} × {name_q}  ip={ip}", flush=True)
        return self.send_json({"ok": True, "king": name_k, "queen": name_q})

    def handle_login(self):
        ip = client_ip(self)
        key = f"login:{ip}"
        now = time.time()
        hits = [t for t in _ip_attempts.get(key, []) if now - t < 3600]
        if len(hits) >= 10:                      # 同一 IP 每小时最多试 10 次密码
            return self.send_json({"error": "尝试次数过多，请 1 小时后再试"}, 429)
        hits.append(now)
        _ip_attempts[key] = hits

        body = read_json(self) or {}
        with db() as conn:
            expected = get_setting(conn, "admin_pass")
        if str(body.get("password") or "") != expected:
            time.sleep(0.6)
            return self.send_json({"error": "密码错误"}, 401)
        tok = secrets.token_urlsafe(24)
        _sessions[tok] = time.time() + 12 * 3600
        payload = json.dumps({"ok": True, "token": tok}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Set-Cookie",
            f"dv_admin={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200")
        self.end_headers()
        self.wfile.write(payload)

    def _candidate_payload(self, body):
        name = str(body.get("name") or "").strip()
        if not name:
            return None, "姓名不能为空"
        gender = body.get("gender")
        if gender not in ("king", "queen"):
            return None, "性别分组必须是 king 或 queen"
        photo = body.get("photo") or ""
        if photo.startswith("data:image"):
            saved = save_data_url(photo)
            if not saved:
                return None, "图片格式不支持或过大（建议 < 4MB）"
            photo = saved
        try:
            sort = int(body.get("sort") or 0)
        except (TypeError, ValueError):
            sort = 0
        return {"name": name[:40],
                "title": str(body.get("title") or "").strip()[:60],
                "photo": str(photo)[:500],
                "gender": gender,
                "sort": sort,
                "active": 1 if body.get("active", True) else 0}, None

    def handle_create_candidate(self):
        body = read_json(self) or {}
        data, err = self._candidate_payload(body)
        if err:
            return self.send_json({"error": err}, 400)
        with _db_lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO candidates(gender,name,title,photo,sort,active) VALUES(?,?,?,?,?,?)",
                (data["gender"], data["name"], data["title"], data["photo"], data["sort"], data["active"]))
            conn.commit()
            cid = cur.lastrowid
        with db() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
        return self.send_json({"ok": True, "candidate": dict(row)})

    def handle_update_candidate(self, cid):
        body = read_json(self) or {}
        data, err = self._candidate_payload(body)
        if err:
            return self.send_json({"error": err}, 400)
        with _db_lock, db() as conn:
            conn.execute(
                "UPDATE candidates SET gender=?,name=?,title=?,photo=?,sort=?,active=? WHERE id=?",
                (data["gender"], data["name"], data["title"], data["photo"],
                 data["sort"], data["active"], cid))
            conn.commit()
        with db() as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
        if not row:
            return self.send_json({"error": "候选人不存在"}, 404)
        return self.send_json({"ok": True, "candidate": dict(row)})

    # ---- 舞伴组队 ----
    @staticmethod
    def _name_key(s):
        """姓名归一化：去掉所有空格并转小写，避免 '沈 昱' 和 '沈昱' 绕过唯一性。"""
        return re.sub(r"\s+", "", str(s)).lower()

    def handle_pair(self):
        with db() as conn:
            if get_setting(conn, "pairs_open", "0") != "1":
                return self.send_json({"error": "舞伴登记已关闭，不能再提交"}, 403)
        ip = client_ip(self)
        now = time.time()
        key = f"pairs:{ip}"
        hits = [t for t in _ip_attempts.get(key, []) if now - t < 3600]
        if len(hits) >= 20:
            return self.send_json({"error": "操作过于频繁，请稍后再试"}, 429)
        hits.append(now)
        _ip_attempts[key] = hits

        body = read_json(self) or {}
        fp = str(body.get("fp") or "")[:512]
        name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()
        partner = re.sub(r"\s+", " ", str(body.get("partner") or "")).strip()

        if not fp or len(fp) < 10:
            return self.send_json({"error": "设备标识缺失，请刷新页面重试"}, 400)
        if not name or not partner:
            return self.send_json({"error": "请把自己和舞伴的名字都填上"}, 400)
        if len(name) > 20 or len(partner) > 20:
            return self.send_json({"error": "名字太长了（最多 20 个字）"}, 400)

        nk, pk = self._name_key(name), self._name_key(partner)
        if nk == pk:
            return self.send_json({"error": "不能和自己组队哦"}, 400)

        with _db_lock, db() as conn:
            secret = get_setting(conn, "secret")
            device = sha(secret + "pairs:" + fp)

            if conn.execute("SELECT 1 FROM pairs WHERE device=?", (device,)).fetchone():
                return self.send_json({"error": "这台设备已经登记过了，不能重复提交"}, 409)

            rows = conn.execute("SELECT name, partner FROM pairs").fetchall()
            names = {self._name_key(r["name"]) for r in rows}
            partners = {self._name_key(r["partner"]) for r in rows}

            if nk in names:
                return self.send_json({"error": f"「{name}」已经报过名了，不能重复"}, 409)
            if nk in partners:
                return self.send_json({"error": f"「{name}」已经是别人的舞伴了"}, 409)
            if pk in names:
                return self.send_json({"error": f"「{partner}」已经报过名了，不能再当舞伴"}, 409)
            if pk in partners:
                return self.send_json({"error": f"「{partner}」已经被选走了，先到先得"}, 409)

            try:
                conn.execute(
                    "INSERT INTO pairs(device,name,partner,ip,created_at) VALUES(?,?,?,?,?)",
                    (device, name, partner, ip, now_iso()))
                conn.commit()
            except sqlite3.IntegrityError:
                return self.send_json({"error": "重复提交：名字或舞伴已存在"}, 409)

        print(f"[pair] {now_iso()}  {name} × {partner}  ip={ip}", flush=True)
        return self.send_json({"ok": True, "name": name, "partner": partner})

    def pairs_payload(self):
        with db() as conn:
            rows = conn.execute(
                "SELECT id,name,partner,created_at FROM pairs ORDER BY id").fetchall()
            is_open = get_setting(conn, "pairs_open", "0") == "1"
        return {"total": len(rows), "pairs": [dict(r) for r in rows], "open": is_open}

    # ---- 按组投票（一对儿一对儿投） ----
    @staticmethod
    def norm_gender(v):
        v = (v or "").strip().lower()
        if v in ("男", "m", "male", "king", "k", "♂"):
            return "king"
        if v in ("女", "f", "female", "queen", "q", "♀"):
            return "queen"
        return ""

    @staticmethod
    def parse_couple_line(line):
        """支持：张三,李四 ／ 张三，李四 ／ 张三×李四 ／ 张三,男,李四,女"""
        parts = [p.strip() for p in
                 re.split(r"[,，、*×]|(?<=.)\s+[xX]\s+(?=.)", line) if p.strip()]
        if len(parts) == 2:
            return parts[0], "", parts[1], ""
        if len(parts) == 4:
            return (parts[0], Handler.norm_gender(parts[1]),
                    parts[2], Handler.norm_gender(parts[3]))
        return None

    def handle_couple_import(self):
        body = read_json(self) or {}
        lines = body.get("lines") or []
        if isinstance(lines, str):
            lines = lines.split("\n")
        if not lines:
            return self.send_json({"error": "没有可导入的内容"}, 400)

        ok = fail = 0
        errors = []
        with _db_lock, db() as conn:
            used = set()
            for r in conn.execute("SELECT a_name,b_name FROM couples").fetchall():
                used.add(self._name_key(r["a_name"]))
                used.add(self._name_key(r["b_name"]))
            sort = conn.execute("SELECT COALESCE(MAX(sort),-1) s FROM couples").fetchone()["s"] + 1
            cand_gender = {self._name_key(r["name"]): r["gender"]
                           for r in conn.execute("SELECT name,gender FROM candidates")}

            for raw in lines:
                line = str(raw).strip()
                if not line:
                    continue
                parsed = self.parse_couple_line(line)
                if not parsed:
                    fail += 1
                    errors.append(f"格式不对：{line}")
                    continue
                a, ag, b, bg = parsed
                ka, kb = self._name_key(a), self._name_key(b)
                if ka == kb:
                    fail += 1
                    errors.append(f"一组里两个人不能同名：{line}")
                    continue
                if ka in used or kb in used:
                    fail += 1
                    errors.append(f"这组里有人已经在别的组了：{line}")
                    continue
                ag = ag or cand_gender.get(ka, "")
                bg = bg or cand_gender.get(kb, "")
                conn.execute(
                    "INSERT INTO couples(a_name,b_name,a_gender,b_gender,sort) VALUES(?,?,?,?,?)",
                    (a, b, ag, bg, sort))
                used.add(ka)
                used.add(kb)
                sort += 1
                ok += 1
            conn.commit()

        msg = f"导入成功 {ok} 组"
        if fail:
            msg += f"，失败 {fail} 行"
        return self.send_json({"ok": True, "imported": ok, "failed": fail,
                               "errors": errors[:8], "msg": msg})

    def handle_couple_vote(self):
        ip = client_ip(self)
        now = time.time()
        key = f"couples:{ip}"
        hits = [t for t in _ip_attempts.get(key, []) if now - t < 3600]
        if len(hits) >= 40:
            return self.send_json({"error": "操作过于频繁，请稍后再试"}, 429)
        hits.append(now)
        _ip_attempts[key] = hits

        body = read_json(self) or {}
        fp = str(body.get("fp") or "")[:512]
        try:
            couple_id = int(body.get("couple_id"))
        except (TypeError, ValueError):
            return self.send_json({"error": "请先选择一组"}, 400)
        if not fp or len(fp) < 10:
            return self.send_json({"error": "设备标识缺失，请刷新页面重试"}, 400)

        with _db_lock, db() as conn:
            secret = get_setting(conn, "secret")
            device = sha(secret + "couples:" + fp)

            if conn.execute("SELECT 1 FROM couple_votes WHERE device=?", (device,)).fetchone():
                return self.send_json({"error": "这台设备已经投过票了，一组只能投一次"}, 409)

            c = conn.execute("SELECT * FROM couples WHERE id=? AND active=1",
                             (couple_id,)).fetchone()
            if not c:
                return self.send_json({"error": "这一组不存在或已下架，请刷新页面"}, 400)

            try:
                conn.execute(
                    "INSERT INTO couple_votes(device,couple_id,ip,created_at) VALUES(?,?,?,?)",
                    (device, couple_id, ip, now_iso()))
                conn.commit()
            except sqlite3.IntegrityError:
                return self.send_json({"error": "这台设备已经投过票了，一组只能投一次"}, 409)

        label = f"{c['a_name']} × {c['b_name']}"
        print(f"[couple-vote] {now_iso()}  {label}  ip={ip}", flush=True)
        return self.send_json({"ok": True, "label": label})

    def couples_payload(self):
        with db() as conn:
            rows = conn.execute(
                """SELECT c.*, COUNT(v.id) AS votes
                   FROM couples c
                   LEFT JOIN couple_votes v ON v.couple_id=c.id
                   WHERE c.active=1
                   GROUP BY c.id ORDER BY c.sort, c.id""").fetchall()
            total = conn.execute("SELECT COUNT(*) c FROM couple_votes").fetchone()["c"]
            cand = {self._name_key(r["name"]): r["gender"]
                    for r in conn.execute("SELECT name,gender FROM candidates")}
        out = []
        for r in rows:
            d = dict(r)
            d["a_gender"] = d["a_gender"] or cand.get(self._name_key(d["a_name"]), "")
            d["b_gender"] = d["b_gender"] or cand.get(self._name_key(d["b_name"]), "")
            d["label"] = f"{d['a_name']} × {d['b_name']}"
            out.append(d)
        return {"total_votes": total, "couples": out}

    def results_payload(self):
        with db() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM votes").fetchone()["c"]
            rows = conn.execute(
                """SELECT c.id,c.gender,c.name,c.title,c.photo,c.sort,c.active,
                          COUNT(v.id) AS votes
                   FROM candidates c
                   LEFT JOIN votes v ON v.king_id=c.id OR v.queen_id=c.id
                   GROUP BY c.id ORDER BY c.gender, votes DESC, c.sort"""
            ).fetchall()
            recent = conn.execute(
                """SELECT v.created_at, k.name AS king, q.name AS queen
                   FROM votes v
                   JOIN candidates k ON k.id=v.king_id
                   JOIN candidates q ON q.id=v.queen_id
                   ORDER BY v.id DESC LIMIT 8"""
            ).fetchall()
        return {
            "total": total,
            "generated_at": now_iso(),
            "candidates": [dict(r) for r in rows],
            "recent": [dict(r) for r in recent],
        }

def mimetypes_guess(path):
    ext = os.path.splitext(path)[1].lower()
    return {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".ico": "image/x-icon",
    }.get(ext, "application/octet-stream")


def main():
    global SERVER_PORT, SYNC_ACTIVE
    ap = argparse.ArgumentParser(description="Dance King / Dance Queen 扫码投票")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args()
    # Render 等平台通过 PORT 环境变量指定端口
    SERVER_PORT = int(os.environ.get("PORT") or args.port)

    os.makedirs(UPLOAD_DIR, exist_ok=True)

    # ---- 启动时先从 GitHub 私有仓库拉取数据（Render 免费版磁盘是临时的）----
    sync = None
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if token:
        from sync_store import SyncManager
        sync = SyncManager(DB_PATH, UPLOAD_DIR, token=token)
        last_err = None
        restored = False
        for attempt in range(1, 4):
            try:
                restored = sync.pull_on_startup()
                last_err = None
                break
            except Exception as e:
                last_err = e
                print(f"[sync] 启动拉取数据失败（第 {attempt} 次）: {e}", flush=True)
                if attempt < 3:
                    time.sleep(3)
        if last_err is not None:
            print("[sync] 无法从 GitHub 私有仓库恢复数据，为避免覆盖远端数据，服务暂不启动。"
                  "请检查 GITHUB_TOKEN / DATA_REPO 配置。", flush=True)
            raise SystemExit(1)
        if restored:
            print(f"[sync] 已从 GitHub 私有仓库恢复数据：{sync.store.repo}", flush=True)
        else:
            print(f"[sync] 私有仓库暂无数据，将上传初始数据：{sync.store.repo}", flush=True)
    else:
        print("[sync] 未设置 GITHUB_TOKEN：本地模式，不启用 GitHub 自动备份", flush=True)

    init_db(seed_if_empty=not os.path.exists(DB_PATH))

    if sync is not None:
        sync.start()
        SYNC_ACTIVE = True

    httpd = ThreadingHTTPServer((args.host, SERVER_PORT), Handler)
    httpd.daemon_threads = True
    lan = lan_ip()
    pub = public_url()
    print(f"\n  ★ Dance King & Dance Queen 投票站已启动", flush=True)
    print(f"    本机访问   http://localhost:{SERVER_PORT}/", flush=True)
    print(f"    局域网访问 http://{lan}:{SERVER_PORT}/", flush=True)
    print(f"    公网访问   {pub + '/' if pub else '（未开启公网，先运行 启动-公网版.command）'}", flush=True)
    print(f"    排行榜     http://localhost:{SERVER_PORT}/results", flush=True)
    print(f"    管理后台   http://localhost:{SERVER_PORT}/admin  (默认密码 admin123)\n", flush=True)

    import signal

    def _ask_shutdown(*_args):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _ask_shutdown)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if sync is not None:
            sync.stop()
            try:
                sync.sync_once()      # 退出前最后再同步一次
            except Exception as e:
                print(f"[sync] 退出前最后一次备份失败: {e}", flush=True)
        print("\n已停止")


if __name__ == "__main__":
    main()
