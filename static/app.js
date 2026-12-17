/* Tapo Live frontend.
 * WebRTC client for go2rtc's WS signalling (proxied by tapo-live server).
 * - video/audio recvonly transceivers kept constant (no transcode, low latency)
 * - push-to-talk: mic transceiver is created on first press via renegotiation,
 *   then only the track is swapped in/out (no renegotiation on later presses).
 */
'use strict';

// role from the server (/api/me): in voidauth mode non-admin viewers can watch and
// move the camera but not change settings/audio/presets.
let isAdmin = true;

// TURN/STUN servers from the server's TURN_* env (empty list when none configured).
const __iceReady = fetch('/api/ice').then(r => r.ok ? r.json() : null).then(d => (d && d.iceServers) || []).catch(() => []);

class TapoPlayer {
  constructor(video, onState) {
    this.video = video;
    this.onState = onState;
    this.src = 'tapo';
    this.want = false;
    this.ws = null;
    this.pc = null;
    this.connected = false;
    this.backoff = 800;
    this.retryTimer = 0;
    this.run = 0;
    this.watchTimer = 0;
    this.stuck = 0;
    this.lastTime = -1;
    this.talkTransceiver = null;
    this.talkTrack = null;
    this.talking = false;
    this.pendingCandidates = [];
    this._candLines = [0];
    this.failCount = 0;
    this.httpMode = false;
    this.httpTimer = 0;
  }

  _emit(state, detail) { try { this.onState(state, detail); } catch (e) {} }

  // Try to start playback. Some mobile/PWA browsers reject play() on launch until
  // there's a user gesture; in that case retry muted and arm a one-shot gesture hook.
  _playVideo() {
    const v = this.video;
    const p = v.play();
    if (!p || !p.catch) return;
    p.catch(() => {
      try { v.muted = true; } catch (e) {}
      v.play().catch(() => this._armGesturePlay());
    });
  }

  _armGesturePlay() {
    if (this._gestureArmed) return;
    this._gestureArmed = true;
    const go = () => {
      this._gestureArmed = false;
      ['pointerdown', 'touchstart', 'keydown'].forEach(ev => document.removeEventListener(ev, go, true));
      try { this.video.play().catch(() => {}); } catch (e) {}
    };
    ['pointerdown', 'touchstart', 'keydown'].forEach(ev => document.addEventListener(ev, go, true));
  }

  setQuality(src) {
    if (this.src === src) return;
    this.src = src;
    if (this.want) {
      if (this.httpMode) this._startHttp();
      else { this._emit('connecting'); this._start(); }
    }
  }

  connect() {
    this.want = true;
    if (!this.ws && !this.pc && !this.httpMode) { this.failCount = 0; this.backoff = 800; this._start(); }
  }

  disconnect() {
    this.want = false;
    clearTimeout(this.retryTimer);
    clearInterval(this.watchTimer);
    this._teardown();
    this._emit('idle');
  }

