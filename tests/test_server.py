import http.client
import json
import tempfile
import threading
import unittest
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

import server


class QuietHandler(server.QueueHTTPRequestHandler):
    def log_message(self, *args):
        pass


class ServerTests(unittest.TestCase):
    def setUp(self):
        server.LOGIN_ATTEMPTS.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.settings = patch.multiple(server, ADMIN_USERNAME="test-admin", ADMIN_PASSWORD="test-password")
        self.settings.start()
        self.old_db = server.DB_FILE
        server.DB_FILE = str(Path(self.temp.name) / "queue.db")
        server.init_db()
        self.httpd = server.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), QuietHandler
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()
        server.DB_FILE = self.old_db
        self.temp.cleanup()
        self.settings.stop()

    def request(self, path, method="GET", body=None, headers=None):
        conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=10)
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        conn.request(method, path, body, headers or {})
        response = conn.getresponse()
        data = response.read()
        result = (response.status, dict(response.getheaders()), data)
        conn.close()
        return result

    def api(self, path, body=None, headers=None):
        status, _, data = self.request(path, "POST" if body is not None else "GET", body,
                                       {"Content-Type": "application/json", **(headers or {})})
        return status, json.loads(data)

    def admin_headers(self):
        status, data = self.api('/api/admin/login', {"username": "test-admin", "password": "test-password"})
        self.assertEqual(status, 200)
        return {"Authorization": "Bearer " + data["token"]}

    def test_admin_authentication(self):
        headers = self.admin_headers()
        self.assertEqual(self.api('/api/admin/tickets', headers=headers)[0], 200)
        for token in ['', 'admin-session-token-3003', headers['Authorization'] + 'x', 'Bearer ' + '9' * 500 + '.n.sig']:
            self.assertEqual(self.api('/api/admin/tickets', headers={"Authorization": token})[0], 401)
        self.assertEqual(self.api('/api/admin/tickets?token=' + headers['Authorization'][7:])[0], 401)
        self.assertEqual(self.api('/api/admin/reset', {})[0], 401)
        with patch.object(server.time, 'time', return_value=server.time.time() + server.ADMIN_SESSION_SECONDS + 1):
            self.assertEqual(self.api('/api/admin/tickets', headers=headers)[0], 401)

    def test_admin_disabled_without_configuration(self):
        with patch.object(server, 'ADMIN_PASSWORD', ''):
            self.assertEqual(self.api('/api/admin/login', {"username": "a", "password": "b"})[0], 503)

    def test_invalid_requests_do_not_issue_tickets(self):
        for body in [b'{', b'[]', b'null', {"idempotency_key": []}, {}, {"idempotency_key": "x" * 129}]:
            self.assertEqual(self.api('/api/queue/issue', body)[0], 400)
        self.assertEqual(self.request('/api/queue/issue', 'POST', b'{}')[0], 415)
        for length, expected in [('no', 400), ('-1', 400), ('8193', 413)]:
            self.assertEqual(self.request('/api/queue/issue', 'POST', b'{}', {
                'Content-Type': 'application/json', 'Content-Length': length
            })[0], expected)
        self.assertEqual(self.api('/api/queue/status')[1]['latest_issued_number'], 0)

    def test_completion_requires_ticket_proof(self):
        _, data = self.api('/api/queue/issue', {"idempotency_key": "proof-test"})
        ticket = data['ticket']
        self.assertEqual(self.api('/api/queue/complete', {"ticket_id": ticket['ticket_id']})[0], 403)
        proof = {"ticket_id": ticket['ticket_id'], "checksum": ticket['checksum']}
        self.assertEqual(self.api('/api/queue/complete', proof)[0], 200)
        self.assertEqual(self.api('/api/queue/complete', proof)[0], 200)
        self.assertEqual(self.api('/api/admin/complete', {"ticket_id": "missing"}, self.admin_headers())[0], 404)

    def test_login_attempts_are_limited(self):
        for _ in range(10):
            self.assertEqual(self.api('/api/admin/login', {"username": "a", "password": "b"})[0], 401)
        self.assertEqual(self.api('/api/admin/login', {"username": "a", "password": "b"})[0], 429)
        with patch.object(server.time, 'monotonic', return_value=server.time.monotonic() + 61):
            self.assertEqual(self.api('/api/admin/login', {"username": "a", "password": "b"})[0], 401)

    def test_parallel_retries_issue_only_one_ticket(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.api('/api/queue/issue', {"idempotency_key": "same-key"}), range(16)))
        self.assertTrue(all(status in (200, 201) for status, _ in results))
        self.assertEqual(len({data['ticket']['ticket_id'] for _, data in results}), 1)
        self.assertEqual(self.api('/api/queue/status')[1]['latest_issued_number'], 1)

    def test_parallel_clients_get_consecutive_numbers(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: self.api('/api/queue/issue', {"idempotency_key": f"client-{i}"}), range(24)))
        self.assertTrue(all(status == 201 for status, _ in results))
        self.assertEqual(sorted(data['ticket']['ticket_number'] for _, data in results), list(range(1, 25)))

    def test_parallel_reset_and_issue_remain_consistent(self):
        headers = self.admin_headers()
        def operation(i):
            if i % 4 == 0:
                return self.api('/api/admin/reset', {}, headers)
            return self.api('/api/queue/issue', {"idempotency_key": f"reset-client-{i}"})
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(operation, range(20)))
        self.assertTrue(all(status in (200, 201) for status, _ in results))
        data = self.api('/api/admin/tickets', headers=headers)[1]
        self.assertEqual(data['latest_number'], data['total_tickets'])
        self.assertEqual([t['ticket_number'] for t in data['tickets']], list(range(1, data['total_tickets'] + 1)))

    def test_fifo_and_reset_invalidates_old_ticket_identity(self):
        first = self.api('/api/queue/issue', {"idempotency_key": "first"})[1]['ticket']
        second = self.api('/api/queue/issue', {"idempotency_key": "second"})[1]['ticket']
        proof = lambda t: {key: t[key] for key in ('ticket_id', 'checksum')}
        self.assertEqual(self.api('/api/queue/complete', proof(second))[0], 400)
        self.assertEqual(self.api('/api/queue/complete', proof(first))[0], 200)
        self.assertEqual(self.api('/api/queue/complete', proof(second))[0], 200)
        self.assertEqual(self.api('/api/admin/reset', {}, self.admin_headers())[0], 200)
        self.api('/api/queue/issue', {"idempotency_key": "after-reset"})
        status = self.api(f"/api/queue/status?ticket_id={first['ticket_id']}&ticket_number=1")[1]
        self.assertEqual(status['my_ticket_status'], 'EXPIRED')
        self.assertEqual(status['waiting_ahead'], 0)

    def test_same_key_can_be_reused_on_new_day(self):
        with patch.object(server, 'get_current_date_key', return_value='2026-12-03'):
            old = self.api('/api/queue/issue', {"idempotency_key": "daily-client"})[1]['ticket']
        with patch.object(server, 'get_current_date_key', return_value='2026-12-04'):
            new = self.api('/api/queue/issue', {"idempotency_key": "daily-client"})[1]['ticket']
            self.assertNotEqual(old['ticket_id'], new['ticket_id'])
            self.assertEqual(new['ticket_number'], 1)
            self.assertEqual(self.api('/api/queue/complete', {key: old[key] for key in ('ticket_id', 'checksum')})[0], 410)
            self.assertEqual(self.api('/api/queue/status?ticket_id=' + old['ticket_id'])[1]['my_ticket_status'], 'EXPIRED')
    def test_public_assets_and_private_files(self):
        for path in ["/", "/index.html?reload=1", "/logo.jpg", "/bg_watercolor.jpg"]:
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 200)
        for path in ["/server.py", "/server.js", "/queue.db", "/queue.db-wal", "/.env", "/.git/config", "/tests/", "/%2eenv", "/../server.py"]:
            for method in ["GET", "HEAD"]:
                with self.subTest(path=path, method=method):
                    self.assertEqual(self.request(path, method)[0], 404)

    def test_api_is_not_cacheable_or_cross_origin(self):
        status, headers, _ = self.request("/api/queue/status")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_health_and_database_failure(self):
        self.assertEqual(self.api('/healthz')[0], 200)
        with patch.object(server, 'get_db', side_effect=server.sqlite3.OperationalError('private/path/queue.db')):
            for path in ['/healthz', '/api/queue/status']:
                status, data = self.api(path)
                self.assertEqual(status, 503)
                self.assertNotIn('private/path', json.dumps(data))

    def test_render_requires_explicit_secrets(self):
        with patch.dict(server.os.environ, {'RENDER': 'true', 'SECRET_KEY': ''}):
            with self.assertRaises(RuntimeError):
                server.validate_config()
        with patch.dict(server.os.environ, {'RENDER': 'true', 'SECRET_KEY': 's' * 64}):
            server.validate_config()
            with patch.object(server, 'ADMIN_PASSWORD', ''):
                with self.assertRaises(RuntimeError):
                    server.validate_config()

    def test_database_path_from_environment(self):
        database = str(Path(self.temp.name) / 'nested' / 'custom.db')
        result = subprocess.run(
            [sys.executable, '-B', '-c', 'import server; server.init_db(); print(server.DB_FILE)'],
            env={**os.environ, 'DB_FILE': database}, capture_output=True, text=True, check=True
        )
        self.assertEqual(result.stdout.strip(), database)
        self.assertTrue(Path(database).is_file())


if __name__ == "__main__":
    unittest.main()
