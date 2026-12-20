"""Loading and saving config.yaml (settings + channel list)."""
from __future__ import annotations

import copy
import os
import secrets
import threading
import time
from pathlib import Path

import yaml

DEFAULT_SETTINGS = {
    # Where recordings / VODs are stored on the server. Relative paths are relative to the
    # folder config.yaml is in. Use the dashboard's Download buttons to save MP4s to your PC.
    "download_dir": "downloads",
    # How often (seconds) each channel is checked for going live.
    "check_interval": 90,
    # How many live checks may run at the same time.
    "check_workers": 4,
    # best | 1080 | 720 | 480 | 360 | audio
    "quality": "best",
    # YouTube only: grab the stream from its very beginning (DVR), automatically.
    # Stopping a recording early with this on can leave partial fragment files behind.
    "youtube_live_from_start": True,
    # Videos are deleted from the server this many hours after they're saved (0 = keep forever).
    # The archive entry, its upload links (qu.ax, pomf2) and info all stay.
    "keep_videos_hours": 48,
    # VOD downloads that may run at once.
    "vod_workers": 2,
    # Minutes between automatic VOD syncs for channels with auto_vods on.
    "vod_sync_interval": 60,
    # How many of the newest VODs to consider per channel per sync.
    "vod_limit": 5,
    # Kick and Twitch live recordings: resolve the stream's direct HLS address and record it
    # straight with ffmpeg from the live edge, reconnecting into a new part if it drops.
    # Off = record them with yt-dlp like YouTube.
    "direct_hls": True,
    # Sites that refuse plain download requests (HTTP 403). For these, yt-dlp's built-in
    # --impersonate sends requests the way a normal browser would (needs curl-cffi).
    "impersonate_sites": "",
    "impersonate_target": "chrome",
    # Optional login cookies (for members-only / age-restricted content).
    # cookies_from_browser: chrome | firefox | edge | brave ...  (leave blank to skip)
    "cookies_from_browser": "",
    "cookies_file": "",
    # When a channel shows a scheduled/upcoming stream, check it this often (seconds)
    # so recording starts within moments of it going live.
    "upcoming_check_interval": 30,
    # Optional commands to run automatically. Placeholders: {channel} {platform} {title} {url} {file}
    # The same values are also passed as env vars SV_CHANNEL, SV_PLATFORM, SV_TITLE, SV_URL, SV_FILE.
    # Example (Windows): msg * "{channel} is live: {title}"
    "on_live_command": "",
    "on_recording_done_command": "",
    "on_offline_command": "",
    # Dashboard
    "web_host": "127.0.0.1",
    "web_port": 8686,
}

DEFAULT_EXPORT = {
    # Local archive: an archive.json + browsable archive.html of everything captured.
    # Always on (locked, see LOCKED_EXPORTS).
    "local_archive": {"enabled": True},
    # File hosts below are always on, with fixed settings (see LOCKED_EXPORTS): values in
    # config.yaml or the dashboard are ignored and these are written back as they are.
    # qu.ax: free file host (256 MB per file; bigger files get split into parts).
    "quax": {"enabled": True, "types": "live,vod,clip", "max_mb": 256, "split_large": True},
    # pomf2.lain.la: free file host (1 GB per file; bigger files get split into parts).
    "lain": {"enabled": True, "types": "live,vod,clip", "max_mb": 1000, "split_large": True,
             "api_url": "https://pomf2.lain.la/upload.php"},
    # catbox.moe: free file host, anonymous uploads (no userhash). 200 MB per file; bigger files
    # get split into parts.
    "catbox": {"enabled": True, "types": "live,vod,clip", "max_mb": 200, "split_large": True},
}

# Export destinations whose settings are fixed: always enabled, never changed from the
# dashboard or config.yaml.
LOCKED_EXPORTS = ("local_archive", "quax", "lain", "catbox")
# Export sections that no longer exist; dropped from old config.yaml files on load.
REMOVED_EXPORTS = ("http_api", "pcmemes")
# Bumped when a default changes in a way old config.yaml files should pick up.
CONFIG_VERSION = 3

