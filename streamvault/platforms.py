"""Platform helpers: turn user input into a channel, and check whether it's live."""
from __future__ import annotations

import re
from dataclasses import dataclass

import yt_dlp
from yt_dlp.utils import DownloadError

PLATFORMS = ("youtube", "kick", "twitch", "tiktok", "rumble")

RUMBLE_UNREADABLE_MSG = ("Couldn't read this Rumble channel page (Rumble may be blocking this server, "
                         "or it changed its page layout)")


def parse_channel(text: str) -> dict:
    """Accepts a channel URL or shorthand and returns a channel dict.

    Examples:
        https://www.youtube.com/@SomeName      youtube:@SomeName      @SomeName
        https://www.youtube.com/channel/UCxxxx
        https://kick.com/somename              kick:somename
        https://www.twitch.tv/somename         twitch:somename
        https://www.tiktok.com/@somename       tiktok:somename
        https://rumble.com/c/somename          rumble:somename
        https://rumble.com/user/somename
    """
    t = text.strip().rstrip("/")
    if not t:
        raise ValueError("Empty channel")
    if is_rumble(t):
        return _rumble_from_text(t)

    # shorthand  platform:name
    m = re.match(r"^(youtube|yt|kick|twitch|ttv|tiktok|tt):(.+)$", t, re.I)
    if m:
        plat, name = m.group(1).lower(), m.group(2).strip().strip("/")
        if plat in ("youtube", "yt"):
            if name.startswith("UC") and len(name) == 24:
                return _yt(f"https://www.youtube.com/channel/{name}", name)
            name = name if name.startswith("@") else "@" + name
            return _yt(f"https://www.youtube.com/{name}", name)
        if plat in ("twitch", "ttv"):
            return _twitch(name)
        if plat in ("tiktok", "tt"):
            return _tiktok(name)
        return _kick(name)

    m = re.match(r"^(?:https?://)?(?:www\.|m\.)?tiktok\.com/@([\w.-]+)", t, re.I)
    if m:
        return _tiktok(m.group(1))

    if t.startswith("@"):
        return _yt(f"https://www.youtube.com/{t}", t)

    m = re.match(r"^(?:https?://)?(?:www\.|m\.)?youtube\.com/(@[\w.\-]+|channel/UC[\w-]{22}|c/[\w.\-]+|user/[\w.\-]+)", t, re.I)
    if m:
        path = m.group(1)
        return _yt(f"https://www.youtube.com/{path}", path.split("/")[-1])

    m = re.match(r"^(?:https?://)?(?:www\.)?kick\.com/([\w-]+)", t, re.I)
    if m:
        return _kick(m.group(1))

    m = re.match(r"^(?:https?://)?(?:www\.|m\.|go\.)?twitch\.tv/(?!videos/|directory|p/|settings|search)([A-Za-z0-9_]{2,25})", t, re.I)
    if m:
        return _twitch(m.group(1))

    raise ValueError(
        "Couldn't recognise that channel. Use a channel URL, e.g. https://www.youtube.com/@name "
        ", https://kick.com/name, https://www.twitch.tv/name, https://www.tiktok.com/@name "
        "or https://rumble.com/c/name"
    )


def _yt(base: str, name: str) -> dict:
    return {"key": f"youtube:{name.lower()}", "platform": "youtube", "name": name, "url": base}


def _kick(name: str) -> dict:
    return {"key": f"kick:{name.lower()}", "platform": "kick", "name": name, "url": f"https://kick.com/{name}"}


def _twitch(name: str) -> dict:
    return {"key": f"twitch:{name.lower()}", "platform": "twitch", "name": name,
            "url": f"https://www.twitch.tv/{name.lower()}"}


def _tiktok(name: str) -> dict:
    name = name.strip().lstrip("@")
    if not re.match(r"^[\w.-]{2,24}$", name):
        raise ValueError("That isn't a TikTok username")
    return {"key": f"tiktok:{name.lower()}", "platform": "tiktok", "name": "@" + name,
            "url": f"https://www.tiktok.com/@{name}"}


