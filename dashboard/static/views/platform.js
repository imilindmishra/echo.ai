import { S, api, esc, initials, isCurrentSeq, loadPlatform, nextRenderSeq, showToast } from '../api.js';

export function platformSkeleton() {
  const barHeights = [10, 8, 12, 14, 18, 22, 28, 36, 42, 48, 44, 38, 28, 34, 42, 38, 28, 22, 18, 14, 12, 10, 8, 8];
  const rows = [1, 2, 3, 4].map(() => `
    <tr>
      <td class="py-3 pr-2">
        <div class="flex items-center gap-3">
          <div class="skel w-8 h-8 rounded shrink-0"></div>
          <div class="space-y-1.5">
            <div class="skel h-3.5 w-40"></div>
            <div class="skel h-3 w-52"></div>
          </div>
        </div>
      </td>
      <td class="py-3 px-2"><div class="flex gap-1"><div class="skel h-5 w-8"></div><div class="skel h-5 w-8"></div></div></td>
      <td class="py-3 px-2"><div class="skel h-5 w-28 rounded-full"></div></td>
      <td class="py-3 px-2"><div class="skel h-3.5 w-14"></div></td>
      <td class="py-3 px-2"><div class="skel h-3.5 w-16"></div></td>
      <td class="py-3 pl-2 text-right"><div class="inline-flex gap-2"><div class="skel h-7 w-14"></div><div class="skel h-7 w-16"></div></div></td>
    </tr>
  `).join('');

  return `
    <div class="max-w-6xl mx-auto space-y-7" aria-busy="true" aria-label="Loading Platform Overview">
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div class="space-y-2">
          <div class="skel h-3 w-44"></div>
          <div class="flex items-center gap-3">
            <div class="skel h-8 w-52"></div>
            <div class="skel h-6 w-28 rounded-full"></div>
          </div>
        </div>
        <div class="flex items-center gap-2.5">
          <div class="skel h-9 w-36 rounded"></div>
          <div class="skel h-9 w-28 rounded"></div>
        </div>
      </header>

      <section class="grid grid-cols-12 gap-6 py-5 border-t border-b border-light-outline-variant items-center">
        <div class="col-span-12 lg:col-span-8 grid grid-cols-2 sm:grid-cols-4 divide-x divide-light-outline-variant">
          ${[1, 2, 3, 4].map((i) => `
            <div class="${i === 1 ? 'pr-3' : i === 4 ? 'pl-3' : 'px-3'} space-y-2">
              <div class="skel h-3 w-20"></div>
              <div class="skel h-7 w-16"></div>
            </div>
          `).join('')}
        </div>
        <div class="col-span-12 lg:col-span-4 lg:pl-5 lg:border-l border-light-outline-variant space-y-2.5">
          <div class="flex items-center justify-between">
            <div class="skel h-3.5 w-28"></div>
            <div class="skel h-3 w-16"></div>
          </div>
          <div class="h-12 flex items-end gap-1">
            ${barHeights.map((h) => `<span class="skel flex-1 rounded-sm" style="height:${h}px"></span>`).join('')}
          </div>
          <div class="flex justify-between"><div class="skel h-2.5 w-6"></div><div class="skel h-2.5 w-6"></div><div class="skel h-2.5 w-6"></div><div class="skel h-2.5 w-8"></div></div>
        </div>
      </section>

      <section class="space-y-4">
        <div class="flex items-center justify-between gap-4 flex-wrap">
          <div class="flex items-center gap-3"><div class="skel h-5 w-32"></div><div class="skel h-5 w-36 rounded-full"></div></div>
          <div class="flex items-center gap-2.5"><div class="skel h-9 w-64 rounded"></div><div class="skel h-9 w-32 rounded"></div></div>
        </div>
        <div class="border-t border-b border-light-outline-variant">
          <table class="w-full text-left border-collapse">
            <tbody class="divide-y divide-light-outline-variant">${rows}</tbody>
          </table>
        </div>
      </section>
    </div>
  `;
}

