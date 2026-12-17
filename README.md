# Tapo Live

Low-latency, motion-activated web frontend for a TP-Link Tapo camera on the local network.
Runs on weak hardware:
no video transcoding, one shared camera connection, ~10% of one core at idle.

```
browser ──wss──▶ tapo-live (aiohttp :5443 https / :5000 http) ──ws──▶ go2rtc (127.0.0.1:1984)
   │                                                                        │
   └──────────────── WebRTC (H.264 1080p/720p + PCMA audio, passthrough) ──┤
                                                    tapo:// source ────────┴─▶ <camera-ip>:8800

motion: ffmpeg ─▶ rtsp://127.0.0.1:8554/tapo_sd (720p) ─▶ 4fps 160×90 gray ─▶ frame diff ─▶ SSE
```

## Access

- https://<host-ip>:5443/  (HTTPS required for the microphone)
- http://<host-ip>:5000/   (same UI, no mic — plain HTTP)

To turn HTTPS off completely, set `TL_HTTPS=0` in `.env` (and drop the `TL_CERT_PATH` /
`TL_KEY_PATH` env lines + cert mount from the compose); only the HTTP port is then opened.
Caveat: browsers only allow the microphone in a secure context, so push-to-talk needs either
that HTTPS listener, a `localhost` origin, or an HTTPS reverse proxy in front of :5000.

