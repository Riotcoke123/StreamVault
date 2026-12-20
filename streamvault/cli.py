"""Command line entry point.

  python streamvault.py                    start the bot + dashboard (http://127.0.0.1:8686)
  python streamvault.py run --no-web       start the bot without the dashboard
  python streamvault.py watch              live-status monitor in the console; auto-records when live
  python streamvault.py enable|disable <key|all>   turn auto-record on/off
  python streamvault.py add <channel>...   add channels (URLs or kick:name / youtube:@name)
  python streamvault.py remove <key>       remove a channel (key as shown by `list`)
  python streamvault.py list               list channels
  python streamvault.py check              check every channel once and print who is live
  python streamvault.py vod <url>...       download VODs/clips now (foreground)
  python streamvault.py sync <key|all>     download newest VODs for channel(s) now (foreground)
  python streamvault.py record <url>       record one live stream now (Ctrl+C to stop)
"""
from __future__ import annotations

import argparse
import os
import logging
import re
import signal
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import __version__, procs
from .config import Config
from .engine import Engine, VodJob
from .platforms import LiveChecker, vods_url

APP_DIR = Path(__file__).resolve().parent.parent


def _ask_password() -> str:
    import getpass
    while True:
        a = getpass.getpass("Password (8+ characters): ")
        if a == getpass.getpass("Same password again: "):
            return a
        print("Those didn't match, try again.")


def _accounts(cfg: Config, args, cmd: str) -> int:
    from .users import UserError, UserStore
    users = UserStore(cfg.data_dir / "streamvault.db")
    try:
        if cmd == "users":
            for u in users.public_list():
                print(f"{u['name']:<24} {'admin' if u['admin'] else 'user'}")
            print(f"sign-ups: {'open' if users.allow_signup else 'closed'}")
            return 0
        if cmd == "add-user":
            first_admin = args.admin and not users.has_admin()
            u = users.create(args.name, _ask_password(), admin=args.admin)
            print(f"Created {'admin' if u['admin'] else 'user'} account '{u['name']}'.")
            if first_admin:
                print("Existing streamers and recordings will belong to this account. Reload the website to sign in.")
            return 0
        users.set_password(args.name, _ask_password())
        print(f"Password changed for '{args.name}'. Their other sign-ins were signed out.")
        return 0
    except UserError as e:
        print(e)
        return 1
    finally:
        users.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="streamvault", description="Auto-record live streams and archive VODs.")
    p.add_argument("--config", default=os.environ.get("SV_CONFIG") or str(APP_DIR / "config.yaml"),
                   help="path to config.yaml (or set SV_CONFIG)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd")

    r = sub.add_parser("run", help="start the bot (default)")
    r.add_argument("--no-web", action="store_true", help="don't start the dashboard")
    r.add_argument("--no-browser", action="store_true", help="don't open the dashboard in a browser")
    r.add_argument("--host")
    r.add_argument("--port", type=int)

    w = sub.add_parser("watch", help="live-status monitor: auto-records the moment a channel goes live")
    w.add_argument("--no-web", action="store_true", help="don't serve the dashboard in the background")
    w.add_argument("--interval", type=int, help="override check interval (seconds)")

    a = sub.add_parser("add", help="add channel(s)")
    a.add_argument("channels", nargs="+")
    a.add_argument("--no-record", action="store_true", help="add with auto-record off")
    a.add_argument("--vods", action="store_true", help="also auto-download VODs")


    rm = sub.add_parser("remove", help="remove a channel")
    rm.add_argument("key")
    en = sub.add_parser("enable", help="turn auto-record on for a channel (or 'all')")
    en.add_argument("key")
    di = sub.add_parser("disable", help="turn auto-record off for a channel (or 'all')")
    di.add_argument("key")
    sub.add_parser("list", help="list channels")
    sub.add_parser("check", help="check all channels once")
    v = sub.add_parser("vod", help="download VODs/clips now")
    v.add_argument("urls", nargs="+")
    v.add_argument("--clip", action="store_true", help="file them as clips")
    v.add_argument("--tags", default="")
    s = sub.add_parser("sync", help="download newest VODs for a channel (or 'all')")
    s.add_argument("key")
    rc = sub.add_parser("record", help="record one live stream now")
    rc.add_argument("url")
    au = sub.add_parser("add-user", help="create a web account (the first admin must be made here)")
    au.add_argument("name")
    au.add_argument("--admin", action="store_true", help="make it an admin account")
    pw = sub.add_parser("set-password", help="set a new password for a web account")
    pw.add_argument("name")
    sub.add_parser("users", help="list web accounts")

    # defaults for when no sub-command is given (plain `python streamvault.py` = run)
    p.set_defaults(no_web=False, no_browser=False, host=None, port=None, interval=None)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    cmd = args.cmd or "run"
    if cmd in ("run", "watch"):
        # safety copy of the archive, accounts and Activity log BEFORE anything loads or migrates them
        from .backup import snapshot
        cp = Path(args.config).expanduser().resolve()
        snapshot(cp, cp.parent / "data")
    cfg = Config(args.config)

    if cmd in ("add-user", "set-password", "users"):
        return _accounts(cfg, args, cmd)
    if cmd == "run":
        return _run(cfg, args)
    if cmd == "watch":
        return _watch(cfg, args)
    if cmd == "add":
        eng = Engine(cfg)
        for c in args.channels:
            try:
                ch = eng.add_channel(c, auto_record=not args.no_record, auto_vods=args.vods)
                print(f"added  {ch['key']:<35} {ch['url']}")
            except ValueError as e:
                print(f"skip   {c}: {e}")
        return 0
    if cmd == "remove":
        if not cfg.get_channel(args.key):
            print(f"No channel '{args.key}'. Use `list` to see keys.")
            return 1
        cfg.remove_channel(args.key)
        print(f"removed {args.key}")
        return 0
    if cmd in ("enable", "disable"):
        keys = [c["key"] for c in cfg.channels] if args.key == "all" else [args.key]
        for k in keys:
            if not cfg.get_channel(k):
                print(f"No channel '{k}'. Use `list` to see keys.")
                return 1
            cfg.update_channel(k, auto_record=(cmd == "enable"))
            print(f"auto-record {'ON ' if cmd == 'enable' else 'OFF'}  {k}")
        return 0
    if cmd == "list":
        if not cfg.channels:
            print("No channels yet. Add one:  python streamvault.py add https://kick.com/name")
        for c in cfg.channels:
            flags = ("REC " if c.get("auto_record") else "    ") + ("VODS" if c.get("auto_vods") else "")
            print(f"{c['key']:<35} {flags:<9} {c['url']}")
        return 0
    if cmd == "check":
        chk = LiveChecker(cfg.ytdlp_auth_opts(), cfg.impersonate_map())
        for c in cfg.channels:
            res = chk.check(c)
            extra = res.title or res.message or ""
            print(f"{c['key']:<35} {res.status.upper():<9} {extra}")
        return 0
    if cmd in ("vod", "sync"):
        eng = Engine(cfg)
        if cmd == "vod":
            tags = [t for t in args.tags.replace(",", " ").split() if t]
            jobs = [VodJob(eng, u, kind="clip" if args.clip else "vod", tags=tags) for u in args.urls]
        else:
            chans = cfg.channels if args.key == "all" else [cfg.get_channel(args.key)]
            if not all(chans):
                print(f"No channel '{args.key}'.")
                return 1
            jobs = [VodJob(eng, vods_url(c), kind="sync", channel=c, limit=c.get("vod_limit")) for c in chans]
        for j in jobs:
            print(f"→ {j.label}")
            _run_job_foreground(j)
        eng._export_pool.shutdown(wait=True)
        return 0
    if cmd == "record":
        return _record_foreground(cfg, args.url)
    return 0


