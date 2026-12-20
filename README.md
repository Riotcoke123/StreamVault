# StreamVault

StreamVault is a web app that **monitors YouTube, Kick, Twitch, TikTok and Rumble channels and records them automatically the moment they go live**. It also **downloads VODs and clips** (from those, and 1,000+ other sites yt-dlp supports) and keeps everything in a **searchable archive**. Every file is saved as **MP4**, and each one has a **⬇ Download MP4** button that saves it to whatever PC you're browsing from. Items can also be **exported** to other sites: they go to qu.ax, pomf2.lain.la and catbox.moe automatically.

You run it on a server or any always-on PC and sign in from any browser. Everyone gets their own account, and only sees and controls their own streamers and recordings.

---

## 1. Host it on a server

### Option A: Docker (easiest)

On a Linux VPS with Docker installed:

```bash
# copy this folder to the server, then inside it:
docker compose up -d --build
docker compose logs -f         # watch it start
```

Open **http://YOUR-SERVER-IP:8686**. Anyone who can reach that address can control StreamVault, so limit it with a firewall/VPN, or change the port line to `"127.0.0.1:8686:8686"` and put it behind nginx with a login. Everything persistent goes in `./storage`: `config.yaml`, the archive database and all recordings. Back that folder up. ffmpeg is already inside the container, and yt-dlp updates itself on every restart.

### Option B: Plain Linux server (systemd)

```bash
sudo useradd -r -m -d /opt/streamvault streamvault
sudo cp -r . /opt/streamvault && sudo chown -R streamvault: /opt/streamvault
sudo apt install -y python3-venv ffmpeg
sudo -u streamvault bash -c 'cd /opt/streamvault && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt'
sudo cp deploy/streamvault.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now streamvault
```

### Put it on your domain with HTTPS (recommended)

Use `deploy/nginx.conf`: change `vault.example.com` to your (sub)domain, then run `sudo certbot --nginx`. When it's behind nginx, set `SV_BEHIND_PROXY=1` and `SV_SECURE_COOKIE=1`. Both are already set in the systemd file; in Docker, uncomment them and bind the port to `127.0.0.1:8686:8686`.

### Or run it on a Windows PC

Double-click `start.bat` (needs Python 3.10+ and ffmpeg: `winget install Gyan.FFmpeg`). It opens the dashboard at http://127.0.0.1:8686, no login needed. `watch.bat` runs the same thing with a live-status board in the console, and restarts itself if it crashes.

---

## 2. Accounts

Everyone signs in with their own username and password. Accounts are stored in an SQLite database,
`data/streamvault.db` (passwords are salted hashes, never plain text).

* **Private by owner.** Streamers, live recordings, downloads and archive items belong to the account
  that added them. Other users can't see, stop, change or delete them, or open their files.
* **`/archive` page** ("Open archive page" in the sidebar) is built for whoever is signed in: only
  their own items. The shared `archive.html` / `archive.json` files can't be opened through the site.