DEFAULT_CHANNEL = {
    "auto_record": True,
    "auto_vods": False,
    "vod_limit": None,      # None = use settings.vod_limit
    "youtube_tab": "streams",  # YouTube VOD source: streams | videos
    "owner": None,          # username of the account that added it (only they + admins can change it)
    "avatar": None,         # profile photo file in data/avatars/
    "avatar_at": None,      # when it was last fetched / uploaded
    "avatar_custom": False, # True = uploaded from the dashboard, never replaced automatically
    "added": None,          # unix time the channel was added (dashboard "Added" column)
    "last_live": None,      # unix time it was last seen live (dashboard "Last Live" column)
}


# Settings that can run programs or change how the server listens: config.yaml / env only,
# never editable from the web dashboard.
SERVER_ONLY_SETTINGS = ("on_live_command", "on_recording_done_command", "on_offline_command",
                        "web_host", "web_port")


class Config:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.base_dir = self.path.resolve().parent
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.settings: dict = copy.deepcopy(DEFAULT_SETTINGS)
        self.export: dict = copy.deepcopy(DEFAULT_EXPORT)
        self.channels: list[dict] = []
        self.auth: dict = {"secret_key": ""}
        self.load()
        self._apply_env()

    # ---------- persistence ----------
    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                self.save()
                return
            data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
            self.settings.update({k: v for k, v in (data.get("settings") or {}).items() if k in DEFAULT_SETTINGS})
            migrate = int(data.get("version") or 1) < CONFIG_VERSION
            if migrate:
                # v2: YouTube records from stream start automatically
                self.settings["youtube_live_from_start"] = True
            for key, val in (data.get("export") or {}).items():
                if key in LOCKED_EXPORTS or key in REMOVED_EXPORTS:
                    continue                    # fixed settings / removed exporter
                if isinstance(val, dict) and key in self.export:
                    self.export[key].update(val)
                else:
                    self.export[key] = val
            self.auth.update(data.get("auth") or {})
            had_pw = bool(self.auth.pop("password_hash", None))   # login removed: forget the old password
            (self.data_dir / "initial-password.txt").unlink(missing_ok=True)
            # Rumble is always impersonated (see impersonate_for), so it never needs to be in this list
            sites = [x for x in str(self.settings.get("impersonate_sites") or "").replace(",", " ").split()
                     if x.lower() != "rumble"]
            dropped_site = len(sites) != len(str(self.settings.get("impersonate_sites") or "").replace(",", " ").split())
            self.settings["impersonate_sites"] = " ".join(sites)
            self.channels = []
            dropped = 0
            for ch in data.get("channels") or []:
                ch.pop("auto_clips", None)      # Kick clips are Downloads-page only now
                if ch.pop("auto_chat", None) is not None:   # chat saving was removed
                    dropped_site = True
                merged = {**DEFAULT_CHANNEL, **ch}
                self.channels.append(merged)
            if any(k in (data.get("settings") or {}) for k in ("record_live_chat", "vod_chat", "youtube_chat_backfill")):
                dropped_site = True                     # chat settings were removed: rewrite the file
            if had_pw or migrate or dropped or dropped_site or any(k in (data.get("export") or {}) for k in REMOVED_EXPORTS):
                self.save()

    def save(self) -> None:
        with self._lock:
            data = {"version": CONFIG_VERSION, "settings": self.settings, "export": self.export, "channels": self.channels,
                    "auth": self.auth}
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
            os.replace(tmp, self.path)

    def _apply_env(self) -> None:
        """Environment overrides, handy for Docker / servers (not written back to config.yaml)."""
        env = os.environ
        if env.get("SV_HOST"):
            self.settings["web_host"] = env["SV_HOST"]
        if env.get("SV_PORT"):
            self.settings["web_port"] = int(env["SV_PORT"])
        if env.get("SV_DOWNLOAD_DIR"):
            self.settings["download_dir"] = env["SV_DOWNLOAD_DIR"]

    # ---------- auth ----------

    def secret_key(self) -> str:
        with self._lock:
            if not self.auth.get("secret_key"):
                self.auth["secret_key"] = secrets.token_hex(32)
                self.save()
            return self.auth["secret_key"]

    # ---------- helpers ----------
    def path_setting(self, key: str) -> Path:
        p = Path(os.path.expanduser(self.settings[key]))
        return p if p.is_absolute() else (self.base_dir / p)

    @property
    def data_dir(self) -> Path:
        d = self.base_dir / "data"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def get_channel(self, key: str) -> dict | None:
        with self._lock:
            return next((c for c in self.channels if c["key"] == key), None)

    def add_channel(self, ch: dict) -> dict:
        with self._lock:
            have = self.get_channel(ch["key"])
            if have:
                if have.get("owner") and ch.get("owner") and have["owner"].lower() != ch["owner"].lower():
                    raise ValueError(f"{ch['key']} is already being recorded by another user")
                raise ValueError(f"{ch['key']} is already in your list")
            merged = {**DEFAULT_CHANNEL, **ch}
            if not merged.get("added"):
                merged["added"] = time.time()
            self.channels.append(merged)
            self.save()
            return merged

    def update_channel(self, key: str, **changes) -> dict:
        with self._lock:
            ch = self.get_channel(key)
            if not ch:
                raise KeyError(key)
            for k, v in changes.items():
                if k in DEFAULT_CHANNEL:
                    ch[k] = v
            self.save()
            return ch

    def remove_channel(self, key: str) -> None:
        with self._lock:
            self.channels = [c for c in self.channels if c["key"] != key]
            self.save()

    def update_settings(self, changes: dict) -> None:
        with self._lock:
            for k, v in changes.items():
                if k in DEFAULT_SETTINGS and k not in SERVER_ONLY_SETTINGS:
                    default = DEFAULT_SETTINGS[k]
                    if isinstance(default, bool):
                        v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
                    elif isinstance(default, int):
                        v = int(v)
                    self.settings[k] = v
            self.save()

    def update_export(self, name: str, changes: dict) -> None:
        if name in LOCKED_EXPORTS or name in REMOVED_EXPORTS:
            return                              # fixed settings: never edited
        with self._lock:
            self.export.setdefault(name, {}).update(changes)
            self.save()

    def impersonate_for(self, platform: str | None) -> str:
        if platform == "rumble":
            # Rumble refuses plain download requests (HTTP 403): always act like a browser there
            return str(self.settings.get("impersonate_target") or "chrome")
        sites = [s.strip().lower() for s in str(self.settings.get("impersonate_sites") or "").replace(",", " ").split()]
        if platform and platform.lower() in sites:
            return str(self.settings.get("impersonate_target") or "chrome")
        return ""

    def impersonate_map(self) -> dict:
        return {p: self.impersonate_for(p) for p in ("youtube", "kick", "rumble", "other") if self.impersonate_for(p)}

    def ytdlp_auth_args(self, platform: str | None = None) -> list[str]:
        args = []
        target = self.impersonate_for(platform)
        if target:
            args += ["--impersonate", target]
        if self.settings.get("cookies_from_browser"):
            args += ["--cookies-from-browser", str(self.settings["cookies_from_browser"])]
        elif self.settings.get("cookies_file"):
            args += ["--cookies", str(self.settings["cookies_file"])]
        return args

    def ytdlp_auth_opts(self) -> dict:
        opts = {}
        if self.settings.get("cookies_from_browser"):
            opts["cookiesfrombrowser"] = (str(self.settings["cookies_from_browser"]),)
        elif self.settings.get("cookies_file"):
            opts["cookiefile"] = str(self.settings["cookies_file"])
        return opts


QUALITY_FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]/b",
    "720": "bv*[height<=720]+ba/b[height<=720]/b",
    "480": "bv*[height<=480]+ba/b[height<=480]/b",
    "360": "bv*[height<=360]+ba/b[height<=360]/b",
    "audio": "ba/b",
}


def format_for(quality: str) -> str:
    return QUALITY_FORMATS.get(str(quality), QUALITY_FORMATS["best"])
