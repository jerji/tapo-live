#!/usr/bin/env python3
"""Tapo Live - low-latency web frontend for the Tapo C200.

Pipeline (everything runs on one box, almost no CPU):

    browser  --wss-->  tapo-live (this aiohttp server)  --ws-->  go2rtc (127.0.0.1:1984)
       |                                                              |
       +<------------------- WebRTC (H.264 + PCMA, no transcode) ----+
                                                                     |
                                                      tapo:// source -> camera (CAM_IP)
    motion:  ffmpeg pulls rtsp://127.0.0.1:8554/tapo_sd (720p)
             4 fps -> 160x90 gray -> frame diff -> SSE to all clients

Endpoints (Basic auth, admin/tapo by default):
    GET  /                    UI
    GET  /api/ws?src=tapo     WebSocket <-> go2rtc WebRTC signalling proxy
    GET  /api/events          Server-Sent Events (motion state)
    GET  /api/status          JSON status (motion, viewers)
    GET  /api/snapshot        JPEG snapshot
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import ssl
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import unquote

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
CERT = Path(os.environ.get("TL_CERT_PATH", str(HERE / "cert.pem")))
KEY = Path(os.environ.get("TL_KEY_PATH", str(HERE / "key.pem")))
AUTH_SECRET_FILE = Path(os.environ.get("TL_AUTH_SECRET_PATH", str(HERE / ".auth_secret")))
# TL_AUTH: "1" (default) = built-in Basic-auth cookie; "0" = no auth;
# "voidauth" = VoidAuth ProxyAuth: the browser's session cookie is verified against VoidAuth's /api/authz/auth-request endpoint
# (TL_VOIDAUTH_URL) which returns Remote-User / Remote-Groups.
_AUTH_RAW = os.environ.get("TL_AUTH", "1").strip().lower()
if _AUTH_RAW in ("0", "false", "no", "off", ""):
    AUTH_MODE = "off"
elif _AUTH_RAW in ("voidauth", "proxy"):
    AUTH_MODE = "voidauth"
else:
    AUTH_MODE = "basic"
AUTH_ENABLED = AUTH_MODE != "off"
# Docker stack: tapo-live generates go2rtc's config at startup (shared ./go2rtc volume).
GO2RTC_CONFIG_PATH = os.environ.get("GO2RTC_CONFIG_PATH", "").strip()
if GO2RTC_CONFIG_PATH:
    _cfg_log = logging.getLogger("tapo-live")
    try:
        import init_go2rtc
        init_go2rtc.main(GO2RTC_CONFIG_PATH)
    except SystemExit as _e:
        if _e.code not in (0, None):
            _cfg_log.warning("init_go2rtc: %s", _e.code)
    except Exception:  # noqa: BLE001
        _cfg_log.exception("init_go2rtc failed")

# VoidAuth base URL, e.g. http://voidauth:2445 (required for TL_AUTH=voidauth)
VOIDAUTH_URL = os.environ.get("TL_VOIDAUTH_URL", "").rstrip("/")
VOIDAUTH_TTL = 30.0
_vo_cache: dict = {}
ADMIN_GROUPS = {g.strip() for g in os.environ.get("TL_ADMIN_GROUPS", "tapo_admins,auth_admins").split(",") if g.strip()}
ADMIN_USERS = {u.strip() for u in os.environ.get("TL_ADMIN_USERS", "").split(",") if u.strip()}

TL_USER = os.environ.get("TL_USER", "admin")
TL_PASS = os.environ.get("TL_PASS", "tapo")
GO2RTC = os.environ.get("GO2RTC_URL", "http://127.0.0.1:1984").rstrip("/")
MOTION_RTSP = os.environ.get("MOTION_RTSP", "rtsp://127.0.0.1:8554/tapo_sd")
ALLOWED_SRC = {"tapo", "tapo_sd"}

# PTZ (ONVIF) — same credentials the old dashboard used.
CAM_IP = os.environ.get("CAM_IP", "")
CAM_PORT = int(os.environ.get("CAM_PORT", "2020"))
CAM_USER = os.environ.get("CAM_USER", "admin")
CAM_PASS = os.environ.get("CAM_PASS", "")
if not CAM_PORT or not CAM_IP:
    raise SystemExit("CAM_IP is not set (put it in /root/tapo-live/config.env or the environment)")
if not CAM_PASS:
    raise SystemExit("CAM_PASS is not set (put it in /root/tapo-live/config.env or the environment)")
PTZ_SPEED = 0.5
PTZ_AUTO_STOP_S = 1.5  # safety net if a client releases the button without sending stop

_ptz_obj = None
_ptz_lock = threading.RLock()


def _ptz_cam():
    """Lazy ONVIF init (blocking; call from a worker thread)."""
    global _ptz_obj
    if _ptz_obj is None:
        from onvif import ONVIFCamera
        cam = ONVIFCamera(CAM_IP, CAM_PORT, CAM_USER, CAM_PASS)
        ptz = cam.create_ptz_service()
        media = cam.create_media_service()
        token = media.GetProfiles()[0].token
        _ptz_obj = (cam, ptz, media, token)
    return _ptz_obj


def _ptz_move(pan: float, tilt: float) -> None:
    with _ptz_lock:
        _, ptz, _, token = _ptz_cam()
        req = ptz.create_type("ContinuousMove")
        req.ProfileToken = token
        req.Velocity = {"PanTilt": {"x": pan, "y": tilt}, "Zoom": {"x": 0.0}}
        ptz.ContinuousMove(req)


def _ptz_stop() -> None:
    with _ptz_lock:
        _, ptz, _, token = _ptz_cam()
        ptz.Stop({"ProfileToken": token})


def _ptz_home() -> None:
    with _ptz_lock:
        _, ptz, _, token = _ptz_cam()
        req = ptz.create_type("AbsoluteMove")
        req.ProfileToken = token
        req.Position = {"PanTilt": {"x": 0.0, "y": 0.0}, "Zoom": {"x": 0.0}}
        ptz.AbsoluteMove(req)


def _ptz_presets() -> list[dict]:
    with _ptz_lock:
        _, ptz, _, token = _ptz_cam()
        return [{"token": str(p.token), "name": p.Name or str(p.token)}
                for p in ptz.GetPresets({"ProfileToken": token})]


def _ptz_goto(token: str) -> bool:
    with _ptz_lock:
        _, ptz, _, prof = _ptz_cam()
        if token not in {str(p.token) for p in ptz.GetPresets({"ProfileToken": prof})}:
            return False
        req = ptz.create_type("GotoPreset")
        req.ProfileToken = prof
        req.PresetToken = token
        ptz.GotoPreset(req)
        return True


def _ptz_save(name: str, token: str | None = None) -> tuple[str, bool]:
    """Save current camera position as a preset (or rename/overwrite an existing one)."""
    with _ptz_lock:
        _, ptz, _, prof = _ptz_cam()
        name = (name or "").strip()
        if not name:
            raise ValueError("name required")
        existing = {str(p.token): (p.Name or "") for p in ptz.GetPresets({"ProfileToken": prof})}
        updated = False
        if token is None:
            # same name -> overwrite that preset instead of creating a duplicate
            for t, n in existing.items():
                if n == name:
                    token = t
                    break
        req = {"ProfileToken": prof, "PresetName": name}
        if token:
            if token not in existing:
                raise KeyError("unknown preset")
            req["PresetToken"] = token
            updated = True
        res = ptz.SetPreset(req)
        new_token = str(getattr(res, "token", res)) if res is not None else token
        return new_token, updated


def _ptz_rename(token: str, name: str) -> bool:
    """Rename a preset without changing its position.

    ONVIF SetPreset with a PresetToken always saves the *current* camera
    position, so we first drive the camera to the preset, wait for it to
    settle, then SetPreset with the new name (position == preset -> kept).
    """
    with _ptz_lock:
        _, ptz, _, prof = _ptz_cam()
        presets = {str(p.token): (p.Name or "") for p in ptz.GetPresets({"ProfileToken": prof})}
        if token not in presets:
            return False
        name = (name or "").strip()[:40]
        if not name:
            raise ValueError("name required")
        if name == presets[token]:
            return True
        go = ptz.create_type("GotoPreset")
        go.ProfileToken = prof
        go.PresetToken = token
        ptz.GotoPreset(go)
        # wait for the move to finish: position stable across polls
        last = None
        stable = 0
        deadline = time.time() + 4.0
        while time.time() < deadline:
            time.sleep(0.25)
            try:
                st = ptz.GetStatus({"ProfileToken": prof})
                cur = (round(st.Position.PanTilt.x, 3), round(st.Position.PanTilt.y, 3))
            except Exception:
                cur = None
            stable = stable + 1 if cur is not None and cur == last else 0
            last = cur
            if stable >= 2:
                break
        req = ptz.create_type("SetPreset")
        req.ProfileToken = prof
        req.PresetToken = token
        req.PresetName = name
        ptz.SetPreset(req)
        return True


def _ptz_remove(token: str) -> bool:
    with _ptz_lock:
        _, ptz, _, prof = _ptz_cam()
        if token not in {str(p.token) for p in ptz.GetPresets({"ProfileToken": prof})}:
            return False
        ptz.RemovePreset({"ProfileToken": prof, "PresetToken": token})
        return True


# ── audio levels (camera speaker / camera microphone, via pytapo) ────────────
_tapo_obj = None
_tapo_lock = threading.RLock()


def _tapo():
    global _tapo_obj
    if _tapo_obj is None:
        from pytapo import Tapo
        _tapo_obj = Tapo(CAM_IP, CAM_USER, CAM_PASS, controlPort=443)
    return _tapo_obj


# Separate persistent client for media-port work (downloads / thumbnails): the
# media server wants user "admin" + cloud password. Kept alive so we don't log
# in to the camera on every request (the camera rate-limits repeated logins
# with "Invalid authentication data").
_media_tapo_obj = None
_media_lock = threading.RLock()


def _media_tapo():
    global _media_tapo_obj
    if _media_tapo_obj is None:
        from pytapo import Tapo
        _media_tapo_obj = Tapo(CAM_IP, "admin", CAM_PASS, CAM_PASS, controlPort=443)
    return _media_tapo_obj


def _audio_read_locked() -> dict:
    cfg = _tapo().getAudioConfig() or {}
    ac = cfg.get("audio_config", {})
    spk = ac.get("speaker", {}) or {}
    mic = ac.get("microphone", {}) or {}
    return {
        "speaker": int(float(spk.get("volume", 0) or 0)),
        "mic": int(float(mic.get("volume", 0) or 0)),
        "mic_mute": mic.get("mute", "off"),
        "speaker_mute": spk.get("mute", "off"),
    }


def _audio_get() -> dict:
    with _tapo_lock:
        return _audio_read_locked()


def _audio_set(speaker=None, mic=None) -> dict:
    with _tapo_lock:
        t = _tapo()
        if speaker is not None:
            t.setSpeakerVolume(int(speaker))
        if mic is not None:
            t.setMicrophone(volume=int(mic))
        return _audio_read_locked()


# ── camera switches (privacy / alarm / motion) + SD card + recordings ────────
REC_DIR = "/tmp/tapo-recordings"


def _bool(v) -> bool:
    return str(v).lower() in ("on", "true", "1", "yes")


def _settings_get_locked() -> dict:
    t = _tapo()
    p = t.getPrivacyMode() or {}
    a = t.getAlarm() or {}
    m = t.getMotionDetection() or {}
    return {
        "privacy": _bool(p.get("enabled", "off")),
        "alarm": _bool(a.get("enabled", "off")),
        "motion": _bool(m.get("enabled", "off")),
    }


def _settings_get() -> dict:
    with _tapo_lock:
        return _settings_get_locked()


def _settings_set(privacy=None, alarm=None, motion=None) -> dict:
    with _tapo_lock:
        t = _tapo()
        if privacy is not None:
            t.setPrivacyMode(bool(privacy))
        if alarm is not None:
            t.setAlarm(bool(alarm))
        if motion is not None:
            t.setMotionDetection(bool(motion))
        return _settings_get_locked()


def _parse_bytes(v):
    """Parse Tapo space strings like '29527900160B' or '27.5GB' into bytes."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().upper()
    mult = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4,
            "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3, "TIB": 1024**4}
    for suf in ("TIB", "GIB", "MIB", "KIB", "TB", "GB", "MB", "KB", "B"):
        if s.endswith(suf):
            try:
                return int(float(s[:-len(suf)].strip()) * mult[suf])
            except ValueError:
                return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _sd_info() -> dict:
    with _tapo_lock:
        sd = _tapo().getSDCard()
    if not sd:
        return {"status": "no_sd"}
    info = (sd[0] or {}).get("hd_info_1", {}) or {}
    total_b = _parse_bytes(info.get("total_space_accurate")) or _parse_bytes(info.get("total_space"))
    free_b = _parse_bytes(info.get("free_space_accurate")) or _parse_bytes(info.get("free_space"))
    percent = info.get("percent")
    # The camera's own percent field is unreliable (reports "0" on a full card);
    # compute used% from the byte counts instead.
    if total_b and free_b is not None:
        percent = round((total_b - free_b) / total_b * 100, 1)
    return {
        "status": info.get("status", "unknown"),
        "total": info.get("total_space"),
        "free": info.get("free_space"),
        "total_bytes": total_b,
        "free_bytes": free_b,
        "percent": percent,
        "type": info.get("type"),
    }


