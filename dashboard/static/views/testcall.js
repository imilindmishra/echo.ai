import {
  S,
  activeClinic,
  api,
  esc,
  initials,
  isCurrentSeq,
  langInfo,
  nextRenderSeq,
  registerCleanup,
  runCleanups,
  sendLanguageSwitch,
  showToast,
  startLiveKitSession,
  stopLiveKitSession,
  toggleLiveKitMute,
} from '../api.js';

let _lastLoadedClinicId = '';

export function testCallSkeleton() {
  const barHeights = [10, 18, 26, 14, 22, 12, 14, 26, 18, 28, 18, 10];
  return `
    <div class="flex flex-col h-full min-h-[calc(100vh-26px)]" aria-busy="true" aria-label="Loading Live Test Call">
      <header class="px-7 py-5 border-b border-light-outline-variant flex items-center justify-between gap-4 flex-wrap">
        <div class="space-y-2">
          <div class="skel h-3 w-40"></div>
          <div class="flex items-center gap-3">
            <div class="skel h-8 w-40"></div>
            <div class="skel h-6 w-28 rounded-full"></div>
          </div>
        </div>
        <div class="flex items-center gap-2.5">
          <div class="skel h-8 w-44 rounded-full"></div>
          <div class="skel h-9 w-24 rounded"></div>
        </div>
      </header>

      <div class="flex-1 grid grid-cols-12 min-h-0">
        <section class="col-span-12 lg:col-span-7 p-7 border-b lg:border-b-0 lg:border-r border-light-outline-variant flex flex-col justify-between gap-6">
          <div class="space-y-6">
            <!-- Obsidian Voice Deck Skeleton -->
            <div class="rounded-xl bg-obsidian border border-obsidian-border p-4 space-y-4">
              <div class="flex items-center justify-between">
                <div class="flex items-center gap-2.5"><div class="skel-dark w-2.5 h-2.5 rounded-full"></div><div class="skel-dark h-4 w-28"></div><div class="skel-dark h-3.5 w-12"></div></div>
                <div class="skel-dark h-6 w-28 rounded-full"></div>
              </div>
              <div class="py-2 flex flex-col items-center gap-2.5">
                <div class="flex items-center gap-4">
                  <div class="h-8 flex items-center gap-1">
                    ${barHeights.slice(0, 6).map((h) => `<span class="skel-dark w-1 rounded-full" style="height:${h}px"></span>`).join('')}
                  </div>
                  <div class="skel-dark w-9 h-9 rounded-full"></div>
                  <div class="h-8 flex items-center gap-1">
                    ${barHeights.slice(6).map((h) => `<span class="skel-dark w-1 rounded-full" style="height:${h}px"></span>`).join('')}
                  </div>
                </div>
                <div class="skel-dark h-3.5 w-48"></div>
              </div>
              <div class="flex items-center justify-center gap-2">
                <div class="skel-dark h-8 w-32 rounded-full"></div>
                <div class="skel-dark h-8 w-28 rounded"></div>
                <div class="skel-dark h-8 w-32 rounded"></div>
              </div>
            </div>

            <!-- Transcript Skeleton -->
            <div class="space-y-3">
              <div class="flex justify-between border-b border-light-outline-variant pb-2"><div class="skel h-4 w-48"></div><div class="skel h-3.5 w-10"></div></div>
              <div class="divide-y divide-light-outline-variant">
                ${[1, 2, 3].map(() => `
                  <div class="py-3 space-y-2">
                    <div class="flex justify-between"><div class="skel h-3.5 w-20"></div><div class="skel h-3 w-12"></div></div>
                    <div class="skel h-4 w-5/6"></div>
                    <div class="skel h-3.5 w-2/3"></div>
                  </div>
                `).join('')}
              </div>
            </div>
          </div>

          <div class="pt-4 border-t border-light-outline-variant flex items-center gap-2.5">
            <div class="skel h-9 flex-1 rounded"></div>
            <div class="skel h-9 w-20 rounded"></div>
          </div>
        </section>

        <aside class="col-span-12 lg:col-span-5 bg-light-surface-container-low p-7 flex flex-col justify-between gap-6">
          <div class="space-y-6">
            <div class="flex justify-between border-b border-light-outline-variant pb-2.5"><div class="skel h-4 w-32"></div><div class="skel h-3.5 w-16"></div></div>
            <div class="relative border-l border-light-outline-variant ml-2 space-y-6 pl-6">
              ${[1, 2, 3, 4].map(() => `
                <div class="relative space-y-2">
                  <span class="skel w-4 h-4 rounded-full absolute -left-8 top-0.5"></span>
                  <div class="flex justify-between"><div class="skel h-3.5 w-32"></div><div class="skel h-4 w-14"></div></div>
                  <div class="skel h-7 w-full rounded"></div>
                </div>
              `).join('')}
            </div>
          </div>
          <div class="pt-4 border-t border-light-outline-variant"><div class="skel h-3.5 w-56"></div></div>
        </aside>
      </div>
    </div>
  `;
}