  _wsURL() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${proto}//${location.host}/api/ws?src=${encodeURIComponent(this.src)}`;
  }

  _teardown() {
    this.run++;
    clearInterval(this.watchTimer);
    clearTimeout(this.httpTimer);
    if (this.httpMode) {
      this.httpMode = false;
      try {
        this.video.onplaying = this.video.onerror = this.video.onended = null;
        this.video.pause();
        this.video.removeAttribute('src');
        this.video.load();
      } catch (e) {}
    }
    try { closeMicGraph(); } catch (e) {}
    try { closeListenGraph(); } catch (e) {}
    if (this.ws) { const ws = this.ws; this.ws = null; try { ws.onclose = null; ws.close(); } catch (e) {} }
    if (this.pc) {
      const pc = this.pc; this.pc = null;
      try { pc.getSenders().forEach(s => { if (s.track) s.track.stop(); }); pc.close(); } catch (e) {}
    }
    this.talkTrack = null;
    this.talkTransceiver = null;
    this.talking = false;
    this.connected = false;
    this.pendingCandidates = [];
    this._candLines = [0];
    this.video.srcObject = null;
  }

  _start() {
    clearTimeout(this.retryTimer);
    this._teardown();
    if (!this.want) return;
    const run = this.run;
    this._emit('connecting');
    let ws;
    try { ws = new WebSocket(this._wsURL()); } catch (e) { this._scheduleRetry(); return; }
    ws.binaryType = 'arraybuffer';
    this.ws = ws;
    ws.onopen = () => { if (this.run === run && this.ws === ws) this._negotiate(ws, run); };
    ws.onmessage = ev => { if (this.run === run && this.ws === ws) this._onMessage(ev); };
    ws.onclose = () => { if (this.run === run && this.ws === ws) this._fail(); };
  }

  _fail() {
    if (!this.want) { this._teardown(); this._emit('idle'); return; }
    this.failCount = (this.failCount || 0) + 1;
    if (this.failCount >= 2) { this._startHttp(); return; }
    this._teardown();
    this._emit('reconnecting');
    this._scheduleRetry();
  }

  // Fallback when WebRTC can't connect (no reachable UDP/TCP 8555 e.g. remote
  // client behind the HTTPS proxy, or a browser without H264): stream go2rtc's fMP4
  // through the tapo-live HTTP API (/api/stream) — same HTTPS origin, ~1 s latency,
  // video+audio, but no push-to-talk.
  _startHttp() {
    clearTimeout(this.retryTimer);
    clearTimeout(this.httpTimer);
    this._teardown();
    if (!this.want) return;
    this.httpMode = true;
    const run = this.run;
    const v = this.video;
    this._emit('connecting');
    v.srcObject = null;
    v.src = `/api/stream?src=${encodeURIComponent(this.src)}`;
    v.autoplay = true;
    v.playsInline = true;
    v.onplaying = () => { if (this.httpMode && this.run === run) { this.connected = true; this._emit('live'); } };
    v.onerror = v.onended = () => {
      if (!this.httpMode || this.run !== run) return;
      this._emit('reconnecting');
      clearTimeout(this.httpTimer);
      this.httpTimer = setTimeout(() => { if (this.want && this.run === run) this._startHttp(); }, 3000);
    };
    this._startHttpWatchdog(run);
    this._playVideo();
    console.info('player: WebRTC unavailable — using HTTPS stream fallback (no intercom, ~1 s latency)');
  }

  _startHttpWatchdog(run) {
    clearInterval(this.watchTimer);
    this.stuck = 0;
    this.lastTime = -1;
    this.watchTimer = setInterval(() => {
      if (this.run !== run || !this.httpMode || !this.want) return;
      const t = this.video.currentTime;
      if (t === this.lastTime && !this.video.paused) {
        if (++this.stuck >= 4) { this.stuck = 0; this._startHttp(); }
      } else { this.stuck = 0; this.lastTime = t; }
    }, 2000);
  }

  _scheduleRetry() {
    clearTimeout(this.retryTimer);
    if (!this.want) return;
    const run = this.run;
    this.retryTimer = setTimeout(() => { if (this.run === run && this.want) this._start(); }, this.backoff);
    this.backoff = Math.min(this.backoff * 1.6, 8000);
  }

  async _negotiate(ws, run) {
    const iceServers = await __iceReady;
    const pc = new RTCPeerConnection({ iceServers });
    this.pc = pc;
    pc.onicecandidate = ev => {
      if (this.run !== run || this.ws !== ws || ws.readyState !== 1) return;
      ws.send(JSON.stringify({ type: 'webrtc/candidate', value: ev.candidate ? ev.candidate.candidate : '' }));
    };
    pc.ontrack = () => { if (this.pc === pc) this._attach(); };
    pc.onconnectionstatechange = () => {
      if (this.pc !== pc) return;
      const st = pc.connectionState;
      if (st === 'connected') {
        this.connected = true;
        this.backoff = 800;
        this._attach();
        this._emit('live');
        // If the browser couldn't negotiate a video track (rejected m-line, e.g. no
        // H264 in WebRTC), switch to the HTTPS fMP4 fallback so video still plays.
        setTimeout(() => {
          if (this.run !== run || this.pc !== pc || this.httpMode || !this.pc) return;
          const hasV = this.pc.getReceivers().some(r => r.track && r.track.kind === 'video' && r.track.readyState === 'live');
          if (!hasV) { console.warn('no live video track — falling back to HTTPS stream'); this._startHttp(); }
        }, 2000);
      } else if (st === 'failed') {
        this._fail();
      } else if (st === 'disconnected') {
        setTimeout(() => { if (this.pc === pc && pc.connectionState !== 'connected') this._fail(); }, 2500);
      }
    };
    pc.addTransceiver('video', { direction: 'recvonly' });
    pc.addTransceiver('audio', { direction: 'recvonly' });
    try {
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      if (this.run !== run || this.ws !== ws) return;
      if (ws.readyState === 1) ws.send(JSON.stringify({ type: 'webrtc/offer', value: offer.sdp }));
      this._startWatchdog(pc, run);
      setTimeout(() => {
        if (this.run !== run || this.pc !== pc || this.httpMode) return;
        if (pc.connectionState !== 'connected') { console.warn('WebRTC connect timeout'); this._fail(); }
      }, 6000);
    } catch (e) {
      console.warn('offer failed', e);
      this._fail();
    }
  }

  _attach() {
    const pc = this.pc;
    if (!pc || this.video.srcObject) return;
    const tracks = pc.getReceivers().map(r => r.track).filter(t => t && t.readyState === 'live');
    if (!tracks.length) return;
    pc.getReceivers().forEach(r => { try { r.jitterBufferTarget = 100; } catch (e) {} });
    const vt = tracks.filter(t => t.kind === 'video');
    const at = tracks.filter(t => t.kind === 'audio');
    let outTracks = tracks;
    if (at.length) {
      // Never rely on <video> playback directly: the audio track goes through the
      // gain graph (listenGain) into a MediaStreamDestination whose track we attach.
      try { outTracks = [...vt, routeCameraAudio(at[0])]; } catch (e) { console.warn('listen graph', e); }
    }
    this.video.srcObject = new MediaStream(outTracks);
    this._playVideo();
  }

  _startWatchdog(pc, run) {
    clearInterval(this.watchTimer);
    this.stuck = 0;
    this.lastTime = -1;
    this.watchTimer = setInterval(() => {
      if (this.run !== run || this.pc !== pc || !this.want) return;
      if (pc.connectionState !== 'connected') return;
      const t = this.video.currentTime;
      if (t === this.lastTime && !this.video.paused) {
        if (++this.stuck >= 3) { this.stuck = 0; this._fail(); }
      } else {
        this.stuck = 0;
        this.lastTime = t;
      }
    }, 2000);
  }

  _onMessage(ev) {
    if (typeof ev.data !== 'string') return;
    let msg;
    try { msg = JSON.parse(ev.data); } catch (e) { return; }
    if (msg.type === 'webrtc/answer') {
      if (this.pc && this.pc.signalingState === 'have-local-offer') {
        const pc = this.pc;
        // Only m-lines the answer accepted (port != 0) have a transport; Firefox
        // rejects the video m-line if it has no H264 and then candidates must be
        // attached to a live m-line (audio) instead of index 0.
        const lines = [];
        let idx = -1;
        for (const ln of msg.value.split(/\r?\n/)) {
          if (ln.startsWith('m=')) {
            idx++;
            if (ln.split(' ')[1] !== '0') lines.push(idx);
            else if (ln.startsWith('m=video')) console.warn('go2rtc rejected the video m-line — this browser lacks H264 support (Firefox needs the OpenH264 plugin)');
          }
        }
        this._candLines = lines.length ? lines : [0];
        pc.setRemoteDescription({ type: 'answer', sdp: msg.value }).then(() => {
          // Trickle candidates can arrive before setRemoteDescription resolves (Firefox
          // is slower than Chrome here); flush the ones we queued while waiting.
          const queued = this.pendingCandidates.splice(0);
          for (const c of queued) this._addIceCandidate(c);
        }).catch(e => { console.warn('srd failed', e); this._fail(); });
      }
    } else if (msg.type === 'webrtc/candidate') {
      if (this.pc && msg.value) {
        if (this.pc.remoteDescription) this._addIceCandidate(msg.value);
        else this.pendingCandidates.push(msg.value);
      }
    } else if (msg.type === 'error') {
      console.warn('go2rtc error:', msg.value);
    }
  }


  async _addIceCandidate(value) {
    if (!this.pc) return;
    for (const i of this._candLines) {
      try { await this.pc.addIceCandidate({ candidate: value, sdpMLineIndex: i }); return; } catch (e) {}
    }
    try { await this.pc.addIceCandidate({ candidate: value, sdpMid: '0' }); } catch (e) {}
  }

  // ── intercom ──────────────────────────────────────────────────────────────
  get canTalk() { return !!(this.pc && this.ws && this.ws.readyState === 1 && this.connected); }

  async talkStart() {
    if (this.talking) return true;
    if (!this.canTalk) return false;
    try {
      if (!this.talkTransceiver) {
        // First press: create sendonly mic transceiver and renegotiate with go2rtc.
        const track = await openMicToGraph();
        if (!this.pc || !this.canTalk) { closeMicGraph(); return false; }
        this.talkTrack = track;
        this.talkTransceiver = this.pc.addTransceiver(track, { direction: 'sendonly' });
        const offer = await this.pc.createOffer();
        await this.pc.setLocalDescription(offer);
        if (!this.ws || this.ws.readyState !== 1) { closeMicGraph(); this.talkTrack = null; return false; }
        this.ws.send(JSON.stringify({ type: 'webrtc/offer', value: offer.sdp }));
      } else {
        // Later presses: swap a fresh gain-controlled track into the transceiver.
        const track = await openMicToGraph();
        this.talkTrack = track;
        await this.talkTransceiver.sender.replaceTrack(track);
      }
      this.talking = true;
      return true;
    } catch (e) {
      console.warn('talk start failed', e);
      this._emit('talk-error', e && e.name === 'NotAllowedError' ? 'microphone permission denied' : 'microphone error');
      return false;
    }
  }

  talkStop() {
    if (!this.talking) return;
    this.talking = false;
    if (this.talkTransceiver) this.talkTransceiver.sender.replaceTrack(null).catch(() => {});
    closeMicGraph();
    this.talkTrack = null;
  }
}

