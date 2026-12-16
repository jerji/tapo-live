FROM python:3.11-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY server.py ./
COPY static ./static

RUN pip install --no-cache-dir aiohttp python-onvif-zeep pytapo

ENV PYTHONUNBUFFERED=1 \
    TL_CERT=/data/cert.pem \
    TL_KEY=/data/key.pem \
    TL_AUTH_SECRET=/data/.auth_secret

EXPOSE 5000 5443

CMD ["python", "server.py"]