def _recording_dates() -> list[str]:
    with _tapo_lock:
        recs = _tapo().getRecordingsList() or []
    dates = []
    for r in recs:
        for v in r.values():
            if isinstance(v, dict) and "date" in v:
                dates.append(str(v["date"]))
    return sorted(set(dates), reverse=True)


def _recording_clips(date: str) -> list[dict]:
    with _tapo_lock:
        recs = _tapo().getRecordings(date) or []
    clips = []
    for r in recs:
        for k, v in r.items():
            start = int(v.get("startTime", 0) or 0)
            end = int(v.get("endTime", 0) or 0)
            clips.append({"id": k, "start": start, "end": end,
                          "duration": max(0, end - start), "type": v.get("vedio_type", 0)})
    clips.sort(key=lambda c: c["start"])
    return clips


def _download_clip(date: str, clip_id: str) -> str | None:
    """Download a clip from the SD card (blocking; call from a worker thread).

    Uses the persistent media client (_media_tapo) so a long download doesn't
    hold _tapo_lock and doesn't trigger a fresh login per request.
    """
    from pytapo.media_stream.downloader import Downloader

    with _media_lock:
        t = _media_tapo()
        recs = t.getRecordings(date) or []
        target = None
        for r in recs:
            if clip_id in r:
                target = r[clip_id]
                break
        if not target:
            return None
        tc = t.getTimeCorrection()
    os.makedirs(REC_DIR, exist_ok=True)
    try:
        now = time.time()
        for fn in os.listdir(REC_DIR):
            p = os.path.join(REC_DIR, fn)
            if os.path.isfile(p) and now - os.path.getmtime(p) > 86400:
                os.remove(p)
    except OSError:
        pass
    fname = f"{date}_{clip_id}.mp4"
    out = os.path.join(REC_DIR, fname)

    async def _run() -> None:
        # NB: Downloader concatenates outputDirectory + fileName directly, so the
        # directory must end with a slash.
        dl = Downloader(t, target["startTime"], target["endTime"], tc, REC_DIR + "/",
                        None, True, 50, fileName=fname)
        async for _ in dl.download():
            pass

    asyncio.run(_run())
    if os.path.exists(out):
        # pytapo's mp4 has the moov atom at the end; remux with faststart so
        # browsers can play/seek it immediately over range requests.
        tmp = out + ".fast.mp4"
        try:
            r = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", out, "-c", "copy",
                 "-movflags", "+faststart", tmp],
                capture_output=True, timeout=120,
            )
            if r.returncode == 0 and os.path.exists(tmp):
                os.replace(tmp, out)
            elif os.path.exists(tmp):
                os.remove(tmp)
        except Exception as e:  # noqa: BLE001
            log.warning("faststart remux failed: %s", e)
        return out
    return None


