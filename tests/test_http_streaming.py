"""Streaming uploads and downloads on the shared HTTP client."""

from __future__ import annotations

import hashlib
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from toolregistry._vendor.httpclient import ResponseTooLargeError
from toolregistry.utils import HttpClientConfig

# Larger than the 1 KiB cap used by the streaming tests, so a buffered read
# must fail while a streamed read succeeds.
_DOWNLOAD_BODY = b"stream-me-" * 16_384


class _Handler(BaseHTTPRequestHandler):
    """Echo the upload length/hash and serve a fixed download body."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        payload = f"{len(body)}:{hashlib.sha256(body).hexdigest()}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(_DOWNLOAD_BODY)))
        self.end_headers()
        self.wfile.write(_DOWNLOAD_BODY)


@pytest.fixture()
def server_url():
    """Run a loopback HTTP server for one test."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.server_close()


class TestStreamingBodies:
    """A file-like upload and a streamed download bypass buffering."""

    def test_file_like_upload_reaches_the_server(self, server_url: str) -> None:
        body = b"u" * (256 * 1024)
        config = HttpClientConfig(base_url=server_url, allow_private_hosts=True)
        with config.to_client() as client:
            response = client.post("/upload", data=io.BytesIO(body))

        length, digest = response.text.split(":", 1)
        assert int(length) == len(body)
        assert digest == hashlib.sha256(body).hexdigest()

    def test_stream_download_ignores_the_buffered_cap(self, server_url: str) -> None:
        config = HttpClientConfig(
            base_url=server_url,
            allow_private_hosts=True,
            max_response_size=1024,
        )
        with config.to_client() as client:
            with client.get("/download", stream=True) as response:
                chunks = list(response.iter_bytes(4096))

        assert b"".join(chunks) == _DOWNLOAD_BODY

    def test_buffered_download_still_honours_the_cap(self, server_url: str) -> None:
        config = HttpClientConfig(
            base_url=server_url,
            allow_private_hosts=True,
            max_response_size=1024,
        )
        with config.to_client() as client:
            with pytest.raises(ResponseTooLargeError):
                client.get("/download")
