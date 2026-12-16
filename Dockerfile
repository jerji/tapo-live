FROM python:3.11-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY server.py init_go2rtc.py ./
COPY static ./static

RUN pip install --no-cache-dir aiohttp==3.14.5 onvif-zeep==0.2.12 pytapo==3.4.18

ENV PYTHONUNBUFFERED=1 \
    TL_CERT_PATH=/data/cert.pem \
    TL_KEY_PATH=/data/key.pem \
    TL_AUTH_SECRET_PATH=/data/.auth_secret

EXPOSE 5000 5443

CMD ["python", "server.py"]
