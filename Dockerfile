# ─────────────────────────────────────────────────────────────
# Screens CMS backend container.
#
# What's running: serve.py — a stdlib HTTP server that serves the React/
# Babel CMS at /, exposes /api/* for the player APK, and (in cloud mode)
# pipes media through the Drive API.
#
# Two modes, picked at runtime by env:
#
#   • LOCAL  — no Drive vars set. Reads media from SCREENS_MEDIA_DIR /
#              SCREENS_SPLASH_DIR on the local filesystem (the
#              Drive-for-Desktop mount on a dev laptop).
#
#   • CLOUD  — GOOGLE_APPLICATION_CREDENTIALS + at least one of
#              SCREENS_DRIVE_BRANDS_ID / SCREENS_DRIVE_SPLASHES_ID set.
#              The container hits Drive directly via service account,
#              streams brand videos through /media/<drive_id>, and
#              caches splashes into /tmp at boot so /splash/<name>
#              serves from local disk.
#
# What you must set on Cloud Run for cloud mode:
#   • Mount Secret `drive-credentials` at /secrets/drive-credentials.json
#   • GOOGLE_APPLICATION_CREDENTIALS=/secrets/drive-credentials.json
#   • SCREENS_DRIVE_BRANDS_ID=<Brand Content folder ID>
#   • SCREENS_DRIVE_SPLASHES_ID=<splash root folder ID>
#   • Deploy with --min-instances=1 --max-instances=1 (state is in-memory)
#
# In-memory state caveat (still): tablet registry, command queue, and
# per-screen playlist live in Python dicts. Restart wipes them. Pin to
# one instance until that's swapped for Firestore / Cloud SQL.
# ─────────────────────────────────────────────────────────────

FROM python:3.11-slim

# curl is convenient for Cloud Run startup probes and ad-hoc debugging.
# ffmpeg (v0.2.20) compresses video and splash uploads with the shared screen
# video recipe when the cloud compressor isn't set or fails; without it (and
# without the cloud compressor) serve.py keeps uploads as they are.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Drive API client up front — these are the only third-party
# Python deps. requirements.txt is intentionally tiny.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy what serve.py + scan-videos.py actually need at runtime. Player
# source, build output, and IDE noise are excluded via .dockerignore.
COPY serve.py        /app/serve.py
COPY scan-videos.py  /app/scan-videos.py
COPY drive_client.py /app/drive_client.py
COPY db.py           /app/db.py
COPY auth.py         /app/auth.py
# The shared screen video recipe (uploads are encoded with it) and its
# vendored copy, used when the cloud compressor's GET /recipe can't be reached.
# Without these the server won't even import: serve.py imports video_recipe.
COPY video_recipe.py   /app/video_recipe.py
COPY video-recipe.json /app/video-recipe.json
# Storage plan step 2 (04/12/2026): reads the screen-copy records and streams
# copies from the media bucket. serve.py imports it, so it must ship.
COPY media_copies.py   /app/media_copies.py
COPY billboard.py      /app/billboard.py
# Advertising bookings, and the loop plan they share with the screen-copies job.
COPY advertising.py    /app/advertising.py
COPY stitched_loop.py  /app/stitched_loop.py
COPY pc_console.py     /app/pc_console.py
COPY app/            /app/app/
COPY brand/          /app/brand/
# v0.1.92: guided-experience HTML (interactive/<name>.html), served read-only
# at /interactive/ and cached by the tablet. Without this the route 404s in
# prod even though serve.py handles it — the files just aren't in the image.
COPY interactive/    /app/interactive/
# VERSION drives serve.py's _read_version() (→ /api/auth/me → CMS sidebar).
# It was never copied, so the running server reported its version as "dev";
# copy it so the sidebar shows the real release.
COPY VERSION         /app/VERSION

# Cloud Run sets PORT to 8080 by default. EXPOSE is documentation only —
# Cloud Run ignores it, but it's useful when running the container
# locally (`docker run -p 8080:8080 ...`).
ENV PORT=8080
EXPOSE 8080

# Default media dirs to placeholder paths inside the container. These
# only matter in LOCAL mode (filesystem reads). In CLOUD mode the
# Drive-API code paths bypass them entirely. serve.py prints a warning
# if MEDIA_DIR doesn't exist but boots regardless.
ENV SCREENS_MEDIA_DIR=/app/media
ENV SCREENS_SPLASH_DIR=/app/splash

# DB path. /data is mounted from a Cloud Storage bucket (gen2 + FUSE)
# so screens.db survives container restarts. Override with
# SCREENS_DB_PATH if you mount the volume elsewhere.
ENV SCREENS_DB_PATH=/data/screens.db

# `-u` flushes stdout immediately so Cloud Run's log stream picks up
# every line without buffering.
CMD ["python", "-u", "serve.py"]
