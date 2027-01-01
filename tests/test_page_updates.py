import os
import unittest
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
    with patch.dict(os.environ, {"FEED_MODE": "mock", "TRADING_MODE": "paper"}):
        import app
except (ImportError, RuntimeError):
    app = None


@unittest.skipIf(app is None, "app packages not installed")
class PageUpdateTests(unittest.TestCase):
    def test_browser_must_check_for_new_versions(self):
        client = TestClient(app.app, base_url="http://127.0.0.1")
        for path in ("/", "/static/paper-hands.js?v=2"):
            r = client.get(path)
            self.assertEqual((r.status_code, r.headers["cache-control"]), (200, "no-cache"), path)


if __name__ == "__main__":
    unittest.main()