* **Admins** see everything (with an **Owner** column, and everyone's items on `/archive`), change
  Settings, see Activity, and manage accounts on the **Users** page: create accounts, reset passwords, make
  or remove admins, delete accounts (their streamers and recordings move to you), and switch
  *Anyone can create an account* on or off.
* **Change owner:** an admin can hand a streamer to another user from its **⋯** menu; its archive
  items move with it.
* **First admin:** created on the server. Until it exists the site only shows setup instructions.
  Everything that existed before accounts belongs to the first admin.

```bash
docker compose exec streamvault python streamvault.py add-user YOURNAME --admin   # Docker
python streamvault.py add-user YOURNAME --admin                                    # without Docker
python streamvault.py set-password NAME     # reset a password from the server
python streamvault.py users                 # list accounts
```

**Activity** (admins) is a searchable log kept in the same database: new accounts, sign-ins
(including failed ones, with IP), sign-outs, password and admin changes, streamers added/removed,
recordings started/stopped/saved, downloads, archive deletions, settings changes, live/offline and
errors. Filter by type or search by text, user or IP; the newest 50,000 entries are kept.

Everyone can change their own password from the sidebar. 10 wrong sign-ins from one address lock it
out for 10 minutes.

### Security (IP bans, floods, hackers)

Admins get a **Security** page: ban an IP or a range (1 hour to forever), see and lift bans, and
see what's been blocked. StreamVault also protects itself, and logs it all in Activity → Security:

* Hacking scanners (asking for /wp-admin, /.env, /.git, phpMyAdmin, *.php …): banned 7 days.
* Floods (over 600 requests a minute, 3 times in 10 minutes): banned 1 hour.
* Password guessing (25 failed sign-ins in an hour): banned 1 day.
* Never auto-banned: signed-in users, admins' IPs, local addresses, Cloudflare, `SV_IP_ALLOW`.
* Safer headers on every page (no framing/clickjacking, strict content policy, HSTS over HTTPS).
* Real visitor IPs can't be faked: proxy headers are only trusted from your own nginx.

Big DDoS attacks must be stopped before they reach the server. Keep the site behind Cloudflare
(orange cloud on), keep port 8686 bound to 127.0.0.1 (the default in docker-compose.yml), and add
the nginx limits: `cp deploy/streamvault-shield.conf /etc/nginx/conf.d/ && nginx -t && systemctl reload nginx`.

Questions or help: riotcokemedia@iceposeidon.network (shown on the sign-in page, the dashboard and
the blocked page).

### Videos are deleted from the server after 48 hours

To save disk space, video files are deleted 48 hours after they arrive on the server (checked every
15 minutes; recordings and downloads still in progress are never touched). The archive entry stays,
with its qu.ax / pomf2 / catbox links and info, and shows that the video was cleaned up.
Change the hours (0 = keep forever) in Settings → "Delete videos from the server after".
Each cleanup is logged in Activity.

### Your data is kept across updates

Everything (streamers, the Archive list, recordings, accounts, the Activity log) lives in
`./storage`. An update only replaces the code, so it never touches it. As a safety net, every start
copies `config.yaml`, `data/archive.json`, `data/vod-archive.txt` and `data/streamvault.db` (accounts
and Activity) into `storage/data/backups/<date-time>/`, keeping the newest 20.

### Updating without breaking recordings

`docker compose up -d --build` is safe: recordings in progress are saved and carry on right after
(see below). To also *wait* until nothing is recording before switching, use the script:

```bash
./update.sh                # pull + build while it keeps recording, switch over once nothing is
                           # recording, downloading or uploading (the switch takes seconds)
./update.sh --max-wait=60  # switch after 60 minutes even if a stream is still live
./update.sh --now          # switch right away
```

Switching while a stream is being recorded is safe too (also for a plain restart or reboot):

* the recording is closed cleanly, converted to MP4 and archived as a part (Docker gives it up to 3 minutes);
* as soon as the new version starts, the stream is recorded again in a new part, so only the few
  seconds of the switch are missed. YouTube carries on from that moment instead of recording the
  whole stream from its start again;
* uploads that hadn't finished run again after the switch;
* a recording that was cut off hard (crash, power loss) is still rescued as an MP4 on the next start.

StreamVault keeps `storage/data/status.json` up to date with what's recording/downloading/uploading;
that's what `update.sh` waits on.

## 3. Using the web app

| Tab | What it does |
|---|---|
| **Live** | Add channels (one URL per line). Each channel has an **Auto-record** switch (records automatically when live) and an **Auto VODs** switch (downloads new VODs on a schedule), plus **Check now**, **Get VODs**, and **Stop** while recording. There's also a box to record any live URL right away. Recently finished recordings have **⬇ Download MP4** buttons. |
| **Downloads** | Paste VOD or clip URLs (or whole channel/playlist links), with optional tags and a note. Shows the queue with progress. |
| **Archive** | Everything captured: live recordings, VODs, clips, and files you upload (clips from your clipper, forums, etc.). Each file has **⬇ Download MP4** and **▶ Play** buttons. You can search, edit title/tags/note, re-export, and delete. |
| **Settings** | Quality, check interval, cookies, export destinations. |
| **Activity** | Live / offline / saved / failed events. |

Downloads support resuming, so a big VOD that gets interrupted picks up where it left off.

### Channel formats

```
https://www.youtube.com/@name   @name   youtube:@name   https://www.youtube.com/channel/UC…
https://kick.com/name           kick:name
https://rumble.com/c/name       rumble:name     https://rumble.com/user/name
```

## 4. How the live monitor works

* Every channel with **auto-record** on is checked every `check_interval` seconds (default 90). Channels with a **scheduled** stream are checked every 30 seconds, so recording starts close to the moment they go live.
* When a channel goes live, yt-dlp + ffmpeg record it. When the stream ends, the file is converted to **MP4** (lossless, no re-encode), added to the archive and exported, and the channel goes back to being watched.
* If a stream drops and comes back, it's re-checked after 20 seconds and recording continues into a new file.
* **Stop** saves the recording and pauses auto-record for that channel. Turn the switch back on when you want it watched again.
* **Crash / reboot during a stream:** the file written so far is safe. On the next start, StreamVault converts it to MP4 and adds it to the archive, marked *"Recovered after an interrupted recording"*.

### Run your own commands on live / saved / offline (config.yaml only)

For safety these can only be set in `config.yaml` on the server, not from the web page:

```yaml
settings:
  on_live_command: 'curl -H "Content-Type: application/json" -d "{\"content\":\"{channel} is live: {url}\"}" https://discord.com/api/webhooks/...'
  on_recording_done_command: ''
  on_offline_command: ''
```

Placeholders are `{channel} {platform} {title} {url} {file}`. They're also passed as environment variables `SV_CHANNEL`, `SV_PLATFORM`, `SV_TITLE`, `SV_URL` and `SV_FILE`.

## 5. Where files go (on the server)

```
downloads/
  archive.html  archive.json             ← standalone archive page (/archive in the app)
  youtube/<channel>/Live/2026-12-13_162000 - <title> [<id>].mp4
  youtube/<channel>/VODs/2026-12-10 - <title> [<id>].mp4
  kick/<channel>/…
  rumble/<channel>/Live/…                 ← Rumble live recordings
  rumble/<channel>/VODs/…                 ← Rumble videos (Downloads page / VOD sync)
  other/<uploader>/Clips/…                ← clips from other sites
  imported/<channel>/…                    ← files uploaded in the Archive tab
data/
  archive.json      ← archive database
  vod-archive.txt   ← IDs already downloaded (no duplicates)
config.yaml         ← settings, channels, export config
```


### Direct HLS Capture (Kick and Twitch lives)

Kick and Twitch live recordings don't go through yt-dlp's downloader. StreamVault asks yt-dlp only
for the stream's direct HLS (`.m3u8`) address and headers, then pipes that straight into ffmpeg,
which copies the stream (no re-encoding) starting at the **live edge**. If ffmpeg stops while the
channel is still live (a dropped connection, an expired playlist, a CDN switch), StreamVault
resolves the address again within a few seconds and keeps recording into `… part2.mp4`,
`… part3.mp4` and so on; when the address can't be resolved any more, the stream has ended and the
parts are archived together. The Active Jobs card shows "direct HLS" (and "reconnecting…" between
parts). If the address can't be resolved at the start, that recording falls back to yt-dlp.
Settings → *Kick & Twitch: Direct HLS Capture* turns it off. YouTube lives still use yt-dlp
(needed for "record from stream start").

### Twitch

Add Twitch streamers as `https://www.twitch.tv/name` or `twitch:name`. Live streams are recorded
with Direct HLS Capture; VOD sync downloads their past broadcasts into `twitch/<name>/VODs/`.
Twitch VOD links (`https://www.twitch.tv/videos/…`) also work on the Downloads page.

### Kick clips (Downloads page only)

Kick clips are downloaded from the **Downloads** page: paste a single clip
(`https://kick.com/name/clips/clip_…`) or a whole clips page (`https://kick.com/name/clips`) and
it's saved as a clip in `kick/<name>/Clips/` automatically. Clips already downloaded are skipped.
The dashboard has no clip controls.

### Profile photos

Each streamer's real profile photo is fetched from YouTube, Kick, Twitch, TikTok or Rumble when you add them and refreshed
weekly (saved in `data/avatars/`). To use your own picture, open the streamer's **⋯** menu →
*Upload profile photo…* (JPG, PNG, WebP or GIF up to 5 MB). *Use their real photo again* switches
back. If a photo can't be loaded, the coloured initials are shown instead.

### Rumble (live + videos)

**Live:** add a Rumble streamer on the dashboard as `https://rumble.com/c/name`,
`https://rumble.com/user/name` or `rumble:name`. Rumble has no "/live" address for a channel, and
yt-dlp can no longer read Rumble's channel pages, so each check reads the channel's **Live** tab
(`rumble.com/c/name/livestreams`) directly: the page carries a list of its streams with each one's
status (on air, scheduled or ended) and its HLS playlist. When one is on air, yt-dlp records that
playlist directly (Rumble refuses its video-info API to many servers with HTTP 403, so the video page
isn't used); Direct HLS isn't used for Rumble. The recording goes into `rumble/<name>/Live/`, converted to MP4, archived and exported like any other live recording.
A Rumble stream that's live right now can also be recorded once with *Record a live URL now*
(paste its `https://rumble.com/v…html` link).

**Videos:** paste Rumble video links (`https://rumble.com/v…html`) or a whole channel
(`https://rumble.com/c/name`) on the **Downloads** page, or turn on VOD sync for a Rumble streamer.
StreamVault finds each video's title, date and HLS playlist in Rumble's page data (a single video
link is looked up in its channel's list) and yt-dlp downloads the playlist, so Rumble's blocked
video-info API isn't needed. Videos already downloaded are skipped. If a video can't be found in
the page data, StreamVault falls back to giving yt-dlp the video link directly.
They're saved as MP4 under `rumble/<channel>/VODs/`. The Downloads page skips a stream that's live
right now (use the live monitor for that).

StreamVault always acts like Chrome on Rumble (it refuses plain requests with HTTP 403), which
needs `curl-cffi` (installed by `start.bat`/`start.sh`/Docker).

## 6. Exports to other sites

Every finished item goes to each enabled exporter (Settings → *Export destinations*, or `export:` in `config.yaml`):

| Exporter | What it does |
|---|---|
| `local_archive` | **Always on.** Keeps `archive.html` + `archive.json` up to date. Can't be turned off from the dashboard or `config.yaml`. |
| `quax` | **Always on.** Uploads each file to **qu.ax** (256 MB limit per file, bigger files split into parts) and saves the link. Fixed settings, no account needed. |
| `lain` | **Always on.** Uploads each file to **pomf2.lain.la** (1 GB limit per file, so most recordings fit without splitting) and saves the link. Fixed settings, no account needed. |
| `catbox` | **Always on.** Uploads each file to **catbox.moe** anonymously (no userhash is sent; 200 MB limit per file, bigger files split into parts) and saves the link. Fixed settings, no account needed. |

Each item in the Archive tab also has **⬆ qu.ax**, **⬆ pomf2.lain.la** and **⬆ catbox.moe** buttons to upload (or re-upload) it to that host on demand.

**Metadata sent with each item:** `type` (live/vod/clip), `platform`, `channel`, `title`, `source_url`, `video_id`, `upload_date`, `duration`, `description`, `tags`, `note`, `archive_id`, `files`.

## 7. Environment variables

| Variable | Meaning |
|---|---|
| `SV_CONFIG` | Path to config.yaml (its folder also holds `data/` and `downloads/`) |
| `SV_HOST` / `SV_PORT` | Listen address (`0.0.0.0` to accept outside connections) / port |
| `SV_DOWNLOAD_DIR` | Override the recordings folder |
| `SV_BEHIND_PROXY=1` | Trust X-Forwarded-* headers from nginx/caddy |

## 8. Command line

```
python streamvault.py                    run the web app + recorder
python streamvault.py run --no-browser   same, without opening a browser (servers)
python streamvault.py watch              console live-status board (+ web app)
python streamvault.py add <url>... [--vods]    list    remove <key>
python streamvault.py enable|disable <key|all>  turn auto-record on/off
python streamvault.py check              who's live right now?
python streamvault.py record <live url>  record one stream now
python streamvault.py vod <url>... [--clip --tags a,b]    sync <key|all>
```

## 9. Troubleshooting

* **Kick "error"**: needs `curl-cffi` (installed by requirements.txt). Restart to update yt-dlp.
* **YouTube "Sign in to confirm you're not a bot"**: very common on datacenter/VPS IPs. Export cookies from a browser logged into a throwaway Google account (a "Get cookies.txt" extension), upload the file to the server, and set *cookies.txt path* in Settings. Raising `check_interval` to 120+ also helps.
* **HTTP 403 from a site**: add it under Settings → *Act like a browser on these sites* so yt-dlp sends requests the way Chrome would. This needs `curl-cffi`, which `start.bat`/`start.sh`/Docker install.
* **Disk space**: live recordings are big (about 1–3 GB/hour at 1080p). Set *Quality* to 720 to roughly halve that.
