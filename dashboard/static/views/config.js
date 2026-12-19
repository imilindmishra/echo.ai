import { LANG_META, S, activeClinic, api, esc, initials, isCurrentSeq, langInfo, loadPlatform, nextRenderSeq, showToast } from '../api.js';

export function configSkeleton() {
  return `
    <div class="max-w-6xl mx-auto space-y-6" aria-busy="true" aria-label="Loading Clinic Configuration">
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div class="space-y-2">
          <div class="skel h-3 w-36"></div>
          <div class="flex items-center gap-3">
            <div class="skel h-8 w-48"></div>
            <div class="skel h-6 w-28 rounded-full"></div>
          </div>
        </div>
        <div class="flex items-center gap-2.5">
          <div class="skel h-9 w-24 rounded"></div>
          <div class="skel h-9 w-32 rounded"></div>
        </div>
      </header>

      <div class="flex items-center gap-6 border-b border-light-outline-variant pb-2.5">
        <div class="skel h-4 w-32"></div>
        <div class="skel h-4 w-28"></div>
        <div class="skel h-4 w-28"></div>
        <div class="skel h-4 w-28"></div>
        <div class="skel h-4 w-28"></div>
      </div>

      <div class="grid grid-cols-12 gap-8 items-start pt-2">
        <div class="col-span-12 lg:col-span-8 space-y-7">
          <div class="skel h-10 w-full rounded-md"></div>
          <div class="space-y-4">
            <div class="skel h-5 w-44"></div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div class="space-y-2"><div class="skel h-3.5 w-32"></div><div class="skel h-10 w-full"></div></div>
              <div class="space-y-2"><div class="skel h-3.5 w-28"></div><div class="skel h-10 w-full"></div></div>
            </div>
            <div class="space-y-2"><div class="skel h-3.5 w-32"></div><div class="skel h-16 w-full"></div></div>
          </div>
          <div class="space-y-3 pt-6 border-t border-light-outline-variant">
            <div class="flex justify-between"><div class="skel h-5 w-40"></div><div class="skel h-3.5 w-36"></div></div>
            <div class="flex gap-2"><div class="skel h-8 w-28 rounded-full"></div><div class="skel h-8 w-24 rounded-full"></div><div class="skel h-8 w-28 rounded-full"></div></div>
          </div>
        </div>

        <aside class="col-span-12 lg:col-span-4 bg-light-surface-container-low rounded-lg border border-light-outline-variant p-5 space-y-5">
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-3">
              <div class="skel w-10 h-10 rounded-full shrink-0"></div>
              <div class="space-y-1.5"><div class="skel h-4 w-32"></div><div class="skel h-3 w-24"></div></div>
            </div>
            <div class="skel h-5 w-16 rounded-full"></div>
          </div>
          <div class="divide-y divide-light-outline-variant border-t border-light-outline-variant">
            ${[1, 2, 3, 4].map(() => `<div class="py-2.5 flex justify-between"><div class="skel h-3.5 w-24"></div><div class="skel h-3.5 w-20"></div></div>`).join('')}
          </div>
          <div class="skel h-9 w-full rounded"></div>
        </aside>
      </div>
    </div>
  `;
}

const TABS = [
  ['identity', 'Identity & Languages'],
  ['doctors', 'Doctors & Hours'],
  ['ehr', 'EHR Connection'],
  ['kb', 'Knowledge Base'],
  ['escalation', 'Escalation Rules'],
];

