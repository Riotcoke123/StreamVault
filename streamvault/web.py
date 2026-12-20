"""Web app (Flask): accounts, dashboard and downloads."""
from __future__ import annotations

import copy
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from datetime import timedelta

from flask import Flask, g, jsonify, redirect, request, send_from_directory, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

from . import procs, security
from .avatars import avatar_dir, save_upload
from .users import UserError, UserStore
from .config import DEFAULT_SETTINGS, LOCKED_EXPORTS, SERVER_ONLY_SETTINGS
from .engine import Engine, safe_name
from .exporters import EXPORTERS
from .exporters.local_archive import build_rows, render_page

STATIC = Path(__file__).parent / "static"
SECRET_KEYS = ("api_key",)
MASK = "••••••••"




def create_app(engine: Engine) -> Flask:
    cfg = engine.config
    app = Flask(__name__, static_folder=None)
    app.config.update(
        MAX_CONTENT_LENGTH=20 * 1024 ** 3,           # 20 GB uploads for importing clips
        SECRET_KEY=cfg.secret_key(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SV_SECURE_COOKIE", "").lower() in ("1", "true", "yes"),
        SESSION_COOKIE_NAME="streamvault",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )
    if os.environ.get("SV_BEHIND_PROXY", "").lower() in ("1", "true", "yes"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    def ok(**kw):
        return jsonify({"ok": True, **kw})

    def err(msg, code=400):
        return jsonify({"ok": False, "error": str(msg)}), code

    users = UserStore(cfg.data_dir / "streamvault.db")
    engine.users = users
    claimed = {"done": False}

    def claim_once() -> None:
        """Anything from before accounts (or with no owner) goes to the first admin, as soon as one exists."""
        if not claimed["done"] and users.has_admin():
            engine.claim_unowned(users.first_admin())
            claimed["done"] = True

    claim_once()

    # ---------- accounts ----------
    PUBLIC = ("/login", "/api/login", "/api/signup", "/favicon.ico", "/robots.txt", "/sitemap.xml",
              "/site.webmanifest", "/apple-touch-icon.png")
    _fails: dict[str, list[float]] = {}
    _fails_lock = threading.Lock()

    shield = security.Shield(users, engine.event)

    def client_ip() -> str:
        return security.client_ip(request)

    def too_many_tries() -> bool:
        now = time.time()
        with _fails_lock:
            tries = [t for t in _fails.get(client_ip(), []) if now - t < 600]
            _fails[client_ip()] = tries
            return len(tries) >= 10

    def failed_try() -> None:
        with _fails_lock:
            _fails.setdefault(client_ip(), []).append(time.time())
        shield.failed_login(client_ip())

    def current_user() -> dict | None:
        u = users.get(session.get("u"))
        if not u or session.get("sv") != u["session_version"]:
            return None
        return u

    def sign_in(u: dict) -> None:
        session.clear()
        session.permanent = True
        session["u"] = u["name"]
        session["sv"] = u["session_version"]

    def act(msg: str, kind: str = "user", user: str | None = None) -> None:
        """Log something a person did, with who and from where."""
        who = user or (g.user["name"] if getattr(g, "user", None) else None)
        engine.event(msg, kind, who, client_ip())

    def is_admin() -> bool:
        return bool(g.user and g.user["admin"])

    def owns(owner) -> bool:
        return is_admin() or (owner or "").lower() == g.user["name"].lower()

    def channel_or_403(key: str):
        """The channel if this user may change it; otherwise an error response."""
        ch = engine.config.get_channel(key)
        if not ch:
            rec = engine.recordings.get(key)
            if rec and key.startswith("oneoff:") and owns(rec.channel.get("owner")):
                return rec.channel, None
            return None, err("no such streamer", 404)
        if not owns(ch.get("owner")):
            return None, err("That streamer belongs to another user", 403)
        return ch, None

    @app.before_request
    def guard():
        g.user = None
        p = request.path
        # the shield runs first, for every request: bans, floods, hacking scanners
        u = current_user() if session.get("u") else None
        blocked = shield.check(client_ip(), request.full_path if request.query_string else p,
                               bool(u and u["admin"]), bool(u))
        if blocked:
            code = blocked[0]
            if p.startswith("/api/"):
                return err({403: "Your IP address is banned. Questions: " + security.CONTACT_EMAIL,
                            429: "Too many requests. Wait a minute and try again.",
                            404: "Not found"}[code], code)
            resp = app.response_class(security.block_page(code), status=code, mimetype="text/html")
            if code == 429:
                resp.headers["Retry-After"] = "60"
            return resp
        if p.startswith(("/img/", "/brand/")) or p in PUBLIC:
            return None
        if not users.has_admin():
            if p.startswith("/api/"):
                return err("StreamVault needs an admin account first", 503)
            return SETUP_PAGE, 503
        claim_once()
        g.user = current_user()
        if not g.user:
            if p.startswith("/api/"):
                return err("Please sign in", 401)
            return redirect("/login")
        # CSRF guard: state-changing API calls must come from the dashboard's own JS
        if request.method not in ("GET", "HEAD", "OPTIONS") and p.startswith("/api/") and \
                request.headers.get("X-StreamVault") != "1":
            return err("Missing X-StreamVault header", 403)
        return None

    @app.after_request
    def no_shared_cache(resp):
        """Everything behind the login is private: Cloudflare and other caches must never keep a copy,
        or they would hand one user's files to everyone."""
        p = request.path
        if not p.startswith(("/img/", "/brand/")) and p not in ("/favicon.ico", "/apple-touch-icon.png"):
            resp.headers["Cache-Control"] = "private, no-store, max-age=0"
            resp.headers["CDN-Cache-Control"] = "no-store"
            resp.headers["Cloudflare-CDN-Cache-Control"] = "no-store"
            resp.headers["Vary"] = "Cookie"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        if not (request.path == "/login" or request.path.startswith("/brand/")
                or request.path in ("/robots.txt", "/sitemap.xml", "/favicon.ico", "/site.webmanifest")):
            resp.headers["X-Robots-Tag"] = "noindex, nofollow"      # private pages never show up on Google
        resp.headers["X-Frame-Options"] = "DENY"                   # no clickjacking in someone else's frame
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        if resp.mimetype == "text/html":
            resp.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob: https:; media-src 'self' blob:; connect-src 'self'; "
                "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
        if request.headers.get("X-Forwarded-Proto") == "https" or request.is_secure:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        resp.headers.pop("Server", None)
        return resp

    @app.get("/login")
    def login_page():
        if not users.has_admin():
            return SETUP_PAGE, 503
        if current_user():
            return redirect("/")
        return send_from_directory(STATIC, "login.html")

    @app.post("/api/login")
    def api_login():
        if request.headers.get("X-StreamVault") != "1":
            return err("Missing X-StreamVault header", 403)
        if too_many_tries():
            return err("Too many tries. Wait 10 minutes and try again.", 429)
        d = request.get_json(force=True)
        name = str(d.get("username", "")).strip()
        u = users.check(name, str(d.get("password", "")))
        if not u:
            failed_try()
            act(f"Failed sign-in for '{name[:40]}'" + ("" if users.get(name) else " (no such account)"), "sign-in", name[:40])
            return err("Wrong username or password", 401)
        sign_in(u)
        act(f"{u['name']} signed in", "sign-in", u["name"])
        return ok(user={"name": u["name"], "admin": u["admin"]})

    @app.post("/api/signup")
    def api_signup():
        if request.headers.get("X-StreamVault") != "1":
            return err("Missing X-StreamVault header", 403)
        if not users.has_admin():
            return err("StreamVault needs an admin account first", 503)
        if not users.allow_signup:
            return err("New sign-ups are turned off. Ask the admin for an account.", 403)
        if too_many_tries():
            return err("Too many tries. Wait 10 minutes and try again.", 429)
        d = request.get_json(force=True)
        try:
            u = users.create(str(d.get("username", "")).strip(), str(d.get("password", "")))
        except UserError as e:
            failed_try()
            return err(e)
        act(f"New account created: {u['name']} (signed up on the website)", "account", u["name"])
        sign_in(u)
        return ok(user={"name": u["name"], "admin": u["admin"]})

    @app.post("/api/logout")
    def api_logout():
        u = current_user()
        if u:
            act(f"{u['name']} signed out", "sign-in", u["name"])
        session.clear()
        return ok()

    @app.get("/logout")
    def logout_page():
        session.clear()
        return redirect("/login")

    @app.post("/api/account/password")
    def change_own_password():
        d = request.get_json(force=True)
        if not users.check(g.user["name"], str(d.get("current", ""))):
            return err("Your current password is wrong", 403)
        try:
            users.set_password(g.user["name"], str(d.get("new", "")))
        except UserError as e:
            return err(e)
        sign_in(users.get(g.user["name"]))         # stay signed in here, sign out everywhere else
        act(f"{g.user['name']} changed their password", "account")
        return ok()

    # ----- your profile photo -----
    def user_photo_key(name: str) -> str:
        return "user_" + name.lower()            # data/avatars/user_<name>.jpg (streamer photos never start with user_)

    def remove_user_photo(name: str) -> None:
        stem = user_photo_key(name)
        for f in avatar_dir(cfg).glob(stem + ".*"):
            f.unlink(missing_ok=True)

    @app.post("/api/account/avatar")
    def upload_own_photo():
        f = request.files.get("file")
        if not f:
            return err("No image")
        try:
            fname = save_upload(cfg, user_photo_key(g.user["name"]), f.filename or "", f.read(5 * 1024 * 1024 + 1))
        except ValueError as e2:
            return err(e2)
        users.set_avatar(g.user["name"], fname)
        act(f"{g.user['name']} changed their profile photo", "account")
        return ok(avatar=fname)

    @app.delete("/api/account/avatar")
    def remove_own_photo():
        remove_user_photo(g.user["name"])
        users.set_avatar(g.user["name"], None)
        act(f"{g.user['name']} removed their profile photo", "account")
        return ok()

    @app.post("/api/users/<name>/avatar")
    def admin_upload_photo(name):
        if (e := admin_only()):
            return e
        u = users.get(name)
        if not u:
            return err("No such user", 404)
        f = request.files.get("file")
        if not f:
            return err("No image")
        try:
            fname = save_upload(cfg, user_photo_key(u["name"]), f.filename or "", f.read(5 * 1024 * 1024 + 1))
        except ValueError as e2:
            return err(e2)
        users.set_avatar(u["name"], fname)
        act(f"{g.user['name']} changed {u['name']}'s profile photo", "account")
        return ok(avatar=fname)

    @app.delete("/api/users/<name>/avatar")
    def admin_remove_photo(name):
        if (e := admin_only()):
            return e
        u = users.get(name)
        if not u:
            return err("No such user", 404)
        remove_user_photo(u["name"])
        users.set_avatar(u["name"], None)
        act(f"{g.user['name']} removed {u['name']}'s profile photo", "account")
        return ok()

    # ----- admin: accounts -----
    def admin_only():
        return None if is_admin() else err("Only admins can do that", 403)

    @app.get("/api/users")
    def list_users():
        if (e := admin_only()):
            return e
        counts: dict[str, int] = {}
        for ch in engine.config.channels:
            k = (ch.get("owner") or "").lower()
            counts[k] = counts.get(k, 0) + 1
        out = [{**u, "streamers": counts.get(u["name"].lower(), 0)} for u in users.public_list()]
        return jsonify({"users": out, "allow_signup": users.allow_signup})

    @app.post("/api/users")
    def create_user():
        if (e := admin_only()):
            return e
        d = request.get_json(force=True)
        try:
            u = users.create(str(d.get("username", "")).strip(), str(d.get("password", "")), bool(d.get("admin")))
        except UserError as e2:
            return err(e2)
        act(f"{g.user['name']} created account {u['name']}" + (" (admin)" if u["admin"] else ""), "account")
        return ok()

    @app.post("/api/users/<name>/password")
    def reset_password(name):
        if (e := admin_only()):
            return e
        try:
            users.set_password(name, str(request.get_json(force=True).get("password", "")))
        except UserError as e2:
            return err(e2)
        act(f"{g.user['name']} reset the password of {name}", "account")
        return ok()

    @app.post("/api/users/<name>/admin")
    def set_admin(name):
        if (e := admin_only()):
            return e
        try:
            mk = bool(request.get_json(force=True).get("admin"))
            users.set_admin(name, mk)
        except UserError as e2:
            return err(e2)
        act(f"{g.user['name']} {'made' if mk else 'removed'} {name} {'an admin' if mk else 'as admin'}", "account")
        return ok()

    @app.delete("/api/users/<name>")
    def delete_user(name):
        if (e := admin_only()):
            return e
        u = users.get(name)
        if not u:
            return err("No such user", 404)
        if u["name"].lower() == g.user["name"].lower():
            return err("You can't delete your own account")
        try:
            users.delete(name)
        except UserError as e2:
            return err(e2)
        remove_user_photo(u["name"])
        # their streamers and archive items go to the admin who deleted the account
        for ch in list(engine.config.channels):
            if (ch.get("owner") or "").lower() == u["name"].lower():
                engine.change_owner(ch["key"], g.user["name"])
        engine.archive.set_owner_where(g.user["name"], lambda it: (it.get("owner") or "").lower() == u["name"].lower())
        act(f"{g.user['name']} deleted account {u['name']} (their streamers and recordings moved to {g.user['name']})", "account")
        return ok()

    @app.post("/api/users/signup")
    def toggle_signup():
        if (e := admin_only()):
            return e
        on = bool(request.get_json(force=True).get("on"))
        users.set_allow_signup(on)
        act(f"{g.user['name']} turned new sign-ups {'on' if on else 'off'}", "account")
        return ok()

    @app.get("/api/activity")
    def activity():
        if (e := admin_only()):
            return e
        a = request.args
        rows = users.activity(limit=int(a.get("limit") or 300), q=a.get("q", "").strip(), kind=a.get("kind", "").strip(),
                              before=float(a["before"]) if a.get("before") else None)
        return jsonify({"rows": rows})

    # ----- admin: security -----
    @app.get("/api/security")
    def security_info():
        if (e := admin_only()):
            return e
        return jsonify({"bans": shield.list_bans(), "your_ip": client_ip(), **shield.stats()})

    @app.post("/api/security/ban")
    def security_ban():
        if (e := admin_only()):
            return e
        d = request.get_json(force=True)
        ip = str(d.get("ip", "")).strip()
        if security.parse_net(ip) and security.parse_net(client_ip()) and \
                security.parse_net(ip).overlaps(security.parse_net(client_ip())):
            return err("That's your own IP address: you'd lock yourself out")
        try:
            hours = float(d.get("hours") or 0) or None
            row = shield.ban(ip, str(d.get("reason") or "banned by an admin").strip() or "banned by an admin",
                             hours, g.user["name"])
        except ValueError as e2:
            return err(e2)
        act(f"{g.user['name']} banned {row['net']} " + (f"for {d.get('hours')} hours" if hours else "permanently")
            + f": {row['reason']}", "security")
        return ok(ban=row)

    @app.delete("/api/security/ban/<int:ban_id>")
    def security_unban(ban_id):
        if (e := admin_only()):
            return e
        row = shield.unban(ban_id)
        if not row:
            return err("No such ban", 404)
        act(f"{g.user['name']} unbanned {row['net']}", "security")
        return ok()

    @app.post("/api/channels/<path:key>/owner")
    def set_owner(key):
        if (e := admin_only()):
            return e
        new = users.get(str(request.get_json(force=True).get("owner", "")))
        if not new:
            return err("No such user")
        try:
            n = engine.change_owner(key, new["name"])
        except KeyError:
            return err("no such streamer", 404)
        return ok(moved=n)

    # ---------- pages / files ----------
    @app.get("/")
    def index():
        return send_from_directory(STATIC, "index.html")

    @app.get("/avatars/<name>")
    def avatar(name):
        return send_from_directory(avatar_dir(cfg), secure_filename(name), max_age=3600)

    @app.get("/img/<name>")
    def img(name):
        if name not in ("kick.png", "youtube.png", "twitch.png", "tiktok.png", "rumble.svg"):
            return err("not found", 404)
        return send_from_directory(STATIC, name, max_age=86400)

    # ----- brand, icons, SEO (public) -----
    BRAND = {"mark.svg", "icon.svg", "favicon.svg", "favicon-32.png", "apple-touch-icon.png", "icon-192.png",
             "icon-512.png", "icon-maskable-512.png", "og-image.png", "sg-500.woff2", "sg-700.woff2"}
    SITE_DESC = ("StreamVault records YouTube, Kick, Twitch, TikTok and Rumble live streams automatically, "
                 "downloads VODs and clips, and keeps everything in a private, searchable archive.")

    @app.get("/brand/<name>")
    def brand(name):
        if name not in BRAND:
            return err("not found", 404)
        return send_from_directory(STATIC / "brand", name, max_age=7 * 86400)

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(STATIC, "favicon.ico", max_age=7 * 86400)

    @app.get("/apple-touch-icon.png")
    def apple_icon():
        return send_from_directory(STATIC / "brand", "apple-touch-icon.png", max_age=7 * 86400)

    def site_url() -> str:
        return (os.environ.get("SV_PUBLIC_URL") or "https://streamvault.iceposeidon.network").rstrip("/")

    @app.get("/robots.txt")
    def robots():
        body = ("User-agent: *\nAllow: /login\nAllow: /brand/\nDisallow: /api/\nDisallow: /files/\n"
                "Disallow: /archive\nDisallow: /avatars/\n"
                f"\nSitemap: {site_url()}/sitemap.xml\n")
        return app.response_class(body, mimetype="text/plain")

    @app.get("/sitemap.xml")
    def sitemap():
        body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                f'  <url><loc>{site_url()}/login</loc><changefreq>monthly</changefreq><priority>1.0</priority></url>\n'
                '</urlset>\n')
        return app.response_class(body, mimetype="application/xml")

    @app.get("/site.webmanifest")
    def manifest():
        return jsonify({
            "name": "StreamVault", "short_name": "StreamVault", "description": SITE_DESC,
            "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#0B0F17", "theme_color": "#0B0F17",
            "icons": [{"src": "/brand/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/brand/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      {"src": "/brand/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                       "purpose": "maskable"},
                      {"src": "/brand/icon.svg", "sizes": "any", "type": "image/svg+xml"}]})

    @app.get("/archive")
    def archive_page():
        """Archive page built for whoever is signed in: only their own items (admins: everyone's)."""
        root = cfg.path_setting("download_dir")
        me = g.user["name"].lower()
        with engine.archive._lock:
            items = [dict(i) for i in engine.archive.items if is_admin() or (i.get("owner") or "").lower() == me]
        page = render_page(build_rows(items, root), base="/files/", keep_hours=engine.keep_hours())
        return app.response_class(page, mimetype="text/html")

    def may_read_file(rel: str) -> bool:
        if Path(rel).name.lower() in ("archive.html", "archive.json") and Path(rel).parent == Path("."):
            return False                  # shared page with everyone's items: use /archive instead
        if is_admin():
            return True
        root = cfg.path_setting("download_dir").resolve()
        try:
            target = (root / rel).resolve()
        except OSError:
            return False
        me = g.user["name"].lower()
        with engine.archive._lock:
            for it in engine.archive.items:
                if (it.get("owner") or "").lower() != me:
                    continue
                for f in (it.get("files") or []):
                    try:
                        if Path(f).resolve() == target:
                            return True
                    except OSError:
                        pass
        for r in list(engine.finished_recordings):
            if (r.get("owner") or "").lower() == me and str(target) in {str(Path(f).resolve()) for f in
                                                                        (r.get("files") or [])}:
                return True
        return False

    @app.get("/files/<path:rel>")
    def files(rel):
        if not may_read_file(rel):
            return err("That file belongs to another user", 403)
        # ?download=1 -> browser saves it to your PC instead of playing it
        as_file = request.args.get("download") == "1"
        return send_from_directory(cfg.path_setting("download_dir"), rel, as_attachment=as_file,
                                   conditional=True, max_age=0)

    @app.get("/api/state")
    def state():
        snap = engine.snapshot(user=g.user["name"], admin=is_admin())
        snap["me"] = {"name": g.user["name"], "admin": is_admin(),
                      "avatar": g.user.get("avatar") or "", "avatar_at": g.user.get("avatar_at") or 0}
        if is_admin():
            people = users.public_list()
            snap["usernames"] = [u["name"] for u in people]
            snap["people"] = {u["name"].lower(): {"avatar": u["avatar"], "avatar_at": u["avatar_at"]}
                              for u in people if u["avatar"]}
        return jsonify(snap)

    # ----- channels -----
    @app.post("/api/channels")
    def add_channel():
        d = request.get_json(force=True)
        added, errors = [], []
        for line in str(d.get("input", "")).splitlines():
            if not line.strip():
                continue
            try:
                ch = engine.add_channel(line, bool(d.get("auto_record", True)),
                                        bool(d.get("auto_vods", False)), owner=g.user["name"])
                added.append(ch)
                act(f"{g.user['name']} added streamer {ch['name']} ({ch['platform']})", "streamer")
            except ValueError as e:
                errors.append(f"{line.strip()}: {e}")
        if not added and errors:
            return err("; ".join(errors))
        return ok(added=added, errors=errors)

    USER_FIELDS = {"auto_record", "auto_vods", "vod_limit", "youtube_tab", "quality"}

    @app.patch("/api/channels/<path:key>")
    def patch_channel(key):
        ch, e = channel_or_403(key)
        if e:
            return e
        d = {k: v for k, v in request.get_json(force=True).items() if k in USER_FIELDS}
        try:
            ch = engine.config.update_channel(key, **d)
        except KeyError:
            return err("no such streamer", 404)
        if d.get("auto_record"):
            engine.check_now(key)
        return ok(channel=ch)

    @app.delete("/api/channels/<path:key>")
    def del_channel(key):
        ch, e = channel_or_403(key)
        if e:
            return e
        engine.remove_channel(key)
        act(f"{g.user['name']} removed streamer {ch.get('name', key)}" + (f" (owner {ch.get('owner')})" if ch.get("owner") and ch.get("owner") != g.user["name"] else ""), "streamer")
        return ok()

    @app.post("/api/channels/<path:key>/check")
    def check(key):
        ch, e = channel_or_403(key)
        if e:
            return e
        engine.check_now(key)
        st = engine.state_of(key)
        if ch and not ch.get("auto_record") and not st["checking"]:
            # manual check for a paused channel: run once and record if live
            st["checking"] = True
            engine._check_pool.submit(_manual_check, engine, ch)
        return ok()

    @app.post("/api/channels/<path:key>/stop")
    def stop(key):
        ch, e = channel_or_403(key)
        if e:
            return e
        if engine.stop_recording(key):
            act(f"{g.user['name']} stopped the recording of {ch.get('name', key)}", "recording")
            return ok()
        return err("not recording", 404)

    @app.post("/api/channels/<path:key>/sync")
    def sync(key):
        ch, e = channel_or_403(key)
        if e:
            return e
        job = engine.sync_vods(key)
        return ok(job=job.to_dict()) if job else err("no such streamer", 404)

    @app.post("/api/channels/<path:key>/avatar")
    def upload_avatar(key):
        ch, e = channel_or_403(key)
        if e:
            return e
        f = request.files.get("file")
        if not f:
            return err("No image")
        try:
            name = save_upload(engine.config, key, f.filename or "", f.read(5 * 1024 * 1024 + 1))
        except ValueError as e2:
            return err(e2)
        engine.config.update_channel(key, avatar=name, avatar_at=time.time(), avatar_custom=True)
        act(f"{g.user['name']} uploaded a profile photo for {ch.get('name', key)}", "streamer")
        return ok(avatar=name)

    @app.post("/api/channels/<path:key>/avatar/refresh")
    def refresh_avatar(key):
        """Go back to / re-fetch the automatic photo from YouTube, Kick or Twitch."""
        ch, e = channel_or_403(key)
        if e:
            return e
        engine.config.update_channel(key, avatar_custom=False)
        engine.avatars.refresh(key)
        return ok()

    # ----- one-off -----
    @app.post("/api/record")
    def record():
        url = str(request.get_json(force=True).get("url", "")).strip()
        if not url.startswith("http"):
            return err("Paste a full live stream URL")
        try:
            rec = engine.record_url(url, owner=g.user["name"])
        except ValueError as e:
            return err(e)
        act(f"{g.user['name']} started recording {url}", "recording")
        return ok(recording=rec.to_dict())

    @app.post("/api/download")
    def download():
        d = request.get_json(force=True)
        urls = [u for u in str(d.get("urls", "")).split() if u.startswith("http")]
        if not urls:
            return err("Paste one or more URLs")
        tags = [t.strip().lstrip("#") for t in str(d.get("tags", "")).replace(",", " ").split() if t.strip()]
        try:
            jobs = engine.download(urls, kind="clip" if d.get("kind") == "clip" else "vod", tags=tags,
                                   note=str(d.get("note", "")), owner=g.user["name"])
        except ValueError as e:
            return err(e)
        return ok(jobs=[j.to_dict() for j in jobs])

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel(job_id):
        job = next((j for j in engine.jobs if j.id == job_id), None)
        if not job:
            return err("no such job", 404)
        if not owns(job.owner):
            return err("That download belongs to another user", 403)
        engine.cancel_job(job_id)
        return ok()

    @app.post("/api/jobs/clear")
    def clear_jobs():
        engine.clear_finished_jobs(owner=None if is_admin() else g.user["name"])
        return ok()

    # ----- archive -----
    def item_or_403(aid: str):
        it = engine.archive.get(aid)
        if not it:
            return None, err("no such item", 404)
        if not owns(it.get("owner")):
            return None, err("That item belongs to another user", 403)
        return it, None

    @app.post("/api/import")
    def import_file():
        f = request.files.get("file")
        if not f or not f.filename:
            return err("No file")
        root = engine.config.path_setting("download_dir")
        dest_dir = root / "imported" / safe_name(request.form.get("channel") or "misc")
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = secure_filename(f.filename) or f"import-{int(time.time())}.mp4"
        dest = dest_dir / f"{datetime.now():%Y-%m-%d} - {name}"
        f.save(dest)
        tags = [t.strip().lstrip("#") for t in (request.form.get("tags") or "").replace(",", " ").split() if t.strip()]
        item = engine.archive_and_export({
            "type": "clip", "platform": request.form.get("platform") or "other",
            "channel": request.form.get("channel") or "", "title": request.form.get("title") or Path(name).stem,
            "source_url": request.form.get("source_url") or "", "upload_date": datetime.now().strftime("%Y%m%d"),
            "duration": procs.probe(dest).get("duration"), "files": [str(dest)],
            "tags": tags, "note": request.form.get("note") or "", "imported": True, "owner": g.user["name"],
        })
        act(f"{g.user['name']} uploaded '{item.get('title')}' to the archive", "archive")
        return ok(item=item)

    @app.patch("/api/archive/<aid>")
    def edit_item(aid):
        it, e = item_or_403(aid)
        if e:
            return e
        d = request.get_json(force=True)
        changes = {}
        if "title" in d:
            changes["title"] = str(d["title"])
        if "note" in d:
            changes["note"] = str(d["note"])
        if "tags" in d:
            tags = d["tags"] if isinstance(d["tags"], list) else str(d["tags"]).replace(",", " ").split()
            changes["tags"] = [t.strip().lstrip("#") for t in tags if t.strip()]
        engine.archive.update(aid, **changes)
        engine.export_again(aid, only="local_archive")
        return ok()

    @app.post("/api/archive/<aid>/export")
    def reexport(aid):
        it, e = item_or_403(aid)
        if e:
            return e
        engine.export_again(aid, only=(request.get_json(silent=True) or {}).get("only"))
        return ok()

    @app.delete("/api/archive/<aid>")
    def del_item(aid):
        it, e = item_or_403(aid)
        if e:
            return e
        engine.remove_archive_item(aid, delete_files=request.args.get("files") == "1")
        act(f"{g.user['name']} removed '{it.get('title')}' from the archive" + (" and deleted its files" if request.args.get("files") == "1" else ""), "archive")
        return ok()

    # ----- settings (admins only: they apply to everyone) -----
    @app.get("/api/settings")
    def get_settings():
        if (e := admin_only()):
            return e
        exp = copy.deepcopy(engine.config.export)
        for sec in exp.values():
            if isinstance(sec, dict):
                for k in SECRET_KEYS:
                    if sec.get(k):
                        sec[k] = MASK
        visible = {k: v for k, v in engine.config.settings.items() if k not in SERVER_ONLY_SETTINGS}
        return jsonify({"settings": visible, "export": exp,
                        "exporters": {n: c.label for n, c in EXPORTERS.items()},
                        "locked": list(LOCKED_EXPORTS),
                        "defaults": DEFAULT_SETTINGS})

    @app.post("/api/settings")
    def save_settings():
        if (e := admin_only()):
            return e
        d = request.get_json(force=True)
        try:
            engine.config.update_settings(d.get("settings") or {})
        except (TypeError, ValueError) as e2:
            return err(e2)
        for name, sec in (d.get("export") or {}).items():
            sec = {k: v for k, v in sec.items() if not (k in SECRET_KEYS and v == MASK)}
            engine.config.update_export(name, sec)
        engine.checker.auth_opts = engine.config.ytdlp_auth_opts()
        engine.checker.impersonate = engine.config.impersonate_map()
        act(f"{g.user['name']} changed settings", "settings")
        return ok(note="Saved. Worker counts and web port apply after a restart.")

    # ----- YouTube sign-in cookies (admin) -----
    def cookies_path() -> Path:
        return cfg.data_dir / "cookies.txt"

    def cookies_info() -> dict:
        p = cookies_path()
        using = str(engine.config.settings.get("cookies_file") or "")
        if not p.exists():
            return {"set": bool(using), "file": using, "ours": False}
        lines = [l for l in p.read_text(encoding="utf-8", errors="replace").splitlines()
                 if l.strip() and not l.startswith("#") or l.startswith("#HttpOnly_")]
        yt = [l for l in lines if "youtube.com" in l.split("\t")[0]]
        exp = [int(f[4]) for f in (l.split("\t") for l in yt) if len(f) >= 7 and f[4].isdigit() and int(f[4]) > 0]
        return {"set": using == str(p), "ours": True, "count": len(lines), "youtube": len(yt),
                "uploaded": p.stat().st_mtime, "expires": min(exp) if exp else None}

    @app.get("/api/settings/cookies")
    def get_cookies():
        if (e := admin_only()):
            return e
        return jsonify(cookies_info())

    @app.post("/api/settings/cookies")
    def upload_cookies():
        if (e := admin_only()):
            return e
        f = request.files.get("file")
        data = f.read(2 * 1024 * 1024 + 1) if f else b""
        if not data or len(data) > 2 * 1024 * 1024:
            return err("Pick a cookies.txt file (under 2 MB)")
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
        rows = [l for l in text.splitlines() if l.strip() and (not l.startswith("#") or l.startswith("#HttpOnly_"))]
        def wanted(line: str) -> bool:      # keep only what YouTube needs; drop every other site's logins
            host = line.split("\t")[0].replace("#HttpOnly_", "").lstrip(".").lower()
            return host == "youtube.com" or host.endswith(".youtube.com") or host == "google.com" \
                or host.endswith(".google.com")
        allrows = [l for l in rows if len(l.split("\t")) >= 7]
        good = [l for l in allrows if wanted(l)]
        if not allrows:
            return err("That isn't a cookies.txt file. Export it with a browser extension such as "
                       "\"Get cookies.txt LOCALLY\" (Netscape format), while signed in to YouTube.")
        if not any("youtube.com" in l.split("\t")[0] for l in good):
            return err("That file has no YouTube cookies. Open youtube.com signed in, then export the cookies again.")
        p = cookies_path()
        p.write_text("# Netscape HTTP Cookie File\n" + "\n".join(good) + "\n", encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:
            pass
        engine.config.update_settings({"cookies_file": str(p), "cookies_from_browser": ""})
        engine.checker.auth_opts = engine.config.ytdlp_auth_opts()
        act(f"{g.user['name']} uploaded YouTube sign-in cookies", "settings")
        return ok(dropped=len(allrows) - len(good), **cookies_info())

    @app.delete("/api/settings/cookies")
    def delete_cookies():
        if (e := admin_only()):
            return e
        cookies_path().unlink(missing_ok=True)
        engine.config.update_settings({"cookies_file": "", "cookies_from_browser": ""})
        engine.checker.auth_opts = engine.config.ytdlp_auth_opts()
        act(f"{g.user['name']} removed the YouTube sign-in cookies", "settings")
        return ok()

    return app


def _manual_check(engine: Engine, ch: dict) -> None:
    st = engine.state_of(ch["key"])
    try:
        res = engine.checker.check(ch)
        st.update(status=res.status, message=res.message, last_check=time.time(), live_title=res.title)
        if res.status == "live":
            engine.start_recording(ch, res)
    finally:
        st["checking"] = False


def serve(engine: Engine, host: str, port: int) -> None:
    app = create_app(engine)
    try:
        from waitress import serve as wserve
        # connection_limit / channel_timeout: slow or idle connections can't tie the server up
        wserve(app, host=host, port=port, threads=12, connection_limit=300, channel_timeout=60,
               cleanup_interval=15, asyncore_use_poll=True, ident="", _quiet=True)
    except ImportError:
        app.run(host=host, port=port, threaded=True, use_reloader=False)


SETUP_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>StreamVault - setup</title><style>body{margin:0;background:#000;color:#f4f4f5;font:15px/1.55 Inter,system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;padding:20px;box-sizing:border-box}
.c{background:#121214;border:1px solid #333338;border-radius:16px;padding:26px;max-width:560px}h1{font-size:20px;margin:0 0 10px}h1 span{color:#53fc18}
p{color:#a1a1aa}code{display:block;background:#0b0b0c;border:1px solid #26262a;border-radius:10px;padding:12px;color:#f4f4f5;font-size:13px;overflow-x:auto;white-space:pre}</style></head>
<body><div class="c"><h1>Stream<span>Vault</span> needs an admin account</h1>
<p>Create the first account on the server. It becomes the admin and gets every streamer and recording that's already here.</p>
<p>Docker:</p><code>cd ~/streamvault
docker compose exec streamvault python streamvault.py add-user YOURNAME --admin</code>
<p>Without Docker:</p><code>python streamvault.py add-user YOURNAME --admin</code>
<p>It asks for a password, then reload this page.</p></div></body></html>"""