RUMBLE_CHANNEL_MSG = ("That's a Rumble video link, not a channel. Add the channel instead "
                      "(https://rumble.com/c/name or https://rumble.com/user/name), or use "
                      "\"Record a live URL now\" for a stream that's live right now.")


def _rumble(name: str, kind: str = "c") -> dict:
    name = name.strip().strip("/")
    if not re.match(r"^[\w.-]{1,80}$", name):
        raise ValueError("That isn't a Rumble channel name")
    kind = "user" if kind.lower() == "user" else "c"
    return {"key": f"rumble:{name.lower()}", "platform": "rumble", "name": name,
            "url": f"https://rumble.com/{kind}/{name}"}


def rumble_channel_url(url: str) -> str | None:
    """https://rumble.com/c/name or /user/name, without any tab (/videos, /livestreams) or query."""
    m = re.match(r"^(?:https?://)?(?:www\.|m\.)?rumble\.com/(c|user)/([\w.-]+)", str(url).strip(), re.I)
    return f"https://rumble.com/{m.group(1).lower()}/{m.group(2)}" if m else None


def rumble_get(url: str, impersonate: str = "chrome") -> str:
    """Rumble refuses plain requests (HTTP 403): fetch the page acting like a browser."""
    from curl_cffi import requests as creq
    r = creq.get(url, impersonate=impersonate or "chrome", timeout=25)
    r.raise_for_status()
    return r.text


_RUMBLE_GRID_RE = re.compile(r'<rum-videos-grid[^>]*>\s*<script type="application/json">(.*?)</script>', re.S)


def rumble_page_videos(html: str) -> list[dict] | None:
    """The videos a Rumble channel page lists, from the JSON in its <rum-videos-grid>.
    [] when the page lists none; None when the page doesn't look like a channel page at all."""
    import json
    blocks = _RUMBLE_GRID_RE.findall(html or "")
    if not blocks:
        return [] if "channel-header" in (html or "") else None
    out = []
    for b in blocks:
        try:
            data = json.loads(b)
        except ValueError:
            continue
        for it in data.get("items") or []:
            if isinstance(it, dict) and it.get("object_type", "video") == "video" and it.get("url"):
                out.append(it)
    return out


def rumble_channel_thumb(html: str) -> str | None:
    """The channel's profile photo URL from its page."""
    for pat in (r'<img[^>]+class="[^"]*channel-header--(?:img|thumb)[^"]*"[^>]+src="([^"]+)"',
                r'<img[^>]+src="([^"]+)"[^>]+class="[^"]*channel-header--(?:img|thumb)[^"]*"',
                r'<meta[^>]+property=["\']?og:image["\']?[^>]+content=["\']?([^"\'\s>]+)',
                r'"by":\{[^{}]*?"thumb":"(https?:[^"]+)"'):
        m = re.search(pat, html or "", re.I)
        if m:
            url = m.group(1).replace("\\/", "/").strip("'\" ")
            return ("https:" + url) if url.startswith("//") else url
    return None


def rumble_channel_videos(url: str, limit: int | None = None, impersonate: str = "chrome",
                          max_pages: int = 40, include_live: bool = False) -> list[dict]:
    """Videos on a Rumble channel, newest first, as Rumble's page data (title, url, eid, upload_date,
    duration, videos[hls]...). Live and scheduled streams are left out unless include_live.
    `url` may be the channel or one of its tabs (/videos, /livestreams, /shorts)."""
    base = rumble_channel_url(url)
    m = re.search(r"rumble\.com/(?:c|user)/[\w.-]+/(videos|livestreams|shorts)", str(url), re.I)
    if m:
        base += "/" + m.group(1).lower()
    out: list[dict] = []
    seen: set = set()
    for page in range(1, max_pages + 1):
        try:
            html = rumble_get(base if page == 1 else f"{base}?page={page}", impersonate)
        except Exception as e:
            if page > 1 and "404" in str(e):
                break
            raise
        vids = rumble_page_videos(html)
        if vids is None:
            if page == 1:
                raise RuntimeError(RUMBLE_UNREADABLE_MSG)
            break
        fresh = [v for v in vids if v["url"] not in seen]
        if not fresh:
            break
        for v in fresh:
            seen.add(v["url"])
            if include_live or (v.get("livestream_status") not in (1, 2) and not v.get("live_placeholder")):
                out.append(v)
        if limit and len(out) >= limit:
            return out[:limit]
    return out


