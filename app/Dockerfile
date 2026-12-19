FROM python:3.12-slim

# Pillow decodes terrarium PNGs in C; the pure-Python fallback is much slower
# when a link check has to warm dozens of DEM tiles.
RUN pip install --no-cache-dir pillow numpy paho-mqtt==2.1.0 cryptography

WORKDIR /app
COPY . /app

ENV PYTHONUNBUFFERED=1
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=5)" || exit 1

CMD ["python3", "main.py"]
