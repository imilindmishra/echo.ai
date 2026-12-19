import { S, activeClinic, esc, loadPlatform, runCleanups } from './api.js';
import { configSkeleton, renderConfig } from './views/config.js';
import { onboardingSkeleton, renderOnboarding } from './views/onboarding.js';
import { operationsSkeleton, renderOperations } from './views/operations.js';
import { platformSkeleton, renderPlatform } from './views/platform.js';
import { renderTestCall, testCallSkeleton } from './views/testcall.js';

const SKELETONS = {
  platform: platformSkeleton,
  operations: operationsSkeleton,
  config: configSkeleton,
  onboarding: onboardingSkeleton,
  testcall: testCallSkeleton,
};

const ACTIVE_NAV_CLASSES = [
  'bg-sidebar-surface',
  'text-on-sidebar-surface',
  'border',
  'border-sidebar-border',
  'nav-pill-active',
  'font-semibold',
];
const IDLE_NAV_CLASSES = [
  'text-sidebar-muted',
  'hover:text-on-sidebar',
  'hover:bg-light-surface/60',
];

function clinicForParam(param) {
  if (!param) return null;
  const decoded = decodeURIComponent(param);
  return S.clinics.find((c) => c.clinic_id === decoded || c.slug === decoded) || null;
}

export function pathForView(view, clinicId = '') {
  if (view === 'platform') return '/';
  if (view === 'operations') {
    return clinicId ? `/operations/${encodeURIComponent(clinicId)}` : '/operations';
  }
  if (view === 'config') {
    return clinicId ? `/config/${encodeURIComponent(clinicId)}` : '/config';
  }
  if (view === 'testcall') {
    const c = S.clinics.find((x) => x.clinic_id === clinicId) || activeClinic();
    return c?.slug ? `/test-call/${encodeURIComponent(c.slug)}` : '/test-call';
  }
  if (view === 'onboarding') {
    return S.onboardClinicId
      ? `/onboarding/${encodeURIComponent(S.onboardClinicId)}`
      : '/onboarding';
  }
  return '/';
}

export function parseRoute(pathname) {
  const clean = (pathname || '/').replace(/\/+$/, '') || '/';
  if (clean === '/' || clean === '/overview') {
    return { view: 'platform', clinicId: '' };
  }
  let m = clean.match(/^\/operations(?:\/([^/]+))?$/);
  if (m) {
    const c = clinicForParam(m[1]);
    return { view: 'operations', clinicId: c ? c.clinic_id : (m[1] ? decodeURIComponent(m[1]) : null) };
  }
  m = clean.match(/^\/config(?:\/([^/]+))?$/);
  if (m) {
    const c = clinicForParam(m[1]);
    return { view: 'config', clinicId: c ? c.clinic_id : (m[1] ? decodeURIComponent(m[1]) : null) };
  }
  m = clean.match(/^\/(?:test-call|call)(?:\/([^/]+))?$/);
  if (m) {
    const c = clinicForParam(m[1]);
    return { view: 'testcall', clinicId: c ? c.clinic_id : null };
  }
  m = clean.match(/^\/onboarding(?:\/([^/]+))?$/);
  if (m) {
    const cid = m[1] ? decodeURIComponent(m[1]) : '';
    return { view: 'onboarding', onboardClinicId: cid };
  }
  return { view: 'platform', clinicId: '' };
}

