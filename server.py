import http.server
import json
import sqlite3
import hashlib
import hmac
import uuid
import os
import secrets
import time
import threading
from collections import deque
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_FILES = {'/': 'index.html', '/index.html': 'index.html',
                '/logo.jpg': 'logo.jpg', '/bg_watercolor.jpg': 'bg_watercolor.jpg'}

# Load environment variables from .env file if present
env_file_path = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(env_file_path):
    with open(env_file_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, val = line.split("=", 1)
                os.environ.setdefault(key.strip(), val.strip())

PORT = int(os.environ.get("PORT", 8000))
DB_FILE = os.path.abspath(os.environ.get("DB_FILE", os.path.join(BASE_DIR, "queue.db")))
SECRET_KEY = os.environ.get("SECRET_KEY", secrets.token_hex(32)).encode('utf-8')
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_SESSION_SECONDS = 8 * 60 * 60
LOGIN_ATTEMPTS = deque()
LOGIN_LOCK = threading.Lock()
MAX_BODY_BYTES = 8192
VIETNAM_TZ = timezone(timedelta(hours=7))

def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_FILE)), exist_ok=True)
    conn = get_db()
    conn.execute("PRAGMA journal_mode=WAL;")
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS daily_counters (
            date_key TEXT PRIMARY KEY,
            current_number INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS tickets (
            ticket_id TEXT PRIMARY KEY,
            date_key TEXT NOT NULL,
            ticket_number INTEGER NOT NULL,
            idempotency_key TEXT UNIQUE,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            checksum TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            completed_at TEXT
        );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_tickets_date_key ON tickets(date_key);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_tickets_idempotency ON tickets(idempotency_key);")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_daily_number ON tickets(date_key, ticket_number);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_tickets_waiting ON tickets(date_key, status, ticket_number);")
    conn.commit()
    conn.close()

def generate_checksum(ticket_id, date_key, ticket_number, created_at):
    raw = f"{ticket_id}:{date_key}:{ticket_number}:{created_at}"
    return hmac.new(SECRET_KEY, raw.encode('utf-8'), hashlib.sha256).hexdigest()

def get_current_date_key():
    now = datetime.now(VIETNAM_TZ)
    return now.strftime("%Y-%m-%d")


