/**
 * Shared state, FastAPI client, formatting helpers, and LiveKit WebRTC controller
 * for Echo.ai Clinical Voice Studio.
 */

export const LANG_META = {
  en: { label: 'English', locale: 'en-US' },
  es: { label: 'Spanish', locale: 'es-US' },
  hi: { label: 'Hindi', locale: 'hi-IN' },
  zh: { label: 'Mandarin', locale: 'zh-CN' },
  fr: { label: 'French', locale: 'fr-FR' },
  ar: { label: 'Arabic', locale: 'ar-EG' },
  vi: { label: 'Vietnamese', locale: 'vi-VN' },
  ko: { label: 'Korean', locale: 'ko-KR' },
};

export const S = {
  view: 'platform',
  clinics: [],
  summary: null,
  selectedClinicId: '', // "" = All Clinics in Platform Overview; auto-scoped in single-clinic views
  opsRange: 'today',    // 'today' | 'yesterday' | '7d'
  opsDate: new Date().toISOString().slice(0, 10),
  opsLocation: 'all',
  configTab: 'identity', // 'identity' | 'doctors' | 'ehr' | 'kb' | 'escalation'
  onboardStep: 0,
  onboardClinicId: '',
  // Live Test Call WebRTC state
  lkRoom: null,
  lkConnected: false,
  lkConnecting: false,
  lkMuted: false,
  lkCallId: '',
  lkStartMs: 0,
  lkLangCode: 'en',
  lkLangIndex: 0,
  lkTrace: [],
  lkTranscript: [],
  audioLevel: 0,
  renderSeq: 0,
  _audioCtx: null,
  _analyserRaf: null,
  _cleanupFns: [],
};

export function nextRenderSeq() {
  S.renderSeq += 1;
  return S.renderSeq;
}

export function isCurrentSeq(seq) {
  return seq === S.renderSeq;
}

export function registerCleanup(fn) {
  if (typeof fn === 'function') S._cleanupFns.push(fn);
}

export function runCleanups() {
  while (S._cleanupFns.length) {
    const fn = S._cleanupFns.pop();
    try { fn(); } catch (_) {}
  }
}

export function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (m) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[m]));
}

export function initials(name) {
  const parts = String(name || 'EC').trim().split(/\s+/).filter(Boolean);
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
  return (parts[0] || 'EC').slice(0, 2).toUpperCase();
}

export function langInfo(code) {
  const k = String(code || 'en').toLowerCase();
  return LANG_META[k] || { label: k.toUpperCase(), locale: k };
}

export function formatTimeAgo(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function shiftDateISO(daysOffset) {
  const d = new Date();
  d.setDate(d.getDate() + daysOffset);
  return d.toISOString().slice(0, 10);
}

export function activeClinic() {
  if (S.selectedClinicId) {
    const match = S.clinics.find((c) => c.clinic_id === S.selectedClinicId);
    if (match) return match;
  }
  return S.clinics[0] || null;
}

export async function api(url, opts = {}) {
  const r = await fetch(url, opts);
  const txt = await r.text();
  let data = {};
  try {
    data = txt ? JSON.parse(txt) : {};
  } catch {
    data = { detail: txt };
  }
  if (!r.ok) {
    throw new Error(data.detail || `HTTP ${r.status}`);
  }
  return data;
}

let _toastTimer = null;
export function showToast(msg, undoLabel = '', undoFn = null) {
  const el = document.getElementById('undoToast');
  const txt = document.getElementById('undoToastText');
  const btn = document.getElementById('undoActionBtn');
  if (!el || !txt || !btn) return;
  txt.textContent = msg;
  if (undoLabel && typeof undoFn === 'function') {
    btn.textContent = undoLabel;
    btn.hidden = false;
    btn.onclick = () => {
      el.hidden = true;
      undoFn();
    };
  } else {
    btn.hidden = true;
    btn.onclick = null;
  }
  el.hidden = false;
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => {
    el.hidden = true;
  }, undoFn ? 5000 : 3200);
}