def rumble_channel_video_urls(url: str, limit: int | None = None, impersonate: str = "chrome",
                              max_pages: int = 40) -> list[str]:
    """Finished videos' page links on a Rumble channel, newest first."""
    return [v["url"] for v in rumble_channel_videos(url, limit, impersonate, max_pages)]


def _rumble_slug(url: str) -> str | None:
    m = re.search(r"rumble\.com/(v[0-9a-z]+)(?:[-.]|$)", str(url), re.I)
    return m.group(1).lower() if m else None


def _is_video(v: dict, slug: str) -> bool:
    u = str(v.get("url") or "").lower()
    return str(v.get("permalink_id") or "").lower() == slug or f"/{slug}-" in u or u.endswith(f"/{slug}.html")


def rumble_find_video(video_url: str, impersonate: str = "chrome", max_pages: int = 40) -> dict | None:
    """A single Rumble video's page data, found by opening its page, following the link to its
    channel and looking it up in the channel's list. None if it can't be found."""
    slug = _rumble_slug(video_url)
    if not slug:
        return None
    html = rumble_get(video_url, impersonate)
    c = (re.search(r'class="media-by--a"[^>]*href="(?:https://rumble\.com)?(/(?:c|user)/[\w.-]+)', html)
         or re.search(r'href="(?:https://rumble\.com)?(/(?:c|user)/[\w.-]+)[?"][^>]*rel=author', html))
    if not c:
        return None
    chan = f"https://rumble.com{c.group(1)}"
    for v in rumble_channel_videos(chan, impersonate=impersonate, max_pages=max_pages, include_live=True):
        if _is_video(v, slug):
            return v
    return None


def rumble_video_meta(v: dict) -> dict:
    """yt-dlp-style metadata for a Rumble video from its page data."""
    date = re.sub(r"[^0-9]", "", str(v.get("upload_date") or ""))[:8] or None
    by = v.get("by") or {}
    return {"title": v.get("title") or "", "id": v.get("permalink_id") or v.get("eid"),
            "webpage_url": v.get("url"), "upload_date": date, "duration": v.get("duration") or None,
            "uploader": by.get("name") or by.get("title") or "", "channel": by.get("name") or "",
            "extractor_key": "Rumble"}


def rumble_stream_hls(video: dict) -> str | None:
    """The direct HLS playlist Rumble lists for a video in its channel-page data."""
    for f in video.get("videos") or []:
        if isinstance(f, dict) and f.get("type") == "hls" and str(f.get("url") or "").startswith("http"):
            return f["url"]
    eid = video.get("eid")
    if not eid:
        return None
    if video.get("livestream_status") == 2:
        return f"https://rumble.com/live-hls-dvr/{eid}/playlist.m3u8"
    return f"https://rumble.com/hls-vod/{eid}/playlist.m3u8"


def _rumble_live_result(v: dict) -> LiveResult:
    return LiveResult("live", url=v.get("url"), title=v.get("title"),
                      video_id=v.get("permalink_id") or v.get("eid"), stream_url=rumble_stream_hls(v))


def rumble_find_live(video_url: str, impersonate: str = "chrome") -> LiveResult | None:
    """For a Rumble video link that is live right now: find it in its channel's stream list, so it
    can be recorded from its direct HLS playlist. None if it isn't live (or can't be found)."""
    slug = _rumble_slug(video_url)
    if not slug:
        return None
    html = rumble_get(video_url, impersonate)
    c = (re.search(r'class="media-by--a"[^>]*href="(?:https://rumble\.com)?(/(?:c|user)/[\w.-]+)', html)
         or re.search(r'href="(?:https://rumble\.com)?(/(?:c|user)/[\w.-]+)[?"][^>]*rel=author', html))
    if not c:
        return None
    vids = rumble_page_videos(rumble_get(f"https://rumble.com{c.group(1)}/livestreams", impersonate)) or []
    for v in vids:
        if _is_video(v, slug):
            return _rumble_live_result(v) if v.get("livestream_status") == 2 else None
    return None