// ── audio graph: listen boost + mic gain ─────────────────────────────────────
// Listening path:  WebRTC audio track -> MediaStreamAudioSourceNode -> listenGain
//                 -> MediaStreamDestination -> (track attached to <video> element)
// (Not MediaElementSource: in Firefox that path silently bypassed the gain.)
let audioCtx = null, listenGain = null, listenDest = null, listenSrcNode = null;
let micGainNode = null;
let micSourceNode = null, rawMicStream = null, micDest = null;

function ensureAudioGraph() {
  if (!audioCtx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    audioCtx = new AC();
    listenGain = audioCtx.createGain();
    listenGain.gain.value = store.hear / 100;
    listenDest = audioCtx.createMediaStreamDestination();
    listenGain.connect(listenDest);
    micGainNode = audioCtx.createGain();
    micGainNode.gain.value = store.mic / 100;
  }
  if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});
  return audioCtx;
}

/** Route a received camera audio track through listenGain; returns the gained track. */
function routeCameraAudio(track) {
  ensureAudioGraph();
  closeListenGraph();
  listenSrcNode = audioCtx.createMediaStreamSource(new MediaStream([track]));
  listenSrcNode.connect(listenGain);
  return listenDest.stream.getAudioTracks()[0];
}

function closeListenGraph() {
  if (listenSrcNode) { try { listenSrcNode.disconnect(); } catch (e) {} listenSrcNode = null; }
}

