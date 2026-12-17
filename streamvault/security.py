"""StreamVault's shield: IP bans, flood protection, scanner blocking and login brute-force bans.

What it does on every request (before anything else runs):
  * Banned IPs (or banned ranges like 1.2.3.0/24) get a "you're banned" page and nothing else.
  * Floods: more than RATE_PER_MIN requests a minute from one IP gets "slow down" (429);
    doing that 3 times in 10 minutes bans the IP for an hour.
  * Hacking scanners: asking for things like /wp-admin, /.env, /.git, phpMyAdmin or *.php
    (none of which exist here) gets a 404; twice in an hour bans the IP for 7 days.
  * Password guessing: 25 failed sign-ins in an hour bans the IP for a day.

Never banned automatically: signed-in admins (and the IPs they use), private/local addresses,
Cloudflare's own servers, and anything in SV_IP_ALLOW (comma-separated IPs or ranges).
Admins manage bans on the Security page. Everything is written to the Activity log ("security").

Real attacks (big DDoS) have to be stopped before they reach the server: that's Cloudflare's job,
plus the nginx limits in deploy/. This shield handles the small stuff that gets through.
"""
from __future__ import annotations

import ipaddress
import os
import re
import threading
import time
from collections import deque

CONTACT_EMAIL = "riotcokemedia@iceposeidon.network"

# https://www.cloudflare.com/ips/  (Dec 2026)
CLOUDFLARE = [
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
]
_CF_NETS = [ipaddress.ip_network(n) for n in CLOUDFLARE]


def _int_env(k: str, d: int) -> int:
    try:
        return max(1, int(os.environ.get(k) or d))
    except ValueError:
        return d


RATE_PER_MIN = _int_env("SV_RATE_LIMIT", 600)      # requests per minute per IP before "slow down"
FLOOD_STRIKES, FLOOD_WINDOW, FLOOD_BAN_H = 3, 600, 1
PROBE_STRIKES, PROBE_WINDOW, PROBE_BAN_H = 2, 3600, 24 * 7
LOGIN_FAILS, LOGIN_WINDOW, LOGIN_BAN_H = 25, 3600, 24

PROBE_RE = re.compile(
    r"(?i)(^/(wp-|wordpress|xmlrpc|phpmyadmin|pma|myadmin|adminer|cgi-bin|boaform|hnap1|actuator|"
    r"vendor/phpunit|owa/|autodiscover|solr/|druid/|console/|manager/html|geoserver|\.well-known/security\.txt\.php)"
    r"|\.(php\d?|aspx?|jsp|cgi|env|ini|bak|sql|sh|git|svn|ds_store|htaccess|htpasswd)(/|$|\?)"
    r"|/\.(env|git|svn|aws|ssh|docker|vscode|idea)(/|$)|\.\./|%2e%2e|/etc/passwd|/proc/self|win\.ini)")


def parse_net(s: str):
    """'1.2.3.4' or '1.2.3.0/24' -> ip_network, or None."""
    try:
        return ipaddress.ip_network(str(s).strip(), strict=False)
    except ValueError:
        return None


