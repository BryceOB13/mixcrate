"""HTTP with retries, per-host rate limiting, cookies, proxy and resumable downloads."""
from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from http.cookiejar import LoadError, MozillaCookieJar
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .config import Network
from .errors import ConfigError, ProviderError

RETRY_STATUS = {408, 429, 500, 502, 503, 504}
MAX_WAIT = 60.0
Progress = Callable[[int, int | None], None]


class RateLimiter:
    def __init__(self, per_second: float, sleep=time.sleep, clock=time.monotonic):
        self.interval, self.sleep, self.clock = 1 / per_second, sleep, clock
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        with self._lock:
            now = self.clock()
            at = max(now, self._next.get(host, 0))
            self._next[host] = at + self.interval
        if at > now:
            self.sleep(at - now)


class Http:
    def __init__(self, cfg: Network, transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        cookies = None
        if cfg.cookies_file:
            cookies = MozillaCookieJar(str(cfg.cookies_file.expanduser()))
            try:
                cookies.load(ignore_discard=True, ignore_expires=True)
            except (OSError, LoadError) as e:
                raise ConfigError(f"Cannot read cookies file {cfg.cookies_file}",
                                  "Export it in Netscape cookies.txt format.") from e
        self.cfg, self.sleep = cfg, sleep
        self.limiter = RateLimiter(cfg.requests_per_second, sleep)
        self.client = httpx.Client(
            transport=transport, timeout=cfg.timeout, follow_redirects=True, cookies=cookies,
            proxy=cfg.proxy if transport is None else None, headers={"User-Agent": "mixcrate/0.1"},
        )

    def close(self) -> None:
        self.client.close()

    def _backoff(self, attempt: int, response: httpx.Response | None = None) -> None:
        delay = min(2**attempt + random.random(), MAX_WAIT)
        if response is not None and (ra := response.headers.get("retry-after", "")).isdigit():
            if int(ra) > MAX_WAIT:
                raise ProviderError(f"{response.url.host} asked us to wait {ra}s before retrying.",
                                    "Its rate limit is used up. Try again later.")
            delay = float(ra)
        self.sleep(delay)

    def request(self, method: str, url: str, **kw) -> httpx.Response:
        host = urlsplit(url).netloc
        for attempt in range(self.cfg.retries + 1):
            self.limiter.wait(host)
            try:
                r = self.client.request(method, url, **kw)
            except httpx.TransportError as e:
                if attempt == self.cfg.retries:
                    raise ProviderError(f"Network error contacting {host}: {type(e).__name__}") from e
                self._backoff(attempt)
                continue
            if r.status_code in RETRY_STATUS and attempt < self.cfg.retries:
                self._backoff(attempt, r)
                continue
            return r
        raise AssertionError("unreachable")

    def get(self, url: str, **kw) -> httpx.Response:
        r = self.request("GET", url, **kw)
        if r.is_error:
            raise ProviderError(f"{urlsplit(url).netloc} returned HTTP {r.status_code} for {urlsplit(url).path}")
        return r

    def json(self, url: str, **kw):
        r = self.get(url, **kw)
        try:
            return r.json()
        except ValueError as e:
            raise ProviderError(f"{urlsplit(url).netloc} returned something other than JSON") from e

    def download(self, url: str, dest: Path, headers: dict | None = None,
                 progress: Progress | None = None) -> Path:
        """Stream to dest.part, resuming where a previous attempt stopped, then rename."""
        part, tag = dest.with_name(dest.name + ".part"), dest.with_name(dest.name + ".etag")
        host = urlsplit(url).netloc
        dest.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(self.cfg.retries + 1):
            have = part.stat().st_size if part.exists() else 0
            h = dict(headers or {})
            # Only resume with a validator, otherwise two different files could be spliced together.
            if have and tag.exists():
                h |= {"Range": f"bytes={have}-", "If-Range": tag.read_text()}
            else:
                have = 0
            h["Accept-Encoding"] = "identity"
            self.limiter.wait(host)
            response = None
            try:
                with self.client.stream("GET", url, headers=h) as r:
                    if r.status_code == 416:
                        part.unlink(missing_ok=True)
                        continue
                    if r.status_code in RETRY_STATUS and attempt < self.cfg.retries:
                        response = r
                    elif r.is_error:
                        raise ProviderError(f"Download from {host} failed with HTTP {r.status_code}")
                    else:
                        resumed = r.status_code == 206
                        got = have if resumed else 0
                        length = r.headers.get("content-length")
                        total = got + int(length) if length else None
                        etag = r.headers.get("etag", "")
                        validator = etag if etag and not etag.startswith("W/") else r.headers.get("last-modified")
                        if validator:
                            tag.write_text(validator)
                        else:
                            tag.unlink(missing_ok=True)
                        started, first = time.monotonic(), got
                        with part.open("ab" if resumed else "wb") as f:
                            for chunk in r.iter_bytes():
                                f.write(chunk)
                                got += len(chunk)
                                if progress:
                                    progress(got, total)
                                if self.cfg.max_kbps:
                                    ahead = (got - first) / (self.cfg.max_kbps * 1024) - (time.monotonic() - started)
                                    if ahead > 0:
                                        self.sleep(ahead)
                        if total is None or got == total:
                            part.replace(dest)
                            tag.unlink(missing_ok=True)
                            return dest
            except httpx.TransportError as e:
                if attempt == self.cfg.retries:
                    raise ProviderError(f"Download from {host} was interrupted: {type(e).__name__}",
                                        "Run the command again to resume.") from e
            if attempt < self.cfg.retries:
                self._backoff(attempt, response)
        raise ProviderError(f"Download from {host} stayed incomplete after {self.cfg.retries + 1} attempts",
                            "Run the command again to resume.")