async function openMicToGraph() {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  ensureAudioGraph();
  closeMicGraph();
  rawMicStream = stream;
  micSourceNode = audioCtx.createMediaStreamSource(stream);
  micSourceNode.connect(micGainNode);
  micDest = audioCtx.createMediaStreamDestination();
  micGainNode.connect(micDest);
  return micDest.stream.getAudioTracks()[0];
}

function closeMicGraph() {
  if (micSourceNode) { try { micSourceNode.disconnect(); } catch (e) {} micSourceNode = null; }
  if (rawMicStream) { rawMicStream.getTracks().forEach(t => { try { t.stop(); } catch (e) {} }); rawMicStream = null; }
  if (micDest) {
    try { micDest.stream.getTracks().forEach(t => t.stop()); } catch (e) {}
    try { micGainNode.disconnect(micDest); } catch (e) {}
    micDest = null;
  }
}

// ── UI glue ──────────────────────────────────────────────────────────────────
const $ = id => document.getElementById(id);
const video = $('video');
const dot = $('dot'), stateBadge = $('state-badge'), motionBadge = $('motion-badge');
const qualityBadge = $('quality-badge'), idleOverlay = $('idle-overlay'), viewersEl = $('viewers');
const qualitySeg = $('quality-seg');
const soundBtn = $('sound-btn'), talkBtn = $('talk-btn'), snapBtn = $('snap-btn'), hint = $('hint');

const store = {
  quality: localStorage.getItem('tl_quality') || 'tapo',
  hear: clampInt(localStorage.getItem('tl_hear'), 0, 300, 100),
  mic: clampInt(localStorage.getItem('tl_mic'), 0, 200, 100),
};
function clampInt(v, lo, hi, dflt) {
  v = parseInt(v, 10);
  if (isNaN(v)) v = dflt;
  return Math.max(lo, Math.min(hi, v));
}

let motionActive = false;
let lastInteraction = 0;

const player = new TapoPlayer(video, (state, detail) => {
  dot.dataset.state = state;
  stateBadge.dataset.state = state;
  stateBadge.textContent = { idle: 'idle', connecting: 'connecting…', live: 'live', reconnecting: 'reconnecting…', offline: 'offline' }[state] || state;
  idleOverlay.style.display = state === 'idle' ? 'flex' : 'none';
  if (state === 'talk-error') {
    hint.textContent = detail || 'microphone error';
    hint.style.color = 'var(--warn)';
    setTimeout(() => { hint.style.color = ''; }, 4000);
  }
});

const touch = () => { lastInteraction = Date.now(); };

// The stream is always live — no idle/motion gating.
function evaluate() { player.connect(); }

function updateMotion(active, ts) {
  motionActive = !!active;
  motionBadge.classList.toggle('on', motionActive);
  document.title = motionActive ? '● Motion — Tapo Live' : 'Tapo Live';
}

function syncButtons() {
  qualitySeg.querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.quality === store.quality));
  qualityBadge.textContent = store.quality === 'tapo' ? '1080p' : '720p';
}

qualitySeg.addEventListener('click', e => {
  const b = e.target.closest('button');
  if (!b) return;
  store.quality = b.dataset.quality;
  localStorage.setItem('tl_quality', store.quality);
  touch();
  syncButtons();
  player.setQuality(store.quality);
});