_THUMB_CACHE: dict[str, bytes] = {}
_THUMB_CACHE_MAX = 200


def _fetch_recording_thumb(start_time: int, timeout: float = 6.0) -> bytes | None:
    """Fetch the camera's own JPEG thumbnail for a detection recording.

    The camera keeps a thumbnail per detection-triggered recording (video_type != 1)
    and serves it on the media port (8800) with the same download request shape but
    media_type 2 and only a start_time. Timed/continuous recordings and unknown
    start times get no answer (timeout).
    """
    from pytapo.media_stream._utils import StreamType

    with _media_lock:
        t = _media_tapo()

        async def _run() -> bytes | None:
            ms = await asyncio.to_thread(t.getMediaSession, StreamType.Download)
            cid = await asyncio.to_thread(t.getUserID)
            ms.set_window_size(50)
            async with ms:
                payload = json.dumps({
                    "type": "request", "seq": 1,
                    "params": {
                        "download": {
                            "client_id": cid, "channels": [0], "media_type": 2,
                            "start_time": str(start_time), "player_id": t.playerID,
                        },
                        "method": "get",
                    },
                })
                image = None
                stream = ms.transceive(payload, no_data_timeout=timeout)
                try:
                    async for resp in stream:
                        if resp.mimetype == "image/jpeg":
                            image = bytes(resp.plaintext)
                        elif resp.mimetype == "application/json":
                            try:
                                data = json.loads(resp.plaintext.decode())
                            except Exception:
                                continue
                            params = data.get("params") or {}
                            if data.get("type") == "response" and params.get("error_code", 0) not in (0, None):
                                break
                            if params.get("event_type") == "stream_status" and params.get("status") == "finished":
                                break
                finally:
                    try:
                        await stream.aclose()
                    except Exception:
                        pass
                return image

        return asyncio.run(_run())