def rumble_error(e: Exception) -> str:
    msg = str(e)
    if "403" in msg:
        return "Rumble refused the request (HTTP 403). It may be blocking this server's IP."
    if "404" in msg:
        return "That Rumble channel wasn't found (HTTP 404). Check the channel name."
    return _short(msg)


def _rumble_from_text(t: str) -> dict:
    """rumble:name, https://rumble.com/c/name or https://rumble.com/user/name -> channel dict."""
    m = re.match(r"^rumble:(?:(c|user)/)?(.+)$", t, re.I)
    if m:
        return _rumble(m.group(2), m.group(1) or "c")
    m = re.match(r"^(?:https?://)?(?:www\.|m\.)?rumble\.com/(c|user)/([\w.-]+)", t, re.I)
    if m:
        return _rumble(m.group(2), m.group(1))
    raise ValueError(RUMBLE_CHANNEL_MSG)


def is_rumble(text: str) -> bool:
    """True for anything pointing at Rumble (URLs, rumble.cloud CDN links, or rumble:name shorthand)."""
    t = str(text).strip().lower()
    return t.startswith("rumble:") or bool(re.search(r"(^|[/.@])rumble\.(com|cloud)([/:?#]|$)", t))


def vods_url(channel: dict) -> str:
    p = channel["platform"]
    if p == "youtube":
        return f"{channel['url']}/{channel.get('youtube_tab') or 'streams'}"
    if p == "kick":
        return f"{channel['url']}/videos"
    if p == "twitch":
        return f"{channel['url']}/videos?filter=archive&sort=time"     # past broadcasts
    if p == "tiktok":
        return channel["url"]                                            # their posted videos
    return channel["url"]


