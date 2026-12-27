FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    BACKGROUND_SCAN_ENABLED=0 \
    AUTO_SCAN_ON_START=0 \
    PROVIDERS_ENABLED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# Scheduling belongs to GitHub Actions; enable BACKGROUND_SCAN_ENABLED=1 only
# when you explicitly want the in-process cron.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