def _device_info() -> dict:
    with _ptz_lock:
        cam, _, _, _ = _ptz_cam()
        info = cam.devicemgmt.GetDeviceInformation()
        return {"manufacturer": info.Manufacturer, "model": info.Model,
                "firmware": info.FirmwareVersion, "serial": info.SerialNumber}

# Motion detector tuning. Calibrated on an idle C200: mean abs diff ~0.1
# (max 0.7), changed-pixel ratio ~0.0001 (max 0.0008). Thresholds leave a
# wide margin without tripping on sensor noise.
FRAME_W, FRAME_H = 160, 90
MOTION_FPS = 4
DIFF_PIXEL = 15        # per-pixel delta that counts as "changed"
MEAN_T = 2.5           # mean |diff| over whole frame
RATIO_T = 0.01         # fraction of changed pixels (1%)
HOLD_S = 3.0           # motion stays "active" this long after last hit

log = logging.getLogger("tapo-live")

# ── auth ─────────────────────────────────────────────────────────────────────


def _secret() -> bytes:
    path = AUTH_SECRET_FILE
    if path.exists():
        return path.read_bytes().strip()
    s = secrets.token_hex(32).encode()
    path.write_bytes(s)
    os.chmod(path, 0o600)
    return s


_SECRET = _secret() if AUTH_MODE == "basic" else b""


def auth_token() -> str:
    return hmac.new(_SECRET, f"{TL_USER}:{TL_PASS}".encode(), hashlib.sha256).hexdigest()


def is_authed(request: web.Request) -> bool:
    hdr = request.headers.get("Authorization", "")
    if hdr.startswith("Basic "):
        try:
            dec = base64.b64decode(hdr[6:]).decode()
        except Exception:
            dec = ""
        if hmac.compare_digest(dec, f"{TL_USER}:{TL_PASS}"):
            return True
    return hmac.compare_digest(request.cookies.get("tl_auth", ""), auth_token())


def _ident_from_headers(user: str, raw_groups: str):
    groups = [unquote(g.strip()) for g in raw_groups.split(",") if g.strip()]
    admin = user in ADMIN_USERS or bool(set(groups) & ADMIN_GROUPS)
    return {"user": user, "groups": groups, "admin": admin}


async def _voidauth_identity(request: web.Request):
    """Ask VoidAuth's auth-request endpoint about the browser's session cookie.

    Sends the client's Cookie + X-Original-URL (VoidAuth matches the ProxyAuth domain
    against that URL) and reads Remote-User / Remote-Groups from the 200 response.
    Returns (identity, redirect_url): when not logged in VoidAuth answers 401 with a
    Location header pointing at its login flow, which we can hand to the browser.
    """
    cookie = request.headers.get("Cookie", "")
    client = request.app.get("client")
    if client is None or not VOIDAUTH_URL:
        return None, None
    host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or request.host or ""
    proto = request.headers.get("X-Forwarded-Proto") or ("https" if request.secure else "http")
    url = f"{proto}://{host}{request.raw_path}"
    key = hashlib.sha256((cookie + "|" + host).encode()).digest()
    now = time.time()
    hit = _vo_cache.get(key)
    if cookie and hit and hit[0] > now:
        return hit[1], None
    try:
        hdrs = {"X-Original-URL": url}
        if cookie:
            hdrs["Cookie"] = cookie
        xff = request.headers.get("X-Forwarded-For") or request.remote or ""
        if xff:
            hdrs["X-Forwarded-For"] = xff
        async with client.get(f"{VOIDAUTH_URL}/api/authz/auth-request", headers=hdrs,
                              allow_redirects=False, timeout=ClientTimeout(total=4)) as r:
            if r.status != 200:
                return None, r.headers.get("Location")
            user = r.headers.get("Remote-User", "").strip()
            if not user:
                return None, None
            ident = _ident_from_headers(user, r.headers.get("Remote-Groups", ""))
    except Exception as e:  # noqa: BLE001
        log.debug("voidauth auth-request: %s", e)
        return None, None
    if len(_vo_cache) > 1024:
        _vo_cache.clear()
    if cookie:
        _vo_cache[key] = (now + VOIDAUTH_TTL, ident)
    return ident, None


def _is_admin_route(request: web.Request) -> bool:
    """Camera-modifying actions: only admins in voidauth mode."""
    path, method = request.path, request.method
    if method == "POST" and path in ("/api/settings", "/api/audio", "/api/presets"):
        return True
    if method in ("PATCH", "DELETE") and path.startswith("/api/presets/"):
        return True
    return False


