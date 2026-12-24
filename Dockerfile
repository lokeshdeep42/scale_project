# On-prem image, built from this checkout (used by docker-compose.yml).
# The OCR models ship inside the rapidocr-onnxruntime wheel, so the running container downloads nothing.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY copilot ./copilot
COPY web ./web
COPY data ./data

# Unprivileged user; /data is the only place the app writes (SQLite, uploads, page images, OCR cache).
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin copilot \
 && mkdir /data && chown copilot:copilot /data
USER copilot

ENV COPILOT_DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]

CMD ["python", "-m", "uvicorn", "copilot.main:app", "--host", "0.0.0.0", "--port", "8000"]
