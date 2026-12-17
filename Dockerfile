FROM denoland/deno:bin AS deno
FROM python:3.12-slim
# Deno: the JavaScript runtime yt-dlp needs for YouTube ("No supported JavaScript runtime")
COPY --from=deno /deno /usr/local/bin/deno
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Everything that should survive restarts (config, archive db, recordings) lives in /srv/streamvault
ENV SV_CONFIG=/srv/streamvault/config.yaml \
    SV_HOST=0.0.0.0 \
    SV_PORT=8686 \
    PYTHONUNBUFFERED=1
VOLUME /srv/streamvault
EXPOSE 8686
# update yt-dlp on every start (sites change often), then run the web app + recorder
CMD ["sh", "-c", "pip install -q -U --no-cache-dir 'yt-dlp[default,curl-cffi]' || true; exec python streamvault.py run --no-browser"]
