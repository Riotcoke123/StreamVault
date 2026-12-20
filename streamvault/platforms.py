"""Platform helpers: turn user input into a channel, and check whether it's live."""
from __future__ import annotations

import re
from dataclasses import dataclass

import yt_dlp
from yt_dlp.utils import DownloadError

PLATFORMS = ("youtube", "kick", "twitch", "tiktok", "rumble")

# How many of a Rumble channel's newest videos to look at for a live (or scheduled) stream
RUMBLE_SCAN = 4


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
        """Rumble has no /live address for a channel: list the channel's newest videos with yt-dlp
        and ask yt-dlp about each one. A stream that's on air reports live_status == is_live."""
        try:
            with self._ydl("rumble", extract_flat="in_playlist", playlistend=RUMBLE_SCAN) as ydl:
                pl = ydl.extract_info(channel["url"], download=False)
        except DownloadError as e:
            return self._classify_error(e)
        entries = [e for e in ((pl or {}).get("entries") or []) if e and (e.get("url") or e.get("webpage_url"))]
        if not entries:
            return LiveResult("offline")
        upcoming = first_error = None
        errors = 0
        checked = entries[:RUMBLE_SCAN]
        for ent in checked:
            res = self._check_simple(ent.get("url") or ent["webpage_url"], "rumble")
            if res.status == "live":
                return res
            if res.status == "upcoming" and upcoming is None:
                upcoming = res
            elif res.status == "error":
                errors += 1
                first_error = first_error or res
        if upcoming:
            return upcoming
        if first_error and errors == len(checked):
            return first_error          # Rumble refused every video we looked at
        return LiveResult("offline")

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
