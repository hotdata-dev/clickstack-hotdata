FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    BRIDGE_LOG=/dev/stdout

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bridge.py .

RUN useradd --system --uid 65532 --no-create-home bridge
USER 65532

EXPOSE 8123

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import os,sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:%s/ping' % os.environ.get('BRIDGE_PORT', '8123'), timeout=3).read().strip() == b'Ok.' else 1)"]

CMD ["python", "bridge.py"]
