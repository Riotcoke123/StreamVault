"""Direct HLS Capture for Twitch live streams (Kick and Rumble are recorded with yt-dlp).

Instead of letting yt-dlp download the stream, StreamVault asks yt-dlp only for the stream's
direct HLS (.m3u8) address and the headers it needs, then pipes that straight into ffmpeg:

    yt-dlp -J  ->  m3u8 URL + headers  ->  ffmpeg -live_start_index -1 -i <m3u8> -c copy part.ts

* Recording starts at the live edge (the newest segment), not minutes behind.
* ffmpeg copies the stream without re-encoding and reconnects on network hiccups.
* If ffmpeg stops while the channel is still live (expired playlist, CDN switch, dropped
  connection), the address is resolved again and recording continues in a new part file.
  When resolving fails the stream has ended and the recording is finished.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import procs

PLATFORMS = ("twitch",)       # Kick: yt-dlp only (its m3u8 lookups 404 too often for direct HLS)


def hls_format(quality: str) -> str:
    """One muxed HLS rendition (Kick/Twitch live renditions carry video+audio together)."""
    if quality in ("1080", "720", "480", "360"):
        return f"b[height<={quality}][protocol^=m3u8]/b[height<={quality}]/b[protocol^=m3u8]/b"
    return "b[protocol^=m3u8]/b"


def resolve(url: str, quality: str, auth_args: list[str], timeout: int = 60) -> dict:
    """Ask yt-dlp for the live stream's direct address. Raises RuntimeError if it isn't live."""
    args = procs.ytdlp_cmd() + ["--ignore-config", "--no-warnings", "--no-playlist", "-J",
                                "-f", hls_format(quality), *auth_args, url]
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=timeout, env=procs.child_env(),
                         creationflags=subprocess.CREATE_NO_WINDOW if procs.IS_WIN else 0)
    if res.returncode != 0 or not res.stdout.strip():
        err = (res.stderr or res.stdout).strip().splitlines()
        raise RuntimeError((err[-1] if err else "yt-dlp couldn't resolve the stream").replace("ERROR: ", ""))
    info = json.loads(res.stdout)
    if info.get("live_status") not in (None, "is_live") and not info.get("is_live"):
        raise RuntimeError(f"not live ({info.get('live_status')})")
    fmts = info.get("requested_formats") or [info]
    inputs = []
    for f in fmts:
        u = f.get("url")                      # for HLS formats: the rendition's .m3u8 playlist
        if not u:
            continue
        inputs.append({"url": u, "headers": {**(info.get("http_headers") or {}), **(f.get("http_headers") or {})}})
    if not inputs:
        raise RuntimeError("yt-dlp found no stream address")
    return {"inputs": inputs, "info": info}


_supported: dict = {}


def _ffmpeg_supports(opt: str, topic: str) -> bool:
    """True if this ffmpeg build knows the option (older builds lack some reconnect options)."""
    if topic not in _supported:
        try:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-h", topic], capture_output=True, text=True,
                               timeout=15, creationflags=subprocess.CREATE_NO_WINDOW if procs.IS_WIN else 0)
            _supported[topic] = r.stdout + r.stderr
        except Exception:
            _supported[topic] = ""
    return f"-{opt} " in _supported[topic] or f"-{opt}\t" in _supported[topic] or f"-{opt}\n" in _supported[topic]


def ffmpeg_args(inputs: list[dict], out: Path) -> list[str]:
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-y"]
    for inp in inputs:
        h = dict(inp.get("headers") or {})
        ua = h.pop("User-Agent", None) or h.pop("user-agent", None)
        if ua:
            args += ["-user_agent", ua]
        hdr = "".join(f"{k}: {v}\r\n" for k, v in h.items() if k.lower() not in ("accept-encoding",))
        if hdr:
            args += ["-headers", hdr]
        opts = [
            ("live_start_index", "-1", "demuxer=hls"),     # start at the live edge
            ("m3u8_hold_counters", "25", "demuxer=hls"),   # playlist stops growing ~25 reloads -> ended
            ("max_reload", "20", "demuxer=hls"),
            ("rw_timeout", "20000000", "full"),            # 20 s without data -> end this part
            ("reconnect", "1", "protocol=http"),
            ("reconnect_streamed", "1", "protocol=http"),
            ("reconnect_on_network_error", "1", "protocol=http"),
            ("reconnect_delay_max", "10", "protocol=http"),
        ]
        for opt, val, topic in opts:
            if _ffmpeg_supports(opt, topic):
                args += [f"-{opt}", val]
        args += ["-i", inp["url"]]
    for i in range(len(inputs)):
        args += ["-map", f"{i}:v?", "-map", f"{i}:a?"]
    args += ["-c", "copy", "-f", "mpegts", str(out)]
    return args


class HlsCapture:
    """Runs the resolve -> ffmpeg -> re-resolve loop for one Recording."""

    MAX_QUICK_FAILS = 5       # parts that die within 15 s in a row before giving up

    def __init__(self, rec):
        self.rec = rec
        self.parts: list[Path] = []

    def _resolve(self) -> dict:
        r = self.rec
        cfg = r.engine.config
        return resolve(r.live.url or r.channel["url"], str(cfg.settings.get("quality", "best")),
                       cfg.ytdlp_auth_args(r.channel["platform"]))

    def run(self, first: dict) -> int:
        r = self.rec
        res = first
        quick_fails = 0
        code = 0
        n = 0
        while True:
            info = res["info"]
            if not r.meta:
                r.meta = {k: info.get(k) for k in ("id", "title", "uploader", "channel", "webpage_url",
                                                   "description", "timestamp", "live_status")}
            n += 1
            base = f"{r.stamp} - {procs_safe(r.meta.get('title') or r.channel['name'], 90)} [{r.meta.get('id') or 'live'}]"
            out = r.out_dir / (f"{base}.ts" if n == 1 else f"{base} part{n}.ts")
            self.parts.append(out)
            r.files.append(out)
            started = time.time()
            r.proc = procs.spawn(ffmpeg_args(res["inputs"], out))
            r.log.append(f"Direct HLS capture: part {n} -> {out.name}")
            for line in r.proc.stdout:
                line = line.rstrip()
                if line:
                    r.log.append(line)
            code = r.proc.wait()
            if r._stop_requested:
                break
            quick_fails = quick_fails + 1 if time.time() - started < 15 else 0
            if quick_fails >= self.MAX_QUICK_FAILS:
                r.log.append("ffmpeg keeps stopping right away; ending this recording")
                break
            # ffmpeg ended on its own: is the channel still live?
            r.status = "reconnecting"
            time.sleep(3 if quick_fails == 0 else 10)
            if r._stop_requested:
                break
            try:
                res = self._resolve()
            except Exception as e:
                r.log.append(f"Stream ended ({e})")
                break
            r.status = "recording"
            r.log.append("Still live: reconnected, continuing in a new part")
        return 0 if any(p.exists() and p.stat().st_size > 0 for p in self.parts) else (code or 1)


def procs_safe(s: str, n: int) -> str:
    import re
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(s)).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:n].rstrip() or "live"
