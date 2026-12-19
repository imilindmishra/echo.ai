import { S, activeClinic, api, esc, formatTimeAgo, isCurrentSeq, nextRenderSeq, shiftDateISO, showToast } from '../api.js';

export function operationsSkeleton() {
  return `
    <div class="max-w-6xl mx-auto space-y-7" aria-busy="true" aria-label="Loading Daily Operations">
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div class="space-y-2">
          <div class="skel h-3 w-40"></div>
          <div class="flex items-center gap-3">
            <div class="skel h-8 w-44"></div>
            <div class="skel h-6 w-28 rounded-full"></div>
          </div>
        </div>
        <div class="flex items-center gap-2.5">
          <div class="skel h-9 w-48 rounded"></div>
          <div class="skel h-9 w-36 rounded"></div>
          <div class="skel h-9 w-28 rounded"></div>
        </div>
      </header>

      <section class="grid grid-cols-2 sm:grid-cols-4 divide-x divide-light-outline-variant py-4 border-t border-b border-light-outline-variant">
        ${[1, 2, 3, 4].map((i) => `
          <div class="${i === 1 ? 'pr-6' : i === 4 ? 'pl-6' : 'px-6'} space-y-2">
            <div class="skel h-3 w-24"></div>
            <div class="skel h-7 w-14"></div>
          </div>
        `).join('')}
      </section>

      <div class="grid grid-cols-12 gap-8 items-start">
        <div class="col-span-12 lg:col-span-8 space-y-8">
          <section class="space-y-3">
            <div class="flex justify-between"><div class="skel h-4 w-56"></div><div class="skel h-3 w-16"></div></div>
            <div class="border border-light-outline-variant rounded-md divide-y divide-light-outline-variant overflow-hidden">
              ${[1, 2].map(() => `
                <div class="p-4 border-l-4 border-rose-border flex items-start justify-between gap-4">
                  <div class="space-y-2 flex-1">
                    <div class="flex gap-2"><div class="skel h-4 w-32"></div><div class="skel h-4 w-20"></div></div>
                    <div class="skel h-3.5 w-full"></div>
                    <div class="skel h-3 w-28"></div>
                  </div>
                  <div class="flex gap-2"><div class="skel h-8 w-20"></div><div class="skel h-8 w-24"></div></div>
                </div>
              `).join('')}
            </div>
          </section>

          <section class="space-y-3">
            <div class="flex justify-between"><div class="skel h-4 w-44"></div><div class="skel h-3 w-28"></div></div>
            <div class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant">
              ${[1, 2, 3, 4].map(() => `
                <div class="py-3 flex items-center justify-between gap-4">
                  <div class="flex items-center gap-4"><div class="skel h-3.5 w-16"></div><div class="skel h-4 w-32"></div><div class="skel h-5 w-24"></div></div>
                  <div class="flex items-center gap-4"><div class="skel h-3.5 w-20"></div><div class="skel h-3.5 w-20"></div></div>
                </div>
              `).join('')}
            </div>
          </section>

          <section class="space-y-3">
            <div class="skel h-4 w-48"></div>
            <div class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant">
              ${[1, 2].map(() => `
                <div class="py-3.5 flex justify-between gap-4">
                  <div class="space-y-2 flex-1"><div class="flex gap-2"><div class="skel h-5 w-16"></div><div class="skel h-4 w-44"></div></div><div class="skel h-3.5 w-5/6"></div></div>
                  <div class="skel h-3 w-20"></div>
                </div>
              `).join('')}
            </div>
          </section>
        </div>

        <aside class="col-span-12 lg:col-span-4 bg-light-surface-container-low rounded-lg border border-light-outline-variant p-5 space-y-6">
          <div class="space-y-3">
            <div class="flex justify-between"><div class="skel h-4 w-36"></div><div class="skel h-3.5 w-16"></div></div>
            <div class="space-y-2"><div class="skel h-3.5 w-28"></div><div class="flex flex-wrap gap-1.5"><div class="skel h-7 w-24"></div><div class="skel h-7 w-24"></div><div class="skel h-7 w-24"></div></div></div>
            <div class="space-y-2 pt-3 border-t border-light-outline-variant"><div class="skel h-3.5 w-32"></div><div class="flex flex-wrap gap-1.5"><div class="skel h-7 w-24"></div><div class="skel h-7 w-24"></div></div></div>
          </div>
          <div class="pt-5 border-t border-light-outline-variant space-y-2.5">
            <div class="skel h-4 w-28"></div>
            ${[1, 2, 3, 4].map(() => `<div class="py-2 flex justify-between border-b border-light-outline-variant"><div class="skel h-3.5 w-20"></div><div class="skel h-3.5 w-28"></div></div>`).join('')}
          </div>
          <div class="pt-4 space-y-2">
            <div class="skel h-4 w-36"></div>
            <div class="skel h-12 w-full"></div>
          </div>
        </aside>
      </div>
    </div>
  `;
}