export async function loadPlatform() {
  const dot = document.getElementById('healthDot');
  const label = document.getElementById('healthLabel');
  try {
    S.summary = await api('/api/platform/summary');
    S.clinics = S.summary.clinics || [];
    const openCount = S.summary.kpis?.open_escalations || 0;
    const badge = document.getElementById('sidebarEscalationBadge');
    const countEl = document.getElementById('sidebarEscalationCount');
    if (badge && countEl) {
      countEl.textContent = String(openCount);
      badge.hidden = openCount <= 0;
    }
    if (dot) dot.className = 'w-2.5 h-2.5 rounded-full bg-success shrink-0';
    if (label) label.textContent = 'Shared Agent Online';
    return S.summary;
  } catch (err) {
    if (dot) dot.className = 'w-2.5 h-2.5 rounded-full bg-light-error shrink-0';
    if (label) label.textContent = 'Backend Offline';
    showToast(`Failed to reach platform API: ${err.message}`);
    return null;
  }
}

// ---------------------------------------------------------------------------
// LiveKit WebRTC Controller
// ---------------------------------------------------------------------------

function _stopAudioMeter() {
  if (S._analyserRaf) {
    cancelAnimationFrame(S._analyserRaf);
    S._analyserRaf = null;
  }
  if (S._audioCtx) {
    try { S._audioCtx.close(); } catch (_) {}
    S._audioCtx = null;
  }
  S.audioLevel = 0;
}

function _startAudioMeter(mediaStreamTrack) {
  _stopAudioMeter();
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx || !mediaStreamTrack) return;
    const ctx = new Ctx();
    const stream = new MediaStream([mediaStreamTrack]);
    const src = ctx.createMediaStreamSource(stream);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 64;
    src.connect(analyser);
    S._audioCtx = ctx;
    const buf = new Uint8Array(analyser.frequencyBinCount);
    const tick = () => {
      if (!S.lkConnected) return;
      analyser.getByteFrequencyData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i];
      S.audioLevel = Math.min(1, sum / (buf.length * 110));
      S._analyserRaf = requestAnimationFrame(tick);
    };
    S._analyserRaf = requestAnimationFrame(tick);
  } catch (_) {
    S.audioLevel = 0;
  }
}

