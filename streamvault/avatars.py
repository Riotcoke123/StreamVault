"""Streamer profile photos for the dashboard.

YouTube: the channel's avatar from yt-dlp's channel info.
Kick:    user.profile_pic from kick.com/api/v2/channels/<slug>.
Twitch:  profileImageURL from Twitch's public GraphQL API.
Rumble:  the channel photo on the public rumble.com/c/<name> page.
Photos are saved in data/avatars/ and refreshed weekly. A photo uploaded from the dashboard
replaces the automatic one and is never overwritten.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path

log = logging.getLogger("streamvault.avatars")

REFRESH_DAYS = 7
MAX_BYTES = 5 * 1024 * 1024
EXT_BY_TYPE = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}


def avatar_dir(config) -> Path:
    d = config.data_dir / "avatars"
    d.mkdir(parents=True, exist_ok=True)
    return d


def file_stem(key: str) -> str:
    return re.sub(r"[^\w.-]+", "_", key).strip("_")[:80] or "channel"


def _kick_photo_url(ch: dict) -> str | None:
    from curl_cffi import requests as creq
    slug = ch["url"].rstrip("/").rsplit("/", 1)[-1]
    r = creq.get(f"https://kick.com/api/v2/channels/{slug}", impersonate="chrome", timeout=20,
                 headers={"Accept": "application/json"})
    r.raise_for_status()
    j = r.json()
    return (j.get("user") or {}).get("profile_pic") or j.get("profile_pic")


def _tiktok_photo_url(ch: dict) -> str | None:
    """The profile photo from the public TikTok profile page (its embedded JSON has avatarLarger)."""
    from curl_cffi import requests as creq
    r = creq.get(ch["url"], impersonate="chrome", timeout=25)
    r.raise_for_status()
    for key in ("avatarLarger", "avatarMedium", "avatarThumb"):
        m = re.search(r'"%s":"(https?:[^"]+)"' % key, r.text)
        if m:
            return m.group(1).encode().decode("unicode_escape").replace("\\/", "/")
    return None


def _rumble_photo_url(ch: dict) -> str | None:
    """The channel's photo from its public Rumble page (Rumble refuses plain requests: act like Chrome)."""
    from curl_cffi import requests as creq
    r = creq.get(ch["url"], impersonate="chrome", timeout=25)
    r.raise_for_status()
    html = r.text
    for pat in (r'<img[^>]+class="[^"]*channel-header--thumb[^"]*"[^>]+src="([^"]+)"',
                r'<img[^>]+src="([^"]+)"[^>]+class="[^"]*channel-header--thumb[^"]*"',
                r'class="[^"]*channel-header--thumb[^"]*"[^>]*style="[^"]*url\(([^)]+)\)',
                r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"'):
        m = re.search(pat, html, re.I)
        if m:
            url = m.group(1).strip("'\" ")
            return ("https:" + url) if url.startswith("//") else url
    return None


TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"   # the public web client id twitch.tv itself uses


def _twitch_photo_url(ch: dict) -> str | None:
    import requests
    login = ch["url"].rstrip("/").rsplit("/", 1)[-1].lower()
    r = requests.post("https://gql.twitch.tv/gql", timeout=20, headers={"Client-Id": TWITCH_CLIENT_ID},
                      json={"query": "query($l:String!){user(login:$l){profileImageURL(width:300)}}",
                            "variables": {"l": login}})
    r.raise_for_status()
    return (((r.json() or {}).get("data") or {}).get("user") or {}).get("profileImageURL")


def _youtube_photo_url(ch: dict, auth_opts: dict) -> str | None:
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": "in_playlist",
            "playlistend": 1, "socket_timeout": 20, **(auth_opts or {})}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(ch["url"], download=False, process=False) or {}
    thumbs = info.get("thumbnails") or []
    for want in ("avatar_uncropped",):
        for t in thumbs:
            if t.get("id") == want and t.get("url"):
                return t["url"]
    # otherwise the most square thumbnail (banners are wide)
    square = [t for t in thumbs if t.get("url") and t.get("width") and t.get("height")
              and abs(t["width"] - t["height"]) <= 4]
    if square:
        return max(square, key=lambda t: t["width"])["url"]
    return None