KICK_CLIP_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?kick\.com/([\w-]+)(?:/clips(?:/(clip_[\w-]+))?/?(?:[?#].*)?$|/?\?(?:[^#]*&)?clip=(clip_[\w-]+))",
    re.I)


def kick_clip_slug(url: str) -> str | None:
    """Channel slug if `url` is a Kick clip (kick.com/name/clips/clip_...) or a channel's clips page
    (kick.com/name/clips); otherwise None."""
    m = KICK_CLIP_RE.match(str(url).strip())
    return m.group(1) if m else None


def platform_of_url(url: str) -> str:
    u = url.lower()
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "kick.com" in u:
        return "kick"
    if "twitch.tv" in u:
        return "twitch"
    if "tiktok.com" in u:
        return "tiktok"
    if is_rumble(u):
        return "rumble"
    return "other"


@dataclass
class LiveResult:
    status: str                 # live | offline | upcoming | error
    url: str | None = None      # direct URL of the live video/stream
    title: str | None = None
    video_id: str | None = None
    message: str | None = None
    stream_url: str | None = None   # Rumble: the stream's direct HLS playlist (recorded instead of url)


class _QuietLogger:
    """Swallow yt-dlp's console output during live checks (errors are returned instead)."""
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


class LiveChecker:
    """Uses yt-dlp as a library to check whether a channel is live right now."""

    def __init__(self, auth_opts: dict | None = None, impersonate: dict | None = None):
        self.auth_opts = auth_opts or {}
        self.impersonate = impersonate or {}   # platform -> target, e.g. {"kick": "chrome"}

    def _ydl(self, platform: str | None = None, **extra) -> yt_dlp.YoutubeDL:
        target = self.impersonate.get(platform or "")
        if target:
            from yt_dlp.networking.impersonate import ImpersonateTarget
            extra.setdefault("impersonate", ImpersonateTarget.from_str(target))
        opts = {
            "quiet": True, "no_warnings": True, "skip_download": True, "logger": _QuietLogger(),
            "noprogress": True, "socket_timeout": 20, "ignore_no_formats_error": True,
            **self.auth_opts, **extra,
        }
        return yt_dlp.YoutubeDL(opts)

    def check(self, channel: dict) -> LiveResult:
        try:
            if channel["platform"] == "youtube":
                return self._check_simple(f"{channel['url']}/live", "youtube")
            if channel["platform"] == "kick":
                return self._check_simple(channel["url"], "kick")
            if channel["platform"] == "twitch":
                return self._check_simple(channel["url"], "twitch")
            if channel["platform"] == "tiktok":
                return self._check_simple(f"{channel['url']}/live", "tiktok")
            if channel["platform"] == "rumble":
                return self._check_rumble(channel)
            return LiveResult("error", message="unknown platform")
        except Exception as e:  # never let one channel crash the monitor
            return self._classify_error(e)

    def _check_simple(self, url: str, platform: str | None = None) -> LiveResult:
        try:
            with self._ydl(platform) as ydl:
                info = ydl.extract_info(url, download=False)
        except DownloadError as e:
            return self._classify_error(e)
        if not info:
            return LiveResult("offline")
        if info.get("_type") == "playlist":  # channel page instead of a stream
            return LiveResult("offline")
        status = info.get("live_status")
        if status == "is_live" or info.get("is_live"):
            return LiveResult("live", url=info.get("webpage_url") or url,
                              title=info.get("title"), video_id=info.get("id"))
        if status == "is_upcoming":
            return LiveResult("upcoming", title=info.get("title"), url=info.get("webpage_url"))
        return LiveResult("offline")

    def _check_rumble(self, channel: dict) -> LiveResult:
        """Rumble has no /live address for a channel, and yt-dlp's Rumble channel reader no longer
        understands Rumble's channel pages. So read the channel's Live tab ourselves: it embeds a
        JSON list of its streams, where livestream_status is 2 = on air, 1 = scheduled, 0 = ended."""
        try:
            html = rumble_get(rumble_channel_url(channel["url"]) + "/livestreams",
                              self.impersonate.get("rumble") or "chrome")
        except Exception as e:
            return LiveResult("error", message=rumble_error(e))
        videos = rumble_page_videos(html)
        if videos is None:
            return LiveResult("error", message=RUMBLE_UNREADABLE_MSG)
        upcoming = None
        for v in videos:
            st = v.get("livestream_status")
            if st == 2 or (v.get("live") is True and not v.get("duration") and st != 0):
                return _rumble_live_result(v)
            if (st == 1 or v.get("live_placeholder")) and upcoming is None:
                upcoming = LiveResult("upcoming", url=v.get("url"), title=v.get("title"))
        return upcoming or LiveResult("offline")

    @staticmethod
    def _classify_error(e: Exception) -> LiveResult:
        msg = str(e)
        low = msg.lower()
        if "not a bot" in low or "sign in to confirm" in low:
            return LiveResult("error", message=YT_BOT_MSG)
        if "impersonat" in low and ("not available" in low or "unsupported" in low):
            return LiveResult("error", message="Browser impersonation isn't available: run "
                              "pip install -U \"yt-dlp[default,curl-cffi]\" (start.bat does this automatically)")
        if any(s in low for s in ("will begin", "premieres in", "is_upcoming", "scheduled")):
            return LiveResult("upcoming", message=_short(msg))
        if any(s in low for s in ("not currently live", "offline", "is not live", "no video formats",
                                  "does not have a live", "not live", "this live event has ended",
                                  "unable to find live", "404", "livestream has ended")):
            return LiveResult("offline")
        return LiveResult("error", message=_short(msg))


YT_BOT_MSG = ("YouTube is blocking this server (\"confirm you're not a bot\"). "
              "Upload YouTube cookies in Settings → YouTube sign-in to fix it.")


def is_yt_bot_block(text: str) -> bool:
    low = (text or "").lower()
    return "not a bot" in low or "sign in to confirm" in low


def _short(msg: str, n: int = 220) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg).replace("ERROR: ", "")
    return msg if len(msg) <= n else msg[: n - 1] + "…"