function rollNumber(el, val) {
  if (!el) return;
  el.textContent = String(val);
  el.classList.remove('digit-roll');
  void el.offsetWidth;
  el.classList.add('digit-roll');
}

export async function renderOperations(container, { setView }) {
  const seq = nextRenderSeq();
  if (!S.selectedClinicId && S.clinics.length) {
    S.selectedClinicId = S.clinics[0].clinic_id;
  }
  const c = activeClinic();
  if (!c) {
    container.innerHTML = `<div class="max-w-6xl mx-auto py-16 text-center text-light-on-surface-variant">No clinic found. Onboard a clinic first.</div>`;
    return;
  }

  // Compute target query date from opsRange
  if (S.opsRange === 'today') S.opsDate = shiftDateISO(0);
  else if (S.opsRange === 'yesterday') S.opsDate = shiftDateISO(-1);

  container.innerHTML = operationsSkeleton();

  let ov = { tiles: {}, appointments: [], messages: [], availability: [], info: {} };
  let briefs = [];
  let escalations = [];
  let fhirErr = '';

  try {
    const pageData = await api(
      `/api/pages/operations?clinic_id=${encodeURIComponent(c.clinic_id)}&date=${encodeURIComponent(S.opsDate)}&location=all`
    );
    if (!isCurrentSeq(seq)) return;
    ov = pageData.overview || ov;
    fhirErr = pageData.fhir_error || '';
    briefs = pageData.call_briefs || [];
    escalations = (pageData.escalations || []).filter((a) => a.status === 'open');
  } catch (err) {
    if (!isCurrentSeq(seq)) return;
    fhirErr = err.message || 'Failed to load clinic operations';
  }

  const locationsList = ov.info?.locations || c.locations || [];
  const appointments = ov.appointments || [];
  const filteredAppts = S.opsLocation === 'all'
    ? appointments
    : appointments.filter((a) => a.location === S.opsLocation || a.locationLabel === S.opsLocation);
  const availList = ov.availability || [];
  const langsText = (c.supported_languages || ['en']).map((l) => l.toUpperCase()).join(', ');

  container.innerHTML = `
    <div class="max-w-6xl mx-auto space-y-7">
      <!-- Breadcrumb & Editorial Header -->
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div>
          <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">
            <button type="button" id="opsBreadcrumbPlatform" class="hover:text-light-on-surface">Platform</button> / ${esc(c.name)}
          </p>
          <div class="flex items-center gap-3 flex-wrap">
            <h1 class="font-headline text-headline-lg text-light-on-surface">Daily Operations</h1>
            <span class="px-2.5 py-0.5 rounded-full bg-sage text-on-sage font-mono text-mono-sm inline-flex items-center gap-1.5">
              <span class="w-1.5 h-1.5 rounded-full bg-success"></span>
              ${esc(c.clinic_id)}
            </span>
          </div>
        </div>
        <div class="flex items-center gap-2.5 shrink-0 flex-wrap">
          <!-- Sliding Segmented Date Control -->
          <div id="dateSegControl" class="relative h-9 p-1 rounded bg-light-surface-container-low border border-light-outline-variant inline-flex items-center gap-1" role="group" aria-label="Date range">
            <span id="dateThumb" class="absolute top-1 left-1 h-7 rounded-sm bg-light-surface border border-light-outline-variant nav-pill-active pointer-events-none transition-all duration-200" style="width:54px;"></span>
            <button type="button" data-range="today" class="date-seg-btn relative z-10 h-7 px-2.5 rounded-sm font-label text-label-md transition-colors duration-150">Today</button>
            <button type="button" data-range="yesterday" class="date-seg-btn relative z-10 h-7 px-2.5 rounded-sm font-label text-label-md transition-colors duration-150">Yesterday</button>
            <button type="button" data-range="custom" class="date-seg-btn relative z-10 h-7 px-2.5 rounded-sm font-label text-label-md transition-colors duration-150">Date</button>
          </div>
          <input id="opsDateInput" type="date" value="${esc(S.opsDate)}" aria-label="Choose date" class="h-9 rounded bg-light-surface border border-light-surface-variant px-2.5 text-body-sm text-light-on-surface font-mono ${S.opsRange === 'custom' ? '' : 'hidden'}">
          <select id="locationFilter" aria-label="Filter by clinic location" class="h-9 rounded bg-light-surface border border-light-surface-variant px-3 pr-8 text-body-sm text-light-on-surface btn-tactile focus:border-light-primary focus:ring-0">
            <option value="all">All Locations (${locationsList.length || 0})</option>
            ${locationsList.map((loc) => `<option value="${esc(loc.id)}" ${S.opsLocation === loc.id ? 'selected' : ''}>${esc(loc.label || loc.name)}</option>`).join('')}
          </select>
          <button type="button" id="opsTestCallBtn" class="h-9 px-4 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-lg btn-pine inline-flex items-center gap-2 transition-colors duration-state-change">
            <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path><line x1="12" x2="12" y1="19" y2="22"></line></svg>
            <span>Test Call</span>
          </button>
        </div>
      </header>

      ${fhirErr ? `
        <div class="rounded-md bg-rose-tint border border-rose-border px-4 py-2.5 text-body-sm text-light-error">
          FHIR Store Note: ${esc(fhirErr)}
        </div>
      ` : ''}

      <!-- Compact 4-Metric KPI Ribbon -->
      <section aria-label="Clinic summary metrics" class="grid grid-cols-2 sm:grid-cols-4 divide-x divide-light-outline-variant py-4 border-t border-b border-light-outline-variant">
        <div class="pr-6">
          <p class="font-body text-label-md text-light-on-surface-variant">Confirmed Appts</p>
          <p id="opsBookedCount" class="font-display text-display-lg text-light-on-surface tabular-nums mt-1">${ov.tiles?.confirmed ?? 0}</p>
        </div>
        <div class="px-6">
          <p class="font-body text-label-md text-light-on-surface-variant">Calls Handled</p>
          <p class="font-display text-display-lg text-light-on-surface tabular-nums mt-1">${briefs.length}</p>
        </div>
        <div class="px-6">
          <p class="font-body text-label-md text-light-on-surface-variant">Needs Follow-up</p>
          <p id="escalationCount" class="font-display text-display-lg ${escalations.length ? 'text-light-error' : 'text-light-on-surface'} tabular-nums mt-1">${escalations.length}</p>
        </div>
        <div class="pl-6">
          <p class="font-body text-label-md text-light-on-surface-variant">Total On Schedule</p>
          <p class="font-display text-display-lg text-light-on-surface tabular-nums mt-1">${ov.tiles?.total ?? 0}</p>
        </div>
      </section>

      <!-- 2-Column Workspace (8 cols Primary Ops / 4 cols Warm-Stone Rail) -->
      <div class="grid grid-cols-12 gap-8 items-start">
        <!-- Left Primary Column (8 cols) -->
        <div class="col-span-12 lg:col-span-8 space-y-8">

          <!-- 1) Escalated Calls Needing Follow-Up -->
          <section class="space-y-3">
            <div class="flex items-center justify-between">
              <div class="flex items-center gap-2">
                <span class="w-1.5 h-1.5 rounded-full ${escalations.length ? 'bg-light-error' : 'bg-success'}" aria-hidden="true"></span>
                <h2 id="escHeading" class="font-title text-title-lg text-light-on-surface">Escalated Calls Needing Follow-Up (${escalations.length})</h2>
              </div>
              <span class="font-mono text-mono-sm text-light-on-surface-variant">SLA &lt; 15m</span>
            </div>

            <div id="escalationsList" class="border border-light-outline-variant rounded-md divide-y divide-light-outline-variant overflow-hidden">
              ${escalations.length ? escalations.map((a) => `
                <article data-alert-id="${esc(a.alert_id)}" class="escalation-card p-4 border-l-4 border-light-error bg-light-surface flex items-start justify-between gap-4">
                  <div class="space-y-1.5 min-w-0">
                    <div class="flex items-center gap-2.5 flex-wrap">
                      <span class="font-title text-title-md text-light-on-surface">${esc(a.caller_name)}</span>
                      <span class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums">${esc(formatTimeAgo(a.created_at))}</span>
                      <span class="px-2 py-0.5 rounded bg-light-error-container text-light-error font-label text-label-md uppercase">${esc(a.severity)}</span>
                    </div>
                    <p class="font-body text-body-sm text-light-on-surface-variant">${esc(a.reason)}</p>
                    <p class="font-mono text-mono-sm text-light-on-surface tabular-nums">${esc(a.caller_phone || a.destination || 'Front Desk')}</p>
                  </div>
                  <div class="flex items-center gap-2 shrink-0">
                    <button type="button" data-callback="${esc(a.caller_phone || a.destination)}" class="callback-btn h-8 px-3 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-md btn-pine transition-colors duration-state-change">Call Back</button>
                    <button type="button" data-resolve-id="${esc(a.alert_id)}" class="resolve-btn h-8 px-3 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-md btn-tactile transition-colors duration-state-change">Mark Resolved</button>
                  </div>
                </article>
              `).join('') : `
                <div class="p-5 text-center font-body text-body-sm text-light-on-surface-variant bg-light-surface">
                  All clear — no open escalations for ${esc(c.name)}.
                </div>
              `}
            </div>
          </section>

          <!-- 2) Today's AI-Booked Appointments -->
          <section class="space-y-3">
            <div class="flex items-center justify-between">
              <h2 class="font-title text-title-lg text-light-on-surface">Appointments (${esc(S.opsDate)})</h2>
              <span class="font-mono text-mono-sm text-light-on-surface-variant">${filteredAppts.length} shown · Google FHIR R4</span>
            </div>

            <div class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant" id="appointmentsList">
              ${filteredAppts.length ? filteredAppts.map((a) => {
                const dotCls = a.statusLabel === 'Confirmed' ? 'bg-success' : a.statusLabel === 'Cancelled' ? 'bg-light-error' : 'bg-warning';
                return `
                  <div data-location="${esc(a.location)}" class="py-3 flex items-center justify-between gap-4">
                    <div class="flex items-center gap-4 min-w-0">
                      <span class="font-mono text-mono-sm text-light-on-surface tabular-nums w-20 shrink-0">${esc(a.time)}</span>
                      <span class="font-title text-title-sm text-light-on-surface truncate">${esc(a.patient)}</span>
                      <span class="px-2 py-0.5 rounded bg-light-surface-container-low border border-light-outline-variant font-label text-label-md text-light-on-surface-variant shrink-0">${esc(a.reason || a.type)}</span>
                    </div>
                    <div class="flex items-center gap-4 shrink-0">
                      <span class="font-body text-body-sm text-light-on-surface-variant">${esc(a.locationLabel)}</span>
                      <span class="inline-flex items-center gap-1.5 font-label text-label-md text-light-on-surface-variant">
                        <span class="w-1.5 h-1.5 rounded-full ${dotCls}" aria-hidden="true"></span>
                        ${esc(a.statusLabel)}
                      </span>
                    </div>
                  </div>
                `;
              }).join('') : `
                <div class="py-6 text-center font-body text-body-sm text-light-on-surface-variant">No appointments scheduled on ${esc(S.opsDate)}.</div>
              `}
            </div>
          </section>

          <!-- 3) Recent Multilingual Call Briefs -->
          <section class="space-y-3">
            <h2 class="font-title text-title-lg text-light-on-surface">Recent Multilingual Call Briefs</h2>
            <div class="border-t border-b border-light-outline-variant divide-y divide-light-outline-variant">
              ${briefs.length ? briefs.slice(0, 6).map((b) => {
                const langTag = (b.detected_language || 'en').toUpperCase();
                return `
                  <div class="py-3.5 flex items-start justify-between gap-4">
                    <div class="space-y-1 min-w-0">
                      <div class="flex items-center gap-2.5 flex-wrap">
                        <span class="px-1.5 py-0.5 rounded bg-sage text-on-sage font-mono text-mono-sm">${esc(langTag)} → EN</span>
                        <span class="font-title text-title-sm text-light-on-surface">${esc(b.caller_name)} · ${esc(b.outcome)}</span>
                      </div>
                      <p class="font-body text-body-sm text-light-on-surface-variant">${esc(b.summary)}</p>
                    </div>
                    <span class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums shrink-0">${esc(formatTimeAgo(b.created_at))} · ${esc(b.channel)}</span>
                  </div>
                `;
              }).join('') : `
                <div class="py-6 text-center font-body text-body-sm text-light-on-surface-variant">No call briefs recorded for ${esc(c.name)} yet.</div>
              `}
            </div>
          </section>
        </div>

        <!-- Right Rail (4 cols, #FAF9F6 Recessed Panel) -->
        <aside class="col-span-12 lg:col-span-4 bg-light-surface-container-low rounded-lg border border-light-outline-variant p-5 space-y-6 relative">
          <!-- Upcoming Availability -->
          <div class="space-y-3.5">
            <div class="flex items-center justify-between">
              <h2 class="font-title text-title-md text-light-on-surface">Upcoming Availability</h2>
              <span class="inline-flex items-center gap-1.5 font-mono text-mono-sm text-success">
                <span class="w-1.5 h-1.5 rounded-full bg-success ehr-live-dot" aria-hidden="true"></span>
                FHIR Live
              </span>
            </div>

            <div class="space-y-4">
              ${availList.length ? availList.map((loc) => `
                <div class="space-y-2 pt-2 first:pt-0 first:border-t-0 border-t border-light-outline-variant">
                  <p class="font-body text-body-sm text-light-on-surface font-medium">${esc(loc.label)}</p>
                  <div class="flex flex-wrap gap-1.5">
                    ${(loc.days || []).length ? loc.days.map((d) => `
                      <button type="button" data-loc="${esc(loc.label)}" data-date="${esc(d.date)}" data-label="${esc(d.label)}" data-free="${d.free}" class="slot-chip h-7 px-2.5 rounded bg-light-surface border border-light-surface-variant hover:border-light-primary font-mono text-mono-sm text-light-on-surface btn-tactile tabular-nums">
                        ${esc(d.label)} · ${d.free}
                      </button>
                    `).join('') : `<span class="font-mono text-mono-sm text-light-on-surface-variant">No free slots</span>`}
                  </div>
                </div>
              `).join('') : `<p class="font-body text-body-sm text-light-on-surface-variant">No upcoming FHIR slots found.</p>`}
            </div>

            <!-- Anchored Spring Slot Popover -->
            <div id="slotPopover" hidden class="popover-spring absolute right-5 top-20 z-30 w-64 rounded-lg bg-light-surface border border-light-outline-variant shadow-xl p-3.5 space-y-2.5">
              <div class="flex items-start justify-between gap-2">
                <div>
                  <p id="slotPopoverTitle" class="font-mono text-mono-sm font-medium text-light-on-surface tabular-nums"></p>
                  <p id="slotPopoverMeta" class="font-body text-label-md text-light-on-surface-variant"></p>
                </div>
                <button type="button" id="closeSlotPopover" aria-label="Close slot details" class="text-light-on-surface-variant hover:text-light-on-surface text-body-sm leading-none px-1">×</button>
              </div>
              <p class="font-mono text-mono-sm text-light-on-surface-variant">FHIR R4 · Atomic ifMatch Lock</p>
              <button type="button" id="popoverTestCallBtn" class="w-full h-8 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-md btn-pine">
                Book via Voice Test Call
              </button>
            </div>
          </div>

          <!-- Clinic Routing Spec Table -->
          <div class="pt-5 border-t border-light-outline-variant space-y-3">
            <div class="flex items-center justify-between">
              <h2 class="font-title text-title-md text-light-on-surface">Clinic Routing</h2>
              <button type="button" id="editRoutingLink" class="font-label text-label-md text-light-primary hover:underline">Edit</button>
            </div>
            <dl class="divide-y divide-light-outline-variant text-body-sm">
              <div class="py-2 flex items-center justify-between gap-2">
                <dt class="text-light-on-surface-variant">Web URL</dt>
                <dd class="font-mono text-mono-sm text-light-on-surface truncate">/call/${esc(c.slug)}</dd>
              </div>
              <div class="py-2 flex items-center justify-between gap-2">
                <dt class="text-light-on-surface-variant">SIP Number</dt>
                <dd class="font-mono text-mono-sm text-light-on-surface tabular-nums">${esc(c.routing?.sip_number || 'Web-only')}</dd>
              </div>
              <div class="py-2 flex items-center justify-between gap-2">
                <dt class="text-light-on-surface-variant">Escalation</dt>
                <dd class="font-mono text-mono-sm text-light-on-surface truncate">${esc(c.escalation?.phone || c.escalation?.notification_target || 'Front Desk')}</dd>
              </div>
              <div class="py-2 flex items-center justify-between gap-2">
                <dt class="text-light-on-surface-variant">Languages</dt>
                <dd class="font-mono text-mono-sm text-light-on-surface">${esc(langsText)}</dd>
              </div>
            </dl>
          </div>

          <!-- FHIR Office Messages -->
          <div class="pt-5 border-t border-light-outline-variant space-y-2.5">
            <h2 class="font-title text-title-md text-light-on-surface">FHIR Office Messages</h2>
            ${(ov.messages || []).length ? ov.messages.map((m) => `
              <div class="py-1.5 border-b last:border-b-0 border-light-outline-variant text-body-sm">
                <div class="flex items-center justify-between gap-2">
                  <span class="font-title text-title-sm text-light-on-surface truncate">${esc(m.name)}</span>
                  <span class="font-mono text-mono-sm text-light-on-surface-variant shrink-0">${esc(m.when)}</span>
                </div>
                <p class="text-light-on-surface-variant text-[13px] mt-0.5">${esc(m.text)}</p>
              </div>
            `).join('') : `<p class="text-body-sm text-light-on-surface-variant">No office messages.</p>`}
          </div>
        </aside>
      </div>
    </div>
  `;

  // Wire header controls
  document.getElementById('opsBreadcrumbPlatform')?.addEventListener('click', () => setView('platform', ''));
  document.getElementById('opsTestCallBtn')?.addEventListener('click', () => setView('testcall', c.clinic_id));
  document.getElementById('editRoutingLink')?.addEventListener('click', () => {
    S.configTab = 'escalation';
    setView('config', c.clinic_id);
  });

  // Segmented date thumb animation
  const segCtrl = document.getElementById('dateSegControl');
  const thumb = document.getElementById('dateThumb');
  const segBtns = Array.from(segCtrl?.querySelectorAll('.date-seg-btn') || []);
  function positionThumb(btn) {
    if (!thumb || !btn) return;
    thumb.style.width = `${btn.offsetWidth}px`;
    thumb.style.transform = `translateX(${btn.offsetLeft - 4}px)`;
    segBtns.forEach((b) => {
      b.classList.toggle('text-light-on-surface', b === btn);
      b.classList.toggle('text-light-on-surface-variant', b !== btn);
    });
  }
  const activeSeg = segBtns.find((b) => b.dataset.range === S.opsRange) || segBtns[0];
  requestAnimationFrame(() => positionThumb(activeSeg));

  segBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      S.opsRange = btn.dataset.range;
      renderOperations(container, { setView });
    });
  });

  document.getElementById('opsDateInput')?.addEventListener('change', (e) => {
    S.opsRange = 'custom';
    S.opsDate = e.target.value || shiftDateISO(0);
    renderOperations(container, { setView });
  });

  document.getElementById('locationFilter')?.addEventListener('change', (e) => {
    S.opsLocation = e.target.value;
    renderOperations(container, { setView });
  });

  // Escalation Resolve + Smooth Collapse + Undo Toast
  let currentEsc = escalations.length;
  document.getElementById('escalationsList')?.addEventListener('click', async (e) => {
    const cb = e.target.closest('.callback-btn');
    if (cb) {
      showToast(`Initiating callback to ${cb.dataset.callback || 'caller'}…`);
      return;
    }
    const btn = e.target.closest('.resolve-btn');
    if (!btn) return;
    const alertId = btn.dataset.resolveId;
    const card = btn.closest('.escalation-card');
    if (!card || !alertId) return;

    try {
      await api(`/api/escalations/${encodeURIComponent(alertId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: 'resolved' }),
      });
      card.classList.add('is-collapsing');
      currentEsc = Math.max(0, currentEsc - 1);
      rollNumber(document.getElementById('escalationCount'), currentEsc);
      const heading = document.getElementById('escHeading');
      if (heading) heading.textContent = `Escalated Calls Needing Follow-Up (${currentEsc})`;
      const badgeCount = document.getElementById('sidebarEscalationCount');
      const badge = document.getElementById('sidebarEscalationBadge');
      if (badgeCount && badge) {
        const nextBadge = Math.max(0, (parseInt(badgeCount.textContent || '0', 10) || 1) - 1);
        badgeCount.textContent = String(nextBadge);
        badge.hidden = nextBadge <= 0;
      }
      setTimeout(() => { card.hidden = true; }, 250);
      showToast('Escalation marked resolved', 'Undo', async () => {
        await api(`/api/escalations/${encodeURIComponent(alertId)}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status: 'open' }),
        });
        renderOperations(container, { setView });
      });
    } catch (err) {
      showToast(`Failed to resolve: ${err.message}`);
    }
  });

  // Slot Popover
  const pop = document.getElementById('slotPopover');
  document.querySelectorAll('.slot-chip').forEach((chip) => {
    chip.addEventListener('click', () => {
      if (!pop) return;
      document.getElementById('slotPopoverTitle').textContent = `${chip.dataset.label} · ${chip.dataset.free} free`;
      document.getElementById('slotPopoverMeta').textContent = chip.dataset.loc;
      pop.hidden = false;
    });
  });
  document.getElementById('closeSlotPopover')?.addEventListener('click', () => {
    if (pop) pop.hidden = true;
  });
  document.getElementById('popoverTestCallBtn')?.addEventListener('click', () => {
    setView('testcall', c.clinic_id);
  });
}