soundBtn.addEventListener('click', () => {
  touch();
  ensureAudioGraph();
  video.muted = !video.muted;
  if (!video.muted) { try { video.volume = 1; } catch (e) {} }
  soundBtn.textContent = video.muted ? '🔇 Hear' : '🔊 Hearing';
  soundBtn.classList.toggle('on', !video.muted);
});

async function pttDown(e) {
  e.preventDefault();
  touch();
  if (!player.connected) {
    player.connect();
    for (let i = 0; i < 40 && !player.connected; i++) await new Promise(r => setTimeout(r, 100));
  }
  if (e.pointerId !== undefined) { try { talkBtn.setPointerCapture(e.pointerId); } catch (err) {} }
  const ok = await player.talkStart();
  talkBtn.classList.toggle('on', !!ok);
  talkBtn.textContent = ok ? '🎙 Talking…' : '🎙 Hold to talk';
}
function pttUp() {
  player.talkStop();
  talkBtn.classList.remove('on');
  talkBtn.textContent = '🎙 Hold to talk';
}
talkBtn.addEventListener('pointerdown', pttDown);
['pointerup', 'pointercancel', 'lostpointercapture'].forEach(ev => talkBtn.addEventListener(ev, pttUp));
talkBtn.addEventListener('contextmenu', e => e.preventDefault());

snapBtn.addEventListener('click', async () => {
  try {
    const r = await fetch('/api/snapshot', { cache: 'no-store' });
    if (!r.ok) throw new Error('snapshot ' + r.status);
    const blob = await r.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `tapo-${new Date().toISOString().replace(/[:.]/g, '-')}.jpg`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  } catch (err) { console.warn(err); }
});

// SSE: motion state + wake logic
let es;
function connectSSE() {
  es = new EventSource('/api/events');
  es.onmessage = ev => {
    let m;
    try { m = JSON.parse(ev.data); } catch (e) { return; }
    if (m.type === 'state' || m.type === 'motion') updateMotion(m.active, m.last_motion || m.ts);
  };
  es.onerror = () => { try { es.close(); } catch (e) {} setTimeout(connectSSE, 3000); };
}
connectSSE();

async function poll() {
  try {
    const r = await fetch('/api/status', { cache: 'no-store' });
    if (!r.ok) return;
    const j = await r.json();
    viewersEl.textContent = j.viewers == null ? '' : `${j.viewers} watching`;
    updateMotion(j.active, j.last_motion);
  } catch (e) {}
}
setInterval(poll, 5000);
poll();

// ── PTZ ──────────────────────────────────────────────────────────────────────
const ptzEl = $('ptz');
function ptzPost(body) {
  return fetch('/api/ptz', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }).catch(() => {});
}
ptzEl.querySelectorAll('button').forEach(b => {
  const dir = b.dataset.dir;
  let active = false, stopTimer = 0;
  const release = () => {
    if (!active) return;
    active = false;
    b.classList.remove('on');
    ptzEl.classList.remove('touching');
    clearTimeout(stopTimer);
    stopTimer = setTimeout(() => ptzPost({ action: 'stop' }), 120);
  };
  b.addEventListener('pointerdown', e => {
    e.preventDefault();
    touch(); evaluate();
    if (dir === 'home') { ptzPost({ direction: 'home' }); return; }
    active = true;
    b.classList.add('on');
    ptzEl.classList.add('touching');
    clearTimeout(stopTimer);
    ptzPost({ direction: dir });
  });
  ['pointerup', 'pointercancel', 'pointerleave'].forEach(ev => b.addEventListener(ev, release));
  b.addEventListener('contextmenu', e => e.preventDefault());
});

const DEFAULT_HINT = hint.textContent;
function flashHint(msg, ok = true) {
  hint.textContent = msg;
  hint.style.color = ok ? 'var(--ok)' : 'var(--warn)';
  setTimeout(() => { hint.style.color = ''; hint.textContent = DEFAULT_HINT; }, 2500);
}

let presetMenu = null;
function closePresetMenu() {
  if (presetMenu) { presetMenu.remove(); presetMenu = null; }
}
document.addEventListener('click', e => { if (presetMenu && !presetMenu.contains(e.target)) closePresetMenu(); }, true);
document.addEventListener('keydown', e => { if (e.key === 'Escape') closePresetMenu(); });
window.addEventListener('resize', closePresetMenu);