def _run(cfg: Config, args) -> int:
    print(f"StreamVault {__version__}")
    if not procs.have("ffmpeg"):
        print("WARNING: ffmpeg not found on PATH - live recording and MP4 conversion need it.")
    eng = Engine(cfg)
    eng.start()
    stop = threading.Event()

    def _sig(*_):
        stop.set()
    signal.signal(signal.SIGINT, _sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _sig)

    if not args.no_web:
        from .web import serve
        host = args.host or cfg.settings.get("web_host", "127.0.0.1")
        port = args.port or int(cfg.settings.get("web_port", 8686))
        warn_if_public(host)
        threading.Thread(target=serve, args=(eng, host, port), daemon=True).start()
        url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}"
        print(f"Dashboard: {url}")
        if not args.no_browser:
            threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print(f"Watching {len(cfg.channels)} channel(s). Downloads go to {cfg.path_setting('download_dir')}")
    print("Press Ctrl+C to stop (active recordings are closed cleanly).")
    try:
        while not stop.is_set():
            stop.wait(1)
    finally:
        print("\nStopping… saving active recordings (they carry on right after a restart)")
        eng.shutdown()
        # don't hold the restart for uploads: unfinished ones are marked pending and run again on start
        eng._export_pool.shutdown(wait=False, cancel_futures=True)
    return 0


def warn_if_public(host: str) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("=" * 66)
        print("  NOTE: there is no password. Anyone who can reach this machine on")
        print(f"  {host} can open the dashboard and control StreamVault.")
        print("  Keep it on 127.0.0.1, or behind a VPN / firewall / reverse-proxy login.")
        print("=" * 66)

def _fmt_age(t):
    if not t:
        return "-"
    s = int(time.time() - t)
    return f"{s}s ago" if s < 60 else f"{s // 60}m ago"