function syncSidebarUI() {
  const sidebar = document.getElementById('sidebar');
  const main = document.getElementById('workspaceMain');
  const label = document.getElementById('switcherLabel');
  const dot = document.getElementById('switcherDot');
  const iso = document.getElementById('isoStatusLine');

  // Consistent left sidebar visible across ALL 5 pages (including Onboarding)
  if (sidebar && main) {
    sidebar.hidden = false;
    if (S.view === 'testcall') {
      main.className = 'flex-1 min-w-0 bg-light-surface rounded-sheet border border-light-outline-variant sheet-elevated flex flex-col overflow-hidden';
    } else {
      main.className = 'flex-1 min-w-0 bg-light-surface rounded-sheet border border-light-outline-variant sheet-elevated p-8 overflow-y-auto';
    }
  }

  // Update sidebar anchor active state + hrefs scoped to active clinic
  document.querySelectorAll('#mainNav .nav-btn').forEach((link) => {
    const v = link.dataset.view;
    const on = v === S.view;
    ACTIVE_NAV_CLASSES.forEach((cls) => link.classList.toggle(cls, on));
    IDLE_NAV_CLASSES.forEach((cls) => link.classList.toggle(cls, !on));
    const svg = link.querySelector('svg');
    if (svg) svg.classList.toggle('text-pine', on);
    if (v === 'operations' || v === 'config' || v === 'testcall') {
      link.setAttribute('href', pathForView(v, S.selectedClinicId));
    }
  });

  if (label && dot && iso) {
    if (S.view === 'platform' && !S.selectedClinicId) {
      label.textContent = `All Clinics · ${S.clinics.length}`;
      dot.className = 'w-1.5 h-1.5 rounded-full bg-success shrink-0';
      iso.textContent = '⌘K to switch · Platform View';
    } else if (S.view === 'onboarding') {
      const ob = S.clinics.find((x) => x.clinic_id === S.onboardClinicId);
      label.textContent = ob ? ob.name : 'New Clinic Draft';
      dot.className = 'w-1.5 h-1.5 rounded-full bg-warning shrink-0';
      iso.textContent = ob ? `${ob.clinic_id} · Onboarding` : 'Self-Service Provisioning';
    } else {
      const c = activeClinic();
      if (c) {
        label.textContent = c.name;
        dot.className = `w-1.5 h-1.5 rounded-full ${c.status === 'active' ? 'bg-success' : 'bg-warning'} shrink-0`;
        iso.textContent = `${c.clinic_id} · Isolated FHIR & KB`;
      } else {
        label.textContent = 'All Clinics';
      }
    }
  }
}

export function startNewOnboarding() {
  S.onboardClinicId = '';
  S.onboardStep = 0;
  setView('onboarding', null, { push: true });
}

export async function setView(view, clinicId = null, { push = true } = {}) {
  runCleanups();
  if (clinicId !== null) S.selectedClinicId = clinicId;
  if (view === 'platform' && clinicId === '') S.selectedClinicId = '';
  if (['operations', 'config', 'testcall'].includes(view) && !S.selectedClinicId && S.clinics.length) {
    S.selectedClinicId = S.clinics[0].clinic_id;
  }
  S.view = view;

  const targetPath = pathForView(view, S.selectedClinicId);
  if (push && window.location.pathname !== targetPath) {
    window.history.pushState({ view, clinicId: S.selectedClinicId, onboardClinicId: S.onboardClinicId }, '', targetPath);
  }

  syncSidebarUI();

  const main = document.getElementById('workspaceMain');
  const ctx = { setView, startNewOnboarding, syncSidebarUI };

  if (view === 'platform') return renderPlatform(main, ctx);
  if (view === 'operations') return renderOperations(main, ctx);
  if (view === 'config') return renderConfig(main, ctx);
  if (view === 'onboarding') return renderOnboarding(main, ctx);
  if (view === 'testcall') return renderTestCall(main, ctx, { initial: true });
}