function openPresetMenu(anchor, p) {
  closePresetMenu();
  if (!isAdmin) return;
  const label = p.name || p.token;
  const m = document.createElement('div');
  m.className = 'preset-menu';
  const addItem = (text, fn, cls) => {
    const b = document.createElement('button');
    b.className = 'pm-item' + (cls ? ' ' + cls : '');
    b.textContent = text;
    b.addEventListener('click', () => { closePresetMenu(); fn(); });
    m.appendChild(b);
  };
  addItem('𑁍 Rename…', async () => {
    const name = (prompt('Preset name:', label) || '').trim();
    if (!name || name === label) return;
    flashHint('Renaming — moving camera to preset first…');
    const r = await fetch(`/api/presets/${encodeURIComponent(p.token)}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }),
    }).catch(() => null);
    const j = r ? await r.json().catch(() => null) : null;
    if (r && r.ok && j && j.ok) { flashHint(`Renamed "${label}" → "${name}"`); loadPresets(); }
    else flashHint('Could not rename preset', false);
  });
  addItem('⟳ Set to current position', async () => {
    if (!confirm(`Move preset "${label}" to the camera's current position?`)) return;
    const r = await fetch('/api/presets', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: label, token: p.token }),
    }).catch(() => null);
    const j = r ? await r.json().catch(() => null) : null;
    if (r && r.ok && j && j.ok) { flashHint(`Updated preset "${label}" to current position`); loadPresets(); }
    else flashHint('Could not update preset', false);
  });
  addItem('🗑 Delete', async () => {
    if (!confirm(`Delete preset "${label}"?`)) return;
    const r = await fetch(`/api/presets/${encodeURIComponent(p.token)}`, { method: 'DELETE' }).catch(() => null);
    if (r && r.ok) { flashHint(`Deleted preset "${label}"`); loadPresets(); }
    else flashHint('Could not delete preset', false);
  }, 'danger');
  document.body.appendChild(m);
  const rect = anchor.getBoundingClientRect();
  const w = m.offsetWidth, h = m.offsetHeight;
  m.style.top = Math.max(8, Math.min(window.innerHeight - h - 8, rect.bottom + 4)) + 'px';
  m.style.left = Math.max(8, Math.min(window.innerWidth - w - 8, rect.right - w)) + 'px';
  presetMenu = m;
}

async function loadPresets() {
  try {
    const r = await fetch('/api/presets');
    if (!r.ok) return;
    const j = await r.json();
    const row = $('presets-row');
    row.innerHTML = '';
    (j.presets || []).forEach(p => {
      const wrap = document.createElement('span');
      wrap.className = 'preset';
      wrap.dataset.token = p.token;
      const b = document.createElement('button');
      b.className = 'btn small';
      b.textContent = p.name || ('#' + p.token);
      b.title = 'Go to this preset';
      b.addEventListener('click', () => {
        touch(); evaluate();
        fetch(`/api/presets/${encodeURIComponent(p.token)}/goto`, { method: 'POST' }).catch(() => {});
      });
      if (isAdmin) {
        const menuBtn = document.createElement('button');
        menuBtn.className = 'btn small px';
        menuBtn.textContent = '⋯';
        menuBtn.title = 'Preset actions';
        menuBtn.addEventListener('click', e => { e.stopPropagation(); openPresetMenu(menuBtn, p); });
        wrap.append(b, menuBtn);
      } else {
        wrap.append(b);
      }
      row.appendChild(wrap);
    });
    if (!isAdmin) return;
    const add = document.createElement('button');
    add.className = 'btn small';
    add.textContent = '＋ Save position';
    add.title = 'Save the current camera position as a preset';
    add.addEventListener('click', async () => {
      const name = (prompt('Preset name (saves the current camera position):') || '').trim();
      if (!name) return;
      const r2 = await fetch('/api/presets', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }),
      }).catch(() => null);
      const j2 = r2 ? await r2.json().catch(() => null) : null;
      if (r2 && r2.ok && j2 && j2.ok) { flashHint((j2.updated ? 'Updated' : 'Saved') + ` preset "${name}"`); loadPresets(); }
      else flashHint('Could not save preset', false);
    });
    row.appendChild(add);
  } catch (e) {}
}

// ── volume controls ──────────────────────────────────────────────────────────
const volHear = $('vol-hear'), volMic = $('vol-mic'), volSpk = $('vol-spk'), volCmic = $('vol-cmic');

function setHear(v) {
  store.hear = v;
  localStorage.setItem('tl_hear', v);
  $('vol-hear-out').textContent = v + '%';
  if (listenGain && audioCtx) listenGain.gain.setTargetAtTime(v / 100, audioCtx.currentTime, 0.01);
}
function setMicGain(v) {
  store.mic = v;
  localStorage.setItem('tl_mic', v);
  $('vol-mic-out').textContent = v + '%';
  if (micGainNode && audioCtx) micGainNode.gain.setTargetAtTime(v / 100, audioCtx.currentTime, 0.01);
}

