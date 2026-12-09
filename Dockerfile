FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY watcher.py .
ENV DATA_DIR=/data PYTHONUNBUFFERED=1 BROWSER_CHANNEL=""
VOLUME /data
CMD ["python", "watcher.py", "-c", "/app/config.yaml"]
