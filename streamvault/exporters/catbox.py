"""catbox.moe file host (anonymous uploads: no userhash is ever sent).

API:  curl -F "reqtype=fileupload" -F "fileToUpload=@video.mp4" https://catbox.moe/user/api.php
Reply is the file's link as plain text, e.g. https://files.catbox.moe/abc123.mp4
Limit: 200 MB per file; bigger files are split into MP4 parts (see filehost.FileHostExporter).
"""
from __future__ import annotations

from pathlib import Path

from .filehost import FileHostExporter, UploadError, UploadRejected


class CatboxExporter(FileHostExporter):
    name = "catbox"
    label = "catbox.moe"
    api = "https://catbox.moe/user/api.php"
    default_max_mb = 200

    def upload_one(self, path: Path) -> str:
        # anonymous: reqtype + file only (no userhash field at all)
        r = self.post_file(self.api, "fileToUpload", path, fields={"reqtype": "fileupload"})
        self.check_status(r)
        text = r.text.strip()
        if text.startswith("https://") or text.startswith("http://"):
            return text.split()[0]
        if not text:
            raise UploadError("empty reply")
        raise UploadRejected(text[:200])        # catbox explains refusals in plain text