@web.middleware
async def auth_mw(request: web.Request, handler):
    if AUTH_MODE == "voidauth":
        ident, redirect = await _voidauth_identity(request) if VOIDAUTH_URL else (None, None)
        if not ident:
            # Not logged in: send browsers to VoidAuth's login flow (401 Location),
            # API/fetch callers just get 401.
            if redirect and request.method == "GET" and not request.path.startswith("/api/"):
                return web.Response(status=302, headers={"Location": redirect})
            return web.Response(status=401, text="Auth required")
        request["identity"] = ident
        if _is_admin_route(request) and not ident["admin"]:
            return web.json_response({"ok": False, "error": "admin required"}, status=403)
        return await handler(request)
    if AUTH_MODE == "basic" and not is_authed(request):
        return web.Response(
            status=401,
            text="Auth required",
            headers={"WWW-Authenticate": 'Basic realm="Tapo Live"'},
        )
    return await handler(request)


# ── motion state + SSE fan-out ───────────────────────────────────────────────

motion = {
    "active": False,
    "score": 0.0,
    "ratio": 0.0,
    "last_motion": 0.0,   # epoch of last trigger
    "triggers": 0,
}
subs: set[asyncio.Queue] = set()
subs_last = 0.0          # last time a UI page was connected (SSE /api/events)
IDLE_GRACE = 30.0        # keep the motion stream this long after the last viewer leaves


def broadcast(msg: dict) -> None:
    for q in list(subs):
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            pass


def frame_score(a: bytes, b: bytes) -> tuple[float, float]:
    s = 0
    c = 0
    for x, y in zip(a, b):
        d = x - y if x > y else y - x
        s += d
        if d > DIFF_PIXEL:
            c += 1
    n = len(a)
    return s / n, c / n


async def motion_loop() -> None:
    """Pull the 720p sub-stream through go2rtc's local RTSP server and diff frames."""
    global subs_last
    nbytes = FRAME_W * FRAME_H
    delay = 2.0  # reconnect backoff when the stream/camera is down (2 -> 30 s)
    while True:
        # Motion detection pulls the camera's 720p substream continuously — only keep
        # it alive while a UI page is open (SSE /api/events). With nobody watching (or
        # after IDLE_GRACE), don't touch the camera at all.
        if subs:
            subs_last = time.time()
        elif time.time() - subs_last > IDLE_GRACE:
            if motion["active"]:
                motion["active"] = False
            delay = 2.0
            await asyncio.sleep(2)
            continue
        proc = None
        got_frames = False
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-fflags", "nobuffer",
                "-i", MOTION_RTSP,
                "-vf", f"fps={MOTION_FPS},scale={FRAME_W}:{FRAME_H}",
                "-f", "rawvideo", "-pix_fmt", "gray", "-",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            prev = None
            last_hit = 0.0
            while True:
                buf = await proc.stdout.readexactly(nbytes)
                got_frames = True
                if prev is not None:
                    mean, ratio = frame_score(prev, buf)
                    motion["score"] = round(mean, 2)
                    motion["ratio"] = round(ratio, 4)
                    now = time.time()
                    if mean > MEAN_T or ratio > RATIO_T:
                        last_hit = now
                        if not motion["active"]:
                            motion["active"] = True
                            motion["last_motion"] = now
                            motion["triggers"] += 1
                            broadcast({"type": "motion", "active": True, "ts": now,
                                       "score": mean, "ratio": ratio})
                    elif motion["active"] and now - last_hit > HOLD_S:
                        motion["active"] = False
                        broadcast({"type": "motion", "active": False, "ts": now})
                prev = buf
        except asyncio.IncompleteReadError:
            pass  # ffmpeg exited / stream dropped
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("motion loop error: %s", e)
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
        if got_frames:
            delay = 2.0
        else:
            delay = min(delay * 1.5, 30.0)
        await asyncio.sleep(delay)


# ── handlers ─────────────────────────────────────────────────────────────────


async def index(request: web.Request) -> web.StreamResponse:
    resp = web.FileResponse(STATIC / "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    if AUTH_MODE == "basic":
        resp.set_cookie("tl_auth", auth_token(), httponly=True, samesite="Lax",
                        secure=request.secure, max_age=86400 * 30)
    return resp


async def api_status(request: web.Request) -> web.Response:
    viewers = None
    try:
        async with request.app["client"].get(f"{GO2RTC}/api/streams", timeout=None) as r:
            data = await r.json(content_type=None)
        viewers = sum(
            1
            for k, v in data.items() if k in ALLOWED_SRC
            for c in (v.get("consumers") or [])
            if c.get("format_name") == "webrtc"
        )
    except Exception as e:  # noqa: BLE001
        log.debug("status: go2rtc unreachable: %s", e)
    out = dict(motion)
    out["now"] = time.time()
    out["viewers"] = viewers
    return web.json_response(out)


async def api_snapshot(request: web.Request) -> web.Response:
    try:
        async with request.app["client"].get(
            f"{GO2RTC}/api/frame.jpeg", params={"src": "tapo_sd"}, timeout=None
        ) as r:
            if r.status != 200:
                return web.Response(status=502, text="snapshot failed")
            body = await r.read()
        return web.Response(body=body, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})
    except Exception as e:  # noqa: BLE001
        return web.Response(status=502, text=f"snapshot failed: {e}")


def _ice_servers() -> list:
    """TURN/STUN servers for the browser's RTCPeerConnection, from TURN_* env vars.
    TURN_URLS: comma/space separated (e.g. turns:turn.example.net:443?transport=tcp)."""
    urls = [u for u in os.environ.get("TURN_URLS", "").replace(",", " ").split() if u]
    if not urls:
        return []
    srv = {"urls": urls}
    if os.environ.get("TURN_USERNAME"):
        srv["username"] = os.environ["TURN_USERNAME"]
    if os.environ.get("TURN_CREDENTIAL"):
        srv["credential"] = os.environ["TURN_CREDENTIAL"]
    return [srv]


