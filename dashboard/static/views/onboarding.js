import { S, api, esc, isCurrentSeq, loadPlatform, nextRenderSeq, showToast } from '../api.js';

export function onboardingSkeleton() {
  return `
    <div class="max-w-6xl mx-auto space-y-6" aria-busy="true" aria-label="Loading Clinic Onboarding">
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div class="space-y-2">
          <div class="skel h-3 w-44"></div>
          <div class="skel h-8 w-52"></div>
        </div>
        <div class="skel h-9 w-36 rounded"></div>
      </header>

      <div class="grid grid-cols-12 gap-8 items-start pt-2 border-t border-light-outline-variant">
        <aside class="col-span-12 lg:col-span-3 bg-light-surface-container-low rounded-lg border border-light-outline-variant p-4 space-y-3">
          <div class="skel h-3 w-28"></div>
          <div class="space-y-2">
            ${[1, 2, 3, 4, 5, 6].map((i) => `
              <div class="flex items-center gap-2.5 px-2 py-2 ${i === 1 ? 'bg-light-surface rounded border border-sidebar-border' : ''}">
                <div class="skel w-5 h-5 rounded-full shrink-0"></div>
                <div class="skel h-3.5 w-32"></div>
              </div>
            `).join('')}
          </div>
        </aside>

        <section class="col-span-12 lg:col-span-9 space-y-6">
          <div class="space-y-2">
            <div class="skel h-3 w-36"></div>
            <div class="skel h-8 w-44"></div>
            <div class="skel h-4 w-3/4"></div>
          </div>
          <div class="space-y-4">
            <div class="space-y-2"><div class="skel h-3.5 w-32"></div><div class="skel h-10 w-full"></div></div>
            <div class="space-y-2"><div class="skel h-3.5 w-28"></div><div class="skel h-16 w-full"></div></div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div class="space-y-2"><div class="skel h-3.5 w-40"></div><div class="skel h-10 w-full"></div></div>
              <div class="space-y-2"><div class="skel h-3.5 w-24"></div><div class="skel h-10 w-full"></div></div>
            </div>
          </div>
          <footer class="pt-6 border-t border-light-outline-variant flex items-center justify-between">
            <div class="skel h-9 w-20 rounded"></div>
            <div class="flex items-center gap-3"><div class="skel h-9 w-28 rounded"></div><div class="skel h-9 w-36 rounded"></div></div>
          </footer>
        </section>
      </div>
    </div>
  `;
}

const STAGES = [
  ['identity_ops', '1. Clinic Profile'],
  ['ehr_connection', '2. EHR Connection'],
  ['knowledge_base', '3. Knowledge Base'],
  ['credentials_escalation', '4. Escalation Rules'],
  ['routing', '5. Phone & Routing'],
  ['validate_activate', '6. Go Live'],
];

