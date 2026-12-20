"""Local archive exporter: keeps a browsable `archive.html` (plus `archive.json`) inside
the downloads folder. Open archive.html in a browser to search and play everything,
no server needed. The folder can be copied anywhere (USB drive, NAS, web host) as is."""
from __future__ import annotations

import html
import json
import os
from pathlib import Path

from .base import Exporter


class LocalArchiveExporter(Exporter):
    name = "local_archive"
    label = "Local archive page"

    def export(self, item: dict, files: list[Path]) -> dict:
        page = self.rebuild()
        return {"page": str(page)}

    def rebuild(self) -> Path:
        root = self.engine.config.path_setting("download_dir")
        root.mkdir(parents=True, exist_ok=True)
        rows = build_rows(self.engine.archive.snapshot(), root)
        (root / "archive.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
        page = root / "archive.html"
        page.write_text(render_page(rows, keep_hours=self.engine.keep_hours()), encoding="utf-8")
        return page


def build_rows(items: list[dict], root: Path) -> list[dict]:
        rows = []
        for it in items:
            if it.get("type") == "chat":
                continue                    # chat-only items (chat saving was removed)
            rel = _rel_paths(it.get("files"), root)
            rows.append({
                "type": it.get("type"), "platform": it.get("platform"), "channel": it.get("channel"),
                "title": it.get("title"), "source_url": it.get("source_url"),
                "date": it.get("upload_date") or it.get("started_date"), "duration": it.get("duration"),
                "tags": it.get("tags") or [], "note": it.get("note") or "", "files": rel,
                "gone": bool(it.get("deleted_files")) and not any(
                    str(f).lower().endswith((".mp4", ".webm", ".mkv", ".ts", ".m4a", ".mp3")) for f in rel),
                "links": [[n, u] for n, r in (it.get("exports") or {}).items() if isinstance(r, dict) and r.get("ok")
                          for u in (r.get("urls") or ([r["url"]] if str(r.get("url") or "").startswith("http") else []))],
            })
        return rows


def render_page(rows: list[dict], base: str = "", keep_hours: float = 48) -> str:
    """The archive page for these rows. `base` (e.g. "/files/") is where the file links point.
    `keep_hours`: how long videos stay on the server (shown as a notice; 0 = kept forever, no notice)."""
    data = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")
    hrs = int(round(float(keep_hours or 0)))
    note = (f'<div class="keep">⏳ Videos stay on this server for only {hrs} hour{"s" if hrs != 1 else ""}, '
            "then they're deleted automatically. Download the ones you want to keep before then. "
            "Archive entries and upload links stay.</div>") if hrs > 0 else ""
    page = PAGE.replace("__KEEPNOTE__", note).replace("__DATA__", data)
    if base:
        page = page.replace("<head>", f'<head><base href="{html.escape(base)}">', 1)
    return page


def _rel_paths(files, root: Path) -> list[str]:
    rel = []
    for f in files or []:
        p = Path(f)
        if p.exists():
            try:
                rel.append(Path(os.path.relpath(p, root)).as_posix())
            except ValueError:  # different drive on Windows
                rel.append(p.as_uri())
    return rel


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>StreamVault Archive</title>
<style>
:root{--bg:#0f1115;--panel:#181b22;--line:#272b35;--text:#e8eaf0;--mute:#8b91a1;--acc:#53fc18}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,Segoe UI,Roboto,sans-serif}
header{padding:20px 24px;border-bottom:1px solid var(--line);display:flex;gap:16px;align-items:center;flex-wrap:wrap}
h1{font-size:20px;margin:0}input,select{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit}
input{flex:1;min-width:220px}main{padding:16px 24px;display:grid;gap:10px}
.it{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.t{font-weight:600}.m{color:var(--mute);font-size:13px;margin-top:2px}.m a{color:var(--mute)}
.b{display:inline-block;font-size:11px;padding:1px 7px;border-radius:99px;border:1px solid var(--line);margin-right:6px;text-transform:uppercase;letter-spacing:.04em}
.youtube{color:#ff5a5a}.kick{color:var(--acc)}.rumble{color:#85c742}.twitch{color:#a970ff}.gone{color:#fbbf24;font-size:13px;margin:6px 0}.tiktok{color:#25f4ee}
video{width:100%;max-height:70vh;margin-top:10px;border-radius:8px;background:#000}
button{background:none;border:1px solid var(--line);color:var(--text);border-radius:8px;padding:4px 10px;cursor:pointer;margin-top:8px;font:inherit;font-size:13px}
.keep{margin:14px 24px 0;padding:10px 14px;border:1px solid #6b4a10;background:#2a1f0b;color:#ffd38a;border-radius:10px;font-size:14px}
.count{color:var(--mute);font-size:13px}.dl{font-size:13px;color:var(--acc);margin-left:6px}
</style></head><body>
<header><h1>StreamVault Archive</h1><input id="q" placeholder="Search title, channel, tag, note…">
<select id="p"><option value="">All platforms</option><option>youtube</option><option>kick</option><option>twitch</option><option>tiktok</option><option>rumble</option><option>other</option></select>
<select id="ty"><option value="">All types</option><option value="live">Live recordings</option><option value="vod">VODs</option><option value="clip">Clips</option></select>
<span class="count" id="c"></span></header>__KEEPNOTE__<main id="list"></main>
<script>
const LOGO={kick:'/img/kick.png',youtube:'/img/youtube.png',twitch:'/img/twitch.png',tiktok:'/img/tiktok.png',rumble:'/img/rumble.svg'};
const DATA=__DATA__;const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const dur=s=>{if(!s)return'';s=Math.round(s);const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return(h?h+':':'')+String(m).padStart(h?2:1,'0')+':'+String(x).padStart(2,'0')};
const dt=d=>d&&d.length===8?d.slice(0,4)+'-'+d.slice(4,6)+'-'+d.slice(6):(d||'');
function render(){const q=$('#q').value.toLowerCase(),p=$('#p').value,ty=$('#ty').value;
const rows=DATA.filter(r=>(!p||r.platform===p)&&(!ty||r.type===ty)&&(!q||[r.title,r.channel,r.note,(r.tags||[]).join(' ')].join(' ').toLowerCase().includes(q)));
$('#c').textContent=rows.length+' of '+DATA.length;
$('#list').innerHTML=rows.map((r,i)=>`<div class="it"><div class="t">${esc(r.title||'(untitled)')}</div>
<div class="m"><span class="b ${esc(r.platform)}">${LOGO[r.platform]?`<img src="${LOGO[r.platform]}" alt="" style="width:12px;height:12px;vertical-align:-2px;margin-right:4px;object-fit:contain">`:''}${esc(r.platform)}</span><span class="b">${esc(r.type)}</span>${esc(r.channel||'')} · ${esc(dt(r.date))} ${r.duration?'· '+dur(r.duration):''}
${r.source_url?` · <a href="${esc(r.source_url)}" target="_blank" rel="noopener">source</a>`:''}
${(r.tags||[]).map(t=>' #'+esc(t)).join('')}${r.note?'<br>'+esc(r.note):''}</div>
${(r.files||[]).filter(f=>/\\.(mp4|webm|mkv|ts|m4a|mp3)$/i.test(f)).map(f=>`<button onclick="play(this,'${encodeURI(f)}')">▶ ${esc(f.split('/').pop())}</button> <a class="dl" href="${encodeURI(f)}" download>⬇ Download</a>`).join(' ')}
${r.gone?'<div class="gone">Video deleted from the server'+((r.links||[]).length?': watch or download it from the links below.':'.')+'</div>':''}
${(r.links||[]).map(([n,u])=>` <a class="dl" href="${esc(u)}" target="_blank" rel="noopener">⬇ ${esc(n)} ↗</a>`).join('')}</div>`).join('');}
function play(btn,src){const v=document.createElement('video');v.controls=true;v.autoplay=true;v.src=src;btn.replaceWith(v)}
['#q','#p','#ty'].forEach(s=>$(s).addEventListener('input',render));render();
</script></body></html>"""