Auth modes (`TL_AUTH` in `.env`): `1` (default) = built-in HTTP Basic + cookie; `0`/`--no-auth` = none;
`proxy` = trust [VoidAuth](https://github.com/voidauth/voidauth) ProxyAuth headers from the reverse proxy.

### VoidAuth ProxyAuth: viewers vs admins (`TL_AUTH=proxy`)

VoidAuth's nginx auth_request flow returns `Remote-User` and `Remote-Groups` (comma separated);
with `TL_AUTH=proxy`, tapo-live reads them:

- every authenticated user can watch, use PTZ / preset goto, snapshot, recordings, etc.
- **admins** are users in `TL_ADMIN_GROUPS` (default `tapo_admins,auth_admins`) or `TL_ADMIN_USERS`;
  only they can change camera settings (`POST /api/settings`), camera audio levels (`POST /api/audio`),
  save/rename/delete presets — other users get `403` from the API and the UI hides those controls.
- `GET /api/me` returns `{user, groups, admin}`.
- **NPMPlus note**: NPMPlus's built-in VoidAuth Auth Request only gates access — since Nov 2026 it strips
  incoming `Remote-*` headers and no longer forwards them from the auth_request response
  (commit `02883a85`, "don't send auth request identity headers to upstreams"). For NPMPlus set
  `TL_VOIDAUTH_URL=http://<voidauth>:2445` instead: tapo-live asks VoidAuth's `/api/authz/auth-request`
  itself using the browser's session cookie + `X-Original-URL` (30 s cache), so no custom nginx config or
  forwarded headers are needed and identity can't be spoofed from port 5000.
- Classic nginx-snippet setups (headers forwarded): set `TL_PROXY_SECRET` and send `X-Proxy-Secret`.

In NPM/NPMPlus (Advanced tab of the proxy host, snippets per the VoidAuth docs, mounted at
`/config/nginx/snippets/`):

```nginx
include /config/nginx/snippets/auth-location.conf;
location / {
  include /config/nginx/snippets/proxy.conf;
  include /config/nginx/snippets/websockets.conf;
  include /config/nginx/snippets/proxy-auth.conf;   # auth_request + Remote-* headers
  proxy_set_header X-Proxy-Secret "changeme";        # same value as TL_PROXY_SECRET
  proxy_pass $forward_scheme://$server:$port;
}
```

Create a VoidAuth ProxyAuth Domain for the host with the groups allowed to access it (viewers) —
the app itself decides admin rights from the forwarded groups.
- Auth: `admin` / `tapo` (HTTP Basic; the UI also sets an auth cookie for WS/SSE)

## Features

- **WebRTC video/audio** via go2rtc's `tapo://` source (H.264 + PCMA, no transcode).
  `video-rtc`-style WS signalling (`webrtc/offer` ↔ `webrtc/answer`, trickle ICE).
- **Motion-activated ("Auto · on motion")** — default mode. The stream is idle
  (disconnected) until the server's frame-differ detects movement, then the page
  connects on its own and disconnects again ~8 s after motion stops. "Always live"
  overrides it. Motion badge + tab title update; SSE keeps all clients in sync.
- **Intercom push-to-talk** — hold the talk button. First press negotiates a
  `sendonly` mic transceiver via WebRTC renegotiation (go2rtc backchannel →
  camera speaker, PCMA 8 kHz). Later presses just swap the track — no
  renegotiation. Track is stopped on release (mic light goes off).
- **Multiple concurrent viewers** — go2rtc fans out one camera connection to
  any number of WebRTC consumers; viewer count is shown in the header.
- **1080p / 720p** switch (two `tapo://` sources: main + `subtype=1`).
- **Snapshot** button (`/api/snapshot` → go2rtc JPEG).
- **PWA** manifest, mobile layout, dark theme.

## Files

- `/root/tapo-live/server.py` — aiohttp server: auth, WS proxy, SSE, motion detector, REST API
- `/root/tapo-live/static/index.html` + `app.js` — UI + WebRTC client
- `/opt/go2rtc/go2rtc.yaml` — go2rtc config (streams `tapo` and `tapo_sd`)
- `/etc/systemd/system/tapo-live.service`, `/etc/systemd/system/go2rtc-tapo.service`
- `/root/tapo-live/cert.pem`, `key.pem` — self-signed (SAN: <host-ip>, localhost) — not in git
- `/root/tapo-live/config.env` — secrets (`TL_USER`, `TL_PASS`, `CAM_IP`, `CAM_PORT`, `CAM_USER`, `CAM_PASS`), loaded by systemd `EnvironmentFile` — not in git
- `/root/tapo-live/.auth_secret` — HMAC secret for the `tl_auth` cookie (0600) — not in git
- `deploy/` — sanitized examples: `config.env.example`, `go2rtc.yaml.example`, both systemd units

## Deploy with Docker Compose

```bash
git clone https://github.com/jerji/tapo-live.git
cd tapo-live
cp .env.example .env && chmod 600 .env          # fill in TL_* and CAM_* creds
mkdir -p data
openssl req -x509 -newkey rsa:2048 -nodes -keyout data/key.pem -out data/cert.pem -days 825 \
  -subj "/CN=tapo-live" -addext "subjectAltName=IP:<host-ip>,IP:127.0.0.1,DNS:localhost"
docker compose up -d
docker compose logs -f
```

Two services on the compose default bridge network (`tapo-live`): `go2rtc` (`alexxit/go2rtc:latest` — override with `GO2RTC_IMAGE` in `.env`, config mounted at
`/config/go2rtc.yaml`) and `tapo-live` (`ghcr.io/jerji/tapo-live:latest`, built by GitHub Actions from `Dockerfile`
on every push to `main` / `v*` tag — `.github/workflows/docker.yml`). Host ports are set in one place — `.env`: `HTTP_PORT` (5000), `HTTPS_PORT` (5443), `WEBRTC_PORT` (8555);
compose publishes them to the fixed container ports. go2rtc's API (:1984) and RTSP (:8554) stay internal to
the network — tapo-live reaches them at `http://go2rtc:1984` / `rtsp://go2rtc:8554` (`GO2RTC_URL` and
`MOTION_RTSP` compose defaults). `./data` is mounted at `/data` for `cert.pem`, `key.pem` and the cookie
secret.

go2rtc's config (`./go2rtc/go2rtc.yaml`) is **generated automatically** on `docker compose up` by the
one-shot `go2rtc-init` service (`init_go2rtc.py`) from the same `.env`: `CAM_IP`, the uppercase SHA-256 of
`CAM_PASS`, `HOST_LAN_IP` (the docker host's LAN IP), `WEBRTC_PORT`, and any `EXTRA_CANDIDATES`
(`host:port` list, e.g. the public IP/DDNS name:8555 for access from outside — forward that UDP+TCP port). Existing `go2rtc/go2rtc.yaml` is left
alone unless `FORCE_GO2RTC=1` (or you delete it). `deploy/go2rtc.yaml.example` is only a reference for the systemd
install.

Remote access behind the HTTPS proxy: WebRTC media goes direct to `:8555` (LAN only). If
WebRTC fails twice (remote client, nothing reachable) — or the browser can't negotiate a
video track — the page automatically falls back to `GET /api/stream?src=tapo` (go2rtc's
fMP4 proxied by tapo-live), which rides the same HTTPS connection through NPM: all ports
other than 443 can stay closed. That mode has ~1 s latency and no push-to-talk; LAN clients
keep WebRTC with intercom. `EXTRA_CANDIDATES` in `.env` adds public WebRTC candidates for
those who do forward 8555. For full-feature remote access without opening any home port,
set `TURN_URLS` / `TURN_USERNAME` / `TURN_CREDENTIAL` in `.env` (a TURN server, e.g. coturn on
a VPS): the browser gets them via `GET /api/ice` and go2rtc's generated config includes them,
so remote clients connect WebRTC through the relay (DTLS-SRTP end-to-end encrypted, relay sees
only ciphertext) — WebRTC uses 443/TLS on the relay host, home ports stay closed.

Deploy/update: `docker compose pull && docker compose up -d`. The image is public on
GHCR (`ghcr.io/jerji/tapo-live`), no login needed. To build locally from source instead:
`docker build -t ghcr.io/jerji/tapo-live:latest .` then `docker compose up -d`.

## Deploy without Docker (systemd)

Requirements: Python 3.11 venv with `aiohttp`, `onvif-zeep`, `pytapo`; `ffmpeg`; go2rtc binary at `/opt/go2rtc/go2rtc`.

```bash
python3 -m venv venv && venv/bin/pip install aiohttp onvif-zeep pytapo
cp deploy/config.env.example config.env && chmod 600 config.env    # fill in creds
cp deploy/go2rtc.yaml.example /opt/go2rtc/go2rtc.yaml               # fill in hash + IPs
openssl req -x509 -newkey rsa:2048 -nodes -keyout key.pem -out cert.pem -days 825 \
  -subj "/CN=tapo-live" -addext "subjectAltName=IP:<LAN_IP>,IP:127.0.0.1,DNS:localhost"
cp deploy/*.service /etc/systemd/system/ && systemctl daemon-reload
systemctl enable --now go2rtc-tapo tapo-live
```

`CAM_PASS` is required (server exits without it); `TL_PASS` defaults to `tapo` — change it in `config.env`.

## Endpoints (all behind Basic auth)

| Route | Description |
|---|---|
| `/` | UI (sets `tl_auth` cookie) |
| `/api/ws?src=tapo\|tapo_sd` | WebSocket signaling proxy → `go2rtc /api/ws` |
| `/api/events` | SSE: `state` / `motion` / `ping` events |
| `/api/status` | JSON: `active, score, ratio, last_motion, triggers, viewers, now` |
| `/api/snapshot` | JPEG from `tapo_sd` |
| `POST /api/ptz` | `{"direction":"up\|down\|left\|right\|upleft\|upright\|downleft\|downright\|home"}` or `{"action":"stop"}` (ONVIF ContinuousMove; auto-stops after 1.5 s if no stop arrives) |
| `GET /api/presets` | ONVIF presets list |
| `POST /api/presets` | `{"name":"..."}` → save the camera's current position as a new preset; `{"name":"...","token":"..."}` → overwrite that preset's position in place (same token; ONVIF SetPreset with PresetToken) |
| `POST /api/presets/{token}/goto` | ONVIF GotoPreset |
| `PATCH /api/presets/{token}` | `{"name":"..."}` → rename without changing position (ONVIF `SetPreset` always saves the *current* position, so the server drives the camera to the preset, waits for it to settle, then renames; takes ~2 s and briefly moves the camera) |
| `DELETE /api/presets/{token}` | ONVIF RemovePreset |
| `GET /api/audio` | camera `speaker` / `mic` volume (0-100) via pytapo |
| `POST /api/audio` | `{"speaker":0-100}` and/or `{"mic":0-100}` — sets camera speaker/mic volume |
| `GET /api/settings` | `{"privacy":bool,"alarm":bool,"motion":bool}` (camera switches) |
| `POST /api/settings` | toggle any of `privacy` / `alarm` / `motion` (pytapo setPrivacyMode / setAlarm / setMotionDetection) |
| `GET /api/sd` | SD card `status,total,free,percent,type` |
| `GET /api/recordings` | list of dates with recordings (newest first) |
| `GET /api/recordings/{date}` | clips for YYYYMMDD: `{id,start,end,duration,type}` |
| `GET /api/recordings/{date}/{clip}/download` | downloads the clip as MP4 from the SD card via pytapo `Downloader` (slow — streams the whole clip; cached in `/tmp/tapo-recordings/`) |
| `GET /api/recordings/{date}/{clip}/file` | same MP4 served inline (range requests supported) for the in-browser `▶` player modal; concurrent requests dedupe on one download |
| `GET /api/recordings/{date}/{clip}/thumb` | the camera's own JPEG thumbnail for a detection recording (media port 8800, `media_type 2` + `start_time`; 640×360, ~2–4 s first fetch, cached in memory). Only detection recordings (type != 1) have one; timed recordings/unknown start times yield 404 after the timeout. |
| `GET /api/info` | device model / firmware / serial (ONVIF DeviceInformation) |

**Volume controls**: two per-browser sliders on the main panel — **Hear** 0-300% (the received WebRTC audio track runs `MediaStreamAudioSourceNode → GainNode → MediaStreamDestination` and that destination track is what's attached to the `<video>`, so the gain is in the only audio path; "🔇 Hear" button still unmutes) and **Mic** 0-200% (gain on the outgoing mic before the WebRTC backchannel track). The camera's own **Cam speaker** / **Cam mic** levels (pytapo `setSpeakerVolume` / `setMicrophone`, shared by all viewers, stored in the camera) are behind a collapsed `⚙ camera audio levels` details — they're set-once settings (currently speaker 40, mic 100), not per-session controls.

**Extras panel** (`⚙ camera settings & recordings`, collapsed, loaded on open): three toggle buttons (Privacy / Alarm / Motion detect), SD card usage line, and a recordings browser — date `select`, then one row per clip with a thumbnail (click = play), start→end time, duration, a `▶` in-browser player button (modal, plays `/api/recordings/.../file`; first open downloads the clip — a minute or two — later opens are instant) and a `⬇ MP4` download link. Downloaded clips are remuxed with `-movflags +faststart` (pytapo's MP4 has its moov atom at the end, which made browsers hang before playing).

PTZ controls in the UI: d-pad overlay bottom-right of the video (press & hold to move,
⌂ = home) and a button row under the main controls: one button per preset (click = go
to) with a `⋯` action menu next to it — **Rename…**, **Set to current position**
(overwrite location in place, same token/name), **Delete** — plus `＋ Save position`
(prompts for a name and stores the current camera position). Pressing PTZ counts as
interaction, so in auto mode it wakes the stream.

## Motion detector

- Input: `rtsp://127.0.0.1:8554/tapo_sd` via go2rtc's local RTSP server (127.0.0.1:8554 only).
- ffmpeg → `fps=4, scale=160:90`, raw gray 8-bit, 14 400 B/frame.
- Per frame pair: mean |diff| and fraction of pixels with |diff| > 15.
  Idle C200 measured: mean ≈ 0.1 (max 0.69), ratio ≈ 0.0001 (max 0.0008).
  Trigger: mean > 2.5 **or** ratio > 0.01. Hold: 3 s.
- Tune via constants at the top of `server.py` (MEAN_T, RATIO_T, HOLD_S, MOTION_FPS).

## go2rtc config

`/opt/go2rtc/go2rtc.yaml` — the tapo source uses the **cloud password** as an
uppercase SHA-256 hash with `admin`:

```yaml
streams:
  tapo:    tapo://admin:<SHA256UPPER>@<camera-ip>          # 1920x1080 H.264 + PCMA
  tapo_sd: tapo://admin:<SHA256UPPER>@<camera-ip>?subtype=1 # 1280x720, used for motion
```

API/RTSP bound to 127.0.0.1 only; WebRTC media on :8555 (TCP+UDP) with candidate
`<host-ip>:8555`.

## Operations

```bash
systemctl status go2rtc-tapo tapo-live
journalctl -u tapo-live -f
systemctl restart tapo-live      # after editing server.py
systemctl restart go2rtc-tapo    # after editing go2rtc.yaml
curl -u admin:tapo -k https://<host-ip>:5443/api/status
```

TLS is self-signed — open https://<host-ip>:5443/ once and accept the warning
(needed before push-to-talk, since getUserMedia requires HTTPS).

## Notes / limits

- The old Flask dashboard (`/root/tapo-dashboard`, service `tapo-dashboard`) is
  disabled and was not modified; it still owns `static/`, `app.py`, tapotalk.
  Ports 5000/5443 are now used by tapo-live.
- Intercom audio is 8 kHz PCMA end-to-end (camera protocol limit); go2rtc
  resamples the browser's Opus to PCMA.
- Video jitter buffer is Chrome's adaptive one (measured ~0.5 s in headless
  Chrome; `jitterBufferTarget = 100` is set but Chrome ignores it in headless).
