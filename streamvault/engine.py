"""The engine: watches channels, records live streams, runs VOD downloads, archives and exports."""
from __future__ import annotations

import glob
import itertools
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import procs
from .archive import ArchiveStore
from .avatars import AvatarFetcher, avatar_dir
from . import hls
from .config import Config, format_for
from .exporters import EXPORTERS, ExportSkipped
from .platforms import LiveChecker, is_yt_bot_block, LiveResult, kick_clip_slug, parse_channel, platform_of_url, vods_url, rumble_channel_url, rumble_channel_video_urls, rumble_channel_videos, rumble_error, rumble_find_live, rumble_find_video, rumble_stream_hls, rumble_video_meta

log = logging.getLogger("streamvault")

VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".ts", ".flv", ".mov", ".m4v", ".m4a", ".mp3", ".aac",
                  ".opus", ".part", ".ytdl", ".frag")
SKIP_SUFFIXES = (".part", ".ytdl", ".tmp", ".log", ".json", ".frag", ".jpg", ".webp", ".png")


def safe_name(s: str, n: int = 80) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s)).strip(" .")
    return (s or "unknown")[:n]


def live_format(quality: str, from_start: bool) -> str:
    """Live streams are usually muxed HLS; prefer a single muxed format so nothing has to be merged."""
    if quality == "audio":
        return "ba/b"
    if from_start:
        return format_for(quality)
    if quality in ("1080", "720", "480", "360"):
        return f"b[height<={quality}]/bv*[height<={quality}]+ba/b"
    return "b/bv*+ba"


# ---------------------------------------------------------------------------
class Recording:
    def __init__(self, engine: "Engine", channel: dict, live: LiveResult):
        self.engine = engine
        self.channel = channel
        self.live = live
        self.id = uuid.uuid4().hex[:10]
        self.started = time.time()
        self.ended: float | None = None
        self.status = "starting"
        self.stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        self.out_dir = (engine.config.path_setting("download_dir") / channel["platform"]
                        / safe_name(channel["name"].lstrip("@")) / "Live")
        self.log = deque(maxlen=60)
        self.meta: dict = {}
        self.files: list[Path] = []
        self.proc = None
        self._stop_requested = False
        self.for_restart = False        # closed because StreamVault was restarting (code update)
        self.from_start = False
        self.method = "yt-dlp"

    def start(self) -> None:
        s = self.engine.config.settings
        self.out_dir.mkdir(parents=True, exist_ok=True)
        if s.get("direct_hls", True) and self.channel["platform"] in hls.PLATFORMS \
                and s.get("quality") != "audio" and procs.have("ffmpeg"):
            self.method = "direct HLS"
            threading.Thread(target=self._run_hls, name=f"hls-{self.channel['key']}", daemon=True).start()
            return
        self._start_ytdlp()

    def _run_hls(self) -> None:
        cap = hls.HlsCapture(self)
        try:
            first = cap._resolve()
        except Exception as e:
            if self._stop_requested:
                self._complete(1)
                return
            self.log.append(f"Direct HLS couldn't resolve the stream ({e}); recording with yt-dlp instead")
            self.method = "yt-dlp"
            self._start_ytdlp()
            return
        self.status = "recording"
        try:
            code = cap.run(first)
        except Exception as e:
            log.exception("direct HLS capture failed")
            self.log.append(f"direct HLS error: {e}")
            code = 1
        self._complete(code)

    def _start_ytdlp(self) -> None:
        s = self.engine.config.settings
        from_start = bool(s.get("youtube_live_from_start")) and self.channel["platform"] == "youtube"
        resumed = getattr(self.engine, "resuming", lambda *a: False)(self.channel["key"], self.live.video_id)
        if resumed:
            # same stream as before a restart: the earlier part is saved, so carry on from now
            # instead of recording the whole stream from its start again
            from_start = False
            self.log.append("Resumed after a StreamVault restart: recording from now (earlier part already saved)")
        target, extra = self.live.url, []
        name = f"{self.stamp} - %(title).90B [%(id)s].%(ext)s"
        if self.channel["platform"] == "rumble" and self.live.stream_url:
            # Rumble refuses its video-info API to many servers (HTTP 403), so record the stream's
            # direct HLS playlist from the channel page instead - still with yt-dlp.
            target = self.live.stream_url
            extra = ["--extractor-args", "generic:is_live=true"]
            title = safe_name(self.live.title or f"{self.channel['name']} live", 90).replace("%", "%%")
            vid = safe_name(self.live.video_id or "rumble", 30).replace("%", "%%")
            name = f"{self.stamp} - {title} [{vid}].%(ext)s"
            self.method = "yt-dlp (Rumble HLS)"
        args = procs.ytdlp_cmd() + [
            "--no-part", "--hls-use-mpegts", "--no-simulate", "--ignore-config",
            "-f", live_format(s.get("quality", "best"), from_start),
            "--merge-output-format", "mp4",
            "-P", str(self.out_dir),
            "-o", name, *extra,
            "--print", procs.META_PRINT, "--print", procs.FILE_PRINT,
            *self.engine.config.ytdlp_auth_args(self.channel["platform"]),
        ]
        if from_start:
            args.append("--live-from-start")
        self.from_start = from_start
        args.append(target)
        self.proc = procs.spawn(args)
        self.status = "recording"
        threading.Thread(target=self._pump, name=f"rec-{self.channel['key']}", daemon=True).start()

    def _pump(self) -> None:
        for line in self.proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            if line.startswith("[SV-META] "):
                try:
                    self.meta = json.loads(line[10:])
                except ValueError:
                    pass
            elif line.startswith("[SV-FILE] "):
                self.files.append(Path(line[10:]))
            else:
                self.log.append(line)
        self._complete(self.proc.wait())

    def _complete(self, code: int) -> None:
        self.ended = time.time()
        self.status = "finishing"
        try:
            self._finish(code)
        except Exception as e:
            log.exception("finishing recording failed")
            self.log.append(f"post-processing error: {e}")
        self.engine.recording_finished(self)

    def _found_files(self) -> list[Path]:
        pattern = str(self.out_dir / (glob.escape(self.stamp) + " - *"))
        found = [Path(p) for p in glob.glob(pattern)]
        found = [p for p in found if p.is_file() and not procs.is_temp(p)
                 and not p.name.lower().endswith(SKIP_SUFFIXES) and ".remux." not in p.name]
        return sorted(set(found) | {f for f in self.files if f.exists()})

    def _finish(self, code: int) -> None:
        self.engine.mark_last_live(self.channel["key"])
        # leftover fragments go; separate video/audio pieces get merged; everything ends up .mp4
        pattern = str(self.out_dir / (glob.escape(self.stamp) + " - *"))
        raw = [Path(p) for p in glob.glob(pattern) if Path(p).is_file() and ".chat" not in Path(p).name
               and not Path(p).name.lower().endswith((".json", ".log", ".jpg", ".webp", ".png", ".txt"))]
        files = procs.merge_pieces(sorted(set(raw) | {f for f in self.files if f.exists()}))
        files = [procs.to_mp4(f) for f in files if f.exists() and f.stat().st_size > 0]
        files = sorted(set(files), key=lambda f: f.stat().st_mtime)
        self.files = files
        if not files:
            self.status = "failed"
            return
        self.status = "done"
        dur = None
        for f in files:
            d = procs.probe(f).get("duration")
            if d:
                dur = (dur or 0) + d
        m = self.meta
        if self.live.stream_url:        # recorded from a bare HLS playlist: yt-dlp knows no title/page
            m = {**m, "title": self.live.title, "id": self.live.video_id, "webpage_url": self.live.url}
        item = {
            "type": "live",
            "platform": self.channel["platform"],
            "channel": self.channel["name"],
            "channel_key": self.channel["key"],
            "title": m.get("title") or self.live.title or f"{self.channel['name']} live",
            "video_id": m.get("id") or self.live.video_id,
            "source_url": m.get("webpage_url") or self.live.url,
            "upload_date": datetime.fromtimestamp(self.started).strftime("%Y%m%d"),
            "started_at": self.started, "ended_at": self.ended,
            "duration": dur or (self.ended - self.started),
            "description": (m.get("description") or "")[:4000],
            "stopped_by_user": self._stop_requested and not self.for_restart,
            "exit_code": code,
            "files": [str(f) for f in files],
            "from_start": bool(getattr(self, "from_start", False)),
            "stream_start": m.get("release_timestamp") or m.get("timestamp"),
            "owner": self.channel.get("owner"),
            "tags": [], "note": ("Part saved when StreamVault restarted for an update; the recording carried on "
                                 "in a new part." if self.for_restart else ""),
        }
        self.engine.archive_and_export(item)

    def stop(self) -> None:
        self._stop_requested = True
        self.status = "stopping"
        if self.proc:
            threading.Thread(target=procs.stop, args=(self.proc,), daemon=True).start()

    def size(self) -> int:
        try:
            return sum(f.stat().st_size for f in self._found_files())
        except OSError:
            return 0

    def to_dict(self) -> dict:
        return {
            "id": self.id, "channel": self.channel["key"], "name": self.channel["name"],
            "owner": self.channel.get("owner"),
            "platform": self.channel["platform"], "status": self.status,
            "title": self.meta.get("title") or self.live.title, "url": self.live.url,
            "started": self.started, "ended": self.ended,
            "elapsed": (self.ended or time.time()) - self.started,
            "bytes": self.size(), "log": list(self.log)[-8:], "method": self.method,
            "files": [str(f) for f in self.files],
        }