async def api_ice(request: web.Request) -> web.Response:
    return web.json_response({"iceServers": _ice_servers()})


async def manifest(request: web.Request) -> web.StreamResponse:
    resp = web.FileResponse(STATIC / "manifest.json", headers={"Cache-Control": "no-cache"})
    resp.headers["Content-Type"] = "application/manifest+json"
    return resp


async def sw_js(request: web.Request) -> web.StreamResponse:
    resp = web.FileResponse(STATIC / "sw.js", headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})
    resp.headers["Content-Type"] = "application/javascript"
    return resp


async def api_stream(request: web.Request) -> web.StreamResponse:
    """/api/stream?src=tapo — HTTP fallback of go2rtc's fMP4 stream, proxied through
    this server so plain HTTPS reverse proxies (NPM) can carry the video: no WebRTC
    UDP port needed, works from anywhere behind the proxy. Higher latency (~1 s),
    no push-to-talk (intercom needs WebRTC)."""
    src = request.query.get("src", "tapo")
    if src not in ALLOWED_SRC:
        raise web.HTTPForbidden(text="unknown stream")
    client = request.app["client"]
    try:
        up = await client.get(f"{GO2RTC}/api/stream.mp4", params={"src": src}, timeout=None)
    except Exception as e:  # noqa: BLE001
        return web.Response(status=502, text=f"stream failed: {e}")
    if up.status != 200:
        up.close()
        return web.Response(status=502, text="stream failed")
    resp = web.StreamResponse(status=200, headers={
        "Content-Type": up.headers.get("Content-Type", "video/mp4"),
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",   # nginx (NPM) must not buffer the live fMP4
    })
    await resp.prepare(request)
    try:
        async for chunk in up.content.iter_chunked(64 * 1024):
            await resp.write(chunk)
    except (ConnectionResetError, asyncio.CancelledError, Exception):
        pass
    finally:
        up.close()
    return resp


async def api_events(request: web.Request) -> web.StreamResponse:
    q: asyncio.Queue = asyncio.Queue(maxsize=64)
    subs.add(q)
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })
    await resp.prepare(request)
    try:
        hello = {"type": "state", **motion, "now": time.time()}
        await resp.write(f"data: {json.dumps(hello)}\n\n".encode())
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), 15)
            except asyncio.TimeoutError:
                msg = {"type": "ping", "now": time.time()}
            await resp.write(f"data: {json.dumps(msg)}\n\n".encode())
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        subs.discard(q)
    return resp


async def api_ws(request: web.Request) -> web.WebSocketResponse:
    src = request.query.get("src", "tapo")
    if src not in ALLOWED_SRC:
        raise web.HTTPForbidden(text="unknown stream")
    client_ws = web.WebSocketResponse(heartbeat=None, max_msg_size=0)
    await client_ws.prepare(request)
    up_url = f"{GO2RTC}/api/ws?src={src}"
    try:
        async with request.app["client"].ws_connect(up_url, heartbeat=None, max_msg_size=0) as up:
            async def c2u() -> None:
                async for m in client_ws:
                    if m.type == WSMsgType.TEXT:
                        await up.send_str(m.data)
                    elif m.type == WSMsgType.BINARY:
                        await up.send_bytes(m.data)

            async def u2c() -> None:
                async for m in up:
                    if m.type == WSMsgType.TEXT:
                        await client_ws.send_str(m.data)
                    elif m.type == WSMsgType.BINARY:
                        await client_ws.send_bytes(m.data)

            t1 = asyncio.create_task(c2u())
            t2 = asyncio.create_task(u2c())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, asyncio.CancelledError):
                    log.debug("ws proxy task: %r", exc)
    except Exception as e:  # noqa: BLE001
        log.debug("ws proxy error: %s", e)
    finally:
        if not client_ws.closed:
            await client_ws.close()
    return client_ws


_PTZ_DIRS = {
    "up": (0.0, PTZ_SPEED), "down": (0.0, -PTZ_SPEED),
    "left": (-PTZ_SPEED, 0.0), "right": (PTZ_SPEED, 0.0),
    "upleft": (-PTZ_SPEED, PTZ_SPEED), "upright": (PTZ_SPEED, PTZ_SPEED),
    "downleft": (-PTZ_SPEED, -PTZ_SPEED), "downright": (PTZ_SPEED, -PTZ_SPEED),
}
_ptz_stop_handle = None