export async function renderOnboarding(container, { setView }) {
  const seq = nextRenderSeq();
  container.innerHTML = onboardingSkeleton();
  let c = S.clinics.find((x) => x.clinic_id === S.onboardClinicId) || null;
  try {
    const q = S.onboardClinicId ? `?clinic_id=${encodeURIComponent(S.onboardClinicId)}` : '';
    const pageData = await api(`/api/pages/onboarding${q}`);
    if (!isCurrentSeq(seq)) return;
    if (pageData.clinic) {
      c = pageData.clinic;
      const idx = S.clinics.findIndex((x) => x.clinic_id === c.clinic_id);
      if (idx >= 0) S.clinics[idx] = c;
      else S.clinics.push(c);
    }
  } catch (_) {
    if (!isCurrentSeq(seq)) return;
  }
  const stepIdx = Math.max(0, Math.min(5, S.onboardStep));
  const [stageKey] = STAGES[stepIdx];

  const railHtml = STAGES.map(([key, label], idx) => {
    const st = c?.onboarding_steps?.[key]?.status || 'pending';
    const err = c?.onboarding_steps?.[key]?.error || '';
    const isCurrent = idx === stepIdx;
    if (isCurrent) {
      return `
        <li aria-current="step">
          <button type="button" data-step="${idx}" class="ob-step-btn w-full px-2.5 py-2.5 rounded bg-light-surface border border-sidebar-border nav-pill-active flex items-center gap-2.5 text-body-sm font-semibold text-light-on-surface text-left">
            <span class="w-5 h-5 rounded-full bg-light-primary text-light-on-primary font-mono text-mono-sm inline-flex items-center justify-center shrink-0">${idx + 1}</span>
            <span class="truncate">${esc(label)}</span>
          </button>
        </li>
      `;
    }
    if (st === 'completed') {
      return `
        <li>
          <button type="button" data-step="${idx}" class="ob-step-btn w-full px-2.5 py-2 rounded flex items-center gap-2.5 text-body-sm text-light-on-surface hover:bg-light-surface/60 text-left">
            <span class="w-5 h-5 rounded-full bg-success-container text-success inline-flex items-center justify-center shrink-0">
              <svg class="w-3 h-3" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>
            </span>
            <span class="truncate">${esc(label)}</span>
          </button>
        </li>
      `;
    }
    if (st === 'failed') {
      return `
        <li class="px-2.5 py-2 rounded flex items-start gap-2.5 text-body-sm text-light-on-surface">
          <span class="w-5 h-5 rounded-full bg-warning-container text-warning font-mono text-mono-sm inline-flex items-center justify-center shrink-0 mt-0.5">!</span>
          <div class="min-w-0">
            <button type="button" data-step="${idx}" class="ob-step-btn font-medium text-left hover:underline">${esc(label)}</button>
            <button type="button" data-step="${idx}" class="ob-step-btn mt-1 px-2 py-0.5 rounded bg-warning-container text-warning font-label text-label-md inline-flex items-center gap-1 hover:underline">
              ${esc((err || 'Failed').slice(0, 24))} · Retry
            </button>
          </div>
        </li>
      `;
    }
    return `
      <li>
        <button type="button" data-step="${idx}" class="ob-step-btn w-full px-2.5 py-2 rounded flex items-center gap-2.5 text-body-sm text-light-on-surface-variant hover:text-light-on-surface hover:bg-light-surface/60 text-left">
          <span class="w-5 h-5 rounded-full bg-light-surface-container-high text-light-on-surface-variant font-mono text-mono-sm inline-flex items-center justify-center shrink-0">${idx + 1}</span>
          <span class="truncate">${esc(label)}</span>
        </button>
      </li>
    `;
  }).join('');

  let stepBody = '';
  let nextLabel = 'Continue →';

  if (stepIdx === 0) {
    nextLabel = 'Save & Continue →';
    stepBody = `
      <div>
        <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Step 1 of 6 · New Tenant</p>
        <h1 class="font-headline text-headline-lg text-light-on-surface">Clinic Profile</h1>
        <p class="font-body text-body-md text-light-on-surface-variant mt-1">Register the clinic's identity, greeting, and supported languages. No code changes or redeployment needed.</p>
      </div>
      <div class="space-y-4">
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">Clinic Display Name</span>
          <input id="obName" type="text" placeholder="e.g., Valley Oak Medical" value="${esc(c?.name || '')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 text-body-sm input-recessed">
        </label>
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">Opening Greeting</span>
          <textarea id="obGreeting" rows="2" placeholder="Thank you for calling Valley Oak Medical. How may I help you today?" class="w-full rounded border border-light-surface-variant bg-light-surface px-3 py-2 text-body-sm input-recessed">${esc(c?.greeting || '')}</textarea>
        </label>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <label class="block space-y-1.5">
            <span class="font-label text-label-lg text-light-on-surface">Supported Languages (comma-separated)</span>
            <input id="obLangs" type="text" value="${esc((c?.supported_languages || ['en', 'es']).join(', '))}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
          </label>
          <label class="block space-y-1.5">
            <span class="font-label text-label-lg text-light-on-surface">Office Phone</span>
            <input id="obPhone" type="text" value="${esc(c?.office_phone || '713 555 0150')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
          </label>
        </div>
      </div>
    `;
  } else if (stepIdx === 1) {
    nextLabel = 'Test & Continue →';
    stepBody = `
      <div>
        <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Step 2 of 6 · ${esc(c?.name || 'Draft Clinic')}</p>
        <h1 class="font-headline text-headline-lg text-light-on-surface">EHR Connection</h1>
        <p class="font-body text-body-md text-light-on-surface-variant mt-1">Bind this clinic to its own isolated FHIR R4 store and Secret Manager credential reference.</p>
      </div>
      <div class="space-y-4">
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">EHR Provider</span>
          <select id="obProvider" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 text-body-sm btn-tactile">
            <option value="google_fhir_r4">Google Cloud Healthcare API (FHIR R4)</option>
          </select>
        </label>
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">FHIR Store Base URL</span>
          <input id="obFhirUrl" type="text" placeholder="https://healthcare.googleapis.com/v1/projects/.../fhir" value="${esc(c?.ehr?.fhir_store_url || '')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
        </label>
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">Secret Manager Reference (or 'adc' for Keyless IAM)</span>
          <input id="obSecretRef" type="text" value="${esc(c?.ehr?.secret_ref || 'adc')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
        </label>
        <div id="obEhrStatus" class="text-body-sm"></div>
      </div>
    `;
  } else if (stepIdx === 2) {
    nextLabel = 'Continue to Escalation Rules →';
    const docs = c?.knowledge_base?.documents || [];
    stepBody = `
      <div>
        <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Step 3 of 6 · ${esc(c?.name || 'Draft Clinic')}</p>
        <h1 class="font-headline text-headline-lg text-light-on-surface">Knowledge Base</h1>
        <p class="font-body text-body-md text-light-on-surface-variant mt-1 text-balance">
          Upload clinic insurance lists, consultation fees, prep guides, and hours so Echo.ai grounds every answer exclusively to this clinic.
        </p>
      </div>

      <!-- Compact Upload Zone -->
      <div id="obDropzone" class="dropzone h-24 bg-light-surface-container-low border border-dashed border-light-surface-variant hover:border-light-primary rounded-lg px-5 flex items-center justify-between gap-4 cursor-pointer">
        <input id="obFileInput" type="file" class="hidden" aria-hidden="true">
        <div class="flex items-center gap-3.5 min-w-0">
          <div class="w-9 h-9 rounded bg-light-surface border border-light-outline-variant flex items-center justify-center shrink-0">
            <svg class="dropzone-icon w-4 h-4 text-light-on-surface-variant" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="17 8 12 3 7 8"></polyline><line x1="12" x2="12" y1="3" y2="15"></line></svg>
          </div>
          <div class="min-w-0">
            <p class="font-title text-title-sm text-light-on-surface">Drop PDF, DOCX, or TXT files here</p>
            <p class="font-body text-label-md text-light-on-surface-variant">Indexed into isolated Gemini File Search store</p>
          </div>
        </div>
        <button type="button" id="obBrowseBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container font-label text-label-md text-light-on-surface btn-tactile shrink-0">Browse files</button>
      </div>

      <!-- Crisp Hairline File Rows -->
      <section id="obFilesList" aria-label="Uploaded documents" class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant">
        ${docs.length ? docs.map((d) => `
          <div class="py-3 flex items-center justify-between gap-4">
            <div class="flex items-center gap-3 min-w-0">
              <span class="w-7 h-7 rounded bg-light-surface-container-low border border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant flex items-center justify-center shrink-0">DOC</span>
              <span class="font-title text-title-sm text-light-on-surface truncate">${esc(d.filename)}</span>
              <span class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums shrink-0">${Math.max(1, Math.round((d.size_bytes || 0) / 1024))} KB</span>
            </div>
            <span class="px-2 py-0.5 rounded-full ${d.status === 'indexed' ? 'bg-success-container text-success' : 'bg-light-error-container text-light-error'} font-label text-label-md inline-flex items-center gap-1.5 shrink-0">
              <span class="w-1.5 h-1.5 rounded-full ${d.status === 'indexed' ? 'bg-success' : 'bg-light-error'}"></span>
              ${esc(d.status)}
            </span>
          </div>
        `).join('') : `<div class="py-4 text-center text-body-sm text-light-on-surface-variant">No documents uploaded yet — drop a file above to verify grounding.</div>`}
      </section>

      <!-- Verify Grounded Answer Card -->
      <section class="bg-light-surface-container rounded-lg border border-light-outline-variant p-5 space-y-4">
        <div class="flex items-center justify-between">
          <h2 class="font-title text-title-md text-light-on-surface">Verify Grounded Answer</h2>
          <span class="font-mono text-mono-sm text-light-on-surface-variant">Strict RAG · 0 hallucination</span>
        </div>
        <form id="obKbForm" class="flex items-center gap-2.5">
          <input id="obKbQuery" type="text" placeholder="Ask a test question to verify retrieval…" class="flex-1 h-9 rounded bg-light-surface border border-light-surface-variant px-3 text-body-sm text-light-on-surface input-recessed focus:border-light-primary focus:ring-0">
          <button type="submit" class="h-9 px-4 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-lg btn-pine shrink-0">Ask Agent</button>
        </form>
        <div id="obKbAnswer" hidden class="bg-light-surface rounded border border-light-outline-variant p-3.5 space-y-2">
          <p id="obKbAnswerText" class="font-body text-body-sm text-light-on-surface leading-relaxed"></p>
          <div id="obKbCiteRow" class="flex items-center gap-2 flex-wrap"></div>
        </div>
      </section>
    `;
  } else if (stepIdx === 3) {
    nextLabel = 'Save & Continue →';
    stepBody = `
      <div>
        <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Step 4 of 6 · ${esc(c?.name || 'Draft Clinic')}</p>
        <h1 class="font-headline text-headline-lg text-light-on-surface">Escalation Rules</h1>
        <p class="font-body text-body-md text-light-on-surface-variant mt-1">Configure where red-flag symptoms or staff message requests route for this clinic.</p>
      </div>
      <div class="space-y-4">
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">Escalation Phone Number</span>
          <input id="obEscPhone" type="text" value="${esc(c?.escalation?.phone || '+17135550199')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
        </label>
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">Internal Notification Target</span>
          <input id="obEscTarget" type="text" value="${esc(c?.escalation?.notification_target || 'triage@clinic.example')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 text-body-sm input-recessed">
        </label>
      </div>
    `;
  } else if (stepIdx === 4) {
    nextLabel = 'Save & Continue →';
    stepBody = `
      <div>
        <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Step 5 of 6 · ${esc(c?.name || 'Draft Clinic')}</p>
        <h1 class="font-headline text-headline-lg text-light-on-surface">Phone &amp; Web Routing</h1>
        <p class="font-body text-body-md text-light-on-surface-variant mt-1">Bind deterministic entry points so incoming callers resolve to this clinic before the first word is spoken.</p>
      </div>
      <div class="space-y-4">
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">Web Call URL Slug (/call/&lt;slug&gt;)</span>
          <input id="obSlug" type="text" value="${esc(c?.slug || '')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
        </label>
        <label class="block space-y-1.5">
          <span class="font-label text-label-lg text-light-on-surface">LiveKit SIP Phone Number (optional)</span>
          <input id="obSip" type="text" placeholder="+17135550188" value="${esc(c?.routing?.sip_number || '')}" class="w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
        </label>
      </div>
    `;
  } else {
    nextLabel = 'Run Pre-Flight & Activate';
    stepBody = `
      <div>
        <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Step 6 of 6 · ${esc(c?.name || 'Draft Clinic')}</p>
        <h1 class="font-headline text-headline-lg text-light-on-surface">Validate &amp; Go Live</h1>
        <p class="font-body text-body-md text-light-on-surface-variant mt-1">Verify EHR connectivity, Knowledge Base readiness, and call routing before activating this clinic on the shared agent.</p>
      </div>
      <div id="obChecksBox" class="rounded-lg border border-light-outline-variant bg-light-surface-container-low p-5 space-y-2.5 text-body-sm text-light-on-surface-variant">
        Click <strong>Run Pre-Flight &amp; Activate</strong> below to validate and activate this tenant.
      </div>
    `;
  }

  container.innerHTML = `
    <div class="max-w-6xl mx-auto space-y-6">
      <!-- Editorial Header (Consistent inside Workspace Sheet with Global Left Sidebar) -->
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div>
          <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Self-Service Provisioning</p>
          <div class="flex items-center gap-3 flex-wrap">
            <h1 class="font-headline text-headline-lg text-light-on-surface">Onboard New Clinic</h1>
            ${c ? `<span class="px-2.5 py-0.5 rounded-full bg-light-surface-container-low border border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant">${esc(c.clinic_id)}</span>` : ''}
          </div>
        </div>
        <button type="button" id="obExitTop" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-lg btn-tactile inline-flex items-center">
          Back to Overview
        </button>
      </header>

      <!-- Main Split Studio -->
      <div class="grid grid-cols-12 gap-8 items-start pt-2 border-t border-light-outline-variant">
        <!-- Left Vertical Step Rail -->
        <aside class="col-span-12 lg:col-span-3 bg-light-surface-container-low rounded-lg border border-light-outline-variant p-4">
          <p class="font-label text-label-sm uppercase text-light-on-surface-variant px-2 mb-3">Setup Progress</p>
          <ol class="space-y-1.5 relative">${railHtml}</ol>
        </aside>

        <!-- Step Workspace Column -->
        <section class="col-span-12 lg:col-span-9 flex flex-col justify-between space-y-6">
          <div class="space-y-6">${stepBody}</div>

          <footer class="pt-6 border-t border-light-outline-variant flex items-center justify-between gap-4 flex-wrap">
            <button type="button" id="obBackBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-lg btn-tactile inline-flex items-center">
              ← Back
            </button>
            <div class="flex items-center gap-3">
              <span class="font-mono text-mono-sm text-light-on-surface-variant">${c ? `Saved · ${esc(stageKey)}` : 'Draft'}</span>
              <button type="button" id="obSaveExitBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-lg btn-tactile inline-flex items-center">
                Save &amp; Exit
              </button>
              <button type="button" id="obNextBtn" class="h-9 px-4 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-lg btn-pine inline-flex items-center">
                ${esc(nextLabel)}
              </button>
            </div>
          </footer>
        </section>
      </div>
    </div>
  `;

  // Navigation & Step buttons
  const exitToPlatform = () => setView('platform', '');
  document.getElementById('obExitTop')?.addEventListener('click', exitToPlatform);
  document.getElementById('obSaveExitBtn')?.addEventListener('click', exitToPlatform);

  document.getElementById('obBackBtn')?.addEventListener('click', () => {
    if (stepIdx > 0) {
      S.onboardStep = stepIdx - 1;
      renderOnboarding(container, { setView });
    } else {
      exitToPlatform();
    }
  });

  document.querySelectorAll('.ob-step-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = parseInt(btn.dataset.step, 10);
      if (target > 0 && !S.onboardClinicId) {
        return showToast('Complete Step 1 (Clinic Profile) first');
      }
      S.onboardStep = target;
      renderOnboarding(container, { setView });
    });
  });

  // Step 3 Dropzone + KB Upload + Grounding Test
  if (stepIdx === 2 && c) {
    const dz = document.getElementById('obDropzone');
    const fileInp = document.getElementById('obFileInput');
    const filesList = document.getElementById('obFilesList');

    async function doUpload(file) {
      if (!file) return;
      const row = document.createElement('div');
      row.className = 'py-3 space-y-2';
      row.innerHTML = `
        <div class="flex items-center justify-between gap-4">
          <div class="flex items-center gap-3 min-w-0">
            <span class="w-7 h-7 rounded bg-light-surface-container-low border border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant flex items-center justify-center shrink-0">DOC</span>
            <span class="font-title text-title-sm text-light-on-surface truncate">${esc(file.name)}</span>
          </div>
          <span class="px-2 py-0.5 rounded-full bg-warning-container text-warning font-label text-label-md inline-flex items-center gap-1.5 shrink-0">
            <span class="w-1.5 h-1.5 rounded-full bg-warning"></span>Indexing
          </span>
        </div>
        <div class="h-0.5 w-full bg-light-surface-container-high rounded-full overflow-hidden">
          <div class="h-full bg-light-primary transition-all duration-700" style="width:60%"></div>
        </div>
      `;
      filesList?.prepend(row);
      const fd = new FormData();
      fd.append('file', file);
      try {
        const res = await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}/kb/upload`, { method: 'POST', body: fd });
        await loadPlatform();
        showToast(`Indexed ${res.document.filename} (${res.document.status})`);
        renderOnboarding(container, { setView });
      } catch (err) {
        showToast(`Upload failed: ${err.message}`);
        renderOnboarding(container, { setView });
      }
    }

    ['dragenter', 'dragover'].forEach((ev) => dz?.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add('is-dragover'); }));
    ['dragleave', 'drop'].forEach((ev) => dz?.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove('is-dragover'); }));
    dz?.addEventListener('drop', (e) => doUpload(e.dataTransfer?.files?.[0]));
    dz?.addEventListener('click', () => fileInp?.click());
    document.getElementById('obBrowseBtn')?.addEventListener('click', (e) => { e.stopPropagation(); fileInp?.click(); });
    fileInp?.addEventListener('change', () => {
      if (fileInp.files?.[0]) doUpload(fileInp.files[0]);
      fileInp.value = '';
    });

    document.getElementById('obKbForm')?.addEventListener('submit', async (e) => {
      e.preventDefault();
      const q = document.getElementById('obKbQuery')?.value.trim();
      if (!q) return;
      const box = document.getElementById('obKbAnswer');
      const txt = document.getElementById('obKbAnswerText');
      const citeRow = document.getElementById('obKbCiteRow');
      box.hidden = false;
      txt.innerHTML = `<span class="text-light-on-surface-variant">Retrieving from ${esc(c.name)}'s File Search store…</span>`;
      citeRow.innerHTML = '';
      try {
        const res = await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}/kb/query`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ question: q }),
        });
        txt.innerHTML = `<span id="obGroundedSentence" class="grounded-sentence">${esc(res.answer)}</span>`;
        const cites = res.citations || [];
        citeRow.innerHTML = cites.length
          ? cites.map((t) => `<button type="button" class="ob-cite-chip chip-pop-in px-2 py-0.5 rounded bg-sage text-on-sage font-mono text-mono-sm hover:underline">${esc(t)}</button>`).join('')
          : `<span class="font-mono text-mono-sm text-light-on-surface-variant">Grounded check complete</span>`;
        const sentence = document.getElementById('obGroundedSentence');
        citeRow.querySelectorAll('.ob-cite-chip').forEach((chip) => {
          chip.addEventListener('mouseenter', () => sentence?.classList.add('is-highlighted'));
          chip.addEventListener('mouseleave', () => sentence?.classList.remove('is-highlighted'));
        });
      } catch (err) {
        txt.innerHTML = `<span class="text-light-error">${esc(err.message)}</span>`;
      }
    });
  }

  // Primary Next / Action Button
  document.getElementById('obNextBtn')?.addEventListener('click', async () => {
    try {
      if (stepIdx === 0) {
        const name = document.getElementById('obName')?.value.trim();
        if (!name) return showToast('Enter a clinic name');
        const langs = document.getElementById('obLangs').value.split(',').map((s) => s.trim().toLowerCase()).filter(Boolean);
        const res = await api('/api/clinics', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            name,
            greeting: document.getElementById('obGreeting').value.trim(),
            supported_languages: langs.length ? langs : ['en'],
            office_phone: document.getElementById('obPhone').value.trim(),
          }),
        });
        S.onboardClinicId = res.clinic_id;
        await loadPlatform();
        S.onboardStep = 1;
        window.history.replaceState({}, '', `/onboarding/${encodeURIComponent(res.clinic_id)}`);
        showToast(`Created ${res.clinic_id}`);
        renderOnboarding(container, { setView });
      } else if (stepIdx === 1) {
        const res = await api(`/api/clinics/${encodeURIComponent(S.onboardClinicId)}/onboarding/ehr`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            provider: document.getElementById('obProvider').value,
            fhir_store_url: document.getElementById('obFhirUrl').value.trim(),
            secret_ref: document.getElementById('obSecretRef').value.trim(),
          }),
        });
        await loadPlatform();
        if (res.ok) {
          showToast('FHIR R4 store verified');
          S.onboardStep = 2;
          renderOnboarding(container, { setView });
        } else {
          const out = document.getElementById('obEhrStatus');
          if (out) out.innerHTML = `<span class="px-2.5 py-1 rounded bg-light-error-container text-light-error font-mono text-mono-sm">Failed: ${esc(res.message)} — update URL &amp; retry</span>`;
        }
      } else if (stepIdx === 2) {
        S.onboardStep = 3;
        renderOnboarding(container, { setView });
      } else if (stepIdx === 3) {
        await api(`/api/clinics/${encodeURIComponent(S.onboardClinicId)}/onboarding/credentials-escalation`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            phone: document.getElementById('obEscPhone').value.trim(),
            notification_target: document.getElementById('obEscTarget').value.trim(),
          }),
        });
        await loadPlatform();
        S.onboardStep = 4;
        renderOnboarding(container, { setView });
      } else if (stepIdx === 4) {
        await api(`/api/clinics/${encodeURIComponent(S.onboardClinicId)}/onboarding/routing`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            web_slug: document.getElementById('obSlug').value.trim(),
            sip_number: document.getElementById('obSip').value.trim(),
          }),
        });
        await loadPlatform();
        S.onboardStep = 5;
        renderOnboarding(container, { setView });
      } else {
        const res = await api(`/api/clinics/${encodeURIComponent(S.onboardClinicId)}/onboarding/validate-activate`, { method: 'POST' });
        await loadPlatform();
        const box = document.getElementById('obChecksBox');
        if (box) {
          box.innerHTML = (res.checks || []).map((ch) => `
            <div class="flex items-center justify-between gap-3 py-1.5 border-b last:border-b-0 border-light-outline-variant">
              <div>
                <span class="font-title text-title-sm text-light-on-surface">${esc(ch.name)}</span>
                <p class="font-mono text-mono-sm text-light-on-surface-variant">${esc(ch.detail)}</p>
              </div>
              <span class="px-2 py-0.5 rounded-full ${ch.ok ? 'bg-success-container text-success' : 'bg-light-error-container text-light-error'} font-label text-label-md">${ch.ok ? 'PASS' : 'FAIL'}</span>
            </div>
          `).join('') + (res.ok ? `
            <div class="pt-3 flex items-center justify-between">
              <span class="font-title text-title-sm text-success">Clinic Activated on Shared Agent!</span>
              <button type="button" id="obLaunchLiveCall" class="h-9 px-4 rounded bg-light-primary text-light-on-primary font-label text-label-md btn-pine">Launch Live Test Call →</button>
            </div>
          ` : '');
          document.getElementById('obLaunchLiveCall')?.addEventListener('click', () => {
            setView('testcall', S.onboardClinicId);
          });
        }
      }
    } catch (err) {
      showToast(`Step error: ${err.message}`);
    }
  });
}
