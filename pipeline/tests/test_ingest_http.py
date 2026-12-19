"""The shared urllib transport, against a local server that misbehaves."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from edictai.ingest.http import HTTPError, urllib_transport


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/truncated"):
            # Promise 1000 bytes, send 10, hang up: http.client raises IncompleteRead.
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"0123456789")
            self.wfile.flush()
            self.close_connection = True
        elif self.path.startswith("/limited"):
            self.send_response(429)
            self.send_header("Retry-After", "7")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path.startswith("/busy"):
            self.send_error(503)
        elif self.path.startswith("/missing"):
            self.send_error(404)
        else:
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def server():
    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_ok(server):
    assert urllib_transport(timeout=5)(f"{server}/ok", {}, {}) == b'{"ok": true}'


def test_truncated_body_is_a_retryable_http_error(server):
    with pytest.raises(HTTPError) as exc:
        urllib_transport(timeout=5)(f"{server}/truncated", {"api_key": "SECRET"}, {})
    assert exc.value.retryable and exc.value.status is None
    assert "IncompleteRead" in str(exc.value)
    assert "SECRET" not in str(exc.value)


def test_server_error_is_retryable(server):
    with pytest.raises(HTTPError) as exc:
        urllib_transport(timeout=5)(f"{server}/busy", {}, {})
    assert exc.value.status == 503 and exc.value.retryable
    assert str(exc.value).startswith("HTTP 503 from ")


def test_not_found_is_not_retryable(server):
    with pytest.raises(HTTPError) as exc:
        urllib_transport(timeout=5)(f"{server}/missing", {}, {})
    assert exc.value.status == 404 and not exc.value.retryable


def test_refused_connection_is_retryable():
    with pytest.raises(HTTPError) as exc:
        urllib_transport(timeout=5)("http://127.0.0.1:9/", {"api_key": "SECRET"}, {})
    assert exc.value.retryable and "SECRET" not in str(exc.value)


def test_invalid_url_does_not_leak_the_query():
    with pytest.raises(HTTPError) as exc:
        urllib_transport(timeout=5)("http://127.0.0.1:9/a b", {"api_key": "SECRET"}, {})
    assert "SECRET" not in str(exc.value)


def test_retrying_backs_off_then_gives_up():
    from edictai.ingest.http import retrying

    slept, calls = [], []

    def flaky():
        calls.append(1)
        raise HTTPError("request to x failed: reset", retryable=True)

    with pytest.raises(HTTPError):
        retrying(flaky, retries=2, sleep=slept.append)
    assert len(calls) == 3 and slept == [30.0, 60.0]

    calls.clear()

    def missing():
        calls.append(1)
        raise HTTPError("HTTP 404 from x", status=404)

    with pytest.raises(HTTPError):
        retrying(missing, sleep=slept.append)
    assert len(calls) == 1


def test_retrying_honours_retry_after_up_to_a_cap():
    from edictai.ingest.http import MAX_RETRY_AFTER, retry_after, retrying

    assert retry_after("120") == 120.0
    assert retry_after("Wed, 21 Oct 2026 07:28:00 GMT") is None
    assert retry_after(None) is None and retry_after("-5") is None

    for asked, expected in ((120.0, 120.0), (5.0, 30.0), (10_000.0, MAX_RETRY_AFTER)):
        slept, calls = [], []

        def limited(asked=asked, calls=calls):
            calls.append(1)
            if len(calls) == 1:
                raise HTTPError("HTTP 429 from x", status=429, retryable=True, retry_after=asked)
            return b"ok"

        assert retrying(limited, sleep=slept.append) == b"ok"
        assert slept == [expected]


def test_retry_after_header_is_read(server):
    with pytest.raises(HTTPError) as exc:
        urllib_transport(timeout=5)(f"{server}/limited", {}, {})
    assert exc.value.status == 429 and exc.value.retry_after == 7.0
