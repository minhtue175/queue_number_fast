"""Disposable local fixture for browser checks; never opens the real queue.db."""
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server


with tempfile.TemporaryDirectory() as directory:
    server.DB_FILE = str(Path(directory) / 'queue.db')
    server.ADMIN_USERNAME = 'browser-admin'
    server.ADMIN_PASSWORD = 'browser-test-password'
    server.init_db()
    httpd = server.http.server.ThreadingHTTPServer(('127.0.0.1', 0), server.QueueHTTPRequestHandler)
    thread = threading.Thread(target=httpd.serve_forever)
    thread.start()
    print(f'http://127.0.0.1:{httpd.server_port}', flush=True)
    try:
        input()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()
