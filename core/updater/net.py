"""HTTPS client for the maznet.pl API v2 (sections 2, 4, 7 and 9).

- HTTPS only, certificate verification always on (ssl default context); a
  redirect to anything but https:// is refused.
- Responses are classified by HTTP status and the envelope's `code`, never by
  `message`. Unknown fields are ignored.
- Downloads stream into a temporary file next to the target, stop as soon as
  more bytes arrive than the signed manifest allows, and are checked against
  the signed size and SHA-256 before the path is handed back.
- Download URLs carry a signature: they are never logged.
"""

import os
import ssl
import json
import hashlib
import tempfile
import urllib.error
import urllib.request

from core.constants import APP_NAME, VERSION

USER_AGENT = f"{APP_NAME}/{VERSION}"
JSON_LIMIT = 2 * 1024 * 1024
CHUNK = 64 * 1024
DEFAULT_RETRY_AFTER = 600       # section 9: no Retry-After -> 10 minutes
MAX_RETRY_AFTER = 24 * 3600


class RetryLater(Exception):
    """429 / 503: wait at least `seconds` before the next request."""

    def __init__(self, seconds, code=None, maintenance=False):
        super().__init__(f"retry after {seconds}s ({code})")
        self.seconds = seconds
        self.code = code
        self.maintenance = maintenance


class Transient(Exception):
    """Network failure or 5xx: exponential back-off."""


class Fatal(Exception):
    """4xx that must not be retried automatically (400, 403, 404, 409, 413, 415, 422)."""

    def __init__(self, status, code=None):
        super().__init__(f"HTTP {status} ({code})")
        self.status = status
        self.code = code


class LinkExpired(Exception):
    """403 link_invalid / 404 file_gone: ask `updates` again for a fresh URL."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class NotModified(Exception):
    """304 for an If-None-Match request."""


class DownloadRejected(Exception):
    """The file does not match the signed manifest; it has been deleted."""


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not str(newurl).lower().startswith("https://"):
            raise Fatal(code, "insecure_redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener():
    context = ssl.create_default_context()  # CERT_REQUIRED + hostname check
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _HttpsOnlyRedirect())


def _retry_after(headers):
    try:
        seconds = int(str(headers.get("Retry-After") or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER
    return min(max(seconds, 1), MAX_RETRY_AFTER)


def _read_json(fp, limit=JSON_LIMIT):
    try:
        raw = fp.read(limit + 1)
    except OSError:
        return None
    if len(raw) > limit:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def classify_error(status, body, headers):
    """Map a non-2xx answer onto the exceptions above (section 9 table)."""
    code = body.get("code") if isinstance(body, dict) else None
    if status in (429, 503):
        data = body.get("data") if isinstance(body, dict) else None
        maintenance = isinstance(data, dict) and data.get("maintenance") is True
        return RetryLater(_retry_after(headers), code, maintenance)
    if status in (403, 404) and code in ("link_invalid", "file_gone"):
        return LinkExpired(code)
    if status >= 500:
        return Transient(f"HTTP {status} ({code})")
    return Fatal(status, code)


def _open(url, headers, timeout):
    if not url.startswith("https://"):
        raise Fatal(0, "insecure_url")
    request = urllib.request.Request(url, method="GET")
    request.add_header("User-Agent", USER_AGENT)
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        return _opener().open(request, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            raise NotModified() from None
        body = _read_json(e) if e.fp is not None else None
        raise classify_error(e.code, body, e.headers or {}) from None
    except (Fatal, RetryLater, LinkExpired):
        raise
    except (urllib.error.URLError, ssl.SSLError, OSError, ValueError) as e:
        raise Transient(type(e).__name__) from None


def get_json(url, etag=None, timeout=15):
    """GET an API resource. Returns (envelope, etag). Raises the exceptions above."""
    headers = {"Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    with _open(url, headers, timeout) as response:
        status = response.status
        body = _read_json(response)
        new_etag = response.headers.get("ETag")
    if body is None or not isinstance(body.get("code"), str):
        raise Transient("malformed response")
    if body.get("ok") is not True:
        raise Fatal(status, body.get("code"))
    return body, new_etag


def download(url, size, sha256, directory, prefix, timeout=60, on_progress=None):
    """Stream `url` into a temp file in `directory`; return its path once size and
    SHA-256 match the signed manifest. On any failure the temp file is removed."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".part", dir=directory)
    digest, written = hashlib.sha256(), 0
    try:
        with os.fdopen(fd, "wb") as out, _open(url, {"Accept": "application/octet-stream"}, timeout) as r:
            while True:
                chunk = r.read(CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > size:
                    raise DownloadRejected("file larger than the manifest")
                digest.update(chunk)
                out.write(chunk)
                if on_progress:
                    on_progress(written, size)
        if written != size:
            raise DownloadRejected("file size does not match the manifest")
        if digest.hexdigest() != sha256:
            raise DownloadRejected("SHA-256 does not match the manifest")
        return path
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def file_matches(path, size, sha256):
    """Size + full SHA-256 of a file already on disk."""
    try:
        if os.path.getsize(path) != size:
            return False
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest() == sha256
    except OSError:
        return False