volHear.value = store.hear;
volHear.addEventListener('input', () => { ensureAudioGraph(); setHear(+volHear.value); });
volMic.value = store.mic;
volMic.addEventListener('input', () => setMicGain(+volMic.value));
setHear(store.hear);
setMicGain(store.mic);

async function sendAudio(body) {
  const r = await fetch('/api/audio', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }).catch(() => null);
  const j = r ? await r.json().catch(() => null) : null;
  if (j && j.ok) {
    if (j.speaker != null) { volSpk.value = j.speaker; $('vol-spk-out').textContent = j.speaker + '%'; }
    if (j.mic != null) { volCmic.value = j.mic; $('vol-cmic-out').textContent = j.mic + '%'; }
    flashHint('Camera audio updated');
  } else flashHint('Could not set camera audio', false);
}

async function loadAudio() {
  try {
    const r = await fetch('/api/audio');
    if (!r.ok) return;
    const j = await r.json();
    if (j.speaker != null) { volSpk.value = j.speaker; $('vol-spk-out').textContent = j.speaker + '%'; }
    if (j.mic != null) { volCmic.value = j.mic; $('vol-cmic-out').textContent = j.mic + '%'; }
  } catch (e) {}
}

volSpk.addEventListener('input', () => { $('vol-spk-out').textContent = volSpk.value + '%'; });
volSpk.addEventListener('change', () => sendAudio({ speaker: +volSpk.value }));
volCmic.addEventListener('input', () => { $('vol-cmic-out').textContent = volCmic.value + '%'; });
volCmic.addEventListener('change', () => sendAudio({ mic: +volCmic.value }));

// ── camera switches, SD card, recordings ─────────────────────────────────────
const extrasEl = $('extras');
const settingsState = { privacy: false, alarm: false, motion: false };
const SETTING_BTNS = [
  ['tgl-privacy', '🔒 Privacy', 'privacy'],
  ['tgl-alarm', '🔔 Alarm', 'alarm'],
  ['tgl-motion', '🏃 Motion detect', 'motion'],
];

function renderSettings() {
  SETTING_BTNS.forEach(([id, label, key]) => {
    const b = $(id);
    b.classList.toggle('on', !!settingsState[key]);
    b.textContent = `${label}: ${settingsState[key] ? 'ON' : 'OFF'}`;
  });
}

async function loadSettings() {
  try {
    const r = await fetch('/api/settings');
    if (!r.ok) return;
    const j = await r.json();
    if (!j.ok) return;
    settingsState.privacy = !!j.privacy; settingsState.alarm = !!j.alarm; settingsState.motion = !!j.motion;
    renderSettings();
  } catch (e) {}
}

SETTING_BTNS.forEach(([id, , key]) => {
  $(id).addEventListener('click', async () => {
    touch();
    const next = !settingsState[key];
    const r = await fetch('/api/settings', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ [key]: next }),
    }).catch(() => null);
    const j = r ? await r.json().catch(() => null) : null;
    if (r && r.ok && j && j.ok) {
      settingsState.privacy = !!j.privacy; settingsState.alarm = !!j.alarm; settingsState.motion = !!j.motion;
      renderSettings();
      flashHint(`${key} ${next ? 'enabled' : 'disabled'}`);
    } else flashHint(`Could not change ${key}`, false);
  });
});

async function loadSD() {
  try {
    const r = await fetch('/api/sd');
    const j = await r.json().catch(() => null);
    const el = $('sd-info');
    if (!r.ok || !j || !j.ok) { el.textContent = '💾 SD: ' + ((j && j.error) || 'error'); return; }
    if (j.total) el.textContent = `💾 SD: ${j.free} free of ${j.total} · ${j.percent != null ? j.percent : '?'}% used · ${j.status}`;
    else el.textContent = '💾 SD: ' + (j.status || 'unknown');
  } catch (e) {}
}

async function loadRecordingClips(date) {
  const list = $('rec-list');
  list.innerHTML = '<div class="rec-empty">Loading clips…</div>';
  try {
    const r = await fetch(`/api/recordings/${encodeURIComponent(date)}`);
    if (!r.ok) throw new Error('http');
    const j = await r.json();
    list.innerHTML = '';
    if (!j.clips || !j.clips.length) { list.innerHTML = '<div class="rec-empty">No clips for this date</div>'; return; }
    j.clips.forEach(c => {
      const row = document.createElement('div');
      row.className = 'rec-item';
      const img = document.createElement('img');
      img.className = 'rec-thumb';
      img.loading = 'lazy';
      img.alt = '';
      img.title = 'Play clip';
      img.src = `/api/recordings/${encodeURIComponent(date)}/${encodeURIComponent(c.id)}/thumb`;
      img.addEventListener('error', () => img.remove());
      img.addEventListener('click', () => openRecordingPlayer(date, c));
      const t = document.createElement('span');
      const s = new Date(c.start * 1000), e2 = new Date(c.end * 1000);
      t.textContent = `⏱ ${s.toLocaleTimeString()} → ${e2.toLocaleTimeString()} (${c.duration}s)`;
      const play = document.createElement('button');
      play.className = 'btn small px';
      play.textContent = '▶';
      play.title = 'Play clip in browser';
      play.addEventListener('click', () => openRecordingPlayer(date, c));
      const a = document.createElement('a');
      a.href = `/api/recordings/${encodeURIComponent(date)}/${encodeURIComponent(c.id)}/download`;
      a.textContent = '⬇ MP4';
      a.title = 'Download clip from SD card';
      a.addEventListener('click', () => flashHint('Downloading clip from SD card — this takes a while…'));
      row.append(img, t, play, a);
      list.appendChild(row);
    });
  } catch (e) {
    list.innerHTML = '<div class="rec-empty">Could not load clips</div>';
  }
}

