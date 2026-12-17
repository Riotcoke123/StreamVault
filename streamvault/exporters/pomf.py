"""Pomf-style file hosts (qu.ax, pomf2.lain.la, ...).

API:  curl -F "files[]=@video.mp4" https://<host>/upload.php
Reply is JSON like {"success": true, "files": [{"url": "https://host/AbCd.mp4", ...}]}

Each host has its own section under `export:` in config.yaml:
    quax:   {enabled, types, max_mb: 256,  split_large, api_url}
    lain:   {enabled, types, max_mb: 1000, split_large, api_url}
Files over max_mb are split into MP4 parts (split_large: true) or skipped (false).
To add another pomf clone: subclass PomfExporter below, set name/label/api/default_max_mb,
register it in exporters/__init__.py and add a section to DEFAULT_EXPORT in config.py.
"""
from __future__ import annotations

from pathlib import Path

from .filehost import FileHostExporter, UploadError, UploadRejected


class PomfExporter(FileHostExporter):
    api = ""
    file_field = "files[]"

    def upload_one(self, path: Path) -> str:
        r = self.post_file(self.options.get("api_url") or self.api, self.file_field, path)
        self.check_status(r)
        text = r.text.strip()
        try:
            data = r.json()
        except ValueError:
            if text.startswith("http"):          # some clones answer with a bare URL
                return text.split()[0]
            raise UploadError(f"unexpected reply: {text[:200]}")
        if isinstance(data, dict):
            if data.get("success") is False:
                msg = data.get("description") or data.get("error") or text[:200]
                raise UploadRejected(str(msg))
            files = data.get("files") or []
            if files and isinstance(files[0], dict) and files[0].get("url"):
                return files[0]["url"]
            if data.get("url"):
                return data["url"]
        raise UploadError(f"no link in reply: {text[:200]}")


class QuaxExporter(PomfExporter):
    name = "quax"
    label = "qu.ax"
    api = "https://qu.ax/upload.php"
    default_max_mb = 256


class LainPomfExporter(PomfExporter):
    name = "lain"
    label = "pomf2.lain.la"
    api = "https://pomf2.lain.la/upload.php"
    default_max_mb = 1000      # pomf2.lain.la allows 1 GB per file