def create_admin_token():
    payload = f"{int(time.time())}.{secrets.token_hex(16)}"
    signature = hmac.new(SECRET_KEY, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def valid_admin_token(token):
    if not isinstance(token, str) or len(token) > 128:
        return False
    try:
        issued_at, nonce, signature = token.split('.')
        age = time.time() - int(issued_at)
        expected = hmac.new(SECRET_KEY, f"{issued_at}.{nonce}".encode(), hashlib.sha256).hexdigest()
        return 0 <= age < ADMIN_SESSION_SECONDS and hmac.compare_digest(signature, expected)
    except (ValueError, TypeError, AttributeError):
        return False

class QueueHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except sqlite3.Error as error:
            self.log_error('Database unavailable: %s', error)
            self.send_json(503, {"success": False, "error": "Dữ liệu tạm thời chưa sẵn sàng, vui lòng thử lại"})

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def is_admin(self):
        authorization = self.headers.get('Authorization', '')
        return authorization.startswith('Bearer ') and valid_admin_token(authorization[7:])

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.end_headers()

    def do_HEAD(self):
        public_file = PUBLIC_FILES.get(urlparse(self.path).path)
        if public_file is None:
            self.send_error(404)
            return
        self.path = '/' + public_file
        super().do_HEAD()

    def send_json(self, status_code, data):
        try:
            payload = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status_code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def do_GET(self):
        parsed_url = urlparse(self.path)
        if parsed_url.path == '/healthz':
            conn = get_db()
            try:
                conn.execute('SELECT 1 FROM daily_counters LIMIT 1').fetchone()
            finally:
                conn.close()
            self.send_json(200, {"success": True})
            return
        if parsed_url.path == '/api/queue/status':
            query_params = parse_qs(parsed_url.query)
            ticket_num_param = query_params.get('ticket_number', [None])[0]
            ticket_id_param = query_params.get('ticket_id', [None])[0]
            
            date_key = get_current_date_key()
            conn = get_db()
            conn.execute("BEGIN;")
            cursor = conn.cursor()
            cursor.execute("SELECT current_number FROM daily_counters WHERE date_key = ?", (date_key,))
            row = cursor.fetchone()
            current_num = row['current_number'] if row else 0
            
            cursor.execute("SELECT COUNT(*) as cnt FROM tickets WHERE date_key = ? AND status = 'ISSUED'", (date_key,))
            total_waiting = cursor.fetchone()['cnt']
            
            waiting_ahead = 0
            my_ticket_status = None
            if ticket_id_param:
                cursor.execute("SELECT status, date_key, ticket_number FROM tickets WHERE ticket_id = ?", (ticket_id_param,))
                t_row = cursor.fetchone()
                if t_row and t_row['date_key'] == date_key:
                    my_ticket_status = t_row['status']
                    ticket_num_param = str(t_row['ticket_number'])
                else:
                    my_ticket_status = 'EXPIRED'
                    ticket_num_param = None

            if ticket_num_param is not None and ticket_num_param != '':
                try:
                    t_num = int(ticket_num_param)
                    cursor.execute(
                        "SELECT COUNT(*) as cnt FROM tickets WHERE date_key = ? AND status = 'ISSUED' AND ticket_number < ?",
                        (date_key, t_num)
                    )
                    waiting_ahead = cursor.fetchone()['cnt']
                    if not ticket_id_param:
                        cursor.execute("SELECT status FROM tickets WHERE date_key = ? AND ticket_number = ?", (date_key, t_num))
                        t_row = cursor.fetchone()
                        if t_row:
                            my_ticket_status = t_row['status']
                except ValueError:
                    waiting_ahead = 0

            now = datetime.now(VIETNAM_TZ)
            conn.close()
            self.send_json(200, {
                "success": True,
                "server_date": date_key,
                "server_time": now.isoformat(),
                "latest_issued_number": current_num,
                "total_waiting": total_waiting,
                "waiting_ahead": waiting_ahead,
                "my_ticket_status": my_ticket_status
            })
            return

        if parsed_url.path == '/api/admin/tickets':
            if not self.is_admin():
                self.send_json(401, {"success": False, "error": "Chưa đăng nhập hoặc phiên làm việc hết hạn"})
                return
            
            date_key = get_current_date_key()
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM tickets WHERE date_key = ? ORDER BY ticket_number ASC", (date_key,))
            rows = cursor.fetchall()
            tickets = []
            waiting_cnt = 0
            completed_cnt = 0
            for r in rows:
                t_dict = {
                    "ticket_id": r['ticket_id'],
                    "date_key": r['date_key'],
                    "ticket_number": r['ticket_number'],
                    "status": r['status'],
                    "created_at": r['created_at'],
                    "completed_at": r['completed_at']
                }
                tickets.append(t_dict)
                if r['status'] == 'ISSUED':
                    waiting_cnt += 1
                elif r['status'] == 'COMPLETED':
                    completed_cnt += 1
            
            cursor.execute("SELECT current_number FROM daily_counters WHERE date_key = ?", (date_key,))
            c_row = cursor.fetchone()
            latest_number = c_row['current_number'] if c_row else 0
            conn.close()

            self.send_json(200, {
                "success": True,
                "date_key": date_key,
                "latest_number": latest_number,
                "total_tickets": len(tickets),
                "waiting_count": waiting_cnt,
                "completed_count": completed_cnt,
                "tickets": tickets
            })
            return

        public_file = PUBLIC_FILES.get(parsed_url.path)
        if public_file is None:
            self.send_json(404, {"success": False, "error": "Không tìm thấy trang"})
            return
        self.path = '/' + public_file
        return super().do_GET()

    def do_POST(self):
        self.path = urlparse(self.path).path
        if self.headers.get('Transfer-Encoding'):
            self.send_json(400, {"success": False, "error": "Không hỗ trợ Transfer-Encoding"})
            return
        if self.headers.get_content_type() != 'application/json':
            self.send_json(415, {"success": False, "error": "Yêu cầu Content-Type: application/json"})
            return
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            if not 0 < content_length <= MAX_BODY_BYTES:
                self.send_json(413 if content_length > MAX_BODY_BYTES else 400,
                               {"success": False, "error": "Kích thước yêu cầu không hợp lệ"})
                return
            body = json.loads(self.rfile.read(content_length).decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            self.send_json(400, {"success": False, "error": "JSON không hợp lệ"})
            return
        if not isinstance(body, dict):
            self.send_json(400, {"success": False, "error": "JSON phải là một object"})
            return
        for field in ('username', 'password', 'ticket_id', 'checksum', 'idempotency_key'):
            if field in body and (not isinstance(body[field], str) or len(body[field]) > 256):
                self.send_json(400, {"success": False, "error": f"{field} không hợp lệ"})
                return

        if self.path == '/api/queue/issue':
            idempotency_key = body.get('idempotency_key') or self.headers.get('X-Idempotency-Key')
            if not idempotency_key or len(idempotency_key) > 128:
                self.send_json(400, {"success": False, "error": "Cần idempotency_key dài tối đa 128 ký tự"})
                return
            date_key = get_current_date_key()

            conn = get_db()
            try:
                # Check and allocate under the same write lock, including retries.
                conn.execute("BEGIN IMMEDIATE TRANSACTION;")
                date_key = get_current_date_key()
                if idempotency_key:
                    cursor = conn.cursor()
                    cursor.execute("SELECT * FROM tickets WHERE idempotency_key = ?", (idempotency_key,))
                    existing = cursor.fetchone()
                    if existing and existing['date_key'] == date_key:
                        conn.close()
                        self.send_json(200, {
                            "success": True,
                            "reissued": True,
                            "ticket": {
                                "ticket_id": existing['ticket_id'],
                                "date_key": existing['date_key'],
                                "ticket_number": existing['ticket_number'],
                                "status": existing['status'],
                                "checksum": existing['checksum'],
                                "created_at": existing['created_at']
                            }
                        })
                        return
                    if existing:
                        cursor.execute("UPDATE tickets SET idempotency_key = NULL WHERE ticket_id = ?", (existing['ticket_id'],))

                cursor = conn.cursor()

                # Get or initialize today's counter
                cursor.execute("SELECT current_number FROM daily_counters WHERE date_key = ?", (date_key,))
                row = cursor.fetchone()

                if row is None:
                    next_number = 1
                    cursor.execute(
                        "INSERT INTO daily_counters (date_key, current_number, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
                        (date_key, next_number)
                    )
                    # 🧹 AUTO PRUNING: Automatically purge data older than 30 days to keep DB micro-sized
                    cursor.execute("DELETE FROM tickets WHERE date_key < date(?, '-30 days')", (date_key,))
                    cursor.execute("DELETE FROM daily_counters WHERE date_key < date(?, '-30 days')", (date_key,))
                else:
                    next_number = row['current_number'] + 1
                    cursor.execute(
                        "UPDATE daily_counters SET current_number = ?, updated_at = CURRENT_TIMESTAMP WHERE date_key = ?",
                        (next_number, date_key)
                    )

                # Create ticket record
                ticket_id = str(uuid.uuid4())
                created_at = datetime.now(VIETNAM_TZ).isoformat()
                checksum = generate_checksum(ticket_id, date_key, next_number, created_at)

                cursor.execute(
                    """INSERT INTO tickets 
                       (ticket_id, date_key, ticket_number, idempotency_key, status, checksum, created_at) 
                       VALUES (?, ?, ?, ?, 'ISSUED', ?, ?)""",
                    (ticket_id, date_key, next_number, idempotency_key, checksum, created_at)
                )

                # Calculate count of people waiting ahead
                cursor.execute(
                    "SELECT COUNT(*) as cnt FROM tickets WHERE date_key = ? AND status = 'ISSUED' AND ticket_number < ?",
                    (date_key, next_number)
                )
                waiting_ahead = cursor.fetchone()['cnt']

                conn.commit()
                conn.close()

                self.send_json(201, {
                    "success": True,
                    "reissued": False,
                    "ticket": {
                        "ticket_id": ticket_id,
                        "date_key": date_key,
                        "ticket_number": next_number,
                        "status": "ISSUED",
                        "checksum": checksum,
                        "created_at": created_at,
                        "waiting_ahead": waiting_ahead
                    }
                })

            except sqlite3.Error as e:
                conn.rollback()
                conn.close()
                self.log_error('Database write failed: %s', e)
                self.send_json(503, {"success": False, "error": "Chưa lưu được dữ liệu, vui lòng thử lại"})
            return

        elif self.path == '/api/queue/complete':
            ticket_id = body.get('ticket_id')
            if not ticket_id:
                self.send_json(400, {"success": False, "error": "Thiếu ticket_id"})
                return

            conn = get_db()
            try:
                conn.execute("BEGIN IMMEDIATE TRANSACTION;")
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,))
                ticket = cursor.fetchone()
                if not ticket:
                    conn.close()
                    self.send_json(404, {"success": False, "error": "Không tìm thấy vé"})
                    return

                if not hmac.compare_digest(body.get('checksum', '').encode(), ticket['checksum'].encode()):
                    conn.close()
                    self.send_json(403, {"success": False, "error": "Mã xác thực vé không hợp lệ"})
                    return

                if ticket['date_key'] != get_current_date_key():
                    conn.close()
                    self.send_json(410, {"success": False, "error": "Vé đã hết hạn"})
                    return

                if ticket['status'] == 'COMPLETED':
                    conn.close()
                    self.send_json(200, {"success": True, "ticket_id": ticket_id, "status": "COMPLETED"})
                    return

                # Strict FIFO check: Cannot complete if any previous ticket for today is still ISSUED
                date_key = ticket['date_key']
                ticket_number = ticket['ticket_number']
                cursor.execute(
                    "SELECT ticket_number FROM tickets WHERE date_key = ? AND status = 'ISSUED' AND ticket_number < ? ORDER BY ticket_number ASC LIMIT 1",
                    (date_key, ticket_number)
                )
                prev_ticket = cursor.fetchone()
                if prev_ticket:
                    conn.close()
                    prev_num = prev_ticket['ticket_number']
                    self.send_json(400, {
                        "success": False,
                        "error": f"Chưa thể hoàn tất! Số thứ tự #{prev_num:03d} trước bạn chưa hoàn thành dịch vụ."
                    })
                    return

                completed_at = datetime.now(VIETNAM_TZ).isoformat()
                cursor.execute(
                    "UPDATE tickets SET status = 'COMPLETED', completed_at = ? WHERE ticket_id = ?",
                    (completed_at, ticket_id)
                )
                conn.commit()
                conn.close()

                self.send_json(200, {
                    "success": True,
                    "ticket_id": ticket_id,
                    "status": "COMPLETED",
                    "completed_at": completed_at
                })
            except sqlite3.Error as e:
                conn.rollback()
                conn.close()
                self.log_error('Database write failed: %s', e)
                self.send_json(503, {"success": False, "error": "Chưa lưu được dữ liệu, vui lòng thử lại"})
            return

        elif self.path == '/api/admin/login':
            with LOGIN_LOCK:
                now = time.monotonic()
                while LOGIN_ATTEMPTS and now - LOGIN_ATTEMPTS[0] >= 60:
                    LOGIN_ATTEMPTS.popleft()
                limited = len(LOGIN_ATTEMPTS) >= 10
                if not limited:
                    LOGIN_ATTEMPTS.append(now)
            if limited:
                self.send_json(429, {"success": False, "error": "Quá nhiều lần đăng nhập, thử lại sau 1 phút"})
                return
            username = body.get('username', '').strip()
            password = body.get('password', '')
            if not ADMIN_USERNAME or not ADMIN_PASSWORD:
                self.send_json(503, {"success": False, "error": "Chưa cấu hình tài khoản Admin trên máy chủ"})
                return
            if (hmac.compare_digest(username.encode(), ADMIN_USERNAME.encode()) and
                    hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode())):
                self.send_json(200, {
                    "success": True,
                    "token": create_admin_token(),
                    "message": "Đăng nhập Admin thành công!"
                })
            else:
                self.send_json(401, {
                    "success": False,
                    "error": "Tài khoản hoặc mật khẩu Admin không chính xác!"
                })
            return

        elif self.path == '/api/admin/complete':
            if not self.is_admin():
                self.send_json(401, {"success": False, "error": "Chưa đăng nhập Admin hoặc phiên đã hết hạn"})
                return

            ticket_id = body.get('ticket_id')
            if not ticket_id:
                self.send_json(400, {"success": False, "error": "Thiếu ticket_id"})
                return

            conn = get_db()
            try:
                conn.execute("BEGIN IMMEDIATE TRANSACTION;")
                cursor = conn.cursor()
                completed_at = datetime.now(VIETNAM_TZ).isoformat()
                cursor.execute(
                    "UPDATE tickets SET status = 'COMPLETED', completed_at = COALESCE(completed_at, ?) WHERE ticket_id = ? AND date_key = ?",
                    (completed_at, ticket_id, get_current_date_key())
                )
                if cursor.rowcount == 0:
                    conn.close()
                    self.send_json(404, {"success": False, "error": "Không tìm thấy vé"})
                    return
                conn.commit()
                conn.close()
                self.send_json(200, {"success": True, "message": "Đã hoàn tất vé từ quyền Admin"})
            except sqlite3.Error as e:
                conn.rollback()
                conn.close()
                self.log_error('Database write failed: %s', e)
                self.send_json(503, {"success": False, "error": "Chưa lưu được dữ liệu, vui lòng thử lại"})
            return

        elif self.path == '/api/admin/reset':
            if not self.is_admin():
                self.send_json(401, {"success": False, "error": "Chưa đăng nhập Admin hoặc phiên đã hết hạn"})
                return

            date_key = get_current_date_key()
            conn = get_db()
            try:
                conn.execute("BEGIN IMMEDIATE TRANSACTION;")
                cursor = conn.cursor()
                cursor.execute("DELETE FROM tickets WHERE date_key = ?", (date_key,))
                cursor.execute("UPDATE daily_counters SET current_number = 0, updated_at = CURRENT_TIMESTAMP WHERE date_key = ?", (date_key,))
                conn.commit()
                conn.close()
                self.send_json(200, {"success": True, "message": "Đã reset toàn bộ số thứ tự hôm nay!"})
            except sqlite3.Error as e:
                conn.rollback()
                conn.close()
                self.log_error('Database write failed: %s', e)
                self.send_json(503, {"success": False, "error": "Chưa lưu được dữ liệu, vui lòng thử lại"})
            return

        self.send_json(404, {"success": False, "error": "Endpoint không tồn tại"})

def validate_config():
    if os.environ.get('RENDER'):
        if len(os.environ.get('SECRET_KEY', '')) < 32:
            raise RuntimeError('Set SECRET_KEY to a random secret of at least 32 characters in Render Environment.')
        if not ADMIN_USERNAME or not ADMIN_PASSWORD:
            raise RuntimeError('Set ADMIN_USERNAME and a new ADMIN_PASSWORD in Render Environment.')


if __name__ == '__main__':
    validate_config()
    init_db()
    print(f"[INFO] Server QR Boc So Thu Tu dang chay tai: http://localhost:{PORT}")
    with http.server.ThreadingHTTPServer(("", PORT), QueueHTTPRequestHandler) as httpd:
        httpd.serve_forever()