async def api_ptz(request: web.Request) -> web.Response:
    """direction=up|down|left|right|upleft|upright|downleft|downright|home, or action=stop."""
    global _ptz_stop_handle
    try:
        data = await request.json()
    except Exception:
        data = {}
    direction = data.get("direction") or data.get("action") or "stop"
    try:
        if direction == "home":
            if _ptz_stop_handle:
                _ptz_stop_handle.cancel()
                _ptz_stop_handle = None
            await asyncio.to_thread(_ptz_home)
            return web.json_response({"ok": True})
        if direction in _PTZ_DIRS:
            pan, tilt = _PTZ_DIRS[direction]
            await asyncio.to_thread(_ptz_move, pan, tilt)
            if _ptz_stop_handle:
                _ptz_stop_handle.cancel()
            _ptz_stop_handle = asyncio.get_running_loop().call_later(
                PTZ_AUTO_STOP_S, lambda: asyncio.ensure_future(asyncio.to_thread(_ptz_stop)))
            return web.json_response({"ok": True, "direction": direction})
        if _ptz_stop_handle:
            _ptz_stop_handle.cancel()
            _ptz_stop_handle = None
        await asyncio.to_thread(_ptz_stop)
        return web.json_response({"ok": True, "stopped": True})
    except Exception as e:  # noqa: BLE001
        log.warning("ptz: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def api_presets(request: web.Request) -> web.Response:
    try:
        presets = await asyncio.to_thread(_ptz_presets)
    except Exception as e:  # noqa: BLE001
        log.warning("presets: %s", e)
        presets = []
    return web.json_response({"presets": presets})


async def api_preset_goto(request: web.Request) -> web.Response:
    token = request.match_info["token"]
    try:
        ok = await asyncio.to_thread(_ptz_goto, token)
    except Exception as e:  # noqa: BLE001
        log.warning("goto preset: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    if not ok:
        return web.json_response({"ok": False, "error": "unknown preset"}, status=404)
    return web.json_response({"ok": True})


async def api_preset_save(request: web.Request) -> web.Response:
    """Save the camera's current position as a preset: {"name": "...", optional "token": "..."}."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    name = (data.get("name") or "").strip()[:40]
    token = data.get("token")
    if not name:
        return web.json_response({"ok": False, "error": "name required"}, status=400)
    try:
        new_token, updated = await asyncio.to_thread(_ptz_save, name, token)
    except KeyError:
        return web.json_response({"ok": False, "error": "unknown preset"}, status=404)
    except Exception as e:  # noqa: BLE001
        log.warning("save preset: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    return web.json_response({"ok": True, "token": new_token, "name": name, "updated": updated})


async def api_preset_rename(request: web.Request) -> web.Response:
    """Rename a preset without changing its position (briefly moves the camera there first)."""
    token = request.match_info["token"]
    try:
        data = await request.json()
    except Exception:
        data = {}
    name = (data.get("name") or "").strip()[:40]
    if not name:
        return web.json_response({"ok": False, "error": "name required"}, status=400)
    try:
        ok = await asyncio.to_thread(_ptz_rename, token, name)
    except Exception as e:  # noqa: BLE001
        log.warning("rename preset: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    if not ok:
        return web.json_response({"ok": False, "error": "unknown preset"}, status=404)
    return web.json_response({"ok": True, "token": token, "name": name})


async def api_preset_delete(request: web.Request) -> web.Response:
    token = request.match_info["token"]
    try:
        ok = await asyncio.to_thread(_ptz_remove, token)
    except Exception as e:  # noqa: BLE001
        log.warning("delete preset: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    if not ok:
        return web.json_response({"ok": False, "error": "unknown preset"}, status=404)
    return web.json_response({"ok": True})


async def api_audio(request: web.Request) -> web.Response:
    """GET: camera speaker/mic levels. POST {"speaker":0-100, "mic":0-100}: set them."""
    try:
        if request.method == "POST":
            try:
                data = await request.json()
            except Exception:
                data = {}
            spk = data.get("speaker")
            mic = data.get("mic")
            spk = None if spk is None else max(0, min(100, int(spk)))
            mic = None if mic is None else max(0, min(100, int(mic)))
            if spk is None and mic is None:
                return web.json_response({"ok": False, "error": "speaker or mic required"}, status=400)
            state = await asyncio.to_thread(_audio_set, spk, mic)
            return web.json_response({"ok": True, **state})
        state = await asyncio.to_thread(_audio_get)
        return web.json_response({"ok": True, **state})
    except Exception as e:  # noqa: BLE001
        log.warning("audio: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def api_settings(request: web.Request) -> web.Response:
    """/api/settings -> {privacy, alarm, motion}. POST {"privacy":bool} etc. to toggle."""
    try:
        if request.method == "POST":
            try:
                data = await request.json()
            except Exception:
                data = {}
            kw = {}
            for k in ("privacy", "alarm", "motion"):
                if k in data:
                    kw[k] = bool(data[k])
            if not kw:
                return web.json_response({"ok": False, "error": "privacy, alarm or motion required"}, status=400)
            state = await asyncio.to_thread(_settings_set, kw.get("privacy"), kw.get("alarm"), kw.get("motion"))
            return web.json_response({"ok": True, **state})
        state = await asyncio.to_thread(_settings_get)
        return web.json_response({"ok": True, **state})
    except Exception as e:  # noqa: BLE001
        log.warning("settings: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def api_sd(request: web.Request) -> web.Response:
    try:
        info = await asyncio.to_thread(_sd_info)
        return web.json_response({"ok": True, **info})
    except Exception as e:  # noqa: BLE001
        log.warning("sd: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)


async def api_recordings(request: web.Request) -> web.Response:
    date = request.match_info.get("date")
    try:
        if date:
            clips = await asyncio.to_thread(_recording_clips, date)
            return web.json_response({"ok": True, "date": date, "clips": clips})
        dates = await asyncio.to_thread(_recording_dates)
        return web.json_response({"ok": True, "dates": dates})
    except Exception as e:  # noqa: BLE001
        log.warning("recordings: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)


_dl_locks: dict[str, asyncio.Lock] = {}


async def _ensure_recording_file(date: str, clip: str) -> str | None:
    """Download (if needed) and return the path of a clip's MP4; dedupes concurrent requests."""
    path = os.path.join(REC_DIR, f"{date}_{clip}.mp4")
    if os.path.exists(path):
        return path
    lock = _dl_locks.setdefault(f"{date}:{clip}", asyncio.Lock())
    async with lock:
        if os.path.exists(path):
            return path
        return await asyncio.to_thread(_download_clip, date, clip)


async def api_recording_download(request: web.Request) -> web.Response:
    date = request.match_info["date"]
    clip = request.match_info["clip"]
    try:
        path = await _ensure_recording_file(date, clip)
    except Exception as e:  # noqa: BLE001
        log.warning("recording download: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    if not path:
        return web.json_response({"ok": False, "error": "clip not found / download failed"}, status=404)
    return web.FileResponse(path, headers={
        "Content-Disposition": f'attachment; filename="{date}_{clip}.mp4"',
        "Content-Type": "video/mp4",
    })


async def api_recording_file(request: web.Request) -> web.Response:
    """Same MP4 as /download but inline (for the in-browser <video> player)."""
    date = request.match_info["date"]
    clip = request.match_info["clip"]
    try:
        path = await _ensure_recording_file(date, clip)
    except Exception as e:  # noqa: BLE001
        log.warning("recording file: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    if not path:
        return web.json_response({"ok": False, "error": "clip not found / download failed"}, status=404)
    return web.FileResponse(path, headers={"Content-Type": "video/mp4",
                                           "Cache-Control": "private, max-age=3600"})


async def api_recording_thumb(request: web.Request) -> web.Response:
    date = request.match_info["date"]
    clip = request.match_info["clip"]
    key = f"{date}:{clip}"
    img = _THUMB_CACHE.get(key)
    if img is None:
        try:
            clips = await asyncio.to_thread(_recording_clips, date)
            start = next((c["start"] for c in clips if c["id"] == clip), None)
            if start is None:
                return web.json_response({"ok": False, "error": "clip not found"}, status=404)
            img = await asyncio.to_thread(_fetch_recording_thumb, start)
        except Exception as e:  # noqa: BLE001
            log.warning("thumb: %s", e)
            img = None
        if img is None:
            return web.json_response({"ok": False, "error": "no thumbnail for this clip"}, status=404)
        if len(_THUMB_CACHE) > _THUMB_CACHE_MAX:
            _THUMB_CACHE.clear()
        _THUMB_CACHE[key] = img
    return web.Response(body=img, content_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


async def api_me(request: web.Request) -> web.Response:
    ident = request.get("identity")
    if ident:
        return web.json_response({"ok": True, **ident})
    if AUTH_MODE == "basic":
        return web.json_response({"ok": True, "user": TL_USER, "groups": [], "admin": True})
    return web.json_response({"ok": True, "user": None, "groups": [], "admin": True})


async def api_info(request: web.Request) -> web.Response:
    try:
        info = await asyncio.to_thread(_device_info)
        return web.json_response({"ok": True, **info})
    except Exception as e:  # noqa: BLE001
        log.warning("info: %s", e)
        return web.json_response({"ok": False, "error": str(e)}, status=500)


# ── app wiring ───────────────────────────────────────────────────────────────


async def _startup(app: web.Application) -> None:
    app["client"] = ClientSession()
    app["motion_task"] = asyncio.create_task(motion_loop())


async def _cleanup(app: web.Application) -> None:
    task = app.get("motion_task")
    if task:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    client = app.get("client")
    if client:
        await client.close()


def make_app() -> web.Application:
    app = web.Application(middlewares=[auth_mw] if AUTH_ENABLED else [], client_max_size=1024 * 1024)
    app.on_startup.append(_startup)
    app.on_cleanup.append(_cleanup)
    app.router.add_get("/", index)
    app.router.add_get("/api/ws", api_ws)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/snapshot", api_snapshot)
    app.router.add_get("/api/stream", api_stream)
    app.router.add_get("/api/ice", api_ice)
    app.router.add_get("/manifest.webmanifest", manifest)
    app.router.add_get("/sw.js", sw_js)
    app.router.add_post("/api/ptz", api_ptz)
    app.router.add_get("/api/presets", api_presets)
    app.router.add_post("/api/presets", api_preset_save)
    app.router.add_post("/api/presets/{token}/goto", api_preset_goto)
    app.router.add_patch("/api/presets/{token}", api_preset_rename)
    app.router.add_delete("/api/presets/{token}", api_preset_delete)
    app.router.add_get("/api/audio", api_audio)
    app.router.add_post("/api/audio", api_audio)
    app.router.add_get("/api/settings", api_settings)
    app.router.add_post("/api/settings", api_settings)
    app.router.add_get("/api/sd", api_sd)
    app.router.add_get("/api/recordings", api_recordings)
    app.router.add_get("/api/recordings/{date}", api_recordings)
    app.router.add_get("/api/recordings/{date}/{clip}/download", api_recording_download)
    app.router.add_get("/api/recordings/{date}/{clip}/file", api_recording_file)
    app.router.add_get("/api/recordings/{date}/{clip}/thumb", api_recording_thumb)
    app.router.add_get("/api/info", api_info)
    app.router.add_get("/api/me", api_me)
    app.router.add_static("/static/", STATIC, show_index=False)
    return app


async def main() -> None:
    parser = argparse.ArgumentParser(description="Tapo Live")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=5000, help="plain HTTP port")
    parser.add_argument("--port-ssl", type=int, default=5443, help="HTTPS port")
    parser.add_argument("--no-http", action="store_true")
    parser.add_argument("--no-https", action="store_true")
    parser.add_argument("--no-auth", action="store_true")
    args = parser.parse_args()
    global AUTH_MODE, AUTH_ENABLED
    if args.no_auth:
        AUTH_MODE = "off"
        AUTH_ENABLED = False
    https_enabled = not args.no_https and os.environ.get("TL_HTTPS", "1").strip().lower() not in ("0", "false", "no", "off", "")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    app = make_app()
    r = web.AppRunner(app)
    await r.setup()

    if not args.no_http:
        await web.TCPSite(r, args.host, args.port).start()
        log.info("HTTP  http://%s:%d/", args.host, args.port)

    if https_enabled:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(CERT, KEY)
        await web.TCPSite(r, args.host, args.port_ssl, ssl_context=ctx).start()
        log.info("HTTPS https://%s:%d/", args.host, args.port_ssl)
    else:
        log.warning("HTTPS disabled (TL_HTTPS=0): use the plain HTTP port — browsers need HTTPS for the microphone")

    await asyncio.Event().wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