async function loadRecordingDates() {
  const sel = $('rec-date'), list = $('rec-list');
  try {
    const r = await fetch('/api/recordings');
    if (!r.ok) {
      const j = await r.json().catch(() => null);
      const msg = (j && j.error) || `HTTP ${r.status}`;
      list.innerHTML = `<div class="rec-empty">Could not load recordings: ${msg}</div>`;
      return;
    }
    const j = await r.json();
    sel.innerHTML = '';
    (j.dates || []).forEach(d => {
      const o = document.createElement('option');
      o.value = d;
      o.textContent = `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`;
      sel.appendChild(o);
    });
    if (!j.dates || !j.dates.length) { list.innerHTML = '<div class="rec-empty">No recordings on SD card</div>'; return; }
    await loadRecordingClips(sel.value);
  } catch (e) {
    list.innerHTML = '<div class="rec-empty">Could not load recordings</div>';
  }
}

function openRecordingPlayer(date, c) {
  const modal = $('rec-modal'), vid = $('rec-video'), status = $('rec-modal-status');
  $('rec-modal-title').textContent = `Recording ${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)} · ${new Date(c.start * 1000).toLocaleTimeString()} (${c.duration}s)`;
  status.textContent = 'Fetching clip from SD card… first open can take a minute or two.';
  modal.hidden = false;
  vid.src = `/api/recordings/${encodeURIComponent(date)}/${encodeURIComponent(c.id)}/file`;
  vid.onloadeddata = () => { status.textContent = ''; };
  vid.onerror = () => { status.textContent = 'Could not fetch this clip (recording in progress or no longer on SD card).'; };
  vid.load();
}

function closeRecordingPlayer() {
  const modal = $('rec-modal'), vid = $('rec-video');
  if (modal.hidden) return;
  modal.hidden = true;
  try { vid.pause(); } catch (e) {}
  vid.removeAttribute('src');
  vid.load();
  $('rec-modal-status').textContent = '';
}

$('rec-modal-close').addEventListener('click', closeRecordingPlayer);
$('rec-modal').addEventListener('click', e => { if (e.target === $('rec-modal')) closeRecordingPlayer(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !$('rec-modal').hidden) closeRecordingPlayer(); });

$('rec-date').addEventListener('change', () => loadRecordingClips($('rec-date').value));
const settingsEl = $('cam-settings');
settingsEl.addEventListener('toggle', () => {
  if (settingsEl.open) { loadSettings(); loadAudio(); }
});
extrasEl.addEventListener('toggle', () => {
  if (extrasEl.open) { loadSD(); loadRecordingDates(); }
});
renderSettings();

async function loadMe() {
  try {
    const r = await fetch('/api/me');
    if (r.ok) {
      const j = await r.json();
      isAdmin = j.admin !== false;
    }
  } catch (e) {}
  if (!isAdmin) {
    document.body.classList.add('viewer');
    const cs = $('cam-settings'); if (cs) cs.style.display = 'none';
    SETTING_BTNS.forEach(([id]) => { const b = $(id); if (b) { b.disabled = true; b.style.display = 'none'; } });
    if (volSpk) volSpk.disabled = true;
    if (volCmic) volCmic.disabled = true;
  }
}

// Resume on app foreground / bfcache restore: reconnect if the stream dropped while
// the PWA was backgrounded, and nudge playback (some browsers pause hidden tabs).
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  if (player.want && !player.connected) { player.connect(); }
  if (player.want) player._playVideo();
});
window.addEventListener('pageshow', e => { if (e.persisted) { evaluate(); player._playVideo(); } });
document.addEventListener('pointerdown', () => {
  if (player.want && !player.connected) player.connect();
  if (player.want) { try { player.video.play().catch(() => {}); } catch (e) {} }
}, { capture: true, passive: true });

syncButtons();
player.setQuality(store.quality);
evaluate();
loadPresets();
loadAudio();
loadMe().then(loadPresets);