# ---------------------------------------------------------------------------
class VodJob:
    _counter = itertools.count(1)

    def __init__(self, engine: "Engine", url: str, kind: str = "vod", channel: dict | None = None,
                 tags: list[str] | None = None, note: str = "", limit: int | None = None,
                 owner: str | None = None):
        self.engine = engine
        self.id = f"j{next(self._counter)}"
        self.owner = owner or (channel or {}).get("owner")
        self.url = url
        self.kind = kind            # vod | clip | sync
        self.channel = channel
        self.tags = tags or []
        self.note = note
        self.limit = limit
        self.status = "queued"
        self.created = time.time()
        self.started: float | None = None
        self.ended: float | None = None
        self.title = ""
        self.percent = 0.0
        self.speed = ""
        self.eta = ""
        self.done_count = 0
        self.log = deque(maxlen=40)
        self.proc = None
        self._meta: dict = {}
        self._meta_override: dict = {}
        self._cancel = False

    def _platform(self) -> str:
        return self.channel["platform"] if self.channel else platform_of_url(self.url)

    @property
    def label(self) -> str:
        if self.kind == "sync" and self.channel:
            return f"VOD sync: {self.channel['name']} ({self.channel['platform']})"
        return self.title or self.url

    def build_args(self) -> list[str]:
        cfg = self.engine.config
        root = cfg.path_setting("download_dir")
        if self.channel:
            out_dir = root / self.channel["platform"] / safe_name(self.channel["name"].lstrip("@")) / "VODs"
            tmpl = "%(upload_date>%Y-%m-%d|unknown-date)s - %(title).90B [%(id)s].%(ext)s"
        elif kick_clip_slug(self.url):
            # Kick clip links / a channel's clips page: same folder as clip sync
            out_dir = root / "kick" / safe_name(kick_clip_slug(self.url)) / "Clips"
            tmpl = "%(upload_date>%Y-%m-%d|unknown-date)s - %(title).90B [%(id)s].%(ext)s"
        else:
            plat = platform_of_url(self.url)
            out_dir = root / (plat if plat != "other" else "other")
            sub = "Clips" if self.kind == "clip" else "VODs"
            tmpl = (f"%(uploader,channel,uploader_id|unknown).60B/{sub}/"
                    "%(upload_date>%Y-%m-%d|unknown-date)s - %(title).90B [%(id)s].%(ext)s")
        out_dir.mkdir(parents=True, exist_ok=True)
        args = procs.ytdlp_cmd() + [
            "--no-simulate", "--ignore-config", "--progress",
            "--progress-template",
            "download:[SV-PROG] %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
            "-f", format_for(cfg.settings.get("quality", "best")),
            "--merge-output-format", "mp4", "--embed-metadata",
            # prefer MP4-friendly formats at the same resolution, and rewrap anything else as .mp4
            "-S", "res,ext:mp4:m4a", "--remux-video", "mp4",
            "--ignore-errors", "--no-overwrites", "--continue",
            "--download-archive", str(cfg.data_dir / "vod-archive.txt"),
            "-P", str(out_dir), "-o", tmpl,
            "--print", procs.META_PRINT, "--print", procs.FILE_PRINT,
            *cfg.ytdlp_auth_args(self.channel["platform"] if self.channel else platform_of_url(self.url)),
        ]
        if platform_of_url(self.url) == "rumble" and self.kind != "sync":
            # Rumble downloads are for finished videos: a stream that's live right now is recorded
            # by the live monitor (add the channel) or "Record a live URL now" instead
            args += ["--match-filter", "live_status!=is_live & live_status!=is_upcoming"]
        if self.kind == "sync":
            n = self.limit or cfg.settings.get("vod_limit", 5)
            args += ["--playlist-end", str(n),
                     "--match-filter", "live_status!=is_live & live_status!=is_upcoming & live_status!=post_live"]
        args += self._targets()
        return args

    def _targets(self) -> list[str]:
        """What to hand yt-dlp. yt-dlp can't read Rumble channel pages any more, so a Rumble
        channel (Downloads page or VOD sync) is turned into its list of video links here."""
        if platform_of_url(self.url) == "rumble" and rumble_channel_url(self.url):
            limit = (self.limit or self.engine.config.settings.get("vod_limit", 5)) if self.kind == "sync" else None
            try:
                urls = rumble_channel_video_urls(self.url, limit=limit,
                                                 impersonate=self.engine.config.impersonate_for("rumble"))
            except Exception as e:
                self.log.append(f"Couldn't list the Rumble channel's videos: {rumble_error(e)}")
                return [self.url]
            self.log.append(f"Rumble channel: {len(urls)} video(s) found")
            if urls:
                return urls
        return [self.url]

    def run(self) -> None:
        if self._cancel:
            self.status = "cancelled"
            return
        self.status = "running"
        self.started = time.time()
        if platform_of_url(self.url) == "rumble" or (self.channel or {}).get("platform") == "rumble":
            plan = self._rumble_plan()
            if plan is not None:
                self._run_rumble(plan)
                return
        try:
            self.proc = procs.spawn(self.build_args())
        except Exception as e:
            self.status = "failed"
            self.log.append(str(e))
            return
        code, errors = self._pump()
        self.ended = time.time()
        if self._cancel:
            self.status = "cancelled"
        elif code == 0 or self.done_count:
            self.status = "done" if not errors else "done (with errors)"
            self.percent = 100.0
        else:
            already = any("already been recorded in the archive" in l for l in self.log)
            self.status = "done (already archived)" if already else "failed"

    def _pump(self) -> tuple[int, int]:
        """Read yt-dlp's output until it exits: progress, metadata, finished files, errors."""
        errors = 0
        for line in self.proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            if line.startswith("[SV-PROG] "):
                parts = line[10:].split("|")
                try:
                    self.percent = float(parts[0].strip().rstrip("%"))
                except (ValueError, IndexError):
                    pass
                self.speed = parts[1].strip() if len(parts) > 1 else ""
                self.eta = parts[2].strip() if len(parts) > 2 else ""
            elif line.startswith("[SV-META] "):
                try:
                    self._meta = json.loads(line[10:])
                    self.title = self._meta.get("title") or self.title
                    self.percent = 0.0
                except ValueError:
                    pass
            elif line.startswith("[SV-FILE] "):
                self._archive_file(Path(line[10:]))
            else:
                if line.startswith("ERROR"):
                    errors += 1
                self.log.append(line)
        return self.proc.wait(), errors

    # ---------- Rumble ----------
    # Rumble refuses the video-info API yt-dlp uses (HTTP 403) to many servers. Its channel pages
    # still list every video's title, date and direct HLS playlist, so Rumble videos are found there
    # and yt-dlp downloads each playlist, named and archived from that page data.
    def _rumble_plan(self) -> list[dict] | None:
        cfg = self.engine.config
        imp = cfg.impersonate_for("rumble")
        try:
            if rumble_channel_url(self.url):
                limit = (self.limit or cfg.settings.get("vod_limit", 5)) if self.kind == "sync" else None
                vids = rumble_channel_videos(self.url, limit=limit, impersonate=imp)
                self.log.append(f"Rumble channel: {len(vids)} video(s) found")
                return vids
            v = rumble_find_video(self.url, impersonate=imp)
        except Exception as e:
            self.log.append(f"Couldn't read Rumble's page: {rumble_error(e)}; trying yt-dlp directly")
            return None
        if not v:
            self.log.append("Couldn't find this video in its Rumble channel's list; trying yt-dlp directly")
            return None
        if v.get("livestream_status") in (1, 2) or v.get("live_placeholder"):
            self.log.append("This Rumble stream is live or scheduled: add the channel on the dashboard "
                            "(or use Record a live URL now) to record it")
            return []
        return [v]

    def _rumble_done_ids(self) -> set:
        f = self.engine.config.data_dir / "vod-archive.txt"
        try:
            return {l.split()[1] for l in f.read_text(encoding="utf-8").splitlines()
                    if l.startswith("rumble ") and len(l.split()) > 1}
        except OSError:
            return set()

    def _run_rumble(self, videos: list[dict]) -> None:
        cfg = self.engine.config
        root = cfg.path_setting("download_dir")
        done_ids = self._rumble_done_ids()
        skipped = errors = 0
        for v in videos:
            if self._cancel:
                break
            meta = rumble_video_meta(v)
            vid = str(meta["id"] or "").lower()
            hls = rumble_stream_hls(v)
            if vid and vid in done_ids:
                skipped += 1
                continue
            if not hls:
                errors += 1
                self.log.append(f"No playlist listed for {v.get('url')}")
                continue
            chname = (self.channel or {}).get("name") or meta["uploader"] or "unknown"
            out_dir = root / "rumble" / safe_name(chname.lstrip("@")) / ("Clips" if self.kind == "clip" else "VODs")
            out_dir.mkdir(parents=True, exist_ok=True)
            d = meta["upload_date"]
            date = f"{d[:4]}-{d[4:6]}-{d[6:]}" if d and len(d) == 8 else "unknown-date"
            name = (f"{date} - {safe_name(meta['title'] or vid, 90)} [{safe_name(vid or 'rumble', 30)}]"
                    .replace("%", "%%") + ".%(ext)s")
            args = procs.ytdlp_cmd() + [
                "--no-simulate", "--ignore-config", "--progress",
                "--progress-template",
                "download:[SV-PROG] %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
                "-f", format_for(cfg.settings.get("quality", "best")),
                "--merge-output-format", "mp4", "-S", "res,ext:mp4:m4a", "--remux-video", "mp4",
                "--no-overwrites", "--continue", "--extractor-args", "generic:is_live=false",
                "-P", str(out_dir), "-o", name,
                "--print", procs.META_PRINT, "--print", procs.FILE_PRINT,
                *cfg.ytdlp_auth_args("rumble"), hls,
            ]
            self.title = meta["title"]
            self.percent = 0.0
            self._meta_override = meta
            before = self.done_count
            try:
                self.proc = procs.spawn(args)
                code, errs = self._pump()
            except Exception as e:
                code, errs = 1, 1
                self.log.append(str(e))
            self._meta_override = {}
            if self.done_count > before and vid:
                with open(cfg.data_dir / "vod-archive.txt", "a", encoding="utf-8") as fh:
                    fh.write(f"rumble {vid}\n")
                done_ids.add(vid)
            elif code != 0 or errs:
                errors += 1
        self.ended = time.time()
        if self._cancel:
            self.status = "cancelled"
        elif self.done_count:
            self.status = "done" if not errors else "done (with errors)"
            self.percent = 100.0
        elif skipped and not errors:
            self.status = "done (already archived)"
        elif not videos:
            self.status = "done"
        else:
            self.status = "failed"

    def _archive_file(self, path: Path) -> None:
        if procs.is_temp(path) or not path.exists():
            return
        path = procs.to_mp4(path)                    # uploads are MP4 only
        self.done_count += 1
        m = {**self._meta, **{k: v for k, v in self._meta_override.items() if v}}
        plat = self.channel["platform"] if self.channel else platform_of_url(m.get("webpage_url") or self.url)
        item = {
            "type": "clip" if self.kind == "clip" else "vod",
            "platform": plat,
            "channel": (self.channel or {}).get("name") or m.get("uploader") or m.get("channel") or "",
            "channel_key": (self.channel or {}).get("key"),
            "title": m.get("title") or path.stem,
            "video_id": m.get("id"),
            "source_url": m.get("webpage_url") or self.url,
            "site": m.get("extractor_key"),
            "upload_date": m.get("upload_date"),
            "duration": m.get("duration") or procs.probe(path).get("duration"),
            "description": (m.get("description") or "")[:4000],
            "files": [str(path)],
            "tags": list(self.tags), "note": self.note, "owner": self.owner,
        }
        item = self.engine.archive_and_export(item)
        self._meta = {}

    def cancel(self) -> None:
        self._cancel = True
        if self.proc and self.proc.poll() is None:
            threading.Thread(target=procs.stop, args=(self.proc, 10), daemon=True).start()
        elif self.status == "queued":
            self.status = "cancelled"

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "label": self.label, "url": self.url, "owner": self.owner,
            "status": self.status, "percent": round(self.percent, 1), "speed": self.speed,
            "eta": self.eta, "done_count": self.done_count, "created": self.created,
            "started": self.started, "ended": self.ended, "log": list(self.log)[-6:],
        }