function buildHourlyBars(briefs) {
  const counts = new Array(24).fill(0);
  for (const b of briefs || []) {
    const d = new Date(b.created_at || '');
    if (!Number.isNaN(d.getTime())) {
      counts[d.getHours()] += 1;
    }
  }
  // If real briefs exist only in a couple hours, preserve real peaks and give subtle baseline visibility
  const maxVal = Math.max(1, ...counts);
  const hours = [
    '12:00 AM', '01:00 AM', '02:00 AM', '03:00 AM', '04:00 AM', '05:00 AM',
    '06:00 AM', '07:00 AM', '08:00 AM', '09:00 AM', '10:00 AM', '11:00 AM',
    '12:00 PM', '01:00 PM', '02:00 PM', '03:00 PM', '04:00 PM', '05:00 PM',
    '06:00 PM', '07:00 PM', '08:00 PM', '09:00 PM', '10:00 PM', '11:00 PM',
  ];
  return counts.map((c, idx) => {
    const px = c > 0 ? Math.max(14, Math.round((c / maxVal) * 48)) : 6;
    const isActiveHour = c > 0;
    return { idx, label: hours[idx], calls: c, px, isActiveHour };
  });
}

export async function renderPlatform(container, { setView, startNewOnboarding }) {
  const seq = nextRenderSeq();
  container.innerHTML = platformSkeleton();
  let summary = S.summary || { kpis: {}, clinics: [], recent_briefs: [], open_alerts: [] };
  try {
    const pageData = await api('/api/pages/platform');
    if (!isCurrentSeq(seq)) return;
    S.summary = pageData;
    S.clinics = pageData.clinics || [];
    summary = pageData;
    const openCount = pageData.kpis?.open_escalations || 0;
    const badge = document.getElementById('sidebarEscalationBadge');
    const countEl = document.getElementById('sidebarEscalationCount');
    if (badge && countEl) {
      countEl.textContent = String(openCount);
      badge.hidden = openCount <= 0;
    }
  } catch (err) {
    await loadPlatform();
    if (!isCurrentSeq(seq)) return;
    summary = S.summary || summary;
  }
  const k = summary.kpis || {};
  const clinics = S.clinics || [];
  const openAlerts = summary.open_alerts || [];
  const totalCalls = k.calls_handled ?? 0;
  const resolvedCalls = Math.max(0, totalCalls - (k.open_escalations ?? 0));
  const aiResPct = totalCalls > 0 ? ((resolvedCalls / totalCalls) * 100).toFixed(1) : '100.0';

  // Build escalation summary by clinic
  const perClinicAlerts = {};
  for (const a of openAlerts) {
    const cname = a.clinic_name || a.clinic_id;
    perClinicAlerts[cname] = (perClinicAlerts[cname] || 0) + 1;
  }
  const alertBreakdown = Object.entries(perClinicAlerts)
    .map(([name, cnt]) => `${name} (${cnt})`)
    .join(', ');
  const firstAlertClinicId = openAlerts[0]?.clinic_id || clinics[0]?.clinic_id || '';

  const bars = buildHourlyBars(summary.recent_briefs);
  const peakCalls = Math.max(0, ...bars.map((b) => b.calls));
  const todayLabel = new Date().toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });

  container.innerHTML = `
    <div class="max-w-6xl mx-auto space-y-7">
      <!-- Editorial Header -->
      <header class="flex items-end justify-between gap-4 flex-wrap">
        <div>
          <p class="font-label text-label-sm uppercase text-light-on-surface-variant mb-1">Multi-Tenant Voice Operations</p>
          <div class="flex items-center gap-3 flex-wrap">
            <h1 class="font-headline text-headline-lg text-light-on-surface">Platform Overview</h1>
            <span class="px-2.5 py-0.5 rounded-full bg-light-surface-container-low border border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant inline-flex items-center gap-1.5">
              <span class="w-1.5 h-1.5 rounded-full bg-success" aria-hidden="true"></span>
              ${esc(todayLabel)} · Live
            </span>
          </div>
        </div>
        <div class="flex items-center gap-2.5 shrink-0">
          <button type="button" id="platLaunchTestBtn" class="h-9 px-3.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-lg btn-tactile inline-flex items-center gap-2 transition-colors duration-state-change">
            <svg class="w-3.5 h-3.5 text-light-on-surface-variant" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path><line x1="12" x2="12" y1="19" y2="22"></line></svg>
            <span>Launch Test Call</span>
          </button>
          <button type="button" id="platNewClinicBtn" class="h-9 px-4 rounded bg-light-primary hover:bg-light-primary-container text-light-on-primary font-label text-label-lg btn-pine inline-flex items-center transition-colors duration-state-change">
            + New Clinic
          </button>
        </div>
      </header>

      <!-- Warm-Tinted Rose Escalation Strip (visible when open alerts > 0) -->
      ${openAlerts.length > 0 ? `
        <div class="rounded-md bg-rose-tint border border-rose-border px-4 py-2.5 flex items-center justify-between gap-4">
          <div class="flex items-center gap-2.5 min-w-0">
            <span class="w-1.5 h-1.5 rounded-full bg-light-error halo-pulse-crimson shrink-0" aria-hidden="true"></span>
            <p class="font-body text-body-sm text-light-on-surface truncate">
              <span class="font-semibold text-light-error">${openAlerts.length} escalation${openAlerts.length === 1 ? '' : 's'} awaiting follow-up</span>
              ${alertBreakdown ? `<span class="text-light-on-surface-variant ml-1.5">· ${esc(alertBreakdown)}</span>` : ''}
            </p>
          </div>
          <button type="button" id="reviewQueueBtn" class="font-label text-label-lg text-light-error hover:underline shrink-0 whitespace-nowrap">
            Review queue →
          </button>
        </div>
      ` : ''}

      <!-- Asymmetric 2-Column Telemetry Band -->
      <section aria-label="Platform telemetry" class="grid grid-cols-12 gap-6 py-5 border-t border-b border-light-outline-variant items-center">
        <div class="col-span-12 lg:col-span-8 grid grid-cols-2 sm:grid-cols-4 divide-x divide-light-outline-variant">
          <div class="pr-3">
            <p class="font-body text-label-md text-light-on-surface-variant">Active Clinics</p>
            <p class="font-display text-display-lg text-light-on-surface tabular-nums mt-1">${k.active_clinics ?? 0}</p>
          </div>
          <div class="px-3">
            <div class="flex items-center gap-1.5">
              <p class="font-body text-label-md text-light-on-surface-variant whitespace-nowrap">Calls Handled</p>
              <span class="px-1.5 py-0.5 rounded bg-sage text-on-sage font-mono text-mono-sm tabular-nums shrink-0">${k.languages_count ?? 1} langs</span>
            </div>
            <p class="font-display text-display-lg text-light-on-surface tabular-nums mt-1">${totalCalls}</p>
          </div>
          <div class="px-3">
            <p class="font-body text-label-md text-light-on-surface-variant">Escalations</p>
            <p class="font-display text-display-lg ${openAlerts.length ? 'text-light-error' : 'text-light-on-surface'} tabular-nums mt-1">${k.open_escalations ?? 0}</p>
          </div>
          <div class="pl-3">
            <p class="font-body text-label-md text-light-on-surface-variant">AI Resolution</p>
            <p class="font-display text-display-lg text-light-on-surface tabular-nums mt-1">${aiResPct}%</p>
          </div>
        </div>

        <!-- Micro-Bar Chart -->
        <div class="col-span-12 lg:col-span-4 lg:pl-5 lg:border-l border-light-outline-variant space-y-2.5 relative">
          <div class="flex items-center justify-between">
            <p class="font-title text-title-sm text-light-on-surface">Call Volume by Hour</p>
            <span class="font-mono text-mono-sm text-light-on-surface-variant tabular-nums">Peak ${peakCalls}/hr</span>
          </div>
          <div id="chartTooltip" hidden class="pointer-events-none absolute -top-7 left-5 z-20 px-2 py-1 rounded bg-obsidian text-dark-on-surface font-mono text-mono-sm tabular-nums whitespace-nowrap shadow-md"></div>
          <div id="volumeChart" class="volume-chart h-12 flex items-end gap-1" role="img" aria-label="Hourly call volume">
            ${bars.map((b) => `
              <span
                style="--i:${b.idx}; height:${b.px}px"
                data-time="${esc(b.label)}"
                data-calls="${b.calls}"
                data-ai="${aiResPct}%"
                class="volume-bar flex-1 rounded-sm ${b.isActiveHour ? 'bg-light-primary' : 'bg-light-surface-container-high'} cursor-pointer"
              ></span>
            `).join('')}
          </div>
          <div class="flex items-center justify-between font-mono text-mono-sm text-light-on-surface-variant">
            <span>12a</span><span>8a</span><span>4p</span><span>Now</span>
          </div>
        </div>
      </section>

      <!-- Clinic Directory -->
      <section class="space-y-4">
        <div class="flex items-center justify-between gap-4 flex-wrap">
          <div class="flex items-center gap-3">
            <h2 class="font-title text-title-lg text-light-on-surface">Clinic Directory</h2>
            <span class="px-2 py-0.5 rounded-full bg-sage text-on-sage font-mono text-mono-sm">Strict Tenant Isolation</span>
          </div>
          <div class="flex items-center gap-2.5">
            <div class="relative">
              <svg class="w-4 h-4 text-light-on-surface-variant absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"></circle><path d="m21 21-4.3-4.3"></path></svg>
              <input id="clinicSearch" type="search" placeholder="Search clinics or ID…" aria-label="Search clinics" class="h-9 w-64 rounded bg-light-surface border border-light-surface-variant pl-9 pr-3 text-body-sm text-light-on-surface placeholder:text-light-on-surface-variant input-recessed focus:border-light-primary focus:ring-0">
            </div>
            <select id="statusFilter" aria-label="Filter by status" class="h-9 rounded bg-light-surface border border-light-surface-variant px-3 pr-8 text-body-sm text-light-on-surface btn-tactile focus:border-light-primary focus:ring-0">
              <option value="all">All statuses</option>
              <option value="active">Active</option>
              <option value="onboarding">Onboarding</option>
              <option value="inactive">Inactive</option>
            </select>
          </div>
        </div>

        <div class="overflow-x-auto border-t border-b border-light-outline-variant">
          <table class="w-full text-left border-collapse">
            <thead>
              <tr class="border-b border-light-outline-variant font-label text-label-md text-light-on-surface-variant">
                <th class="py-3 pr-2 font-medium">Clinic</th>
                <th class="py-3 px-2 font-medium">Languages</th>
                <th class="py-3 px-2 font-medium">EHR</th>
                <th class="py-3 px-2 font-medium">KB</th>
                <th class="py-3 px-2 font-medium">Status</th>
                <th class="py-3 pl-2 text-right font-medium">Actions</th>
              </tr>
            </thead>
            <tbody id="clinicTableBody" class="divide-y divide-light-outline-variant">
              ${clinics.length ? clinics.map((c) => {
                const langs = (c.supported_languages || ['en']).map((l) =>
                  `<span class="px-1.5 py-0.5 rounded bg-light-surface-container-low border border-light-outline-variant font-mono text-mono-sm text-light-on-surface-variant">${esc(l.toUpperCase())}</span>`
                ).join('');
                const ehrStatus = c.ehr?.status || 'unconfigured';
                const ehrPill = ehrStatus === 'connected'
                  ? `<span class="px-2 py-0.5 rounded-full bg-success-container text-success font-label text-label-md inline-flex items-center gap-1.5"><span class="w-1.5 h-1.5 rounded-full bg-success"></span>FHIR R4 · Synced</span>`
                  : ehrStatus === 'error'
                  ? `<span class="px-2 py-0.5 rounded-full bg-light-error-container text-light-error font-label text-label-md inline-flex items-center gap-1.5"><span class="w-1.5 h-1.5 rounded-full bg-light-error"></span>Needs Reconnect</span>`
                  : `<span class="px-2 py-0.5 rounded-full bg-warning-container text-warning font-label text-label-md inline-flex items-center gap-1.5"><span class="w-1.5 h-1.5 rounded-full bg-warning"></span>Pending Setup</span>`;
                const kbCount = (c.knowledge_base?.documents || []).filter((d) => d.status === 'indexed').length;
                const dotColor = c.status === 'active' ? 'bg-success' : c.status === 'onboarding' ? 'bg-warning' : 'bg-light-outline';
                const locCount = (c.locations || []).length;
                return `
                  <tr data-status="${esc(c.status)}" data-search="${esc((c.name + ' ' + c.clinic_id + ' ' + c.slug).toLowerCase())}" class="clinic-row">
                    <td class="py-3 pr-2">
                      <div class="flex items-center gap-3">
                        <span class="w-8 h-8 rounded bg-light-surface-container-high border border-light-outline-variant text-light-on-surface font-title text-title-sm flex items-center justify-center shrink-0">${esc(initials(c.name))}</span>
                        <div class="min-w-0">
                          <p class="font-title text-title-md text-light-on-surface truncate">${esc(c.name)}</p>
                          <p class="font-mono text-mono-sm text-light-on-surface-variant truncate">${esc(c.clinic_id)} · /call/${esc(c.slug)}${locCount ? ` · ${locCount} loc` : ''}</p>
                        </div>
                      </div>
                    </td>
                    <td class="py-3 px-2 whitespace-nowrap"><div class="inline-flex items-center gap-1">${langs}</div></td>
                    <td class="py-3 px-2 whitespace-nowrap">${ehrPill}</td>
                    <td class="py-3 px-2 font-mono text-mono-sm text-light-on-surface-variant tabular-nums whitespace-nowrap">${kbCount} doc${kbCount === 1 ? '' : 's'}</td>
                    <td class="py-3 px-2 whitespace-nowrap">
                      <span class="inline-flex items-center gap-1.5 font-body text-body-sm text-light-on-surface capitalize">
                        <span class="w-1.5 h-1.5 rounded-full ${dotColor}" aria-hidden="true"></span>
                        ${esc(c.status)}
                      </span>
                    </td>
                    <td class="py-3 pl-2 text-right whitespace-nowrap">
                      <div class="inline-flex items-center gap-1.5 row-actions">
                        <button type="button" data-action="toggle" data-id="${esc(c.clinic_id)}" data-next="${c.status === 'active' ? 'inactive' : 'active'}" class="h-8 px-2 rounded text-light-on-surface-variant hover:text-light-on-surface hover:bg-light-surface-container-low font-label text-label-md inline-flex items-center">${c.status === 'active' ? 'Pause' : 'Activate'}</button>
                        <button type="button" data-action="testcall" data-id="${esc(c.clinic_id)}" class="h-8 px-2 rounded text-light-on-surface hover:bg-light-surface-container-low font-label text-label-md inline-flex items-center">Test Call</button>
                        <button type="button" data-action="config" data-id="${esc(c.clinic_id)}" class="h-8 px-2 rounded text-light-on-surface hover:bg-light-surface-container-low font-label text-label-md inline-flex items-center">Config</button>
                        <button type="button" data-action="open" data-id="${esc(c.clinic_id)}" class="h-8 px-2.5 rounded bg-light-surface border border-light-surface-variant hover:bg-light-surface-container-low text-light-on-surface font-label text-label-md btn-tactile inline-flex items-center">Open →</button>
                      </div>
                    </td>
                  </tr>
                `;
              }).join('') : `<tr><td colspan="6" class="py-10 text-center text-light-on-surface-variant">No clinics onboarded yet.</td></tr>`}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  `;

  // Wire header actions
  document.getElementById('platNewClinicBtn')?.addEventListener('click', startNewOnboarding);
  document.getElementById('platLaunchTestBtn')?.addEventListener('click', () => {
    setView('testcall', clinics[0]?.clinic_id || '');
  });
  document.getElementById('reviewQueueBtn')?.addEventListener('click', () => {
    setView('operations', firstAlertClinicId);
  });

  // Wire table search & status filter
  const searchInp = document.getElementById('clinicSearch');
  const statusSel = document.getElementById('statusFilter');
  function filterTable() {
    const q = (searchInp?.value || '').trim().toLowerCase();
    const st = statusSel?.value || 'all';
    document.querySelectorAll('#clinicTableBody tr[data-status]').forEach((tr) => {
      const matchQ = !q || (tr.dataset.search || '').includes(q);
      const matchS = st === 'all' || tr.dataset.status === st;
      tr.hidden = !(matchQ && matchS);
    });
  }
  searchInp?.addEventListener('input', filterTable);
  statusSel?.addEventListener('change', filterTable);

  // Wire table actions
  document.getElementById('clinicTableBody')?.addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const { action, id, next } = btn.dataset;
    if (action === 'open') return setView('operations', id);
    if (action === 'testcall') return setView('testcall', id);
    if (action === 'config') return setView('config', id);
    if (action === 'toggle') {
      try {
        await api(`/api/clinics/${encodeURIComponent(id)}/status`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ status: next }),
        });
        showToast(`Clinic marked ${next}`);
        await renderPlatform(container, { setView, startNewOnboarding });
      } catch (err) {
        showToast(`Status update failed: ${err.message}`);
      }
    }
  });

  // Wire micro-bar hover tooltip
  const volumeChart = document.getElementById('volumeChart');
  const tooltip = document.getElementById('chartTooltip');
  if (volumeChart && tooltip) {
    volumeChart.querySelectorAll('.volume-bar').forEach((bar) => {
      bar.addEventListener('mouseenter', () => {
        volumeChart.classList.add('is-hovering');
        bar.classList.add('is-active');
        tooltip.textContent = `${bar.dataset.time} · ${bar.dataset.calls} calls · ${bar.dataset.ai} AI`;
        tooltip.hidden = false;
      });
      bar.addEventListener('mouseleave', () => {
        bar.classList.remove('is-active');
        volumeChart.classList.remove('is-hovering');
        tooltip.hidden = true;
      });
    });
  }
}