def _download(url: str, dest_stem: Path, impersonate: bool) -> Path:
    if impersonate:
        from curl_cffi import requests as creq
        r = creq.get(url, impersonate="chrome", timeout=25)
    else:
        import requests
        r = requests.get(url, timeout=25, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    data = r.content
    if not data or len(data) > MAX_BYTES:
        raise ValueError("photo missing or too large")
    ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
    ext = EXT_BY_TYPE.get(ctype) or (".png" if data[:4] == b"\x89PNG" else
                                     ".webp" if data[8:12] == b"WEBP" else ".jpg")
    for old in dest_stem.parent.glob(dest_stem.name + ".*"):
        old.unlink(missing_ok=True)
    out = dest_stem.with_suffix(ext)
    out.write_bytes(data)
    return out


class AvatarFetcher:
    """Fetches missing / stale photos in the background, one at a time."""

    def __init__(self, engine):
        self.engine = engine
        self._wake = threading.Event()
        self._busy: set = set()
        self._force: set = set()

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="avatars").start()

    def refresh(self, key: str) -> None:
        self._force.add(key)
        self._wake.set()

    def _due(self, ch: dict) -> bool:
        if ch.get("avatar_custom"):
            return False
        if ch["key"] in self._force:
            return True
        cfg = self.engine.config
        have = ch.get("avatar") and (avatar_dir(cfg) / ch["avatar"]).exists()
        age = time.time() - float(ch.get("avatar_at") or 0)
        retry = 6 * 3600 if not have else REFRESH_DAYS * 86400   # failed fetches retry after 6h
        return age > retry

    def _loop(self) -> None:
        time.sleep(3)
        while not self.engine._stop.is_set():
            for ch in list(self.engine.config.channels):
                if self.engine._stop.is_set():
                    return
                if ch.get("platform") in ("youtube", "kick", "twitch", "tiktok") and self._due(ch):
                    self.fetch(ch)
                    time.sleep(1.5)                     # be gentle with the sites
            self._wake.wait(600)
            self._wake.clear()

    def photo_for(self, ch: dict) -> str | None:
        """Fetch a profile photo for any channel (saved as a streamer or not). Returns the file name."""
        cfg = self.engine.config
        have = existing(cfg, ch["key"])
        if have:
            return have
        if ch["key"] in self._busy:
            return None
        self._busy.add(ch["key"])
        try:
            if ch["platform"] == "kick":
                url = _kick_photo_url(ch)
            elif ch["platform"] == "twitch":
                url = _twitch_photo_url(ch)
            elif ch["platform"] == "tiktok":
                url = _tiktok_photo_url(ch)
            elif ch["platform"] == "rumble":
                url = _rumble_photo_url(ch)
            else:
                url = _youtube_photo_url(ch, cfg.ytdlp_auth_opts())
            if not url:
                return None
            return _download(url, avatar_dir(cfg) / file_stem(ch["key"]),
                             impersonate=ch["platform"] in ("kick", "tiktok", "rumble")).name
        except Exception as e:
            log.info("profile photo for %s: %s", ch["key"], e)
            return None
        finally:
            self._busy.discard(ch["key"])

    def fetch(self, ch: dict) -> bool:
        key = ch["key"]
        if key in self._busy:
            return False
        self._busy.add(key)
        self._force.discard(key)
        cfg = self.engine.config
        try:
            if ch["platform"] == "kick":
                url = _kick_photo_url(ch)
            elif ch["platform"] == "twitch":
                url = _twitch_photo_url(ch)
            elif ch["platform"] == "tiktok":
                url = _tiktok_photo_url(ch)
            elif ch["platform"] == "rumble":
                url = _rumble_photo_url(ch)
            else:
                url = _youtube_photo_url(ch, cfg.ytdlp_auth_opts())
            if not url:
                raise ValueError("no profile photo found")
            out = _download(url, avatar_dir(cfg) / file_stem(key), impersonate=ch["platform"] in ("kick", "tiktok", "rumble"))
            if cfg.get_channel(key) and not (cfg.get_channel(key) or {}).get("avatar_custom"):
                cfg.update_channel(key, avatar=out.name, avatar_at=time.time())
            return True
        except Exception as e:
            log.info("profile photo for %s: %s", key, e)
            if cfg.get_channel(key):
                cfg.update_channel(key, avatar_at=time.time())   # don't retry for a while
            return False
        finally:
            self._busy.discard(key)


def existing(config, key: str) -> str | None:
    """A photo already saved for this channel key (any image type)."""
    for p in sorted(avatar_dir(config).glob(file_stem(key) + ".*")):
        if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif") and p.stat().st_size > 0:
            return p.name
    return None


def save_upload(config, key: str, filename: str, data: bytes) -> str:
    """Store a photo uploaded from the dashboard; returns the file name."""
    if not data or len(data) > MAX_BYTES:
        raise ValueError("Pick an image under 5 MB")
    if data[:3] == b"\xff\xd8\xff":
        ext = ".jpg"
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        ext = ".png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = ".webp"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        ext = ".gif"
    else:
        raise ValueError("That isn't a JPG, PNG, WebP or GIF image")
    stem = avatar_dir(config) / file_stem(key)
    for old in stem.parent.glob(stem.name + ".*"):
        old.unlink(missing_ok=True)
    out = stem.with_suffix(ext)
    out.write_bytes(data)
    return out.name