# ---------------------------------------------------------------------------
class Engine:
    def __init__(self, config: Config):
        self.config = config
        self.archive = ArchiveStore(config.data_dir / "archive.json")
        self.checker = LiveChecker(config.ytdlp_auth_opts(), config.impersonate_map())
        self.recordings: dict[str, Recording] = {}           # channel key -> active recording
        self.channel_state: dict[str, dict] = {}             # channel key -> status info
        self.jobs: list[VodJob] = []
        self._job_q: "queue.Queue[VodJob]" = queue.Queue()
        self._lock = threading.RLock()
        self._check_pool = ThreadPoolExecutor(max_workers=int(config.settings.get("check_workers", 4)),
                                              thread_name_prefix="check")
        self._export_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="export")
        self._stop = threading.Event()
        self.events = deque(maxlen=100)
        self.finished_recordings: deque = deque(maxlen=30)
        self.avatars = AvatarFetcher(self)
        self._exports_inflight = 0
        self._resume = self._load_resume()                   # streams cut off by the last restart

    # ---------- lifecycle ----------
    def start(self) -> None:
        for _ in range(max(1, int(self.config.settings.get("vod_workers", 2)))):
            threading.Thread(target=self._job_worker, daemon=True, name="vod-worker").start()
        threading.Thread(target=self._monitor_loop, daemon=True, name="monitor").start()
        threading.Thread(target=self._recover_loop, daemon=True, name="recover").start()
        threading.Thread(target=lambda: (self._stop.wait(15), self.resume_pending_exports()), daemon=True,
                         name="resume-exports").start()
        threading.Thread(target=self._status_loop, daemon=True, name="status").start()
        threading.Thread(target=self._cleanup_loop, daemon=True, name="cleanup").start()
        threading.Thread(target=lambda: (self._stop.wait(20), self._fill_avatars()), daemon=True,
                         name="archive-avatars").start()
        self.avatars.start()
        self.event("StreamVault started" + ("" if procs.have("ffmpeg") else
                   " - WARNING: ffmpeg not found; live recording needs ffmpeg"))

    def shutdown(self) -> None:
        """Stop for a restart / code update without losing anything:
        - every active recording is closed cleanly, converted to MP4 and archived (as a part);
        - those streams are remembered, so after the restart they're recorded again right away
          (from now, not from the stream's start);
        - uploads that don't finish are marked pending and run again after the restart."""
        self._stop.set()
        recs = list(self.recordings.values())
        self._save_resume(recs)
        if recs:
            self.event(f"⏸ StreamVault is restarting: saving {len(recs)} recording(s); they carry on "
                       "automatically right after", "recording")
        for rec in recs:
            rec.for_restart = True
            rec.stop()
        for job in self.jobs:
            if job.status in ("queued", "running"):
                job.cancel()
        # wait for recordings to be closed, converted to MP4 and archived (docker allows 180 s)
        deadline = time.time() + float(os.environ.get("SV_STOP_WAIT") or 150)
        while time.time() < deadline and self.recordings:
            time.sleep(0.5)
        self.write_status()

    # ---------- surviving restarts ----------
    def _resume_path(self) -> Path:
        return self.config.data_dir / "resume.json"

    def _load_resume(self) -> dict:
        p = self._resume_path()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        p.unlink(missing_ok=True)
        return {k: v for k, v in data.items() if time.time() - float(v.get("at") or 0) < 6 * 3600}

    def _save_resume(self, recs: list) -> None:
        data = {r.channel["key"]: {"video_id": r.live.video_id or (r.meta or {}).get("id"), "at": time.time()}
                for r in recs if not r.channel["key"].startswith("oneoff:")}
        if data:
            try:
                self._resume_path().write_text(json.dumps(data), encoding="utf-8")
            except OSError as e:
                log.warning("couldn't save resume info: %s", e)

    def resuming(self, key: str, video_id: str | None) -> bool:
        """True (once) if this channel's stream was being recorded when StreamVault last restarted."""
        r = self._resume.get(key)
        if not r or (video_id and r.get("video_id") and r["video_id"] != video_id):
            return False
        self._resume.pop(key, None)
        return True

    def resume_pending_exports(self) -> None:
        """Uploads cut off by a restart run again."""
        n = 0
        for it in self.archive.snapshot():
            if it.get("export_pending") and any(Path(f).exists() for f in it.get("files") or []):
                self._submit_export(it["archive_id"], None)
                n += 1
        if n:
            self.event(f"⟳ Resuming {n} upload(s) that were interrupted by the last restart", "archive")

    def busy_counts(self) -> dict:
        rec = len(self.recordings)
        dl = sum(1 for j in self.jobs if j.status in ("queued", "running"))
        return {"recording": rec, "downloads": dl, "uploads": self._exports_inflight,
                "busy": rec + dl + self._exports_inflight}

    def write_status(self) -> None:
        """data/status.json: what's running right now. update.sh reads it to switch to new code
        only when nothing is recording, downloading or uploading."""
        st = {**self.busy_counts(), "updated": time.time(),
              "streams": [r.channel.get("name") for r in self.recordings.values()]}
        p = self.config.data_dir / "status.json"
        try:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(st), encoding="utf-8")
            os.replace(tmp, p)
        except OSError:
            pass

    def _status_loop(self) -> None:
        while not self._stop.is_set():
            self.write_status()
            self._stop.wait(5)

    def _recover_loop(self) -> None:
        """Rescue cut-off recordings at start, and again a few minutes later for files that were
        still being written right before the restart."""
        for wait in (0, 180, 600):
            if self._stop.wait(wait):
                return
            try:
                self.recover_interrupted()
            except Exception as e:      # noqa: BLE001
                log.warning("recovery failed: %s", e)

    def recover_interrupted(self) -> None:
        """After a crash / server restart, live recordings that were cut off are still raw
        MPEG-TS and not in the archive. Convert them to MP4 and archive them."""
        root = self.config.path_setting("download_dir")
        if not root.exists():
            return
        self.repair_fragment_items()
        known = {str(Path(f)) for it in self.archive.snapshot() for f in it.get("files") or []}
        active = {r.stamp for r in self.recordings.values()}
        for p in sorted(root.glob("*/*/Live/*")):
            try:
                if (not p.is_file() or procs.is_temp(p) or p.name.lower().endswith(SKIP_SUFFIXES) or ".remux." in p.name
                        or ".chat." in p.name or ".chat-raw" in p.name
                        or str(p) in known or p.stat().st_size == 0
                        or any(p.name.startswith(s) for s in active)
                        or time.time() - p.stat().st_mtime < 60):
                    continue
                # only raw (unfinished) recordings; finished MP4s that aren't in the archive were
                # removed from it on purpose
                if "mpegts" not in procs.probe(p).get("format", "") and p.suffix.lower() != ".ts":
                    continue
                final = procs.remux_to_mp4(p)
                if str(final) in known or final.suffix.lower() != ".mp4":
                    continue
                platform, chan = p.parts[-4], p.parts[-3]
                m = re.match(r"(\d{4}-\d{2}-\d{2})_(\d{6}) - (.*?)(?: \[([^\]]+)\])?$", final.stem)
                title = m.group(3) if m else final.stem
                ch = next((c for c in self.config.channels if c["platform"] == platform
                           and safe_name(c["name"].lstrip("@")) == chan), None)
                self.archive_and_export({
                    "type": "live", "platform": platform, "channel": ch["name"] if ch else chan,
                    "channel_key": ch["key"] if ch else None, "title": title,
                    "video_id": m.group(4) if m else None, "source_url": ch["url"] if ch else "",
                    "upload_date": m.group(1).replace("-", "") if m else None,
                    "duration": procs.probe(final).get("duration"), "files": [str(final)],
                    "tags": [], "note": "Recovered after an interrupted recording", "recovered": True,
                })
                known.add(str(final))
                self.event(f"♻ Recovered interrupted recording: {final.name}", "recording")
            except Exception as e:
                log.warning("recovery of %s failed: %s", p, e)

    def repair_fragment_items(self) -> None:
        """Archive items that got a leftover yt-dlp fragment (…f247.mkv-Frag585) instead of the video:
        merge the video/audio pieces still on disk into an MP4, then upload that."""
        for it in self.archive.snapshot():
            bad = it.get("repair_from") or []
            if not bad:
                continue
            pieces: set[Path] = set()
            for b in bad:
                p = Path(b)
                m = procs.PIECE_RE.match(procs.TEMP_RE.sub("", p.name))
                stem = m.group("base") if m else procs.TEMP_RE.sub("", p.name).rsplit(".", 1)[0]
                for q in p.parent.glob(glob.escape(stem) + ".*"):
                    if q.is_file() and ".chat" not in q.name and q.suffix.lower() in procs.MEDIA_EXT | {".mkv"} \
                            or procs.is_temp(q):
                        pieces.add(q)
            files = [procs.to_mp4(f) for f in procs.merge_pieces(sorted(pieces))
                     if f.exists() and f.stat().st_size > 0]
            files = [f for f in files if f.suffix.lower() == ".mp4"]
            self.archive.update(it["archive_id"], repair_from=[],
                                files=sorted(set(it.get("files") or []) | {str(f) for f in files}))
            if files:
                self.event(f"🔧 Repaired '{it.get('title')}': merged it into {files[0].name}, uploading again",
                           "archive", it.get("owner"))
                self.export_again(it["archive_id"])
            else:
                self.event(f"'{it.get('title')}' only had a broken fragment and the video pieces are gone; "
                           f"nothing to upload", "archive", it.get("owner"))

    # ---------- delete old videos ----------
    def keep_hours(self) -> float:
        try:
            return max(0.0, float(self.config.settings.get("keep_videos_hours", 48) or 0))
        except (TypeError, ValueError):
            return 48.0

    def _cleanup_loop(self) -> None:
        self._stop.wait(300)                       # let recovery of interrupted recordings run first
        while not self._stop.is_set():
            try:
                self.cleanup_old_videos()
            except Exception as e:                 # noqa: BLE001
                log.warning("cleanup failed: %s", e)
            self._stop.wait(900)                   # every 15 minutes

    def _in_use(self) -> set[str]:
        """Files that a recording or download is still writing."""
        busy: set[str] = set()
        for r in list(self.recordings.values()):
            for f in getattr(r, "files", []) or []:
                busy.add(str(f))
        return busy

    @staticmethod
    def _age(p: Path, since: float = 0) -> float:
        """Seconds since the file arrived on the server. ctime is when it was written/renamed here,
        so an old timestamp copied from the website can't make a new download look old."""
        st = p.stat()
        return time.time() - max(st.st_mtime, st.st_ctime, since or 0)

    def cleanup_old_videos(self) -> dict:
        """Delete video files older than keep_videos_hours. Archive entries stay (with their
        upload links and info); they just show that the file is gone from the server."""
        hours = self.keep_hours()
        if hours <= 0:
            return {"deleted": 0, "bytes": 0}
        limit = hours * 3600
        busy = self._in_use()
        active_stamps = {r.stamp for r in self.recordings.values()}
        running = any(j.status == "running" for j in self.jobs)
        deleted, freed, touched = 0, 0, False

        def gone(p: Path, since: float = 0) -> bool:
            nonlocal deleted, freed
            try:
                if not p.is_file() or str(p) in busy or any(p.name.startswith(s) for s in active_stamps):
                    return False
                if self._age(p, since) < limit:
                    return False
                size = p.stat().st_size
                p.unlink()
                deleted += 1
                freed += size
                return True
            except OSError as e:
                log.warning("couldn't delete %s: %s", p, e)
                return False

        # 1) videos that are in the archive
        now = time.time()
        for it in self.archive.snapshot():
            files = it.get("files") or []
            vids = [f for f in files if Path(f).suffix.lower() in VIDEO_SUFFIXES]
            if not vids:
                continue
            removed = [f for f in vids if gone(Path(f), it.get("archived_at") or 0) or not Path(f).exists()]
            if removed:
                self.archive.update(it["archive_id"], files=[f for f in files if f not in removed],
                                    deleted_files=(it.get("deleted_files") or []) + removed,
                                    files_deleted_at=now)
                touched = True

        # 2) leftover video files in the download folder that aren't in the archive
        root = self.config.path_setting("download_dir")
        known = {str(Path(f)) for it in self.archive.snapshot() for f in it.get("files") or []}
        if root.exists():
            for p in root.rglob("*"):
                if (p.suffix.lower() not in VIDEO_SUFFIXES and not procs.is_temp(p)) or str(p) in known:
                    continue
                if running and (procs.is_temp(p) or p.suffix.lower() in (".part", ".ytdl", ".frag")):
                    continue                        # a download in progress may still need it
                gone(p)

        if deleted:
            gb = freed / 1024 ** 3
            self.event(f"🧹 Deleted {deleted} video file{'s' if deleted != 1 else ''} older than "
                       f"{hours:g} hours from the server ({gb:.2f} GB freed). Archive entries and upload links stay.",
                       "archive")
        if touched and self.config.export.get("local_archive", {}).get("enabled"):
            try:
                EXPORTERS["local_archive"](self.config.export["local_archive"], self).rebuild()
            except Exception:                      # noqa: BLE001
                pass
        return {"deleted": deleted, "bytes": freed}

    def yt_blocked(self) -> None:
        """Say once an hour, in plain words, that YouTube wants cookies from this server."""
        if time.time() - getattr(self, "_yt_block_said", 0) > 3600:
            self._yt_block_said = time.time()
            from .platforms import YT_BOT_MSG
            self.event("⚠ " + YT_BOT_MSG, "error")

    def event(self, msg: str, kind: str = "system", user: str | None = None, ip: str | None = None) -> None:
        """Something happened. Shown in the admin Activity log (kept in the database)."""
        log.info(msg)
        self.events.appendleft({"t": time.time(), "msg": msg, "kind": kind, "user": user})
        users = getattr(self, "users", None)
        if users is not None:
            users.log(kind, msg, user, ip)

    # ---------- ownership ----------
    def claim_unowned(self, owner: str) -> None:
        """Streamers and archive items from before accounts existed belong to the first admin."""
        n = 0
        for ch in list(self.config.channels):
            if not ch.get("owner"):
                self.config.update_channel(ch["key"], owner=owner)
                n += 1
        n += self.archive.set_owner_where(owner, lambda it: not it.get("owner"))
        if n:
            self.event(f"Gave {n} streamer(s)/archive item(s) from before accounts to {owner}", "account", owner)

    def change_owner(self, key: str, owner: str) -> int:
        """Hand a streamer (and its archive items) to another account."""
        ch = self.config.get_channel(key)
        if not ch:
            raise KeyError(key)
        self.config.update_channel(key, owner=owner)
        rec = self.recordings.get(key)
        if rec:
            rec.channel["owner"] = owner
        n = self.archive.set_owner_where(owner, lambda it: it.get("channel_key") == key)
        self.event(f"{ch['name']} now belongs to {owner} ({n} archive item(s) moved)", "streamer", owner)
        return n

    # ---------- channels ----------
    def add_channel(self, text: str, auto_record: bool = True, auto_vods: bool = False,
                    owner: str | None = None) -> dict:
        ch = parse_channel(text)
        ch.update(auto_record=auto_record, auto_vods=auto_vods, owner=owner)
        ch = self.config.add_channel(ch)
        self.avatars.refresh(ch["key"])
        return ch

    def remove_channel(self, key: str) -> None:
        rec = self.recordings.get(key)
        if rec:
            rec.stop()
        ch = self.config.get_channel(key)
        if ch and ch.get("avatar"):
            (avatar_dir(self.config) / ch["avatar"]).unlink(missing_ok=True)
        self.config.remove_channel(key)
        self.channel_state.pop(key, None)

    def state_of(self, key: str) -> dict:
        return self.channel_state.setdefault(key, {
            "status": "waiting", "last_check": None, "next_check": 0.0, "checking": False,
            "message": None, "failures": 0, "next_vod_sync": 0.0, "live_title": None,
        })

    def check_now(self, key: str) -> None:
        self.state_of(key)["next_check"] = 0.0

    # ---------- monitor ----------
    def _monitor_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            for ch in list(self.config.channels):
                st = self.state_of(ch["key"])
                if ch.get("auto_record") and ch["key"] not in self.recordings \
                        and not st["checking"] and st["next_check"] <= now:
                    st["checking"] = True
                    self._check_pool.submit(self._do_check, ch)
                if ch.get("auto_vods") and st["next_vod_sync"] <= now:
                    st["next_vod_sync"] = now + int(self.config.settings.get("vod_sync_interval", 60)) * 60
                    self.sync_vods(ch["key"], quiet=True)
            self._stop.wait(2)

    def _do_check(self, ch: dict) -> None:
        st = self.state_of(ch["key"])
        interval = int(self.config.settings.get("check_interval", 90))
        try:
            res = self.checker.check(ch)
            if res.status == "error" and is_yt_bot_block(res.message or "") or "Settings → YouTube sign-in" in (res.message or ""):
                self.yt_blocked()
        except Exception as e:
            res = LiveResult("error", message=str(e))
        st.update(last_check=time.time(), checking=False, message=res.message)
        if res.status == "error":
            st["failures"] += 1
            st["status"] = "error"
            st["next_check"] = time.time() + min(interval * (2 ** min(st["failures"], 4)), 1800)
            if st["failures"] in (1, 4):
                self.event(f"⚠ Couldn't check {ch['name']} ({ch['platform']}): {res.message}", "error", ch.get("owner"))
            return
        prev = st.get("seen_status")
        st["failures"] = 0
        st["status"] = res.status
        st["seen_status"] = res.status
        st["live_title"] = res.title
        if res.status == "upcoming":
            st["next_check"] = time.time() + int(self.config.settings.get("upcoming_check_interval", 30))
        else:
            st["next_check"] = time.time() + interval

        # status-change notifications / hooks
        if res.status != prev:
            if res.status == "live":
                self.event(f"🔴 {ch['name']} ({ch['platform']}) is LIVE: {res.title or res.url}", "stream", ch.get("owner"))
                self.run_hook("on_live_command", ch, title=res.title, url=res.url)
            elif res.status == "upcoming" and prev != "live":
                self.event(f"⏰ {ch['name']} ({ch['platform']}) has a stream scheduled: {res.title or ''}", "stream", ch.get("owner"))
            elif res.status == "offline" and prev == "live":
                self.event(f"⚫ {ch['name']} ({ch['platform']}) went offline", "stream", ch.get("owner"))
                self.run_hook("on_offline_command", ch)

        if res.status == "live":
            self.mark_last_live(ch["key"])

        if res.status == "live" and ch.get("auto_record") and ch["key"] not in self.recordings \
                and not self._stop.is_set():
            self.start_recording(ch, res)

    def mark_last_live(self, key: str) -> None:
        """Remember when a saved channel was last seen live (shown in the dashboard)."""
        if self.config.get_channel(key):
            try:
                self.config.update_channel(key, last_live=time.time())
            except KeyError:
                pass

    def run_hook(self, setting: str, ch: dict, title: str | None = None, url: str | None = None,
                 file: str | None = None) -> None:
        """Run a user-defined command (from settings) in the background."""
        cmd = str(self.config.settings.get(setting) or "").strip()
        if not cmd:
            return
        vals = {"channel": ch.get("name", ""), "platform": ch.get("platform", ""),
                "title": title or "", "url": url or ch.get("url", ""), "file": file or ""}
        for k, v in vals.items():
            cmd = cmd.replace("{" + k + "}", str(v).replace('"', "'"))
        env = procs.child_env()
        env.update({f"SV_{k.upper()}": str(v) for k, v in vals.items()})

        def _go():
            import subprocess
            try:
                subprocess.run(cmd, shell=True, env=env, timeout=600,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:
                self.event(f"Hook {setting} failed: {e}", "error")
        threading.Thread(target=_go, daemon=True).start()

    # ---------- recording ----------
    def start_recording(self, ch: dict, res: LiveResult) -> Recording:
        with self._lock:
            if ch["key"] in self.recordings:
                return self.recordings[ch["key"]]
            rec = Recording(self, ch, res)
            self.recordings[ch["key"]] = rec
        self.state_of(ch["key"])["status"] = "recording"
        rec.start()
        self.event(f"● Recording {ch['name']} ({ch['platform']}): {res.title or res.url}", "recording", ch.get("owner"))
        return rec

    def record_url(self, url: str, owner: str | None = None) -> Recording:
        """Record any live URL right now (one-off, not tied to a saved channel)."""
        plat = platform_of_url(url)
        live = LiveResult("live", url=url)
        if plat == "rumble":
            try:
                live = rumble_find_live(url, self.config.impersonate_for("rumble")) or live
            except Exception as e:
                log.info("Rumble stream lookup for %s: %s", url, e)
        fake = {"key": f"oneoff:{uuid.uuid4().hex[:6]}", "platform": plat if plat != "other" else "other",
                "name": "one-off", "url": url}
        try:
            fake = {**parse_channel(url), "key": fake["key"]}
        except ValueError:
            pass
        fake["owner"] = owner
        if plat == "rumble":
            fake["platform"] = "rumble"
        return self.start_recording(fake, live)

    def stop_recording(self, key: str) -> bool:
        rec = self.recordings.get(key)
        if not rec:
            return False
        rec.stop()
        ch = self.config.get_channel(key)
        if ch:  # don't immediately restart a stream the user stopped by hand
            self.config.update_channel(key, auto_record=False)
            self.event(f"Stopped {key} and paused auto-record for it")
        return True

    def recording_finished(self, rec: Recording) -> None:
        with self._lock:
            self.recordings.pop(rec.channel["key"], None)
        st = self.state_of(rec.channel["key"])
        st["status"] = "offline"
        if rec.status == "done":
            st["failures"] = 0
            st["next_check"] = time.time() + 20   # quick re-check: stream may have reconnected
            self.event(f"✔ Saved {rec.channel['name']}: {', '.join(f.name for f in rec.files)}", "recording", rec.channel.get("owner"))
            self.run_hook("on_recording_done_command", rec.channel,
                          title=rec.meta.get("title") or rec.live.title, url=rec.live.url,
                          file=str(rec.files[0]) if rec.files else None)
        else:
            st["failures"] += 1
            st["status"] = "error"
            st["message"] = (list(rec.log)[-1] if rec.log else "recording failed")
            st["next_check"] = time.time() + min(60 * (2 ** min(st["failures"], 4)), 1800)
            self.event(f"✖ Recording failed for {rec.channel['name']}: {st['message']}", "error", rec.channel.get("owner"))
        self.finished_recordings.appendleft(rec.to_dict())

    # ---------- VODs ----------
    def queue_job(self, job: VodJob) -> VodJob:
        with self._lock:
            self.jobs.append(job)
            self.jobs = [j for j in self.jobs if j.status in ("queued", "running")] + \
                        [j for j in self.jobs if j.status not in ("queued", "running")][-60:]
        self._job_q.put(job)
        return job

    def download(self, urls: list[str], kind: str = "vod", tags: list[str] | None = None, note: str = "",
                 owner: str | None = None) -> list[VodJob]:
        jobs = []
        for u in urls:
            u = u.strip()
            if u:
                k = "clip" if kick_clip_slug(u) else kind      # Kick clip links are always clips
                jobs.append(self.queue_job(VodJob(self, u, kind=k, tags=tags, note=note, owner=owner)))
        if jobs:
            self.event(f"Queued {len(jobs)} download(s): {', '.join(urls)[:300]}", "download", owner)
        return jobs

    def sync_vods(self, key: str, quiet: bool = False) -> VodJob | None:
        ch = self.config.get_channel(key)
        if not ch:
            return None
        for j in self.jobs:
            if j.kind == "sync" and j.channel and j.channel["key"] == key and j.status in ("queued", "running"):
                return j
        job = VodJob(self, vods_url(ch), kind="sync", channel=ch, limit=ch.get("vod_limit"))
        if not quiet:
            self.event(f"VOD sync queued for {ch['name']}", "download", ch.get("owner"))
        return self.queue_job(job)

    def cancel_job(self, job_id: str) -> bool:
        for j in self.jobs:
            if j.id == job_id:
                j.cancel()
                return True
        return False

    def clear_finished_jobs(self, owner: str | None = None) -> None:
        """Clear finished jobs; with `owner`, only that user's."""
        with self._lock:
            self.jobs = [j for j in self.jobs if j.status in ("queued", "running")
                         or (owner is not None and (j.owner or "").lower() != owner.lower())]

    def _job_worker(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._job_q.get(timeout=1)
            except queue.Empty:
                continue
            try:
                job.run()
            except Exception as e:
                job.status = "failed"
                job.log.append(str(e))
            if job.status == "failed" and any(is_yt_bot_block(l) for l in job.log[-20:]):
                self.yt_blocked()
            if job.kind != "sync" or job.done_count:
                self.event(f"{'✔' if job.status.startswith('done') else '✖'} {job.label}: {job.status}"
                           + (f" ({job.done_count} new)" if job.kind == "sync" else ""), "download", job.owner)

    # ---------- archive + export ----------
    # ---------- profile photos on archive items ----------
    def _item_channel(self, it: dict) -> dict | None:
        """The channel an archive item came from, as a channel dict (saved streamer or not)."""
        ch = self.config.get_channel(it.get("channel_key")) if it.get("channel_key") else None
        if ch:
            return ch
        plat, name = it.get("platform"), str(it.get("channel") or "").strip()
        if plat not in ("kick", "twitch", "tiktok", "youtube", "rumble") or not name:
            return None
        if plat == "youtube" and not name.startswith("@"):
            return None                       # a display name, not a handle: can't look it up
        try:
            return parse_channel(f"{plat}:{name}")
        except ValueError:
            return None

    def item_avatar(self, it: dict) -> str | None:
        ch = self._item_channel(it)
        if not ch:
            return None
        if ch.get("avatar") and (avatar_dir(self.config) / ch["avatar"]).exists():
            return ch["avatar"]
        return self.avatars.photo_for(ch)

    def _fill_avatars(self, only: str | None = None) -> None:
        """Give archive items their channel's profile photo (runs in the background)."""
        tried: set[str] = set()
        for it in self.archive.snapshot():
            if only and it["archive_id"] != only:
                continue
            if it.get("avatar") and (avatar_dir(self.config) / it["avatar"]).exists():
                continue
            ch = self._item_channel(it)
            if not ch or ch["key"] in tried:
                continue
            tried.add(ch["key"])
            name = self.item_avatar(it)
            if name:
                for other in self.archive.snapshot():     # every item from this channel
                    o = self._item_channel(other)
                    if o and o["key"] == ch["key"] and other.get("avatar") != name:
                        self.archive.update(other["archive_id"], avatar=name)

    def archive_and_export(self, item: dict) -> dict:
        item = self.archive.add(item)
        threading.Thread(target=self._fill_avatars, args=(item["archive_id"],), daemon=True,
                         name="item-avatar").start()
        self._submit_export(item["archive_id"], None)
        return item

    def export_again(self, archive_id: str, only: str | None = None) -> None:
        self._submit_export(archive_id, only)

    def _submit_export(self, archive_id: str, only: str | None) -> None:
        if only is None:
            self.archive.update(archive_id, export_pending=True)   # survives a restart until done
        with self._lock:
            self._exports_inflight += 1

        def run():
            try:
                self._export(archive_id, only)
                if only is None:            # finished (a killed upload never gets here)
                    self.archive.update(archive_id, export_pending=False)
            finally:
                with self._lock:
                    self._exports_inflight -= 1
        try:
            self._export_pool.submit(run)
        except RuntimeError:            # shutting down: stays pending, runs after the restart
            with self._lock:
                self._exports_inflight -= 1

    def _export(self, archive_id: str, only: str | None) -> None:
        item = self.archive.get(archive_id)
        if not item:
            return
        files = [Path(f) for f in item.get("files") or []]
        for name, cls in EXPORTERS.items():
            if only and name != only:
                continue
            opts = self.config.export.get(name) or {}
            exporter = cls(opts, self)
            if not exporter.enabled:
                continue
            try:
                result = exporter.export(item, files)
                self.archive.set_export(archive_id, name, {"ok": True, "at": time.time(), **(result or {})})
            except ExportSkipped as e:
                self.archive.set_export(archive_id, name, {"skipped": str(e), "at": time.time()})
            except Exception as e:
                log.exception("export %s failed", name)
                self.archive.set_export(archive_id, name, {"ok": False, "error": str(e)[:400], "at": time.time()})
                self.event(f"Export to {cls.label} failed for '{item.get('title')}': {e}", "error", item.get("owner"))
        # keep the local page in sync with result badges
        if self.config.export.get("local_archive", {}).get("enabled") and only != "local_archive":
            try:
                EXPORTERS["local_archive"](self.config.export["local_archive"], self).rebuild()
            except Exception:
                pass

    def remove_archive_item(self, archive_id: str, delete_files: bool = False) -> None:
        item = self.archive.get(archive_id)
        if item and delete_files:
            for f in (item.get("files") or []) + (item.get("chat_files") or []):
                Path(f).unlink(missing_ok=True)
        self.archive.remove(archive_id)
        if self.config.export.get("local_archive", {}).get("enabled"):
            EXPORTERS["local_archive"](self.config.export["local_archive"], self).rebuild()

    # ---------- dashboard state ----------
    def snapshot(self, user: str | None = None, admin: bool = True) -> dict:
        """Dashboard state. Non-admins only get what they own."""
        u = (user or "").lower()

        def mine(owner) -> bool:
            return admin or (owner or "").lower() == u

        chans = []
        for ch in self.config.channels:
            if not mine(ch.get("owner")):
                continue
            st = dict(self.state_of(ch["key"]))
            rec = self.recordings.get(ch["key"])
            chans.append({**ch, "state": st, "recording": rec.to_dict() if rec else None})
        oneoffs = [r.to_dict() for k, r in self.recordings.items()
                   if k.startswith("oneoff:") and mine(r.channel.get("owner"))]
        with self.archive._lock:
            arc = [dict(i) for i in self.archive.items if mine(i.get("owner")) and i.get("type") != "chat"]
        return {
            "channels": chans,
            "oneoff_recordings": oneoffs,
            "finished_recordings": [r for r in self.finished_recordings if mine(r.get("owner"))][:10],
            "jobs": [j.to_dict() for j in reversed(self.jobs) if mine(j.owner)],
            "archive": arc[:200],
            "archive_total": len(arc),
            "events": list(self.events)[:40] if admin else [],
            "ffmpeg": procs.have("ffmpeg"),
            "download_dir": str(self.config.path_setting("download_dir")) if admin else "",
            "keep_hours": self.keep_hours(),
        }