export async function startLiveKitSession(clinic, onUpdate) {
  if (!clinic || S.lkConnected || S.lkConnecting) return;
  S.lkConnecting = true;
  const langCode = S.lkLangCode || 'en';
  const t0 = performance.now();

  if (typeof onUpdate === 'function') onUpdate('connecting');

  try {
    const tok = await api(`/api/clinics/${encodeURIComponent(clinic.slug)}/call-token`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        test_mode: true,
        caller_name: 'Dashboard Admin Test',
        language: langCode,
      }),
    });

    const routeMs = Math.max(4, Math.round(performance.now() - t0));
    S.lkCallId = tok.call_id;
    S.lkTrace.push({
      id: `trace-${Date.now()}`,
      title: 'Tenant Scoped',
      tool: 'route_clinic',
      detail: `slug="${clinic.slug}" · tenant="${tok.clinic_id}" · room="${tok.room_name}"`,
      ms: routeMs,
      ts: '00:01',
      tone: 'pine',
    });

    if (typeof window.LivekitClient === 'undefined') {
      throw new Error('LiveKit WebRTC SDK failed to load from CDN');
    }

    const LK = window.LivekitClient;
    const room = new LK.Room();

    room.on(LK.RoomEvent.TrackSubscribed, (track) => {
      if (track.kind === LK.Track.Kind.Audio) {
        const audioEl = document.getElementById('lkAudio');
        if (audioEl) track.attach(audioEl);
        if (track.mediaStreamTrack) _startAudioMeter(track.mediaStreamTrack);
      }
    });

    room.on(LK.RoomEvent.DataReceived, (payload) => {
      try {
        const msg = JSON.parse(new TextDecoder().decode(payload));
        if (msg.type === 'echo.trace' && msg.event) {
          const ev = msg.event;
          const elapsed = S.lkStartMs ? Math.max(1, Math.round((Date.now() - S.lkStartMs) / 1000)) : 2;
          const mm = String(Math.floor(elapsed / 60)).padStart(2, '0');
          const ss = String(elapsed % 60).padStart(2, '0');
          S.lkTrace.push({
            id: `trace-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
            title: ev.tool === 'search_clinic_kb'
              ? 'Knowledge Base Cited'
              : ev.tool?.includes('route')
              ? 'Tenant Scoped'
              : 'EHR Tool Executed',
            tool: ev.tool || 'tool',
            detail: ev.detail || '',
            ms: ev.ms || 0,
            ts: `${mm}:${ss}`,
            tone: ev.status === 'error' ? 'err' : ev.tool?.includes('book') ? 'ok' : 'pine',
          });
          if (typeof onUpdate === 'function') onUpdate('trace');
        } else if (msg.type === 'echo.transcript' && msg.text) {
          S.lkTranscript.push({
            speaker: msg.speaker || 'Agent',
            text: msg.text,
            translation: msg.translation || '',
            time: msg.time || 'live',
            citation: msg.citation || '',
            traceId: msg.traceId || '',
          });
          if (typeof onUpdate === 'function') onUpdate('transcript');
        }
      } catch (_) {}
    });

    room.on(LK.RoomEvent.Disconnected, () => {
      _stopAudioMeter();
      S.lkConnected = false;
      S.lkConnecting = false;
      S.lkRoom = null;
      if (typeof onUpdate === 'function') onUpdate('disconnected');
    });

    await room.connect(tok.livekit_url, tok.token);
    try {
      await room.localParticipant.setMicrophoneEnabled(true, {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      });
    } catch (micErr) {
      showToast(`Connected without mic (${micErr.message}); use text simulator below.`);
    }

    S.lkRoom = room;
    S.lkConnected = true;
    S.lkConnecting = false;
    S.lkMuted = false;
    S.lkStartMs = Date.now();
    showToast(`Live call connected to ${clinic.name}`);
    if (typeof onUpdate === 'function') onUpdate('connected');
  } catch (err) {
    S.lkConnecting = false;
    S.lkConnected = false;
    S.lkRoom = null;
    showToast(`Could not start LiveKit call: ${err.message}`);
    if (typeof onUpdate === 'function') onUpdate('error');
  }
}

export async function sendLanguageSwitch(langCode) {
  const code = String(langCode || 'en').toLowerCase();
  S.lkLangCode = code;
  if (S.lkConnected && S.lkRoom?.localParticipant) {
    try {
      const payload = new TextEncoder().encode(JSON.stringify({ type: 'echo.set_language', language: code }));
      await S.lkRoom.localParticipant.publishData(payload, { reliable: true, topic: 'echo.control' });
    } catch (_) {}
  }
  return code;
}

export async function toggleLiveKitMute() {
  S.lkMuted = !S.lkMuted;
  if (S.lkRoom?.localParticipant) {
    try {
      await S.lkRoom.localParticipant.setMicrophoneEnabled(
        !S.lkMuted,
        !S.lkMuted ? { echoCancellation: true, noiseSuppression: true, autoGainControl: true } : undefined,
      );
    } catch (_) {}
  }
  return S.lkMuted;
}

export async function stopLiveKitSession(onUpdate) {
  _stopAudioMeter();
  if (S.lkRoom) {
    try {
      await S.lkRoom.disconnect();
    } catch (_) {}
    S.lkRoom = null;
  }
  S.lkConnected = false;
  S.lkConnecting = false;
  if (typeof onUpdate === 'function') onUpdate('disconnected');
}
