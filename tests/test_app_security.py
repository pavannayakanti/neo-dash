import unittest

from fastapi import HTTPException
from starlette.requests import Request

from app import _same_origin


def request_with(host, headers):
    return Request({
        "type": "http", "method": "POST", "scheme": "http",
        "server": ("127.0.0.1", 8000), "path": "/api/paper/pause",
        "headers": [(b"host", host.encode()), *[(k.encode(), v.encode()) for k, v in headers.items()]],
    })


class PostOriginTests(unittest.TestCase):
    def test_accepts_localhost_same_origin(self):
        _same_origin(request_with("localhost:8000", {"origin": "http://localhost:8000"}))

    def test_rejects_cross_origin_and_dns_rebinding_hosts(self):
        for request in (
            request_with("localhost:8000", {"origin": "https://evil.example"}),
            request_with("evil.example", {"origin": "http://evil.example"}),
            request_with("localhost:8000", {"sec-fetch-site": "cross-site"}),
        ):
            with self.subTest(request=request):
                with self.assertRaises(HTTPException) as raised:
                    _same_origin(request)
                self.assertEqual(raised.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