// ---------------------------------------------------------------------------
// ⌘K Quick-Switcher Modal
// ---------------------------------------------------------------------------
function initCmdk() {
  const modal = document.getElementById('cmdkModal');
  const input = document.getElementById('cmdkInput');
  const results = document.getElementById('cmdkResults');
  if (!modal || !input || !results) return;

  function buildItems() {
    const items = [
      { title: 'Platform Overview', sub: `/ · All ${S.clinics.length} Clinics`, view: 'platform', clinicId: '' },
      { title: 'Onboard New Clinic', sub: '/onboarding · 6-Stage Provisioning', view: 'onboarding', clinicId: null },
    ];
    for (const c of S.clinics) {
      items.push({ title: `${c.name} — Daily Operations`, sub: `/operations/${c.clinic_id}`, view: 'operations', clinicId: c.clinic_id });
      items.push({ title: `${c.name} — Live Test Call`, sub: `/test-call/${c.slug}`, view: 'testcall', clinicId: c.clinic_id });
      items.push({ title: `${c.name} — Clinic Configuration`, sub: `/config/${c.clinic_id}`, view: 'config', clinicId: c.clinic_id });
    }
    return items;
  }

  function renderCmdk(query) {
    const q = (query || '').trim().toLowerCase();
    const list = buildItems().filter((i) => !q || i.title.toLowerCase().includes(q) || i.sub.toLowerCase().includes(q));
    results.innerHTML = list.length
      ? list.map((item, idx) => `
          <button type="button" data-idx="${idx}" data-view="${esc(item.view)}" data-clinic="${item.clinicId === null ? '__NULL__' : esc(item.clinicId)}" class="cmdk-row w-full text-left flex items-center justify-between px-4 py-2.5 hover:bg-light-surface-container-low">
            <div>
              <p class="font-title text-title-sm text-light-on-surface">${esc(item.title)}</p>
              <p class="font-mono text-mono-sm text-light-on-surface-variant">${esc(item.sub)}</p>
            </div>
            <span class="font-label text-label-md text-light-on-surface-variant">Jump →</span>
          </button>
        `).join('')
      : `<div class="px-4 py-6 text-center text-body-sm text-light-on-surface-variant">No matching clinic or view.</div>`;
  }

  function openCmdk() {
    modal.hidden = false;
    input.value = '';
    renderCmdk('');
    setTimeout(() => input.focus(), 20);
  }
  function closeCmdk() {
    modal.hidden = true;
  }

  document.getElementById('workspaceSwitcherBtn')?.addEventListener('click', openCmdk);
  input.addEventListener('input', (e) => renderCmdk(e.target.value));
  modal.addEventListener('click', (e) => {
    if (e.target === modal) closeCmdk();
  });
  results.addEventListener('click', (e) => {
    const row = e.target.closest('.cmdk-row');
    if (!row) return;
    const v = row.dataset.view;
    const cid = row.dataset.clinic === '__NULL__' ? null : row.dataset.clinic;
    closeCmdk();
    if (v === 'onboarding') startNewOnboarding();
    else setView(v, cid);
  });

  document.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      modal.hidden ? openCmdk() : closeCmdk();
    } else if (e.key === 'Escape' && !modal.hidden) {
      closeCmdk();
    }
  });
}

// ---------------------------------------------------------------------------
// Bootstrap & History Navigation
// ---------------------------------------------------------------------------
document.getElementById('mainNav')?.addEventListener('click', (e) => {
  const link = e.target.closest('.nav-btn[data-view]');
  if (!link) return;
  if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
  e.preventDefault();
  const v = link.dataset.view;
  if (v === 'onboarding') startNewOnboarding();
  else setView(v);
});

window.addEventListener('popstate', () => {
  const route = parseRoute(window.location.pathname);
  if (route.view === 'onboarding') {
    S.onboardClinicId = route.onboardClinicId || '';
    setView('onboarding', null, { push: false });
  } else {
    setView(route.view, route.clinicId, { push: false });
  }
});

initCmdk();

(async () => {
  // Paint the exact route-specific skeleton synchronously before any network request
  const bootRoute = parseRoute(window.location.pathname);
  S.view = bootRoute.view;
  if (bootRoute.view === 'onboarding') {
    S.onboardClinicId = bootRoute.onboardClinicId || '';
  } else if (bootRoute.clinicId) {
    S.selectedClinicId = bootRoute.clinicId;
  }
  syncSidebarUI();
  const main = document.getElementById('workspaceMain');
  const skelFn = SKELETONS[bootRoute.view] || platformSkeleton;
  if (main) main.innerHTML = skelFn();

  await loadPlatform();
  const route = parseRoute(window.location.pathname);
  if (route.view === 'onboarding') {
    S.onboardClinicId = route.onboardClinicId || '';
    await setView('onboarding', null, { push: false });
  } else {
    await setView(route.view, route.clinicId, { push: false });
  }
})();