export async function renderTestCall(container, { setView }, { initial = false } = {}) {
  const seq = nextRenderSeq();
  runCleanups();
  if (!S.selectedClinicId && S.clinics.length) {
    S.selectedClinicId = S.clinics[0].clinic_id;
  }
  let c = activeClinic();
  if (!c) {
    container.innerHTML = `<div class="p-10 text-center text-light-on-surface-variant">Select a clinic to launch a test call.</div>`;
    return;
  }
  const needsSkeleton = initial || _lastLoadedClinicId !== c.clinic_id;
  if (needsSkeleton) {
    container.innerHTML = testCallSkeleton();
    try {
      const pageData = await api(`/api/pages/test-call?clinic_id=${encodeURIComponent(c.clinic_id)}`);
      if (!isCurrentSeq(seq)) return;
      if (pageData.clinic) {
        c = pageData.clinic;
        const idx = S.clinics.findIndex((x) => x.clinic_id === c.clinic_id);
        if (idx >= 0) S.clinics[idx] = c;
      }
      _lastLoadedClinicId = c.clinic_id;
    } catch (_) {
      if (!isCurrentSeq(seq)) return;
    }
  }

  const clinicLangs = c.supported_languages?.length ? c.supported_languages : ['en'];
  const allLangCodes = Array.from(new Set(['en', ...clinicLangs, 'es', 'hi', 'fr', 'zh', 'ar']));
  const currLangCode = S.lkLangCode || 'en';
  const currLang = langInfo(currLangCode);
  const agentCode = initials(c.name);
  const patientUrl = `${window.location.origin}/call/${c.slug}`;
  const langOptionsHtml = allLangCodes.map((code) => {
    const info = langInfo(code);
    const inClinic = clinicLangs.includes(code);
    const suffix = code === 'en' ? ' (Default)' : inClinic ? ' (Clinic)' : '';
    return `<option value="${esc(code)}" ${currLangCode === code ? 'selected' : ''}>${esc(info.label)} · ${esc(info.locale)}${suffix}</option>`;
  }).join('');

  const traceListHtml = S.lkTrace.length
    ? S.lkTrace.map((t) => {
        const dotColor = t.tone === 'err' ? 'bg-light-error' : t.tone === 'ok' ? 'bg-success' : 'bg-pine';
        const pillCls = t.tone === 'ok' ? 'bg-success-container text-success' : 'bg-light-surface border border-light-outline-variant text-light-on-surface-variant';
        return `
          <li id="${esc(t.id)}" data-cite-target="${esc(t.citeId || '')}" class="trace-node relative space-y-1.5 ${t.citeId ? 'cursor-pointer' : ''}">
            <span class="w-4 h-4 rounded-full bg-light-surface border border-light-outline-variant inline-flex items-center justify-center absolute -left-8 top-0.5" aria-hidden="true">
              <span class="w-1.5 h-1.5 rounded-full ${dotColor}"></span>
            </span>
            <div class="flex items-center justify-between gap-2">
              <p class="font-title text-title-sm text-light-on-surface">${esc(t.title)}</p>
              <div class="flex items-center gap-2">
                <span class="px-1.5 py-0.5 rounded ${pillCls} font-mono text-mono-sm tabular-nums">${t.ms ? `${t.ms}ms` : 'live'}</span>
                <span class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums">${esc(t.ts || '')}</span>
              </div>
            </div>
            <div class="rounded bg-light-surface border border-light-outline-variant px-2.5 py-1.5 font-mono text-mono-sm text-light-on-surface-variant break-all">
              ${esc(t.detail)}
            </div>
          </li>
        `;
      }).join('')
    : `
      <li class="trace-node relative space-y-1.5">
        <span class="w-4 h-4 rounded-full bg-light-surface border border-light-outline-variant inline-flex items-center justify-center absolute -left-8 top-0.5"><span class="w-1.5 h-1.5 rounded-full bg-pine"></span></span>
        <p class="font-title text-title-sm text-light-on-surface">Ready for Tenant Scoping</p>
        <div class="rounded bg-light-surface border border-light-outline-variant px-2.5 py-1.5 font-mono text-mono-sm text-light-on-surface-variant">
          tenant="${esc(c.clinic_id)}" · slug="${esc(c.slug)}"
        </div>
      </li>
    `;

  const transcriptHtml = S.lkTranscript.length
    ? S.lkTranscript.map((m) => `
        <div class="py-3 first:pt-0 last:pb-0 space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="font-label text-label-md ${m.speaker === 'Caller' ? 'text-light-on-surface' : 'text-pine'}">${esc(m.speaker)}</span>
            <span class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums">${esc(m.time)}</span>
          </div>
          <p class="font-body text-body-md text-light-on-surface leading-relaxed">${esc(m.text)}</p>
          ${m.translation ? `<p class="font-body text-body-sm text-light-on-surface-variant pl-3 border-l-2 border-light-outline-variant">${esc(m.translation)}</p>` : ''}
          ${m.citation ? `
            <div>
              <button type="button" id="${esc(m.citeId || '')}" data-trace="${esc(m.traceId || '')}" class="cite-link px-2 py-0.5 rounded bg-sage text-on-sage font-mono text-mono-sm hover:underline">
                ${esc(m.citation)}
              </button>
            </div>
          ` : ''}
        </div>
      `).join('')
    : `
      <div class="py-4 text-body-sm text-light-on-surface-variant">
        Click <strong>Start Voice Call</strong> above to speak directly to <strong>${esc(c.name)}</strong> via LiveKit WebRTC, or type a question below to test grounded Knowledge Base retrieval in real time.
      </div>
    `;

  container.innerHTML = `
    <div class="flex flex-col h-full min-h-[calc(100vh-26px)]">
      <!-- Slim Studio Header -->
      <header class="px-7 py-5 border-b border-light-outline-variant flex items-center justify-between gap-4 flex-wrap">
        <div>
          <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-0.5">Voice Simulation Studio</p>
          <div class="flex items-center gap-3 flex-wrap">
            <h1 class="font-headline text-headline-lg text-light-on-surface">Live Test Call</h1>
            <span class="px-2.5 py-0.5 rounded-full bg-light-surface-container-low border border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant">
              ${esc(c.clinic_id)}
            </span>
          </div>
        </div>
        <div class="flex items-center gap-2.5 shrink-0 flex-wrap">
          <button type="button" id="copyPatientUrlBtn" title="${esc(patientUrl)}" class="h-8 px-3 rounded-full bg-sage text-on-sage font-mono text-mono-sm inline-flex items-center gap-1.5 hover:opacity-90">
            <span class="w-1.5 h-1.5 rounded-full bg-success" aria-hidden="true"></span>
            /call/${esc(c.slug)} · Copy Link
          </button>
          <button type="button" id="tcResetBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-lg btn-tactile inline-flex items-center gap-1.5 transition-colors duration-state-change">
            <svg class="w-3.5 h-3.5 text-light-on-surface-variant" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"></path><path d="M3 3v5h5"></path></svg>
            <span>Reset</span>
          </button>
        </div>
      </header>

      <!-- 2-Pane Split Studio (7 cols / 5 cols) -->
      <div class="flex-1 grid grid-cols-12 min-h-0">
        <!-- Left Pane: Obsidian Hardware Voice Deck + Transcript -->
        <section class="col-span-12 lg:col-span-7 p-7 border-b lg:border-b-0 lg:border-r border-light-outline-variant flex flex-col justify-between gap-6">
          <div class="space-y-6">
            <!-- Obsidian Hardware Voice Deck (#131615) -->
            <div id="obsidianDeck" class="rounded-xl bg-obsidian border border-obsidian-border p-4 text-dark-on-surface space-y-3.5 transition-colors duration-200">
              <div class="flex items-center justify-between gap-4">
                <div class="flex items-center gap-2.5">
                  <span id="liveDot" class="w-2 h-2 rounded-full ${S.lkConnected ? 'bg-dark-primary animate-pulse' : 'bg-obsidian-muted'} shrink-0" aria-hidden="true"></span>
                  <span id="callStateLabel" class="font-label text-label-lg text-dark-on-surface">${S.lkConnected ? 'Live Session' : S.lkConnecting ? 'Connecting…' : 'Ready to Connect'}</span>
                  <span id="callTimer" class="font-mono text-mono-sm text-obsidian-muted tabular-nums">00:00</span>
                </div>
                <div class="flex items-center gap-2">
                  <label for="tcLangSelect" class="sr-only">Conversation Language</label>
                  <select id="tcLangSelect" aria-label="Conversation Language" class="h-8 rounded-full bg-dark-surface-container border border-obsidian-border px-3 pr-7 font-label text-label-md text-dark-on-surface focus:border-dark-primary focus:ring-0">
                    ${langOptionsHtml}
                  </select>
                </div>
              </div>

              <!-- Luminous Multi-Bar Teal/Emerald Waveform Around AI Emblem -->
              <div class="py-1 flex flex-col items-center justify-center gap-2">
                <div class="flex items-center gap-4">
                  <div class="h-8 flex items-center gap-1" aria-hidden="true">
                    <span class="wave-bar w-1 h-2.5 rounded-full bg-dark-primary-container"></span>
                    <span class="wave-bar w-1 h-5 rounded-full bg-dark-primary"></span>
                    <span class="wave-bar w-1 h-7 rounded-full bg-dark-primary"></span>
                    <span class="wave-bar w-1 h-4 rounded-full bg-dark-primary-container"></span>
                    <span class="wave-bar w-1 h-6 rounded-full bg-dark-primary"></span>
                    <span class="wave-bar w-1 h-3 rounded-full bg-dark-primary-container"></span>
                  </div>
                  <span class="w-9 h-9 rounded-full bg-dark-primary-container border border-dark-primary text-dark-primary font-title text-title-sm flex items-center justify-center shrink-0">
                    ${esc(agentCode)}
                  </span>
                  <div class="h-8 flex items-center gap-1" aria-hidden="true">
                    <span class="wave-bar w-1 h-4 rounded-full bg-dark-primary-container"></span>
                    <span class="wave-bar w-1 h-7 rounded-full bg-dark-primary"></span>
                    <span class="wave-bar w-1 h-5 rounded-full bg-dark-primary"></span>
                    <span class="wave-bar w-1 h-8 rounded-full bg-dark-primary"></span>
                    <span class="wave-bar w-1 h-5 rounded-full bg-dark-primary"></span>
                    <span class="wave-bar w-1 h-2.5 rounded-full bg-dark-primary-container"></span>
                  </div>
                </div>
                <p id="speakingCaption" class="font-body text-body-sm text-obsidian-muted">
                  ${S.lkConnected ? `${esc(c.name)} Receptionist active (${esc(currLang.label)})` : `${esc(c.name)} · Shared 10-State Orchestrator`}
                </p>
              </div>

              <!-- Single-Row Tactile Dark Glass Control Dock -->
              <div class="pt-1 flex items-center justify-center gap-2 flex-wrap">
                ${!S.lkConnected ? `
                  <button type="button" id="startCallBtn" ${S.lkConnecting ? 'disabled' : ''} class="h-8 px-3.5 rounded-full bg-dark-primary text-obsidian font-label text-label-md font-semibold inline-flex items-center gap-1.5 whitespace-nowrap">
                    <span>${S.lkConnecting ? 'Connecting…' : 'Start Voice Call'}</span>
                  </button>
                ` : `
                  <button type="button" id="muteBtn" class="h-8 px-2.5 rounded bg-dark-surface-container border border-obsidian-border hover:bg-dark-surface-container-high text-dark-on-surface font-label text-label-md inline-flex items-center gap-1.5 whitespace-nowrap">
                    <span>${S.lkMuted ? 'Unmute' : 'Mute'}</span>
                  </button>
                `}
                <button type="button" id="escalateBtn" class="h-8 px-2.5 rounded bg-dark-surface-container border border-obsidian-border hover:bg-dark-surface-container-high text-dark-on-surface font-label text-label-md inline-flex items-center gap-1.5 whitespace-nowrap">
                  <span>Simulate Escalation</span>
                </button>
                ${S.lkConnected ? `
                  <span class="w-px h-5 bg-obsidian-border mx-0.5 shrink-0" aria-hidden="true"></span>
                  <button type="button" id="endCallBtn" class="h-8 px-3.5 rounded-full bg-light-error hover:opacity-90 text-light-on-error font-label text-label-md inline-flex items-center gap-1.5 whitespace-nowrap">
                    <span>End Call</span>
                  </button>
                ` : ''}
              </div>
            </div>

            <!-- Live Transcript / Grounded Response Stream -->
            <div class="space-y-3">
              <div class="flex items-center justify-between border-b border-light-outline-variant pb-2">
                <h2 class="font-title text-title-md text-light-on-surface">Live Transcript &amp; Grounded Q&amp;A</h2>
                <span class="font-mono text-mono-sm text-light-on-surface-variant">${esc(currLangCode.toUpperCase())}</span>
              </div>
              <div id="transcriptStream" class="divide-y divide-light-outline-variant max-h-72 overflow-y-auto">${transcriptHtml}</div>
            </div>
          </div>

          <!-- Simulated Caller Utterance Input (Live Gemini File Search KB Test) -->
          <form id="utteranceForm" class="pt-4 border-t border-light-outline-variant flex items-center gap-2.5">
            <label for="utteranceInput" class="sr-only">Test a clinic question</label>
            <input id="utteranceInput" type="text" placeholder="Ask a question to test ${esc(c.name)}'s isolated Knowledge Base…" class="flex-1 h-9 rounded border border-light-surface-variant bg-light-surface px-3 text-body-sm text-light-on-surface placeholder:text-light-on-surface-variant input-recessed focus:border-light-primary focus:ring-0">
            <button type="submit" class="h-9 px-4 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-lg btn-pine inline-flex items-center">Send</button>
          </form>
        </section>

        <!-- Right Pane: Real-Time Execution Trace (#FAF9F6) -->
        <aside class="col-span-12 lg:col-span-5 bg-light-surface-container-low p-7 flex flex-col justify-between gap-6">
          <div class="space-y-6">
            <div class="flex items-center justify-between border-b border-light-outline-variant pb-2.5">
              <h2 class="font-title text-title-md text-light-on-surface">Execution Trace</h2>
              <span id="traceCount" class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums">${S.lkTrace.length} event${S.lkTrace.length === 1 ? '' : 's'}</span>
            </div>
            <ol id="traceTimeline" class="relative border-l border-light-outline-variant ml-2 space-y-6 pl-6 max-h-[430px] overflow-y-auto">
              ${traceListHtml}
              <li class="relative flex items-center justify-between gap-2 pt-1">
                <span class="w-4 h-4 rounded-full bg-success-container border border-success inline-flex items-center justify-center absolute -left-8 top-1 ${S.lkConnected ? 'animate-pulse' : ''}" aria-hidden="true">
                  <span class="w-1.5 h-1.5 rounded-full bg-success"></span>
                </span>
                <p class="font-body text-body-sm text-light-on-surface-variant">${S.lkConnected ? 'Listening for caller…' : 'Tenant sandbox armed'}</p>
                <span class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums">${S.lkConnected ? 'Live' : 'Idle'}</span>
              </li>
            </ol>
          </div>
          <div class="pt-4 border-t border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant tabular-nums flex items-center justify-between">
            <span>LiveKit WebRTC · FHIR R4 · Strict RAG</span>
          </div>
        </aside>
      </div>
    </div>
  `;

  // 60fps Spring-Damped Waveform RAF Loop (cleaned up automatically on view switch)
  const waveBars = Array.from(document.querySelectorAll('.wave-bar'));
  const barHeights = waveBars.map(() => 10);
  const barVels = waveBars.map(() => 0);
  let rafId = null;
  function animateWave(t) {
    const tm = t * 0.0045;
    waveBars.forEach((bar, i) => {
      let target = 4;
      if (S.lkConnected && !S.lkMuted) {
        const amp = 10 + (S.audioLevel * 18);
        target = 6 + Math.abs(Math.sin(tm * 1.9 + i * 0.65) * amp + Math.cos(tm * 0.9 - i * 0.4) * 4);
      } else if (!S.lkConnected) {
        target = 4 + Math.abs(Math.sin(tm * 0.45 + i * 0.45) * 5);
      }
      barVels[i] = (barVels[i] + (target - barHeights[i]) * 0.22) * 0.72;
      barHeights[i] += barVels[i];
      bar.style.height = `${Math.max(3, Math.min(30, barHeights[i])).toFixed(1)}px`;
    });
    rafId = requestAnimationFrame(animateWave);
  }
  rafId = requestAnimationFrame(animateWave);

  // Live Call Timer
  const timerEl = document.getElementById('callTimer');
  const timerId = setInterval(() => {
    if (!timerEl) return;
    if (!S.lkConnected || !S.lkStartMs) {
      timerEl.textContent = '00:00';
      return;
    }
    const sec = Math.max(0, Math.floor((Date.now() - S.lkStartMs) / 1000));
    timerEl.textContent = `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`;
  }, 1000);

  registerCleanup(() => {
    if (rafId) cancelAnimationFrame(rafId);
    clearInterval(timerId);
  });

  // Cross-pane Citation <-> Trace Hover Linking
  document.querySelectorAll('.cite-link[data-trace]').forEach((chip) => {
    const target = document.getElementById(chip.dataset.trace);
    if (!target) return;
    const toggle = (on) => {
      chip.classList.toggle('is-linked', on);
      target.classList.toggle('is-linked', on);
    };
    chip.addEventListener('mouseenter', () => toggle(true));
    chip.addEventListener('mouseleave', () => toggle(false));
    target.addEventListener('mouseenter', () => toggle(true));
    target.addEventListener('mouseleave', () => toggle(false));
  });

  // Wire buttons
  document.getElementById('copyPatientUrlBtn')?.addEventListener('click', () => {
    if (navigator.clipboard) navigator.clipboard.writeText(patientUrl).catch(() => {});
    showToast(`Copied ${patientUrl}`);
  });

  document.getElementById('tcResetBtn')?.addEventListener('click', async () => {
    await stopLiveKitSession();
    S.lkTrace = [];
    S.lkTranscript = [];
    S.lkStartMs = 0;
    renderTestCall(container, { setView });
  });

  document.getElementById('startCallBtn')?.addEventListener('click', () => {
    startLiveKitSession(c, () => renderTestCall(container, { setView }));
  });

  document.getElementById('muteBtn')?.addEventListener('click', async () => {
    await toggleLiveKitMute();
    renderTestCall(container, { setView });
  });

  document.getElementById('endCallBtn')?.addEventListener('click', async () => {
    await stopLiveKitSession(() => renderTestCall(container, { setView }));
    showToast('Call ended');
  });

  document.getElementById('tcLangSelect')?.addEventListener('change', async (e) => {
    const code = e.target.value || 'en';
    await sendLanguageSwitch(code);
    const next = langInfo(code);
    S.lkTrace.push({
      id: `trace-lang-${Date.now()}`,
      title: S.lkConnected ? 'Language Switched Live' : 'Language Selected',
      tool: 'set_language',
      detail: `locale="${next.locale}" · clinic="${c.clinic_id}"`,
      ms: 10,
      ts: 'live',
      tone: 'pine',
    });
    showToast(`Language set to ${next.label} (${next.locale})`);
    renderTestCall(container, { setView }, { initial: false });
  });

  document.getElementById('escalateBtn')?.addEventListener('click', async () => {
    const deck = document.getElementById('obsidianDeck');
    deck?.classList.remove('obsidian-escalating');
    void deck?.offsetWidth;
    deck?.classList.add('obsidian-escalating');
    try {
      const alert = await api('/api/escalations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          clinic_id: c.clinic_id,
          call_id: S.lkCallId || `sim-${Date.now()}`,
          caller_name: 'Test Call Simulator',
          severity: 'urgent',
          reason: `Simulated clinical red-flag escalation during ${c.name} test call`,
        }),
      });
      S.lkTrace.push({
        id: `trace-esc-${Date.now()}`,
        title: 'Urgent Escalation Logged',
        tool: 'escalate',
        detail: `alert_id="${alert.alert_id}" · dest="${alert.destination}"`,
        ms: 42,
        ts: 'live',
        tone: 'err',
      });
      showToast(`Escalation alert ${alert.alert_id} saved to Firestore`);
      setTimeout(() => renderTestCall(container, { setView }), 350);
    } catch (err) {
      showToast(`Escalation failed: ${err.message}`);
    }
  });

  // Simulated Caller KB Utterance Form (hits real isolated Gemini File Search store)
  document.getElementById('utteranceForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const inp = document.getElementById('utteranceInput');
    const q = inp?.value.trim();
    if (!q) return;
    inp.value = '';
    const t0 = performance.now();
    S.lkTranscript.push({ speaker: 'Caller', text: q, time: 'now' });
    renderTestCall(container, { setView });

    try {
      const res = await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}/kb/query`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: q }),
      });
      const ms = Math.round(performance.now() - t0);
      const traceId = `trace-kb-${Date.now()}`;
      const citeId = `cite-kb-${Date.now()}`;
      const citeText = (res.citations || [])[0] || '';
      S.lkTrace.push({
        id: traceId,
        citeId,
        title: 'Knowledge Base Cited',
        tool: 'search_clinic_kb',
        detail: `store="${res.store_id || c.clinic_id}" · cited="${citeText || 'none'}"`,
        ms,
        ts: 'live',
        tone: res.found ? 'ok' : 'pine',
      });
      S.lkTranscript.push({
        speaker: `${c.name} AI`,
        text: res.answer,
        time: 'now',
        citation: citeText,
        citeId,
        traceId,
      });
      renderTestCall(container, { setView });
    } catch (err) {
      showToast(`KB query error: ${err.message}`);
    }
  });
}
