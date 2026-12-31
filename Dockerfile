FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    BACKGROUND_SCAN_ENABLED=0 \
    AUTO_SCAN_ON_START=0 \
    PROVIDERS_ENABLED=1 \
    OBSCURA_BIN=/usr/local/bin/obscura

WORKDIR /app

# System deps for downloading/extracting Obscura.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl tar \
    && rm -rf /var/lib/apt/lists/*

# Obscura headless browser (render-enabled build for screenshots).
ARG OBSCURA_VERSION=v0.3.0
RUN curl -sL -o /tmp/obscura.tar.gz \
      https://github.com/h4ckf0r0day/obscura/releases/download/${OBSCURA_VERSION}/obscura-x86_64-linux.tar.gz \
    && tar xzf /tmp/obscura.tar.gz -C /usr/local/bin \
    && chmod +x /usr/local/bin/obscura /usr/local/bin/obscura-worker \
    && rm -f /tmp/obscura.tar.gz \
    && /usr/local/bin/obscura --version

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]