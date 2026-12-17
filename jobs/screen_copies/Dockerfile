# screen-copies Cloud Run Job (storage plan step 1, approved 04/12/2026).
# Build from the REPO ROOT so the shared modules are in the context:
#   docker build -f jobs/screen_copies/Dockerfile .
#
# ffmpeg/ffprobe: the same pinned static 9.1 build the Brand Asset Manager's
# cloud compressor (tmrw-video) uses, so both make the same copies from the
# same recipe. Pinned by digest, not just the tag.
FROM mwader/static-ffmpeg:9.1@sha256:dd09509d8c2152bfa601c8c20e3dd166bde906d37951b9f7e8bbd922267f5ac9 AS ffmpeg

FROM python:3.12-slim

COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg /ffprobe /usr/local/bin/ffprobe

WORKDIR /app

# Drive listing reuses drive_client.py (google-api-python-client + google-auth).
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Allowlist, like the server's Dockerfile: everything the job reads at runtime.
COPY drive_client.py   /app/drive_client.py
COPY video_recipe.py   /app/video_recipe.py
COPY video-recipe.json /app/video-recipe.json
COPY media_copies.py   /app/media_copies.py
COPY stitched_loop.py  /app/stitched_loop.py
COPY jobs/screen_copies/main.py /app/main.py
COPY jobs/screen_copies/loop_job.py /app/loop_job.py
COPY jobs/screen_copies/proof_video_job.py /app/proof_video_job.py

ENV SCREEN_COPIES_RECIPE=/app/video-recipe.json
CMD ["python", "-u", "main.py"]
