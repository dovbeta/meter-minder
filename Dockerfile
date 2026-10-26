FROM python:3.12-slim

# Day/month boundaries and the 23:40 DAH auto-submission use local time, so pin Kyiv.
ENV PYTHONUNBUFFERED=1 TZ=Europe/Kyiv DATA_DIR=/data HOST=0.0.0.0 PORT=8765
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py lighting.json ./
COPY web ./web

RUN useradd --system --uid 10001 app && mkdir -p /data && chown app /data
USER app
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=4)"
CMD ["python", "server.py"]
