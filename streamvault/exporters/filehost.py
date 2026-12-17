"""Shared base for simple file-host exporters (qu.ax, pomf2.lain.la, ...).

Handles: which item types to upload, the per-file size limit, splitting files that are
too big into MP4 parts (stream copy, no re-encode), retries, and the result format
({"url": first_link, "urls": [...all parts...], "parts": n}).
Subclasses only implement `upload_one(path) -> url`.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder

from .. import procs
from .base import Exporter, ExportSkipped

VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".ts", ".m4a", ".mp3"}
UA = {"User-Agent": "StreamVault/1.0"}


_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}
_locks_lock = threading.Lock()
GAP_SECONDS = 5                         # pause between two uploads to the same site
WAITS_429 = (60, 180, 300, 600)         # "Too Many Requests": wait this long before trying again


class FileHostExporter(Exporter):
    default_max_mb = 200
    no_retry_status = (400, 401, 403, 412, 413)

    def upload_one(self, path: Path) -> str:
        raise NotImplementedError

    # -----------------------------------------------------------------
    def export(self, item: dict, files: list[Path]) -> dict:
        types = {t.strip() for t in str(self.options.get("types") or "live,vod,clip").split(",") if t.strip()}
        if item.get("type") not in types:
            raise ExportSkipped(f"'{item.get('type')}' items aren't set to upload to {self.label}")
        files = [f for f in files if f.exists()]
        if not files:
            raise ExportSkipped("File no longer on disk")
        # only finished MP4 videos are uploaded (never fragments, .mkv/.webm leftovers, chat files...)
        files = [f for f in files if f.suffix.lower() == ".mp4" and not procs.is_temp(f)]
        if not files:
            raise ExportSkipped("No finished MP4 to upload")

        # decimal MB, so a file just under the advertised limit never gets rejected
        limit = int(float(self.options.get("max_mb") or self.default_max_mb) * 1_000_000)
        urls: list[str] = []
        for f in files:
            if f.stat().st_size <= limit:
                urls.append(self._with_retries(f))
                continue
            if not self.options.get("split_large", True):
                raise ExportSkipped(f"{f.name} is {f.stat().st_size / 1e6:.0f} MB ({self.label} limit is "
                                    f"{limit / 1e6:.0f} MB) and splitting is off")
            if f.suffix.lower() not in VIDEO_EXT or not procs.have("ffmpeg"):
                raise ExportSkipped(f"{f.name} is over the {self.label} limit and can't be split")
            tmp = Path(tempfile.mkdtemp(prefix=f"sv-{self.name}-"))
            try:
                for part in split_video(f, limit, tmp):
                    urls.append(self._with_retries(part))
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        return {"url": urls[0], "urls": urls, "parts": len(urls)}

    def _with_retries(self, path: Path) -> str:
        """One upload at a time per site, a short pause between uploads, and when the site says
        "Too Many Requests" (429) wait 1, 3, 5, then 10 minutes before trying again."""
        with _locks_lock:
            lock = _host_locks.setdefault(self.name, threading.Lock())
        with lock:
            last, errors, limited = None, 0, 0
            while True:
                wait = GAP_SECONDS - (time.time() - _host_last.get(self.name, 0))
                if wait > 0:
                    time.sleep(wait)
                try:
                    return self.upload_one(path)
                except RateLimited as e:
                    if limited >= len(WAITS_429):
                        raise RuntimeError(f"{self.label} upload of {path.name} failed: still rate-limited "
                                           f"after waiting {sum(WAITS_429) // 60} minutes. Try Re-export later.") from None
                    time.sleep(max(e.retry_after or 0, WAITS_429[limited]))
                    limited += 1
                    last = e
                except UploadRejected as e:      # permanent problem: don't hammer the host
                    raise RuntimeError(f"{self.label} upload of {path.name} failed: {e}") from None
                except (requests.RequestException, UploadError) as e:
                    last, errors = e, errors + 1
                    if errors >= 3:
                        break
                    time.sleep(10 * errors)
                finally:
                    _host_last[self.name] = time.time()
        raise RuntimeError(f"{self.label} upload of {path.name} failed: {last}")

    @property
    def timeout(self) -> int:
        return int(self.options.get("timeout") or 1800)

    def post_file(self, url: str, file_field: str, path: Path, fields: dict | None = None) -> requests.Response:
        """Multipart POST that streams the file from disk (no loading 1 GB into memory)."""
        with open(path, "rb") as fh:
            enc = MultipartEncoder({**(fields or {}), file_field: (path.name, fh, "application/octet-stream")})
            return requests.post(url, data=enc, headers={**UA, "Content-Type": enc.content_type},
                                 timeout=self.timeout)

    def check_status(self, r: requests.Response) -> None:
        if r.status_code == 429:
            try:
                ra = int(r.headers.get("Retry-After") or 0)
            except ValueError:
                ra = 0
            raise RateLimited(min(ra, 1800))
        if r.status_code in self.no_retry_status:
            raise UploadRejected(f"HTTP {r.status_code}: {r.text.strip()[:200]}")
        if r.status_code >= 400:
            raise UploadError(f"HTTP {r.status_code}: {r.text.strip()[:200]}")


class UploadError(Exception):
    """Temporary failure: retry."""


class UploadRejected(Exception):
    """Permanent failure: don't retry."""


class RateLimited(Exception):
    """HTTP 429: the site wants us to slow down."""

    def __init__(self, retry_after: int = 0):
        super().__init__(f"HTTP 429: too many requests (retry after {retry_after or '?'} s)")
        self.retry_after = retry_after


def split_video(path: Path, limit: int, out_dir: Path) -> list[Path]:
    """Cut a video into MP4 parts under `limit` bytes (stream copy, cuts on keyframes)."""
    duration = procs.probe(path).get("duration") or 0
    size = path.stat().st_size
    if not duration:
        raise RuntimeError(f"Can't read the length of {path.name} to split it")
    seg = duration * (limit * 0.85) / size          # headroom: cuts land on keyframes
    pattern = out_dir / f"{path.stem[:80]} - part%03d.mp4"
    for _ in range(5):                              # bitrate varies: shrink pieces until all fit
        for old in out_dir.glob("*part*.mp4"):
            old.unlink()
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path), "-map", "0:v?", "-map", "0:a?",
             "-c", "copy", "-f", "segment", "-segment_time", f"{max(seg, 1):.2f}", "-reset_timestamps", "1",
             "-segment_format", "mp4", "-segment_format_options", "movflags=+faststart", str(pattern)],
            check=True, capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW if procs.IS_WIN else 0)
        parts = sorted(out_dir.glob("*part*.mp4"))
        biggest = max((p.stat().st_size for p in parts), default=0)
        if parts and biggest <= limit:
            return parts
        seg *= 0.85 * limit / max(biggest, 1)
    raise RuntimeError("Couldn't split the file into parts under the size limit")
