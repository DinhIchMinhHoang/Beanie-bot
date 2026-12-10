FROM python:3.12-slim-bookworm

# PyNaCl wheel bundles libsodium; only ffmpeg + opus needed at runtime.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libopus0 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home --shell /usr/sbin/nologin bot

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Ho_Chi_Minh

WORKDIR /app

# Requirements first: dependency layer is cached until requirements.txt changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Root fs is read-only at runtime. Logs (data/logs), .heartbeat and last_request_channel.txt all live in the data volume.
RUN mkdir -p /app/data/logs \
 && chown -R 10001:10001 /app/data

USER 10001
VOLUME ["/app/data"]
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD ["python", "docker/healthcheck.py"]

CMD ["python", "main.py"]