export async function renderConfig(container, { setView }) {
  const seq = nextRenderSeq();
  if (!S.selectedClinicId && S.clinics.length) {
    S.selectedClinicId = S.clinics[0].clinic_id;
  }
  let c = activeClinic();
  if (!c) {
    container.innerHTML = `<div class="max-w-6xl mx-auto py-16 text-center text-light-on-surface-variant">Select a clinic to configure.</div>`;
    return;
  }
  container.innerHTML = configSkeleton();
  try {
    const pageData = await api(`/api/pages/config?clinic_id=${encodeURIComponent(c.clinic_id)}`);
    if (!isCurrentSeq(seq)) return;
    if (pageData.clinic) {
      c = pageData.clinic;
      const idx = S.clinics.findIndex((x) => x.clinic_id === c.clinic_id);
      if (idx >= 0) S.clinics[idx] = c;
    }
  } catch (_) {
    if (!isCurrentSeq(seq)) return;
  }

  let draftLangs = [...(c.supported_languages || ['en'])];
  const kbDocs = c.knowledge_base?.documents || [];
  const indexedCount = kbDocs.filter((d) => d.status === 'indexed').length;

  container.innerHTML = `
    <div class="max-w-6xl mx-auto space-y-6">
      <!-- Editorial Header -->
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div>
          <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Tenant Configuration</p>
          <div class="flex items-center gap-3 flex-wrap">
            <h1 class="font-headline text-headline-lg text-light-on-surface">Clinic Configuration</h1>
            <span class="px-2.5 py-0.5 rounded-full bg-light-surface-container-low border border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant">
              ${esc(c.clinic_id)}
            </span>
          </div>
        </div>
        <div class="flex items-center gap-2.5 shrink-0">
          <button type="button" id="cfgTestCallBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-lg btn-tactile inline-flex items-center transition-colors duration-state-change">
            Test Call
          </button>
          <button type="button" id="saveConfigBtn" disabled class="h-9 px-4 rounded bg-light-primary text-light-on-primary font-label text-label-lg btn-pine inline-flex items-center opacity-45 cursor-not-allowed">
            Save Changes
          </button>
        </div>
      </header>

      <!-- Sliding Underline Tabs -->
      <div id="configTablist" role="tablist" aria-label="Configuration categories" class="relative flex items-center gap-6 border-b border-light-outline-variant overflow-x-auto">
        <span id="tabIndicator" class="absolute bottom-0 left-0 h-0.5 bg-light-primary pointer-events-none transition-all duration-200" style="width:120px;"></span>
        ${TABS.map(([id, label]) => `
          <button type="button" role="tab" data-tab="${id}" aria-selected="${S.configTab === id ? 'true' : 'false'}" class="config-tab py-2.5 whitespace-nowrap text-body-sm ${S.configTab === id ? 'text-light-on-surface font-semibold' : 'text-light-on-surface-variant hover:text-light-on-surface'}">
            ${esc(label)}
          </button>
        `).join('')}
      </div>

      <!-- 2-Column Settings Layout (8 cols Form / 4 cols Sticky Agent Card) -->
      <div class="grid grid-cols-12 gap-8 items-start pt-2">
        <div id="configFormArea" class="col-span-12 lg:col-span-8 space-y-7">

          <!-- Inline Security Callout -->
          <div class="rounded-md bg-light-surface-container-low border border-light-outline-variant px-4 py-2.5 flex items-center gap-2.5 text-light-on-surface-variant font-body text-body-sm">
            <svg class="w-4 h-4 text-pine shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="18" height="11" x="3" y="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>
            <span>Core safety gates, medical boundaries, 911 escalation &amp; strict tenant isolation are enforced globally across all clinics.</span>
          </div>

          <!-- TAB 1: Identity & Languages -->
          <div data-panel="identity" ${S.configTab === 'identity' ? '' : 'hidden'} class="space-y-6">
            <section class="space-y-4">
              <h2 class="font-title text-title-lg text-light-on-surface">Identity &amp; Voice Greeting</h2>
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                <label class="block space-y-1.5">
                  <span class="font-label text-label-lg text-light-on-surface">Clinic Display Name</span>
                  <input id="cfgName" type="text" data-initial="${esc(c.name)}" value="${esc(c.name)}" class="cfg-field w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 text-body-sm text-light-on-surface input-recessed focus:border-light-primary focus:ring-0">
                </label>
                <label class="block space-y-1.5">
                  <span class="font-label text-label-lg text-light-on-surface">Default Language</span>
                  <select id="cfgDefaultLang" data-initial="${esc(c.default_language || 'en')}" class="cfg-field w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 text-body-sm text-light-on-surface btn-tactile focus:border-light-primary focus:ring-0">
                    ${Object.entries(LANG_META).map(([code, m]) => `<option value="${code}" ${(c.default_language || 'en') === code ? 'selected' : ''}>${esc(m.label)} (${esc(m.locale)})</option>`).join('')}
                  </select>
                </label>
              </div>
              <label class="block space-y-1.5">
                <span class="font-label text-label-lg text-light-on-surface">Opening Greeting</span>
                <textarea id="cfgGreeting" rows="2" data-initial="${esc(c.greeting)}" class="cfg-field w-full rounded border border-light-surface-variant bg-light-surface px-3 py-2.5 text-body-sm text-light-on-surface input-recessed focus:border-light-primary focus:ring-0">${esc(c.greeting)}</textarea>
              </label>
            </section>

            <section class="space-y-3 pt-6 border-t border-light-outline-variant">
              <div class="flex items-center justify-between">
                <h2 class="font-title text-title-lg text-light-on-surface">Supported Languages</h2>
                <span class="font-mono text-mono-sm text-light-on-surface-variant">Google STT Chirp 3 · Auto-detect</span>
              </div>
              <div id="langChipsRow" class="flex items-center gap-2 flex-wrap"></div>
            </section>
          </div>

          <!-- TAB 2: Doctors & Hours -->
          <div data-panel="doctors" ${S.configTab === 'doctors' ? '' : 'hidden'} class="space-y-6">
            <section class="space-y-3">
              <h2 class="font-title text-title-lg text-light-on-surface">Providers &amp; Specialties</h2>
              <div class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant">
                ${(c.doctors || []).map((d) => `
                  <div class="py-3 flex items-center justify-between">
                    <div>
                      <p class="font-title text-title-sm text-light-on-surface">${esc(d.name)}</p>
                      <p class="font-body text-body-sm text-light-on-surface-variant">${esc(d.specialty)}</p>
                    </div>
                    <span class="font-mono text-mono-sm text-light-on-surface-variant">${esc(d.id)}</span>
                  </div>
                `).join('') || `<div class="py-4 text-body-sm text-light-on-surface-variant">No providers configured yet.</div>`}
              </div>
              <div class="flex items-center gap-2 pt-2">
                <input id="newDocName" type="text" placeholder="Dr. Maya Lin" class="flex-1 h-9 rounded border border-light-surface-variant px-3 text-body-sm input-recessed">
                <input id="newDocSpec" type="text" placeholder="Specialty (e.g. Pediatrics)" class="flex-1 h-9 rounded border border-light-surface-variant px-3 text-body-sm input-recessed">
                <button type="button" id="addDoctorBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low font-label text-label-md btn-tactile">+ Add Provider</button>
              </div>
            </section>

            <section class="space-y-3 pt-6 border-t border-light-outline-variant">
              <div class="flex items-center justify-between">
                <h2 class="font-title text-title-lg text-light-on-surface">Clinic Locations &amp; Hours</h2>
                <span class="font-mono text-mono-sm text-light-on-surface-variant">${esc(c.timezone)}</span>
              </div>
              <div class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant">
                ${(c.locations || []).map((l) => `
                  <div class="py-3 space-y-1">
                    <div class="flex items-center justify-between">
                      <span class="font-title text-title-sm text-light-on-surface">${esc(l.name)} (Code ${esc(l.code)})</span>
                      <span class="font-mono text-mono-sm text-light-on-surface-variant">${esc(l.id)}</span>
                    </div>
                    <p class="font-body text-body-sm text-light-on-surface-variant">${esc(l.hours_text || 'See schedule')}${l.address ? ` · ${esc(l.address)}` : ''}</p>
                  </div>
                `).join('') || `<div class="py-4 text-body-sm text-light-on-surface-variant">No locations configured yet.</div>`}
              </div>
            </section>
          </div>

          <!-- TAB 3: EHR Connection -->
          <div data-panel="ehr" ${S.configTab === 'ehr' ? '' : 'hidden'} class="space-y-4">
            <h2 class="font-title text-title-lg text-light-on-surface">Isolated EHR Connection</h2>
            <label class="block space-y-1.5">
              <span class="font-label text-label-lg text-light-on-surface">FHIR R4 Store Base URL</span>
              <input id="cfgFhirUrl" type="text" data-initial="${esc(c.ehr?.fhir_store_url || '')}" value="${esc(c.ehr?.fhir_store_url || '')}" class="cfg-field w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm text-light-on-surface input-recessed focus:border-light-primary focus:ring-0">
            </label>
            <div class="space-y-1.5">
              <span class="font-label text-label-lg text-light-on-surface">Credential Reference (Cloud Secret Manager / Keyless IAM)</span>
              <div class="flex items-center gap-2">
                <input id="secretField" type="text" readonly value="${esc(c.ehr?.secret_ref_display || 'Keyless GCP IAM (ADC)')}" class="flex-1 h-10 rounded border border-light-surface-variant bg-light-surface-container-low px-3 font-mono text-mono-sm text-light-on-surface focus:ring-0">
                <button type="button" id="copySecretBtn" class="h-10 px-3 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface-variant hover:text-light-on-surface btn-tactile inline-flex items-center gap-1.5 font-label text-label-md">
                  <svg class="w-4 h-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path></svg>
                  <span>Copy</span>
                </button>
                <button type="button" id="testEhrBtn" class="h-10 px-3.5 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-md btn-pine">
                  Verify FHIR Ping
                </button>
              </div>
              <p id="ehrPingOut" class="font-mono text-mono-sm text-light-on-surface-variant"></p>
            </div>
          </div>

          <!-- TAB 4: Knowledge Base -->
          <div data-panel="kb" ${S.configTab === 'kb' ? '' : 'hidden'} class="space-y-5">
            <div class="flex items-center justify-between">
              <h2 class="font-title text-title-lg text-light-on-surface">Clinic Knowledge Base (Gemini File Search)</h2>
              <span class="font-mono text-mono-sm text-light-on-surface-variant truncate max-w-xs">${esc(c.knowledge_base?.store_id || 'Auto-created on upload')}</span>
            </div>

            <div id="cfgDropzone" class="dropzone h-24 bg-light-surface-container-low border border-dashed border-light-surface-variant hover:border-light-primary rounded-lg px-5 flex items-center justify-between gap-4 cursor-pointer">
              <input id="cfgKbFile" type="file" class="hidden">
              <div class="flex items-center gap-3.5 min-w-0">
                <div class="w-9 h-9 rounded bg-light-surface border border-light-outline-variant flex items-center justify-center shrink-0">
                  <svg class="dropzone-icon w-4 h-4 text-light-on-surface-variant" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="17 8 12 3 7 8"></polyline><line x1="12" x2="12" y1="3" y2="15"></line></svg>
                </div>
                <div class="min-w-0">
                  <p class="font-title text-title-sm text-light-on-surface">Drop PDF, DOCX, or TXT files here</p>
                  <p class="font-body text-label-md text-light-on-surface-variant">Strictly scoped to ${esc(c.name)}</p>
                </div>
              </div>
              <button type="button" id="cfgBrowseKbBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container font-label text-label-md btn-tactile shrink-0">Browse file</button>
            </div>

            <div class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant">
              ${kbDocs.length ? kbDocs.map((d) => `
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
              `).join('') : `<div class="py-6 text-center text-body-sm text-light-on-surface-variant">No documents uploaded yet.</div>`}
            </div>

            <!-- Verify Grounded Answer Card -->
            <section class="bg-light-surface-container rounded-lg border border-light-outline-variant p-5 space-y-3.5">
              <div class="flex items-center justify-between">
                <h3 class="font-title text-title-md text-light-on-surface">Verify Grounded Answer</h3>
                <span class="font-mono text-mono-sm text-light-on-surface-variant">Strict RAG · 0 hallucination</span>
              </div>
              <form id="cfgKbForm" class="flex items-center gap-2.5">
                <input id="cfgKbQuery" type="text" placeholder="Ask about consultation fees, hours, insurance, or policies…" class="flex-1 h-9 rounded bg-light-surface border border-light-surface-variant px-3 text-body-sm input-recessed">
                <button type="submit" class="h-9 px-4 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-lg btn-pine shrink-0">Ask Agent</button>
              </form>
              <div id="cfgKbAnswer" hidden class="bg-light-surface rounded border border-light-outline-variant p-3.5 space-y-2">
                <p id="cfgKbAnswerText" class="font-body text-body-sm text-light-on-surface leading-relaxed"></p>
                <div id="cfgKbCites" class="flex items-center gap-2 flex-wrap"></div>
              </div>
            </section>
          </div>

          <!-- TAB 5: Escalation Rules & Routing -->
          <div data-panel="escalation" ${S.configTab === 'escalation' ? '' : 'hidden'} class="space-y-4">
            <h2 class="font-title text-title-lg text-light-on-surface">Escalation &amp; Routing Endpoints</h2>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <label class="block space-y-1.5">
                <span class="font-label text-label-lg text-light-on-surface">Escalation Phone</span>
                <input id="cfgEscPhone" type="text" data-initial="${esc(c.escalation?.phone || '')}" value="${esc(c.escalation?.phone || '')}" class="cfg-field w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
              </label>
              <label class="block space-y-1.5">
                <span class="font-label text-label-lg text-light-on-surface">Internal Notification Target</span>
                <input id="cfgEscTarget" type="text" data-initial="${esc(c.escalation?.notification_target || '')}" value="${esc(c.escalation?.notification_target || '')}" class="cfg-field w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 text-body-sm input-recessed">
              </label>
              <label class="block space-y-1.5">
                <span class="font-label text-label-lg text-light-on-surface">Web Call URL Slug (/call/&lt;slug&gt;)</span>
                <input id="cfgSlug" type="text" data-initial="${esc(c.slug)}" value="${esc(c.slug)}" class="cfg-field w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
              </label>
              <label class="block space-y-1.5">
                <span class="font-label text-label-lg text-light-on-surface">LiveKit SIP Number</span>
                <input id="cfgSip" type="text" data-initial="${esc(c.routing?.sip_number || '')}" value="${esc(c.routing?.sip_number || '')}" class="cfg-field w-full h-10 rounded border border-light-surface-variant bg-light-surface px-3 font-mono text-mono-sm input-recessed">
              </label>
            </div>
            <label class="block space-y-1.5">
              <span class="font-label text-label-lg text-light-on-surface">Urgent Triage Instructions</span>
              <textarea id="cfgUrgent" rows="2" data-initial="${esc(c.escalation?.urgent_instructions || '')}" class="cfg-field w-full rounded border border-light-surface-variant bg-light-surface px-3 py-2 text-body-sm input-recessed">${esc(c.escalation?.urgent_instructions || '')}</textarea>
            </label>
          </div>

        </div>

        <!-- Right (4 cols): Sticky Active Agent Card -->
        <aside class="col-span-12 lg:col-span-4 bg-light-surface-container-low rounded-lg border border-light-outline-variant p-5 space-y-5">
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-3">
              <span class="w-10 h-10 rounded-full bg-light-primary text-light-on-primary font-title text-title-md flex items-center justify-center shrink-0">${esc(initials(c.name))}</span>
              <div>
                <p class="font-title text-title-md text-light-on-surface">${esc(c.name)}</p>
                <p class="font-body text-label-md text-light-on-surface-variant">Dynamic Tenant Persona</p>
              </div>
            </div>
            <span class="px-2 py-0.5 rounded-full ${c.status === 'active' ? 'bg-success-container text-success' : 'bg-warning-container text-warning'} font-label text-label-md inline-flex items-center gap-1.5">
              <span class="w-1.5 h-1.5 rounded-full ${c.status === 'active' ? 'bg-success' : 'bg-warning'}"></span>
              ${esc(c.status)}
            </span>
          </div>

          <dl class="divide-y divide-light-outline-variant text-body-sm border-t border-light-outline-variant">
            <div class="py-2.5 flex items-center justify-between gap-2">
              <dt class="text-light-on-surface-variant">Languages</dt>
              <dd class="font-mono text-mono-sm text-light-on-surface">${esc((c.supported_languages || ['en']).join(', ').toUpperCase())}</dd>
            </div>
            <div class="py-2.5 flex items-center justify-between gap-2">
              <dt class="text-light-on-surface-variant">Providers</dt>
              <dd class="font-mono text-mono-sm text-light-on-surface tabular-nums">${(c.doctors || []).length} active</dd>
            </div>
            <div class="py-2.5 flex items-center justify-between gap-2">
              <dt class="text-light-on-surface-variant">Docs Indexed</dt>
              <dd class="font-mono text-mono-sm text-light-on-surface tabular-nums">${indexedCount} files</dd>
            </div>
            <div class="py-2.5 flex items-center justify-between gap-2">
              <dt class="text-light-on-surface-variant">Escalation Target</dt>
              <dd class="font-mono text-mono-sm text-light-on-surface truncate max-w-[140px]">${esc(c.escalation?.phone || c.escalation?.notification_target || 'Front Desk')}</dd>
            </div>
          </dl>

          <div class="pt-1">
            <span class="w-full px-3 py-2 rounded bg-sage text-on-sage font-label text-label-md inline-flex items-center justify-center gap-2">
              <svg class="w-3.5 h-3.5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="11" x="3" y="11" rx="2" ry="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>
              Tenant-Isolated Vault · FHIR R4
            </span>
          </div>
        </aside>
      </div>
    </div>

    <!-- Floating Bottom Unsaved-Changes Pill -->
    <div id="dirtyPill" hidden class="dirty-pill-in fixed bottom-6 left-1/2 z-40 rounded-full bg-obsidian text-dark-on-surface px-4 py-2 shadow-xl border border-obsidian-border flex items-center gap-3">
      <span class="w-1.5 h-1.5 rounded-full bg-warning"></span>
      <span class="font-body text-body-sm">Unsaved changes</span>
      <span class="w-px h-4 bg-obsidian-border"></span>
      <button type="button" id="discardChangesBtn" class="font-label text-label-md text-obsidian-muted hover:text-dark-on-surface">Discard</button>
      <button type="button" id="pillSaveBtn" class="px-3 py-1 rounded-full bg-dark-primary text-obsidian font-label text-label-md font-semibold">Save</button>
    </div>
  `;

  document.getElementById('cfgTestCallBtn')?.addEventListener('click', () => setView('testcall', c.clinic_id));

  // Sliding tab underline
  const tabIndicator = document.getElementById('tabIndicator');
  const tabs = Array.from(document.querySelectorAll('.config-tab'));
  function activateTab(tabBtn) {
    S.configTab = tabBtn.dataset.tab;
    if (tabIndicator) {
      tabIndicator.style.width = `${tabBtn.offsetWidth}px`;
      tabIndicator.style.transform = `translateX(${tabBtn.offsetLeft}px)`;
    }
    tabs.forEach((t) => {
      const on = t === tabBtn;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      t.classList.toggle('text-light-on-surface', on);
      t.classList.toggle('font-semibold', on);
      t.classList.toggle('text-light-on-surface-variant', !on);
    });
    document.querySelectorAll('#configFormArea [data-panel]').forEach((p) => {
      p.hidden = p.dataset.panel !== S.configTab;
    });
  }
  const initialTab = tabs.find((t) => t.dataset.tab === S.configTab) || tabs[0];
  requestAnimationFrame(() => activateTab(initialTab));
  tabs.forEach((t) => t.addEventListener('click', () => activateTab(t)));

  // Dirty tracking
  const fields = Array.from(document.querySelectorAll('.cfg-field'));
  const saveBtn = document.getElementById('saveConfigBtn');
  const dirtyPill = document.getElementById('dirtyPill');
  let langsDirty = false;

  function checkDirty() {
    const isDirty = langsDirty || fields.some((f) => f.value !== f.getAttribute('data-initial'));
    if (saveBtn) {
      saveBtn.disabled = !isDirty;
      saveBtn.classList.toggle('opacity-45', !isDirty);
      saveBtn.classList.toggle('cursor-not-allowed', !isDirty);
      saveBtn.classList.toggle('hover:bg-light-primary-container', isDirty);
    }
    if (dirtyPill) dirtyPill.hidden = !isDirty;
  }

  fields.forEach((f) => {
    f.addEventListener('input', checkDirty);
    f.addEventListener('change', checkDirty);
  });

  // Language chips interactive row
  function renderLangChips() {
    const row = document.getElementById('langChipsRow');
    if (!row) return;
    const availableToAdd = Object.keys(LANG_META).filter((code) => !draftLangs.includes(code));
    row.innerHTML = draftLangs.map((code, idx) => {
      const info = langInfo(code);
      const isPrimary = idx === 0;
      return `
        <span class="lang-chip lang-chip-in h-8 px-3 rounded-full ${isPrimary ? 'bg-sage text-on-sage' : 'bg-light-surface-container-low border border-light-outline-variant text-light-on-surface'} font-label text-label-md inline-flex items-center gap-2">
          ${esc(info.label)}${isPrimary ? ' · Primary' : ''}
          ${draftLangs.length > 1 ? `<button type="button" data-rm-lang="${esc(code)}" class="remove-chip hover:opacity-70">×</button>` : ''}
        </span>
      `;
    }).join('') + (availableToAdd.length ? `
      <select id="addLangSelect" class="h-8 px-3 rounded-full border border-dashed border-light-surface-variant bg-light-surface text-light-on-surface-variant hover:border-light-primary font-label text-label-md">
        <option value="">+ Add language</option>
        ${availableToAdd.map((code) => `<option value="${code}">${esc(langInfo(code).label)}</option>`).join('')}
      </select>
    ` : '');

    row.querySelectorAll('[data-rm-lang]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const chip = btn.closest('.lang-chip');
        const code = btn.dataset.rmLang;
        chip?.classList.add('is-removing');
        setTimeout(() => {
          draftLangs = draftLangs.filter((x) => x !== code);
          langsDirty = true;
          renderLangChips();
          checkDirty();
        }, 160);
      });
    });

    document.getElementById('addLangSelect')?.addEventListener('change', (e) => {
      const code = e.target.value;
      if (!code) return;
      draftLangs.push(code);
      langsDirty = true;
      renderLangChips();
      checkDirty();
    });
  }
  renderLangChips();

  async function commitSave() {
    try {
      const payload = {
        name: document.getElementById('cfgName').value.trim(),
        default_language: document.getElementById('cfgDefaultLang').value,
        greeting: document.getElementById('cfgGreeting').value.trim(),
        supported_languages: draftLangs,
        slug: document.getElementById('cfgSlug').value.trim(),
        ehr: { fhir_store_url: document.getElementById('cfgFhirUrl').value.trim() },
        routing: {
          web_slug: document.getElementById('cfgSlug').value.trim(),
          sip_number: document.getElementById('cfgSip').value.trim(),
        },
        escalation: {
          phone: document.getElementById('cfgEscPhone').value.trim(),
          notification_target: document.getElementById('cfgEscTarget').value.trim(),
          urgent_instructions: document.getElementById('cfgUrgent').value.trim(),
        },
      };
      await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      await loadPlatform();
      showToast('Configuration saved to Firestore');
      renderConfig(container, { setView });
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  }

  saveBtn?.addEventListener('click', commitSave);
  document.getElementById('pillSaveBtn')?.addEventListener('click', commitSave);
  document.getElementById('discardChangesBtn')?.addEventListener('click', () => {
    fields.forEach((f) => { f.value = f.getAttribute('data-initial'); });
    draftLangs = [...(c.supported_languages || ['en'])];
    langsDirty = false;
    renderLangChips();
    checkDirty();
  });

  // Add Provider
  document.getElementById('addDoctorBtn')?.addEventListener('click', async () => {
    const name = document.getElementById('newDocName')?.value.trim();
    const spec = document.getElementById('newDocSpec')?.value.trim() || 'Primary Care';
    if (!name) return showToast('Enter a provider name');
    const id = 'dr-' + name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
    const doctors = [...(c.doctors || []), { id, name, specialty: spec }];
    await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ doctors }),
    });
    await loadPlatform();
    showToast(`Added ${name}`);
    renderConfig(container, { setView });
  });

  // Copy Secret Morph
  const copyBtn = document.getElementById('copySecretBtn');
  if (copyBtn) {
    const origHtml = copyBtn.innerHTML;
    copyBtn.addEventListener('click', () => {
      const val = document.getElementById('secretField')?.value || '';
      if (navigator.clipboard) navigator.clipboard.writeText(val).catch(() => {});
      copyBtn.innerHTML = `<svg class="w-4 h-4 text-success" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg><span class="text-success">Copied</span>`;
      setTimeout(() => { copyBtn.innerHTML = origHtml; }, 1500);
    });
  }

  // Test EHR Ping
  document.getElementById('testEhrBtn')?.addEventListener('click', async () => {
    const out = document.getElementById('ehrPingOut');
    if (out) out.textContent = 'Pinging FHIR R4 store…';
    try {
      const res = await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}/onboarding/ehr`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fhir_store_url: document.getElementById('cfgFhirUrl').value.trim() }),
      });
      await loadPlatform();
      if (out) out.textContent = `${res.ok ? '✓' : '✗'} ${res.message}`;
      showToast(res.ok ? 'FHIR R4 store connected' : `FHIR error: ${res.message}`);
    } catch (err) {
      if (out) out.textContent = `✗ ${err.message}`;
    }
  });

  // KB Dropzone & Upload
  const dz = document.getElementById('cfgDropzone');
  const fileInp = document.getElementById('cfgKbFile');
  async function handleFileUpload(file) {
    if (!file) return;
    const fd = new FormData();
    fd.append('file', file);
    showToast(`Uploading & indexing ${file.name}…`);
    try {
      const res = await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}/kb/upload`, { method: 'POST', body: fd });
      await loadPlatform();
      showToast(`Indexed ${res.document.filename} (${res.document.status})`);
      renderConfig(container, { setView });
    } catch (err) {
      showToast(`KB upload failed: ${err.message}`);
    }
  }
  ['dragenter', 'dragover'].forEach((ev) => dz?.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add('is-dragover'); }));
  ['dragleave', 'drop'].forEach((ev) => dz?.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove('is-dragover'); }));
  dz?.addEventListener('drop', (e) => handleFileUpload(e.dataTransfer?.files?.[0]));
  dz?.addEventListener('click', () => fileInp?.click());
  document.getElementById('cfgBrowseKbBtn')?.addEventListener('click', (e) => { e.stopPropagation(); fileInp?.click(); });
  fileInp?.addEventListener('change', () => {
    if (fileInp.files?.[0]) handleFileUpload(fileInp.files[0]);
    fileInp.value = '';
  });

  // KB Grounded Answer Test + Citation Hover Highlight
  document.getElementById('cfgKbForm')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const q = document.getElementById('cfgKbQuery')?.value.trim();
    if (!q) return;
    const box = document.getElementById('cfgKbAnswer');
    const txt = document.getElementById('cfgKbAnswerText');
    const citesEl = document.getElementById('cfgKbCites');
    box.hidden = false;
    txt.innerHTML = `<span class="text-light-on-surface-variant">Querying ${esc(c.name)}'s isolated Gemini File Search store…</span>`;
    citesEl.innerHTML = '';
    try {
      const res = await api(`/api/clinics/${encodeURIComponent(c.clinic_id)}/kb/query`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: q }),
      });
      txt.innerHTML = `<span id="cfgGroundedSentence" class="grounded-sentence">${esc(res.answer)}</span>`;
      const cites = res.citations || [];
      citesEl.innerHTML = cites.length
        ? cites.map((title) => `<button type="button" class="cfg-cite-chip chip-pop-in px-2 py-0.5 rounded bg-sage text-on-sage font-mono text-mono-sm hover:underline">${esc(title)}</button>`).join('')
        : `<span class="font-mono text-mono-sm text-light-on-surface-variant">No citation matched</span>`;
      const sentence = document.getElementById('cfgGroundedSentence');
      citesEl.querySelectorAll('.cfg-cite-chip').forEach((chip) => {
        chip.addEventListener('mouseenter', () => sentence?.classList.add('is-highlighted'));
        chip.addEventListener('mouseleave', () => sentence?.classList.remove('is-highlighted'));
      });
    } catch (err) {
      txt.innerHTML = `<span class="text-light-error">${esc(err.message)}</span>`;
    }
  });
}
