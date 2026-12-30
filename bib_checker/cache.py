"""Persistent SQLite HTTP cache with polite per-host rate limiting."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


@dataclass
class HTTPResponse:
    url: str
    status: int
    body: bytes
    content_type: str = ""
    from_cache: bool = False

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, errors="replace")

    def json(self) -> Any:
        return json.loads(self.text())


class RateLimitedHTTPCache:
    """Thread-safe HTTP client backed by SQLite cache and per-host throttling."""

    # Polite minimum interval (seconds) between requests per host.
    DEFAULT_HOST_INTERVALS: dict[str, float] = {
        "api.crossref.org": 0.15,
        "export.arxiv.org": 0.50,
        "arxiv.org": 0.25,
        "aclanthology.org": 0.10,
        "api2.openreview.net": 0.25,
        "api.openreview.net": 0.25,
        "api.openalex.org": 0.15,
        "api.semanticscholar.org": 1.15,
        "api.datacite.org": 0.20,
        "www.ebi.ac.uk": 0.20,
        "eutils.ncbi.nlm.nih.gov": 0.35,
        "api.github.com": 0.25,
        "proceedings.mlr.press": 0.25,
        "proceedings.iclr.cc": 0.30,
        "proceedings.neurips.cc": 0.25,
        "papers.nips.cc": 0.25,
        "openaccess.thecvf.com": 0.25,
        "www.ecva.net": 0.30,
        "jmlr.org": 0.30,
    }

    def __init__(
        self,
        cache_path: str | Path | None = None,
        *,
        ttl_seconds: int = 7 * 24 * 3600,
        timeout: float = 20.0,
        max_retries: int = 3,
        email: str | None = None,
        use_cache: bool = True,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.timeout = timeout
        self.max_retries = max_retries
        self.email = email
        self.use_cache = use_cache
        self._host_locks: dict[str, threading.Lock] = {}
        self._host_last: dict[str, float] = {}
        self._host_backoff: dict[str, float] = {}
        self._host_disabled: dict[str, tuple[float, str]] = {}
        self._meta_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        if cache_path and use_cache:
            path = Path(cache_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(path), check_same_thread=False)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS http_cache (
                    cache_key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    content_type TEXT NOT NULL,
                    body BLOB NOT NULL,
                    stored_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._db_lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _cache_key(self, method: str, url: str, accept: str, body: bytes | None) -> str:
        h = hashlib.sha256()
        h.update(method.encode())
        h.update(b"\0")
        h.update(url.encode())
        h.update(b"\0")
        h.update(accept.encode())
        if body:
            h.update(b"\0")
            h.update(body)
        return h.hexdigest()

    def _read_cache(self, key: str) -> HTTPResponse | None:
        if not self._conn or not self.use_cache:
            return None
        with self._db_lock:
            row = self._conn.execute(
                "SELECT url, status, content_type, body, stored_at FROM http_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
        if not row:
            return None
        url, status, content_type, body, stored_at = row
        # Do not serve stale transient errors from cache.
        if status == 429 or status >= 500 or status == 0:
            return None
        ttl = self.ttl_seconds if status < 400 else min(self.ttl_seconds, 24 * 3600)
        if time.time() - stored_at > ttl:
            return None
        return HTTPResponse(
            url=url, status=status, body=body, content_type=content_type, from_cache=True
        )

    def _write_cache(self, key: str, resp: HTTPResponse) -> None:
        if not self._conn or not self.use_cache:
            return
        if resp.status == 429 or resp.status >= 500 or resp.status == 0:
            return
        # Cap individual cached body to 20 MB
        if len(resp.body) > 20 * 1024 * 1024:
            return
        with self._db_lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO http_cache (cache_key, url, status, content_type, body, stored_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (key, resp.url, resp.status, resp.content_type, resp.body, time.time()),
            )
            self._conn.commit()

    def _host_lock(self, host: str) -> threading.Lock:
        with self._meta_lock:
            if host not in self._host_locks:
                self._host_locks[host] = threading.Lock()
            return self._host_locks[host]

    def disable_host(self, host: str, reason: str, duration: float = 3600.0) -> None:
        with self._meta_lock:
            self._host_disabled[host] = (time.time() + duration, reason)

    def is_host_disabled(self, host: str) -> str | None:
        with self._meta_lock:
            info = self._host_disabled.get(host)
            if not info:
                return None
            until, reason = info
            if time.time() > until:
                del self._host_disabled[host]
                return None
            return reason

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        accept: str = "application/json",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: float | None = None,
        cache: bool = True,
        retries: int | None = None,
        allow_statuses: tuple[int, ...] = (200, 404),
    ) -> HTTPResponse:
        key = self._cache_key(method, url, accept, data)
        if cache:
            cached = self._read_cache(key)
            if cached is not None:
                return cached

        parsed = urlparse(url)
        host = parsed.netloc.lower()
        disabled_reason = self.is_host_disabled(host)
        if disabled_reason:
            raise RuntimeError(f"Host {host} skipped: {disabled_reason}")

        ua = "bib-checker/0.1 (academic citation verification)"
        if self.email:
            ua += f" mailto:{self.email}"
        req_headers = {
            "User-Agent": ua,
            "Accept": accept,
            "Accept-Encoding": "gzip",
        }
        if headers:
            req_headers.update(headers)

        max_retries = self.max_retries if retries is None else retries
        req_timeout = self.timeout if timeout is None else timeout
        lock = self._host_lock(host)
        base_interval = self.DEFAULT_HOST_INTERVALS.get(host, 0.20)

        last_err: Exception | None = None
        for attempt in range(max_retries + 1):
            with lock:
                interval = max(base_interval, self._host_backoff.get(host, 0.0))
                wait = interval - (time.time() - self._host_last.get(host, 0.0))
                if wait > 0:
                    time.sleep(wait)
                self._host_last[host] = time.time()

            try:
                req = Request(url, data=data, headers=req_headers, method=method)
                with urlopen(req, timeout=req_timeout) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                        with contextlib.suppress(OSError):
                            raw = gzip.decompress(raw)
                    status = int(resp.getcode() or 200)
                    ctype = resp.headers.get("Content-Type", "")
                    final_url = resp.geturl() or url
                    result = HTTPResponse(
                        url=final_url, status=status, body=raw, content_type=ctype
                    )
                    with self._meta_lock:
                        self._host_backoff[host] = max(0.0, self._host_backoff.get(host, 0.0) * 0.7)
                    if cache:
                        self._write_cache(key, result)
                    return result
            except HTTPError as err:
                status = int(err.code)
                try:
                    raw = err.read() or b""
                    if err.headers and err.headers.get("Content-Encoding", "").lower() == "gzip":
                        with contextlib.suppress(OSError):
                            raw = gzip.decompress(raw)
                except Exception:
                    raw = b""
                ctype = err.headers.get("Content-Type", "") if err.headers else ""
                if status in allow_statuses and status != 429 and status < 500:
                    result = HTTPResponse(url=url, status=status, body=raw, content_type=ctype)
                    if cache:
                        self._write_cache(key, result)
                    return result
                if status == 429 or status >= 500:
                    # Detect hard daily-quota exhausted messages (e.g., OpenAlex free shared budget)
                    snippet = raw[:400].decode("utf-8", errors="ignore").lower()
                    if status == 429 and (
                        "daily budget" in snippet or "insufficient budget" in snippet
                    ):
                        self.disable_host(
                            host, "API daily free budget exhausted on this IP (set API key)"
                        )
                        raise RuntimeError(f"HTTP 429 {host}: daily free budget exhausted") from err
                    with self._meta_lock:
                        cur = self._host_backoff.get(host, base_interval)
                        self._host_backoff[host] = min(cur * 1.8, 8.0)
                    last_err = err
                    if attempt < max_retries:
                        retry_after = err.headers.get("Retry-After") if err.headers else None
                        delay = (
                            float(retry_after)
                            if (retry_after and retry_after.isdigit())
                            else (1.5 * (2**attempt))
                        )
                        time.sleep(min(delay, 12.0))
                        continue
                else:
                    result = HTTPResponse(url=url, status=status, body=raw, content_type=ctype)
                    # Only cache 404/410 aggressively
                    if cache and status in (404, 410):
                        self._write_cache(key, result)
                    return result
            except (URLError, TimeoutError, OSError) as err:
                last_err = err
                if attempt < max_retries:
                    time.sleep(min(1.0 * (2**attempt), 8.0))
                    continue
        raise RuntimeError(f"HTTP request failed for {url}: {last_err}")

    def get(self, url: str, **kwargs: Any) -> HTTPResponse:
        return self.request(url, method="GET", **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> tuple[int, Any]:
        resp = self.request(url, method="GET", accept="application/json", **kwargs)
        if resp.status != 200:
            return resp.status, None
        return 200, resp.json()

    def post_json(self, url: str, payload: Any, **kwargs: Any) -> tuple[int, Any]:
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if kwargs.get("headers"):
            headers.update(kwargs.pop("headers"))
        resp = self.request(
            url, method="POST", accept="application/json", headers=headers, data=data, **kwargs
        )
        if resp.status != 200:
            return resp.status, None
        return 200, resp.json()
