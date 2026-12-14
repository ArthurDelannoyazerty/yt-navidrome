FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim AS python-builder
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# Keep expensive, pinned dependencies independent of the nightly downloader.
FROM python-builder AS app-builder
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# The downloader is isolated so nightly yt-dlp updates never alter the API/beets venv.
FROM python-builder AS downloader-builder
ARG DOWNLOADER_BUILD=initial
RUN --mount=type=cache,target=/root/.cache/uv \
    echo "$DOWNLOADER_BUILD" \
 && uv venv --python /usr/local/bin/python /opt/ytdlp \
 && uv pip install --python /opt/ytdlp/bin/python --prerelease=allow \
      "yt-dlp[default]" "tenacity>=9,<10"

# Spotify only discovers metadata and candidate URLs. Its dependency versions
# must never change the working yt-dlp downloader or API/beets environment.
FROM python-builder AS spotdl-builder
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv --python /usr/local/bin/python /opt/spotdl \
 && uv pip install --python /opt/spotdl/bin/python "spotdl==4.6.0"

# CPU music analysis has a pinned, isolated environment. Its NumPy/TensorFlow
# dependencies cannot change the matching/downloading runtimes. Model weights
# are fetched once, with pinned checksums, into persistent state at runtime.
FROM python-builder AS audio-analysis-builder
COPY requirements-audio-analysis.txt ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv --python /usr/local/bin/python /opt/audio-analysis \
 && uv pip install --python /opt/audio-analysis/bin/python \
      --only-binary=:all: -r requirements-audio-analysis.txt

# A single verified FFmpeg/ffprobe pair and fpcalc replace Debian's full
# video/display/graphics dependency tree. CI exercises these same binaries.
FROM python-builder AS multimedia-builder
COPY tools/install_media_tools.py ./
RUN python install_media_tools.py /opt/media-tools

FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    INGESTOR_STATE_DIR=/data/state NAVIDROME_LIB_DIR=/data/library \
    YTDLP_PYTHON=/opt/ytdlp/bin/python SPOTDL_PYTHON=/opt/spotdl/bin/python \
    AUDIO_ANALYSIS_PYTHON=/opt/audio-analysis/bin/python UV_PYTHON_DOWNLOADS=never \
    UV_CACHE_DIR=/data/state/uv-cache TZ=Europe/Paris
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata libstdc++6 libgomp1 libatomic1 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=multimedia-builder /opt/media-tools/bin/ /usr/local/bin/
COPY --from=multimedia-builder /opt/media-tools/licenses/ /usr/local/share/licenses/yt-navidrome/
COPY --from=ghcr.io/denoland/deno:bin-2.9.5 /deno /usr/local/bin/deno
COPY --from=app-builder /app/.venv /app/.venv
COPY --from=downloader-builder /opt/ytdlp /opt/ytdlp
COPY --from=spotdl-builder /opt/spotdl /opt/spotdl
COPY --from=audio-analysis-builder /opt/audio-analysis /opt/audio-analysis
WORKDIR /app
COPY beets.yaml ./
COPY src/ ./src/
COPY tools/ ./tools/
# Verify the actual final image, including a conventional download conversion,
# ffprobe and pyacoustid's standalone fpcalc backend (no provider requests).
RUN ffmpeg -nostdin -v error -f lavfi -i "sine=frequency=440:duration=12" -c:a aac -y /tmp/media-smoke.m4a \
 && ffmpeg -nostdin -v error -i /tmp/media-smoke.m4a -map 0:a:0 -c:a libopus -y /tmp/media-smoke.opus \
 && test "$(ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of default=nw=1:nk=1 /tmp/media-smoke.opus)" = opus \
 && fpcalc -version \
 && python -c "import acoustid; duration, fingerprint = acoustid.fingerprint_file('/tmp/media-smoke.opus', maxlength=8, force_fpcalc=True); assert duration > 0 and fingerprint" \
 && rm /tmp/media-smoke.m4a /tmp/media-smoke.opus
RUN /opt/spotdl/bin/python /app/src/spotdl_bridge.py smoke --output /tmp/spotdl-smoke.json \
 && rm /tmp/spotdl-smoke.json
RUN /opt/audio-analysis/bin/python /app/src/audio_analysis_engine.py probe \
      --models-dir /tmp/audio-analysis-models --output /tmp/audio-analysis-smoke.json \
 && rm /tmp/audio-analysis-smoke.json
RUN useradd -m -u 1000 pipeline \
 && mkdir -p /data/state /data/library \
 && chown -R pipeline:pipeline /data /home/pipeline
USER pipeline
WORKDIR /app/src
EXPOSE 8008
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8008/healthz')" || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8008", "--workers", "1", "--timeout-graceful-shutdown", "30"]