def is_private(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_unspecified


def is_cloudflare(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in _CF_NETS)


def _ip(v: str | None) -> str | None:
    v = (v or "").strip()
    return v if v and "/" not in v and parse_net(v) else None


def client_ip(req) -> str:
    """The visitor's real IP, in a way that can't be faked:
    * Proxy headers are only read when the request came from our own nginx (a private/local address).
      Someone connecting straight to the port gets their real address, whatever headers they send.
    * nginx's X-Real-IP is the address that connected to nginx. If that's a Cloudflare server, the
      visitor is in Cloudflare's CF-Connecting-IP. If it isn't Cloudflare, it IS the visitor (and a
      CF-Connecting-IP they typed themselves is ignored)."""
    remote = req.remote_addr or "?"
    if not is_private(remote):
        return remote
    real = _ip(req.headers.get("X-Real-IP"))
    cf = _ip(req.headers.get("CF-Connecting-IP"))
    if real and not is_private(real):
        return cf if (cf and is_cloudflare(real)) else real
    if cf:
        return cf
    xff = _ip((req.headers.get("X-Forwarded-For") or "").split(",")[0])
    return xff or real or remote


class Shield:
    def __init__(self, users, log_event):
        self.users = users                 # UserStore: bans live in the same database
        self.log = log_event               # (msg, kind, user, ip)
        self._lock = threading.Lock()
        self._hits: dict[str, deque] = {}
        self._strikes: dict[str, list[tuple[str, float]]] = {}
        self._safe: dict[str, float] = {}  # IPs admins used recently
        self._bans: list[tuple] = []
        self._bans_at = 0.0
        self.blocked = 0
        allow = [parse_net(x) for x in (os.environ.get("SV_IP_ALLOW") or "").replace(";", ",").split(",") if x.strip()]
        self._allow = [n for n in allow if n]
        with users._lock:
            users._db.executescript("""
                CREATE TABLE IF NOT EXISTS bans (
                    id      INTEGER PRIMARY KEY AUTOINCREMENT,
                    net     TEXT NOT NULL UNIQUE,
                    reason  TEXT,
                    created REAL NOT NULL,
                    expires REAL,
                    by      TEXT,
                    hits    INTEGER NOT NULL DEFAULT 0
                );
            """)
        self._reload()

    # ---------- bans ----------
    def _reload(self) -> None:
        now = time.time()
        with self.users._lock:
            self.users._db.execute("DELETE FROM bans WHERE expires IS NOT NULL AND expires < ?", (now,))
            rows = self.users._db.execute("SELECT * FROM bans").fetchall()
        self._bans = [(parse_net(r["net"]), dict(r)) for r in rows if parse_net(r["net"])]
        self._bans_at = now

    def banned(self, ip: str) -> dict | None:
        if time.time() - self._bans_at > 30:
            self._reload()
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return None
        now = time.time()
        for net, row in self._bans:
            if a.version == net.version and a in net and (not row["expires"] or row["expires"] > now):
                return row
        return None

    def list_bans(self) -> list[dict]:
        self._reload()
        return sorted((r for _, r in self._bans), key=lambda r: -r["created"])

    def protected(self, ip_or_net: str) -> str | None:
        """Why this address must never be banned (or None)."""
        net = parse_net(ip_or_net)
        if not net:
            return "That isn't an IP address or range"
        if (net.version == 4 and net.prefixlen < 16) or (net.version == 6 and net.prefixlen < 32):
            return "That range is too big (the most is /16 for IPv4 or /32 for IPv6)"
        a = net.network_address
        if a.is_private or a.is_loopback or a.is_link_local:
            return "That's a private/local address (your own server or network)"
        if any(net.overlaps(n) for n in _CF_NETS):
            return "That's Cloudflare's own server range: banning it would block everyone"
        if any(net.overlaps(n) for n in self._allow):
            return "That address is on the SV_IP_ALLOW list"
        return None

    def ban(self, ip_or_net: str, reason: str, hours: float | None, by: str | None) -> dict:
        net = parse_net(ip_or_net)
        why = self.protected(ip_or_net)
        if why:
            raise ValueError(why)
        now = time.time()
        exp = now + hours * 3600 if hours else None
        with self.users._lock:
            self.users._db.execute(
                "INSERT INTO bans(net, reason, created, expires, by) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(net) DO UPDATE SET reason = excluded.reason, created = excluded.created, "
                "expires = excluded.expires, by = excluded.by", (str(net), reason[:300], now, exp, by))
        self._reload()
        return next(r for n, r in self._bans if n == net)

    def unban(self, ban_id: int) -> dict | None:
        with self.users._lock:
            row = self.users._db.execute("SELECT * FROM bans WHERE id = ?", (int(ban_id),)).fetchone()
            self.users._db.execute("DELETE FROM bans WHERE id = ?", (int(ban_id),))
        self._reload()
        return dict(row) if row else None

    def _count_hit(self, row: dict) -> None:
        try:
            with self.users._lock:
                self.users._db.execute("UPDATE bans SET hits = hits + 1 WHERE id = ?", (row["id"],))
        except Exception:                       # noqa: BLE001
            pass

    # ---------- automatic ----------
    def mark_safe(self, ip: str) -> None:
        self._safe[ip] = time.time()

    def _auto_ok(self, ip: str) -> bool:
        if is_private(ip) or is_cloudflare(ip) or self._safe.get(ip, 0) > time.time() - 30 * 86400:
            return False
        a = parse_net(ip)
        return bool(a) and not any(a.overlaps(n) for n in self._allow)

    def _strike(self, ip: str, kind: str, limit: int, window: float, ban_h: float, reason: str) -> None:
        if not self._auto_ok(ip):
            return
        now = time.time()
        with self._lock:
            s = [(k, t) for k, t in self._strikes.get(ip, []) if now - t < 86400]
            s.append((kind, now))
            self._strikes[ip] = s
            n = sum(1 for k, t in s if k == kind and now - t < window)
        if n >= limit and not self.banned(ip):
            try:
                self.ban(ip, reason, ban_h, "auto")
            except ValueError:
                return
            dur = f"{int(ban_h)} hour{'s' if ban_h != 1 else ''}" if ban_h < 48 else f"{int(ban_h // 24)} days"
            self.log(f"Auto-banned {ip} for {dur}: {reason}", "security", None, ip)

    def failed_login(self, ip: str) -> None:
        self._strike(ip, "login", LOGIN_FAILS, LOGIN_WINDOW, LOGIN_BAN_H,
                     f"{LOGIN_FAILS}+ failed sign-ins in an hour (password guessing)")

    def check(self, ip: str, path: str, admin: bool, signed_in: bool = False):
        """None = let it through; otherwise (status, kind) to block it.
        Auto-bans only ever hit visitors who aren't signed in: signed-in users just get the 404/429."""
        if admin:
            self.mark_safe(ip)
            return None
        row = self.banned(ip)
        if row:
            self.blocked += 1
            self._count_hit(row)
            return 403, "banned"
        if not signed_in and PROBE_RE.search(path):
            self.blocked += 1
            self._strike(ip, "probe", PROBE_STRIKES, PROBE_WINDOW, PROBE_BAN_H,
                         f"scanning for hacking targets (asked for {path[:80]})")
            return 404, "probe"
        now = time.time()
        with self._lock:
            q = self._hits.get(ip)
            if q is None:
                q = self._hits[ip] = deque()
                if len(self._hits) > 50000:            # forget idle IPs so memory can't be flooded
                    for k in [k for k, v in list(self._hits.items()) if not v or now - v[-1] > 120][:25000]:
                        self._hits.pop(k, None)
            while q and now - q[0] > 60:
                q.popleft()
            q.append(now)
            over = len(q) > RATE_PER_MIN
            first_over = len(q) == RATE_PER_MIN + 1
        if over:
            self.blocked += 1
            if first_over and not signed_in:
                self._strike(ip, "flood", FLOOD_STRIKES, FLOOD_WINDOW, FLOOD_BAN_H,
                             f"flooding the site (over {RATE_PER_MIN} requests a minute, {FLOOD_STRIKES} times)")
            return 429, "flood"
        return None

    def stats(self) -> dict:
        return {"rate_per_min": RATE_PER_MIN, "blocked": self.blocked, "watching": len(self._hits),
                "rules": [
                    f"More than {RATE_PER_MIN} requests a minute: slowed down; {FLOOD_STRIKES} times in 10 minutes = banned {FLOOD_BAN_H} hour",
                    f"Looking for hacking targets (/wp-admin, /.env, .php …): {PROBE_STRIKES} tries in an hour = banned 7 days",
                    f"{LOGIN_FAILS} failed sign-ins in an hour = banned {LOGIN_BAN_H} hours",
                    "Never auto-banned: signed-in users, admins' IPs, local addresses, Cloudflare, SV_IP_ALLOW",
                ]}


BLOCK_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} - StreamVault</title><style>body{{margin:0;background:#000;color:#f4f4f5;font:15px/1.55 Inter,system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;padding:20px;box-sizing:border-box}}
.c{{background:#121214;border:1px solid #333338;border-radius:16px;padding:26px;max-width:460px;text-align:center}}h1{{font-size:20px;margin:0 0 10px}}p{{color:#a1a1aa;margin:8px 0}}a{{color:#53fc18}}</style></head>
<body><div class="c"><h1>{title}</h1><p>{text}</p><p>Questions or need help? Email <a href="mailto:{email}">{email}</a></p></div></body></html>"""


def block_page(status: int) -> str:
    title, text = {
        403: ("You're blocked", "Your IP address is banned from this StreamVault server."),
        429: ("Slow down", "Too many requests from your IP address. Wait a minute and try again."),
    }.get(status, ("Not found", "That page doesn't exist."))
    return BLOCK_PAGE.format(title=title, text=text, email=CONTACT_EMAIL)
