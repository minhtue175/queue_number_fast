import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

import server


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = server.DB_FILE
        server.DB_FILE = str(Path(self.temp.name) / "queue.db")
        server.init_db()
        self.httpd = server.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), server.QueueHTTPRequestHandler
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()
        server.DB_FILE = self.old_db
        self.temp.cleanup()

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
        status, _, data = self.request(path, "POST" if body is not None else "GET", body, headers)
        return status, json.loads(data)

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


if __name__ == "__main__":
    unittest.main()