def _board(eng: Engine) -> list[str]:
    lines = []
    for ch in eng.config.channels:
        st = eng.state_of(ch["key"])
        rec = eng.recordings.get(ch["key"])
        if rec:
            el = int(time.time() - rec.started)
            status = f"● REC {el // 3600}:{el % 3600 // 60:02d}:{el % 60:02d}  {rec.size() / 1e6:,.0f} MB"
            detail = rec.meta.get("title") or rec.live.title or ""
        else:
            status = ("checking…" if st["checking"] and not st["last_check"] else st["status"]).upper()
            if not ch.get("auto_record"):
                status += " (paused)"
            detail = st.get("live_title") or (st.get("message") if st["status"] == "error" else "") or ""
        lines.append(f"  {ch['platform']:<8} {ch['name'][:24]:<24} {status:<26} {str(detail)[:60]}")
    return lines


def _watch(cfg: Config, args) -> int:
    """Live-status monitor. Checks every channel on a loop; the moment one goes live,
    recording starts automatically. Leave it running (or set it to start with Windows)."""
    if args.interval:
        cfg.settings["check_interval"] = max(15, args.interval)   # session-only override
    if not cfg.channels:
        print("No channels to watch yet. Add some first, e.g.\n"
              "  python streamvault.py add https://kick.com/name https://www.youtube.com/@name\n"
              "or open the dashboard (start.bat) and add them on the Live tab.")
        return 3
    paused = [c["key"] for c in cfg.channels if not c.get("auto_record")]
    print(f"StreamVault {__version__} - live monitor")
    print(f"Watching {len(cfg.channels)} channel(s), checking every {cfg.settings['check_interval']}s "
          f"(scheduled streams every {cfg.settings.get('upcoming_check_interval', 30)}s).")
    if paused:
        print(f"Auto-record is OFF for: {', '.join(paused)}  (turn on: python streamvault.py enable <key>)")
    if not procs.have("ffmpeg"):
        print("WARNING: ffmpeg not found on PATH - recordings will fail until it's installed.")
    eng = Engine(cfg)
    eng.start()
    if not args.no_web:
        from .web import serve
        host, port = cfg.settings.get("web_host", "127.0.0.1"), int(cfg.settings.get("web_port", 8686))
        warn_if_public(host)
        threading.Thread(target=serve, args=(eng, host, port), daemon=True).start()
        print(f"Dashboard also running at http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}")
    print("Ctrl+C to stop (any recording in progress is saved properly).\n")

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: stop.set())

    seen_events = set()
    last_board, last_print = None, 0.0
    try:
        while not stop.is_set():
            for e in reversed(list(eng.events)[:20]):
                k = (e["t"], e["msg"])
                if k not in seen_events:
                    seen_events.add(k)
                    print(f"[{time.strftime('%H:%M:%S', time.localtime(e['t']))}] {e['msg']}")
            board = _board(eng)
            # reprint the board when anything other than the REC counter changes, or every 5 min
            sig = [re.sub(r"REC [\d:]+\s+[\d,]+ MB", "REC", l) for l in board]
            if sig != last_board or time.time() - last_print > 300:
                print(f"--- status @ {time.strftime('%H:%M:%S')} " + "-" * 50)
                print("\n".join(board))
                print("-" * 70)
                last_board, last_print = sig, time.time()
            stop.wait(2)
    finally:
        print("\nStopping… saving any recordings in progress")
        eng.shutdown()
        eng._export_pool.shutdown(wait=True)
    return 0


def _run_job_foreground(job: VodJob) -> None:
    t = threading.Thread(target=job.run, daemon=True)
    t.start()
    last = ""
    try:
        while t.is_alive():
            line = f"   {job.title[:60]:<60} {job.percent:5.1f}%  {job.speed:>12}  ETA {job.eta}"
            if line != last:
                sys.stdout.write("\r" + line)
                sys.stdout.flush()
                last = line
            time.sleep(0.5)
    except KeyboardInterrupt:
        job.cancel()
        t.join()
    print(f"\r   {job.status}" + (f" - {job.done_count} file(s) saved" if job.done_count else "") + " " * 60)
    if job.status == "failed":
        print("\n".join("   " + l for l in list(job.log)[-5:]))


def _record_foreground(cfg: Config, url: str) -> int:
    eng = Engine(cfg)
    try:
        rec = eng.record_url(url)
    except ValueError as e:
        print(e)
        return 1
    print(f"Recording {url}\nSaving to {rec.out_dir}\nPress Ctrl+C to stop.")
    try:
        while rec.status in ("starting", "recording"):
            sys.stdout.write(f"\r   {rec.status}  {time.time() - rec.started:7.0f}s  {rec.size() / 1e6:9.1f} MB ")
            sys.stdout.flush()
            time.sleep(1)
    except KeyboardInterrupt:
        rec.stop()
    while rec.status not in ("done", "failed"):
        time.sleep(0.5)
    eng._export_pool.shutdown(wait=True)
    print(f"\n{rec.status}: " + (", ".join(str(f) for f in rec.files) or "\n".join(list(rec.log)[-5:])))
    return 0 if rec.status == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
