FROM python:3.11-slim

WORKDIR /app

# Audio tooling (ffmpeg for on-robot WAV voicepack building, mpv optional for external speakers)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    mpv \
    iputils-ping \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src
COPY web ./web
COPY voice_packs ./voice_packs
COPY fetch_keys.py ./fetch_keys.py
COPY build_voice_packs.py ./build_voice_packs.py

ENV HOST=0.0.0.0
ENV PORT=8799
ENV DATA_DIR=/app/data
ENV MEDIA_DIR=/app/media
ENV VOICE_PACKS_DIR=/app/voice_packs

EXPOSE 8799

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8799/api/health', timeout=3)"

CMD ["uvicorn", "src.api:app", "--host", "0.0.0.0", "--port", "8799"]
