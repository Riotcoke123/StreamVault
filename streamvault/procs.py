"""Cross-platform helpers for running yt-dlp / ffmpeg as child processes."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

IS_WIN = os.name == "nt"

META_FIELDS = ("id,title,uploader,channel,uploader_id,channel_id,upload_date,timestamp,duration,"
               "webpage_url,extractor_key,description,live_status")
META_PRINT = "video:[SV-META] %(.{" + META_FIELDS + "})j"
FILE_PRINT = "after_move:[SV-FILE] %(filepath)s"


def ytdlp_cmd() -> list[str]:
    return [sys.executable, "-m", "yt_dlp", "--no-colors", "--newline"]


def child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def spawn(args: list[str], cwd: Path | None = None) -> subprocess.Popen:
    kw = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
              cwd=str(cwd) if cwd else None, env=child_env(), bufsize=1,
              text=True, encoding="utf-8", errors="replace")
    if IS_WIN:
        # Share our console (no CREATE_NO_WINDOW) so CTRL_BREAK can reach yt-dlp/ffmpeg for a clean stop.
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(args, **kw)


def stop(proc: subprocess.Popen, grace: float = 30.0) -> None:
    """Ask the process tree to stop cleanly (so ffmpeg closes the file), then force it."""
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(proc.pid, signal.SIGINT)
    except Exception:
        pass
    deadline = time.time() + grace
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.25)
    kill(proc)


def kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


def probe(path: Path) -> dict:
    if not have("ffprobe"):
        return {}
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW if IS_WIN else 0)
        fmt = json.loads(out.stdout or "{}").get("format") or {}
        dur = fmt.get("duration")
        return {"format": fmt.get("format_name", ""), "duration": float(dur) if dur else None}
    except Exception:
        return {}


def remux_to_mp4(path: Path) -> Path:
    """Losslessly rewrap an MPEG-TS recording (what you get from a live grab) as a real MP4.
    Returns the final path (unchanged if nothing needed doing or ffmpeg is missing)."""
    if not have("ffmpeg") or not path.exists() or path.stat().st_size == 0:
        return path
    info = probe(path)
    if "mpegts" not in info.get("format", "") and path.suffix.lower() != ".ts":
        return path
    final = path.with_suffix(".mp4")
    tmp = path.with_name(path.stem + ".remux.mp4")
    res = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-fflags", "+genpts+discardcorrupt",
         "-i", str(path), "-map", "0:v?", "-map", "0:a?", "-c", "copy", "-movflags", "+faststart", str(tmp)],
        capture_output=True, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if IS_WIN else 0)
    if res.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
        if final.exists() and final != path:
            final = final.with_name(final.stem + f"-{int(time.time())}.mp4")
        path.unlink(missing_ok=True)
        os.replace(tmp, final)
        return final
    tmp.unlink(missing_ok=True)
    return path  # keep the .ts/.mp4-named TS; it still plays in VLC/mpv


# ---------------------------------------------------------------------------
# Only finished MP4s get archived and uploaded. These helpers clean up what yt-dlp leaves behind.
TEMP_RE = re.compile(r"(?i)(-frag\d+|\.part(-frag\d+)?|\.ytdl|\.frag|\.temp|\.tmp|\.remux\.mp4)$")
PIECE_RE = re.compile(r"^(?P<base>.+)\.f[0-9A-Za-z_-]+\.(?P<ext>mp4|m4a|webm|mkv|ts|mp3|aac|opus)$", re.I)
MEDIA_EXT = {".mp4", ".mkv", ".webm", ".ts", ".flv", ".mov", ".m4v", ".m4a", ".mp3", ".aac", ".opus"}


def is_temp(p) -> bool:
    """yt-dlp/ffmpeg work files: fragments (…-Frag585), .part, .ytdl, half-made remuxes."""
    return bool(TEMP_RE.search(Path(p).name))


def _ffmpeg(args: list[str]) -> bool:
    res = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], capture_output=True,
                         text=True, creationflags=subprocess.CREATE_NO_WINDOW if IS_WIN else 0)
    return res.returncode == 0


def _free_name(p: Path) -> Path:
    return p if not p.exists() else p.with_name(p.stem + f"-{int(time.time())}" + p.suffix)


def merge_pieces(files: list[Path]) -> list[Path]:
    """yt-dlp downloads video and audio separately (name.f247.webm + name.f251.webm) and merges
    them at the end. If a recording was stopped before that, merge them here into name.mp4.
    Leftover fragments are deleted. Returns the cleaned-up file list."""
    out, groups = [], {}
    for f in files:
        f = Path(f)
        if is_temp(f):
            f.unlink(missing_ok=True)
            continue
        m = PIECE_RE.match(f.name)
        if m:
            groups.setdefault(f.with_name(m.group("base")), []).append(f)
        else:
            out.append(f)
    for base, pieces in groups.items():
        pieces = [p for p in pieces if p.exists() and p.stat().st_size > 0]
        merged_exists = any(o.with_suffix("") == base or o.stem == base.name for o in out)
        if merged_exists or not pieces:
            for p in pieces:
                p.unlink(missing_ok=True)          # already merged by yt-dlp
            continue
        if not have("ffmpeg"):
            out.extend(pieces)
            continue
        dest = _free_name(base.with_name(base.name + ".mp4"))
        tmp = dest.with_name(dest.stem + ".remux.mp4")
        inputs = [a for p in pieces for a in ("-i", str(p))]
        maps = [a for i in range(len(pieces)) for a in ("-map", str(i))]
        ok = (_ffmpeg([*inputs, *maps, "-c", "copy", "-movflags", "+faststart", str(tmp)])
              or _ffmpeg([*inputs, *maps, "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                          "-movflags", "+faststart", str(tmp)]))
        if ok and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, dest)
            for p in pieces:
                p.unlink(missing_ok=True)
            out.append(dest)
        else:
            tmp.unlink(missing_ok=True)
            out.extend(pieces)
    return out


def to_mp4(path: Path) -> Path:
    """Make sure a finished video is a real .mp4 (lossless rewrap; audio re-encoded to AAC only if
    MP4 can't hold it). Returns the new path, or the old one if it couldn't be converted."""
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0 or path.suffix.lower() not in MEDIA_EXT:
        return path
    fmt = probe(path).get("format", "")
    if path.suffix.lower() == ".mp4" and "mp4" in fmt and "mpegts" not in fmt:
        return path
    if "mpegts" in fmt or path.suffix.lower() == ".ts":
        path = remux_to_mp4(path)
        if path.suffix.lower() == ".mp4" and "mpegts" not in probe(path).get("format", ""):
            return path
    if not have("ffmpeg"):
        return path
    dest = _free_name(path.with_suffix(".mp4")) if path.suffix.lower() != ".mp4" else path
    tmp = dest.with_name(dest.stem + ".remux.mp4")
    base = ["-i", str(path), "-map", "0:v?", "-map", "0:a?"]
    ok = (_ffmpeg([*base, "-c", "copy", "-movflags", "+faststart", str(tmp)])
          or _ffmpeg([*base, "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(tmp)]))
    if ok and tmp.exists() and tmp.stat().st_size > 0:
        if dest != path:
            path.unlink(missing_ok=True)
        os.replace(tmp, dest)
        return dest
    tmp.unlink(missing_ok=True)
    return path
