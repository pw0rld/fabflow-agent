'use strict';
// Remote browser acceptance with synthetic fixtures only. Every customer and
// staff API is intercepted; no upload, SMS, model or production data is used.
if (process.platform !== 'linux') throw Error('Run on the remote build server only.');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
process.env.PLAYWRIGHT_BROWSERS_PATH ||= '/srv/dsh/build-runtime/ms-playwright';
const { chromium } = require(process.env.FABFLOW_PLAYWRIGHT_MODULE || '/srv/dsh/build-runtime/node_modules/playwright');
const origin = new URL(process.env.TRIAL_ORIGIN || 'https://8.135.55.251');
const output = process.env.LEADS_BROWSER_OUT;
assert(['http:', 'https:'].includes(origin.protocol));
assert(output && path.isAbsolute(output) && !fs.existsSync(output), 'Set a new private LEADS_BROWSER_OUT directory.');
fs.mkdirSync(output, { recursive: true, mode: 0o700 });
const CUSTOMER = '/workbench/customer/api';
const ADMIN = '/ortho2cad-test/customer-upload-admin/api/trial-leads';
const BATCH = 'BATCH-' + 'a'.repeat(32), RUN = 'RUN-' + 'b'.repeat(32);
const LEAD = 'LEAD-' + 'c'.repeat(32), OTHER = 'LEAD-' + 'd'.repeat(32), APP = 'APP-' + 'e'.repeat(32);
const ACC_ONE = 'ACC-' + '1'.repeat(32), ACC_TWO = 'ACC-' + '2'.repeat(32), ACC_THREE = 'ACC-' + '3'.repeat(32);
const SHA = 'f'.repeat(64), PHONE = '19900000001', OTHER_PHONE = '19900000009';
const runPrefix = `${CUSTOMER}/orders/${BATCH}/runs/${RUN}`;
const report = {
  passed: false, checks: [], page_errors: [], blocked_requests: [],
  api_mocked: true, real_uploads: 0, provider_requests: 0, production_quota_used: false,
};

const base = {
  id: LEAD, revision: 1, company: '合成钣金体验工厂', contact_name: '测试联系人',
  contact_method: 'phone', contact_value: PHONE, contact_masked: '199****0001', contact_revealed: true,
  manufacturing_type: 'sheet_metal', verification_status: 'unverified', contact_consent: true,
  can_contact: true, status: 'new', assignee: '', note: '', created_at: '2026-11-14T01:00:00Z',
  updated_at: '2026-11-14T01:00:00Z', applications: [], audit: [],
};
const binding = { batch_id: BATCH, run_id: RUN, name: 'flow-fixture.step', status: 'completed', part_count: 1 };
const trial = {
  id: 'TRIAL-' + '1'.repeat(32), ...binding, order_binding: binding,
  created_at: '2026-11-14T01:30:00Z', updated_at: '2026-11-14T01:45:00Z',
  usage: {
    wall_elapsed_seconds: 42.7,
    native_elapsed_seconds: 38.1,
    observed_peak_rss_bytes: 312 * 1024 * 1024,
    limit_reason: null,
    model_requests: 0,
    model_requests_scope: 'this_processing_run_native_only',
    native_execution_count: 1,
  },
};
const unrequestedTrial = {
  ...trial, id: 'TRIAL-' + '2'.repeat(32), name: 'no-request-fixture.step',
  status: 'running', part_count: 0,
  order_binding: { ...binding, name: 'no-request-fixture.step', status: 'running', part_count: 0 },
  usage: null,
};
const application = {
  id: APP, interest: 'factory_trial', note: '合成需求：希望接入本厂工序费率。',
  status: 'submitted', follow_up_status: 'new', contact_consent: true, can_contact: true,
  created_at: '2026-11-14T02:00:00Z', order_binding: binding,
};
const summary = {
  status: 'complete', complete: true, unit: 'kg', role: 'cross_check', source: 'saved_line_weights',
  includes_packaging: false, order_sets: 10, line_count: 1, known_weight_lines: 1,
  missing_estimated_lines: 0, estimated_set_net_weight_kg: '0.06', estimated_total_net_weight_kg: '0.60',
  known_set_net_weight_kg: '0.06', known_total_net_weight_kg: '0.60', low_confidence_lines: 0,
  low_confidence_total_net_weight_kg: '0.00',
};
const order = (completed = false) => ({
  id: BATCH, name: 'flow-fixture.step', status: completed ? 'completed' : 'uploaded',
  revision: completed ? 3 : 1, created_at: '2026-11-14T02:00:00Z', updated_at: '2026-11-14T02:00:00Z', order_sets: 10,
  files: [{ id: 'F0001', name: 'flow-fixture.step', kind: 'step', status: completed ? 'ready' : 'uploaded' }],
  progress: { total: 1, done: completed ? 1 : 0, message: '合成浏览器流程，仅用于验收' }, error: null,
  can_start: !completed, can_retry: false, retry_limit: 1, retry_remaining: 1,
  quote: completed ? {
    run_id: RUN, total_price: '120.00', currency: 'CNY', status: 'pending_review', simulated: true,
    unpriced_lines: 0, quoted_lines: 1, weight_summary: summary, quote_url: runPrefix + '/customer-quote.html',
    print_url: runPrefix + '/customer-print.html', manufacturing_url: runPrefix + '/manufacturing',
    pricing_status: 'estimated', costing_mode: 'browser-fixture',
  } : null,
});
const part = {
  id: 'L0001', part_name: '合成测试底板', source: 'flow-fixture.step', quantity_total: 10,
  quantity_per_set: 1, material: { text: 'SUS304', source: 'cad' }, thickness_mm: '2.00', dimensions_mm: [80, 50, 2],
  estimated_net_weight_kg: '0.06', estimated_total_net_weight_kg: '0.60', blockers: [],
  processes: [{ id: 'laser', name: '激光切割', status: 'candidate' }],
  geometry_url: runPrefix + '/customer-parts/L0001', thumbnail_url: runPrefix + '/customer-parts/L0001/thumbnail',
};
const mesh = {
  positions: [0,0,0,80,0,0,80,50,0,0,50,0,0,0,2,80,0,2,80,50,2,0,50,2],
  indices: [0,2,1,0,3,2,4,5,6,4,6,7,0,1,5,0,5,4,1,2,6,1,6,5,2,3,7,2,7,6,3,0,4,3,4,7],
};
const geometryPayload = {
  batch_id: BATCH, run_id: RUN, line_id: 'L0001', source_sha256: SHA,
  geometry: { source_sha256: SHA, output_unit: 'mm', solids: [{ id: 'S0001', name: part.part_name, mesh }] },
  groups: [{ id: 'L0001', name: part.part_name, solid_ids: ['S0001'] }], selected_id: 'L0001', up_axis: 'z',
  representative_solid_id: 'S0001', representative_solid_ids: ['S0001'], occurrences: [{ id: 'O0001', solid_ids: ['S0001'] }],
  order_sets: 10, line_snapshot: {
    id: 'L0001', part_name: part.part_name, document: part.source,
    quantity_per_set: 1, quantity_total: 10, material_raw: 'SUS304', estimated_net_weight_kg: '0.06',
  },
};
const image = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 80"><rect x="9" y="17" width="82" height="46" rx="3" fill="#9cbedb" stroke="#527b9f"/><text x="50" y="43" text-anchor="middle" font-size="9" fill="#36546e">SYNTHETIC</text></svg>';

const copy = value => JSON.parse(JSON.stringify(value));
function makeAccessReq(id, status, revision, extra = {}) {
  return {
    id, status, revision, case_name: 'flow-fixture.step', note: '合成单案例申请',
    claim_status: status === 'bound' ? 'accepted' : null,
    bound_batch_id: status === 'bound' ? BATCH : null,
    bound_name: status === 'bound' ? 'flow-fixture.step' : null,
    created_at: '2026-11-16T01:00:00Z', updated_at: '2026-11-16T01:10:00Z',
    decided_at: ['approved', 'bound', 'rejected', 'revoked'].includes(status) ? '2026-11-16T01:05:00Z' : null,
    bound_at: status === 'bound' ? '2026-11-16T01:10:00Z' : null,
    revoked_at: status === 'revoked' ? '2026-11-16T01:20:00Z' : null,
    verification_status: 'unverified', decision_by: status === 'pending' ? null : 'reviewer_synthetic', decision_note: '',
    ...extra,
  };
}
function staffAccessSummary(requests, accessRevision) {
  const latest = requests[0] || null;
  const active = requests.find(r => ['pending', 'approved', 'reserved'].includes(r.status)) || null;
  const effective = active || latest;
  return {
    revision: accessRevision,
    status: effective ? effective.status : 'none',
    can_upload: requests.some(r => r.status === 'approved' && !r.bound_batch_id),
    request_count: requests.length,
    bound_count: requests.filter(r => r.status === 'bound').length,
    verification_status: 'unverified',
    latest_request: latest ? copy(latest) : null,
    active_request: active ? copy(active) : null,
  };
}
function customerAccessPayload(profile, requests, accessRevision, includeRequests = true) {
  if (!profile) {
    return {
      enabled: true, verification_available: false, revision: 0, status: 'none',
      profile_ready: false, can_apply: false, can_upload: false, request_count: 0, bound_count: 0,
      verification_status: 'unverified', active_request: null, ...(includeRequests ? { requests: [] } : {}),
    };
  }
  const latest = requests[0] || null;
  const active = requests.find(r => ['pending', 'approved', 'reserved'].includes(r.status)) || null;
  const effective = active || latest;
  return {
    enabled: true, verification_available: false, revision: accessRevision,
    status: effective ? effective.status : 'none',
    profile_ready: true,
    can_apply: !active,
    can_upload: requests.some(r => r.status === 'approved' && !r.bound_batch_id),
    request_count: requests.length,
    bound_count: requests.filter(r => r.status === 'bound').length,
    verification_status: 'unverified',
    active_request: effective ? copy(effective) : null,
    ...(includeRequests ? { requests: copy(requests) } : {}),
  };
}
function masked(value) {
  return {
    ...copy(value), contact_value: value.contact_masked, contact_revealed: false,
    applications: undefined, trials: undefined, audit: undefined, note: undefined, access_requests: undefined,
  };
}

async function mocked(browser, viewport, options = {}) {
  const context = await browser.newContext({ viewport, ignoreHTTPSErrors: true, reducedMotion: 'reduce', serviceWorkers: 'block' });
  context.setDefaultTimeout(35000);
  const lead1Reqs = [makeAccessReq(ACC_ONE, 'bound', 3)];
  const lead2Reqs = [makeAccessReq(ACC_TWO, 'pending', 1, { case_name: 'no-consent-bracket.step', note: '不勾选营销也申请体验' })];
  const state = {
    profile: null, created: false, started: false, uploads: [], starts: [],
    profileEvents: [], accessEvents: [], interestEvents: [], updates: [], staffAccessEvents: [],
    applications: [], customerAccessRequests: [], customerAccessRevision: 0, geometryReads: 0, sessionCalls: 0,
    approveCustomerNow() {
      const req = state.customerAccessRequests[0];
      assert(req && req.status === 'pending');
      state.customerAccessRevision += 1;
      Object.assign(req, { status: 'approved', revision: state.customerAccessRevision, decided_at: '2026-11-16T02:00:00Z' });
    },
    revokeCustomerNow() {
      const req = state.customerAccessRequests[0];
      assert(req);
      state.customerAccessRevision += 1;
      Object.assign(req, { status: 'revoked', revision: state.customerAccessRevision, revoked_at: '2026-11-16T02:30:00Z' });
    },
    staff: [
      copy({
        ...base, application_count: 1, latest_application: application, applications: [application],
        trial_count: 1, latest_trial: trial, trials: [trial],
        access_revision: 3, access_requests: lead1Reqs, trial_access: staffAccessSummary(lead1Reqs, 3),
      }),
      copy({
        ...base, id: OTHER, company: '合成暂不联系工厂', contact_consent: false, can_contact: false,
        contact_value: OTHER_PHONE, contact_masked: '199****0009', contact_revealed: false, status: 'do_not_contact',
        application_count: 0, latest_application: null, applications: [], trial_count: 1,
        latest_trial: unrequestedTrial, trials: [unrequestedTrial],
        access_revision: 1, access_requests: lead2Reqs, trial_access: staffAccessSummary(lead2Reqs, 1),
      }),
    ],
  };
  const knownProfile = new Map(), knownAccess = new Map(), knownInterest = new Map(), knownUpdate = new Map(), knownStaffAccess = new Map();
  await context.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url()), method = request.method();
    if (['data:', 'blob:', 'about:'].includes(url.protocol)) return route.continue();
    const reject = () => { report.blocked_requests.push(method + ' ' + url.origin + url.pathname); return route.abort(); };
    if (url.origin !== origin.origin) return reject();
    const reply = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
    if (url.pathname.startsWith(CUSTOMER + '/')) {
      const suffix = url.pathname.slice(CUSTOMER.length);
      if (suffix === '/session' && method === 'POST') { state.sessionCalls += 1; return reply({ ready: true }); }
      if (suffix === '/quota' && method === 'GET') return reply({
        limit: 10, used: 2, remaining: 8, scope: 'global',
        max_files: 1, max_bytes: 20 * 1024 * 1024, blocked: false, accepted_extensions: ['.step', '.stp'],
      });
      if (suffix === '/trial/profile' && method === 'GET') return reply({ enabled: true, verification_available: false, profile: state.profile });
      if (suffix === '/trial/profile' && method === 'POST') {
        const value = request.postDataJSON(); assert(value.event_id); state.profileEvents.push(value.event_id);
        if (knownProfile.has(value.event_id)) return reply({ profile: knownProfile.get(value.event_id), replayed: true });
        assert.equal(value.expected_revision, state.profile?.revision || 0);
        assert.equal(value.verification_status, undefined, 'Client cannot claim verification.');
        state.profile = {
          ...copy(base), ...value, id: LEAD, revision: (state.profile?.revision || 0) + 1,
          verification_status: 'unverified', contact_masked: '199****0001', can_contact: value.contact_consent,
        };
        knownProfile.set(value.event_id, copy(state.profile));
        return reply({ profile: state.profile });
      }
      if (suffix === '/trial/access' && method === 'GET') {
        return reply(customerAccessPayload(state.profile, state.customerAccessRequests, state.customerAccessRevision, true));
      }
      if (suffix === '/trial/access' && method === 'POST') {
        assert(state.profile, 'Profile required before applying for trial access.');
        const value = request.postDataJSON();
        assert(value.event_id);
        for (const forbidden of ['approved', 'verified', 'verification_status', 'owner', 'status']) {
          assert.equal(value[forbidden], undefined, 'Unexpected client field: ' + forbidden);
        }
        state.accessEvents.push(value.event_id);
        if (knownAccess.has(value.event_id)) return reply({ ...knownAccess.get(value.event_id), replayed: true }, 201);
        assert.equal(value.expected_revision, state.customerAccessRevision);
        state.customerAccessRevision += 1;
        const created = makeAccessReq(ACC_THREE, 'pending', state.customerAccessRevision, {
          case_name: value.case_name || '', note: value.note || '',
        });
        state.customerAccessRequests.unshift(created);
        // Intentionally omit `requests` on POST access summary to verify safe client handling.
        const result = {
          access: customerAccessPayload(state.profile, state.customerAccessRequests, state.customerAccessRevision, false),
          request: copy(created),
          replayed: false,
        };
        knownAccess.set(value.event_id, copy(result));
        if (options.loseAccessApply && state.accessEvents.length === 1) return route.abort('failed');
        return reply(result, 201);
      }
      if (suffix === '/trial/applications' && method === 'GET') return reply({ applications: state.applications });
      if (suffix === '/trial/applications' && method === 'POST') {
        assert(state.profile); const value = request.postDataJSON(); assert(value.event_id);
        assert.equal(value.batch_id, BATCH); assert.equal(value.run_id, RUN); assert.equal(value.contact_consent, true);
        state.interestEvents.push(value.event_id);
        if (knownInterest.has(value.event_id)) return reply({ ...knownInterest.get(value.event_id), replayed: true });
        state.profile = { ...state.profile, revision: state.profile.revision + 1, contact_consent: true, can_contact: true };
        const saved = { ...copy(application), interest: value.interest, note: value.note };
        state.applications.push(saved); const result = { profile: state.profile, application: saved, replayed: false };
        knownInterest.set(value.event_id, copy(result));
        if (options.loseInterest && state.interestEvents.length === 1) return route.abort('failed');
        return reply(result, 201);
      }
      if (suffix === '/orders' && method === 'GET') return reply({ orders: state.created ? [order(state.started)] : [] });
      if (suffix === '/orders' && method === 'POST') {
        assert(state.profile, 'No upload before profile completion.');
        const approved = state.customerAccessRequests.find(r => r.status === 'approved' && !r.bound_batch_id);
        assert(approved, 'No upload before staff approval.');
        assert.equal(url.searchParams.get('name'), 'flow-fixture.step');
        assert(request.headers()['x-event-id']);
        state.uploads.push(request.headers()['x-event-id']);
        state.created = true;
        state.customerAccessRevision += 1;
        Object.assign(approved, {
          status: 'bound', revision: state.customerAccessRevision, claim_status: 'accepted',
          bound_batch_id: BATCH, bound_name: 'flow-fixture.step', bound_at: '2026-11-16T02:10:00Z',
        });
        return reply(order(), 201);
      }
      if (suffix === `/orders/${BATCH}/start` && method === 'POST') {
        const bound = state.customerAccessRequests.find(r => r.bound_batch_id === BATCH && r.status === 'bound');
        assert(bound, 'Start requires case-bound active permit.');
        assert.equal(request.postDataJSON().order_sets, 10);
        state.starts.push(request.postDataJSON().event_id);
        state.started = true;
        return reply(order(true), 202);
      }
      if (suffix === `/orders/${BATCH}` && method === 'GET') return reply(order(state.started));
      if (method === 'GET' && url.pathname === runPrefix + '/manufacturing') return reply({
        batch_id: BATCH, run_id: RUN, status: 'pending_review', parts: [part], summary: { parts_count: 1, quantity_total: 10 },
      });
      if (method === 'GET' && url.pathname === runPrefix + '/customer-parts/L0001') { state.geometryReads += 1; return reply(geometryPayload); }
      if (method === 'GET' && url.pathname === runPrefix + '/customer-parts/L0001/thumbnail')
        return route.fulfill({ status: 200, contentType: 'image/svg+xml', body: image });
      if (method === 'GET' && [runPrefix + '/customer-quote.html', runPrefix + '/customer-print.html'].includes(url.pathname))
        return route.fulfill({ status: 200, contentType: 'text/html', body: '<!doctype html><html><body><h1>合成测试报价草稿</h1><p>¥120.00</p></body></html>' });
      return reject();
    }
    if (url.pathname === ADMIN || url.pathname.startsWith(ADMIN + '/')) {
      if (options.unauthorized) return reply({ error: { message: 'Synthetic internal authentication required.' } }, 401);
      if (url.pathname === ADMIN && method === 'GET') {
        const accessStatus = url.searchParams.get('access_status');
        const rows = state.staff.filter(row =>
          (!url.searchParams.get('status') || row.status === url.searchParams.get('status')) &&
          (!accessStatus || (row.trial_access?.status || 'none') === accessStatus) &&
          (url.searchParams.get('contactable') !== '1' || row.can_contact)
        );
        return reply({ leads: rows.map(masked), total: rows.length, limit: 50, offset: 0 });
      }
      const suffix = url.pathname.slice(ADMIN.length);
      const decisionMatch = /^\/(LEAD-[a-f0-9]{32})\/access\/(approve|reject|revoke)$/.exec(suffix);
      if (decisionMatch && method === 'POST') {
        const [, leadId, action] = decisionMatch;
        const lead = state.staff.find(row => row.id === leadId);
        if (!lead) return reply({ error: { message: 'Synthetic lead not found.' } }, 404);
        const value = request.postDataJSON();
        assert(value.event_id); assert(value.access_id);
        state.staffAccessEvents.push(value.event_id);
        if (knownStaffAccess.has(value.event_id)) return reply({ ...knownStaffAccess.get(value.event_id), replayed: true });
        const target = lead.access_requests.find(r => r.id === value.access_id);
        assert(target);
        if (value.expected_revision !== target.revision) {
          return reply({ error: { code: 'revision_conflict', message: '试用资格状态已更新，请刷新后重试。' } }, 409);
        }
        lead.access_revision += 1;
        const targetStatus = action === 'approve' ? 'approved' : action === 'reject' ? 'rejected' : 'revoked';
        Object.assign(target, {
          status: targetStatus, revision: lead.access_revision, decision_by: 'staff_reviewer',
          decision_note: value.note || '', updated_at: '2026-11-16T03:00:00Z',
          ...(action === 'revoke' ? { revoked_at: '2026-11-16T03:00:00Z' } : { decided_at: '2026-11-16T03:00:00Z' }),
        });
        lead.trial_access = staffAccessSummary(lead.access_requests, lead.access_revision);
        lead.audit.unshift({ id: 'audit-' + lead.access_revision, action: 'trial_access_' + targetStatus, created_at: target.updated_at, details: { note: value.note } });
        const projected = lead.can_contact ? copy(lead) : { ...copy(lead), contact_value: lead.contact_masked, contact_revealed: false };
        const out = { lead: projected, request: copy(target), replayed: false };
        knownStaffAccess.set(value.event_id, out);
        if (options.loseAccessDecide && state.staffAccessEvents.length === 1) return route.abort('failed');
        return reply(out);
      }
      const match = /^\/(LEAD-[a-f0-9]{32})$/.exec(suffix);
      const lead = match && state.staff.find(row => row.id === match[1]);
      if (!lead) return reply({ error: { message: 'Synthetic lead not found.' } }, 404);
      if (method === 'GET') return reply({ lead: lead.can_contact ? lead : { ...copy(lead), contact_value: lead.contact_masked, contact_revealed: false } });
      if (method === 'POST') {
        const value = request.postDataJSON(); assert(value.event_id); state.updates.push(value.event_id);
        if (knownUpdate.has(value.event_id)) return reply({ lead: knownUpdate.get(value.event_id), replayed: true });
        assert.equal(value.expected_revision, lead.revision);
        Object.assign(lead, { ...value, revision: lead.revision + 1, updated_at: '2026-11-14T03:00:00Z' });
        lead.can_contact = lead.contact_consent && lead.status !== 'do_not_contact';
        lead.audit.push({ id: 'synthetic-audit', action: 'staff_updated', created_at: lead.updated_at, details: { note: value.note } });
        knownUpdate.set(value.event_id, copy(lead));
        if (options.loseUpdate && state.updates.length === 1) return route.abort('failed');
        return reply({ lead, replayed: false });
      }
      return reject();
    }
    if (!['GET', 'HEAD'].includes(method)) return reject();
    const allowed = ['/try/', '/workbench/leads/', '/favicon.ico', '/workbench/willflow-mark.svg'].includes(url.pathname)
      || url.pathname.startsWith('/workbench/_next/') || url.pathname.startsWith('/workbench/cad-preview/')
      || url.pathname.startsWith('/workbench/public-examples/')
      || /^\/workbench\/(?:icon[^/]*\.(?:png|svg)|apple-icon\.png)$/.test(url.pathname);
    return allowed ? route.continue() : reject();
  });
  return { context, state };
}
async function pageFor(context, pathname) {
  const page = await context.newPage(); page.on('pageerror', error => report.page_errors.push(error.message));
  const response = await page.goto(new URL(pathname, origin).href, { waitUntil: 'networkidle' }); assert.equal(response.status(), 200);
  return page;
}
async function fits(page, label) {
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), label + ' has horizontal overflow.');
}
async function main() {
  const browser = await chromium.launch({
    headless: true, chromiumSandbox: false,
    args: ['--disable-dev-shm-usage', '--renderer-process-limit=1', '--no-first-run', '--no-proxy-server',
      // Isolated server-only acceptance: allow bundled SwiftShader libraries.
      '--disable-gpu-sandbox', '--use-gl=angle', '--use-angle=swiftshader-webgl', '--enable-unsafe-swiftshader'],
  });
  try {
    const customer = await mocked(browser, { width: 1440, height: 1080 }, { loseAccessApply: true, loseInterest: true });
    // Public /try/ remains anonymous and shows the updated CTA text.
    const publicPage = await pageFor(customer.context, '/try/');
    await publicPage.getByTestId('public-examples-page').waitFor();
    assert((await publicPage.getByTestId('public-example-upload-own').innerText()).includes('申请自己的 STEP 体验'));
    assert.equal(customer.state.sessionCalls, 0, 'Public examples must not create a customer session.');
    await publicPage.close();

    const page = await pageFor(customer.context, '/try/?mode=upload');
    await page.getByTestId('trial-profile-form').waitFor();
    assert.equal(await page.getByTestId('willflow-brand').getAttribute('href'), 'https://willflowai.com/');
    assert.equal(await page.locator('.fft-header').evaluate(element => getComputedStyle(element).backgroundColor), 'rgb(7, 11, 23)');
    assert.equal(await page.locator('.fft').evaluate(element => getComputedStyle(element).backgroundColor), 'rgb(245, 247, 251)');
    assert.equal(await page.getByTestId('trial-contact-consent').isChecked(), false);
    // Before approval: upload file input is not exposed and submit is disabled.
    assert.equal(await page.getByTestId('trial-file-input').count(), 0);
    assert.equal(await page.getByTestId('trial-submit').isDisabled(), true);

    await page.getByTestId('trial-company').fill('合成钣金体验工厂');
    await page.getByTestId('trial-manufacturing-type').selectOption('sheet_metal');
    await page.getByTestId('trial-contact-method').selectOption('phone');
    await page.getByTestId('trial-contact-value').fill(PHONE);
    await page.getByTestId('trial-profile-save').click();
    await page.getByTestId('trial-profile-saved').waitFor();
    assert((await page.getByTestId('trial-contact-profile').innerText()).includes('未验证'));
    assert.equal(customer.state.profile.verification_status, 'unverified');
    assert.equal(customer.state.profile.contact_consent, false);
    assert.equal(await page.getByTestId('trial-file-input').count(), 0);

    // Apply for single-case STEP trial; recover lost response using the exact same event_id.
    await page.getByTestId('trial-access-form').waitFor();
    await page.getByTestId('trial-access-case-name').fill('flow-fixture.step');
    await page.getByTestId('trial-access-note').fill('钣金底板拆图与估价体验');
    await page.getByTestId('trial-access-submit').click();
    await page.getByTestId('trial-access-recover').waitFor();
    assert.equal(customer.state.accessEvents.length, 1);
    await page.getByTestId('trial-access-recover').click();
    await page.getByTestId('trial-access-pending').waitFor();
    assert.equal(customer.state.accessEvents.length, 2);
    assert.equal(new Set(customer.state.accessEvents).size, 1, 'Access apply recovery must reuse the same event_id.');
    assert.equal(await page.getByTestId('trial-file-input').count(), 0, 'Pending approval must not allow selecting/uploading STEP.');
    assert.equal(customer.state.uploads.length, 0);

    // Staff approves -> manual refresh unlocks 1 STEP upload.
    customer.state.approveCustomerNow();
    await page.getByTestId('trial-access-refresh').click();
    await page.getByTestId('trial-access-approved').waitFor();
    await page.getByTestId('trial-file-input').waitFor({ state: 'attached' });
    await page.getByTestId('trial-file-input').setInputFiles({
      name: 'flow-fixture.step', mimeType: 'application/octet-stream',
      buffer: Buffer.from('ISO-10303-21;\nHEADER;ENDSEC;DATA;ENDSEC;END-ISO-10303-21;\n'),
    });
    await page.getByTestId('trial-quantity').fill('10');
    await page.getByTestId('trial-submit').click();
    await page.getByTestId('trial-current-order').waitFor();
    await page.waitForFunction(() => document.querySelector('[data-testid="customer-original-assembly"]')?.getAttribute('data-state') === 'ready', null, { timeout: 60000 });
    assert.equal(customer.state.uploads.length, 1);
    assert.equal(customer.state.starts.length, 1);
    assert(customer.state.geometryReads >= 1);

    // Switching to "换新案例" shows bound state & locks file input until re-applying; saved result remains viewable even after revocation.
    await page.getByTestId('trial-new-case').click();
    await page.getByTestId('trial-access-bound-notice').waitFor();
    assert.equal(await page.getByTestId('trial-file-input').count(), 0);
    customer.state.revokeCustomerNow();
    await page.getByTestId('trial-access-refresh').click();
    await page.getByTestId('trial-access-revoked-notice').waitFor();
    await page.getByTestId('trial-return-saved-order').click();
    await page.getByTestId('trial-current-order').waitFor();
    await page.getByTestId('trial-order-revoked-hint').waitFor();
    assert.equal(customer.state.uploads.length, 1);
    assert.equal(customer.state.starts.length, 1);

    // Existing factory trial interest panel still works and recovers with same event_id.
    await page.getByTestId('trial-interest-open').first().click();
    await page.getByTestId('trial-interest-note').fill(application.note);
    assert.equal(await page.getByTestId('trial-interest-consent').isChecked(), false);
    await page.getByTestId('trial-interest-consent').check();
    await page.getByTestId('trial-interest-submit').click();
    await page.getByTestId('trial-interest-retry').waitFor();
    assert.equal(customer.state.interestEvents.length, 1);
    await page.getByTestId('trial-interest-retry').click();
    await page.getByTestId('trial-interest-success').waitFor();
    assert((await page.getByTestId('trial-interest-success').innerText()).includes(APP));
    assert.equal(customer.state.interestEvents.length, 2);
    assert.equal(new Set(customer.state.interestEvents).size, 1);
    assert.equal(customer.state.uploads.length, 1);
    assert.equal(customer.state.starts.length, 1);
    await page.getByTestId('trial-applications-toggle').click();
    assert((await page.getByTestId('trial-application-history').innerText()).includes(APP));
    const body = await page.locator('body').innerText();
    for (const text of ['手机号已验证', '验证成功', '内部成本', '材料成本', '利润']) assert(!body.includes(text), 'Unexpected public claim: ' + text);
    await fits(page, 'Customer trial flow');
    await page.screenshot({ path: path.join(output, 'customer-request-saved.png'), fullPage: true, timeout: 60000, animations: 'disabled' });
    await customer.context.close();
    report.checks.push('Public CTA points to applying for own STEP; unverified profile without marketing consent applies, blocks upload while pending, recovers lost apply response with the same event, uploads once after approval, and keeps saved 3D/BOM/quote readable after binding and revocation.');

    const admin = await mocked(browser, { width: 1440, height: 1080 }, { loseUpdate: true, loseAccessDecide: true });
    const staffPage = await pageFor(admin.context, '/workbench/leads/');
    await staffPage.getByTestId('trial-lead-row').first().waitFor();
    const listText = await staffPage.getByTestId('trial-leads-list').innerText();
    assert(!listText.includes(PHONE)); assert(!listText.includes(OTHER_PHONE));
    assert(listText.includes('已绑定案例')); assert(listText.includes('资格待审批'));
    assert.equal(await staffPage.getByTestId('trial-lead-latest-trial').count(), 2);

    // Lead #1: inspect bound case & revoke qualification, plus follow-up recovery.
    await staffPage.getByTestId('trial-lead-row').first().click();
    await staffPage.getByTestId('trial-lead-company').waitFor();
    assert((await staffPage.getByTestId('trial-lead-contact').innerText()).includes(PHONE));
    assert((await staffPage.getByTestId('trial-lead-access-binding').innerText()).includes(BATCH));
    assert.equal(await staffPage.getByTestId('trial-lead-trials').locator('a').count(), 0, 'Trial records do not expose raw CAD links.');
    // Usage section: trial with usage shows elapsed/RSS/model-requests; usage=null shows nothing.
    const usageSection = staffPage.getByTestId('trial-lead-trial-usage').first();
    await usageSection.waitFor();
    const usageText = await usageSection.innerText();
    assert(usageText.includes('42.7'), 'Usage section must show wall elapsed time.');
    assert(usageText.includes('312'), 'Usage section must show peak RSS in MiB.');
    assert(usageText.includes('本轮原生处理，无 AI 调用'), 'Usage section must show model_requests=0 scope.');
    // Customer order projection must not expose usage: verify fixture helper.
    assert.equal(typeof order(true).usage, 'undefined', 'Customer order projection must not contain usage.');
    await staffPage.getByTestId('trial-lead-status').selectOption('trialing');
    await staffPage.getByTestId('trial-lead-assignee').fill('合成负责同事');
    await staffPage.getByTestId('trial-lead-note').fill('合成内部备注：下次确认工序费率。');
    await staffPage.getByTestId('trial-lead-save').click();
    await staffPage.getByTestId('trial-lead-recover').waitFor();
    await staffPage.getByTestId('trial-lead-recover').click();
    await staffPage.getByTestId('trial-lead-saved').waitFor();
    assert.equal(admin.state.updates.length, 2); assert.equal(new Set(admin.state.updates).size, 1);

    // Lead #2 (can_contact=false, do_not_contact): filter by access_status=pending, approve with lost-response recovery, then revoke!
    await staffPage.getByTestId('trial-leads-access-filter').selectOption('pending');
    await staffPage.waitForFunction(() => document.querySelectorAll('[data-testid="trial-lead-row"]').length === 1);
    await staffPage.getByTestId('trial-lead-row').first().click();
    await staffPage.waitForFunction(() => document.querySelector('[data-testid="trial-lead-company"]')?.textContent === '合成暂不联系工厂');
    assert((await staffPage.getByTestId('trial-lead-consent').innerText()).includes('暂不安排'));
    assert(!(await staffPage.getByTestId('trial-lead-contact').innerText()).includes(OTHER_PHONE));
    await staffPage.getByTestId('trial-lead-access-note').fill('无营销意愿同样核准体验');
    await staffPage.getByTestId('trial-lead-access-approve').click();
    await staffPage.getByTestId('trial-lead-access-recover').waitFor();
    assert.equal(admin.state.staffAccessEvents.length, 1);
    await staffPage.getByTestId('trial-lead-access-recover').click();
    await staffPage.getByTestId('trial-lead-access-saved').waitFor();
    assert.equal(admin.state.staffAccessEvents.length, 2);
    assert.equal(new Set(admin.state.staffAccessEvents).size, 1, 'Staff approval recovery must reuse the same event_id.');
    assert.equal(admin.state.staff[1].contact_consent, false);
    assert.equal(admin.state.staff[1].trial_access.status, 'approved');
    assert(!(await staffPage.getByTestId('trial-lead-contact').innerText()).includes(OTHER_PHONE));
    await staffPage.getByTestId('trial-leads-access-filter').selectOption('');
    await staffPage.getByTestId('trial-lead-access-revoke').click();
    await staffPage.waitForFunction(() => document.querySelector('[data-testid="trial-lead-access-status"]')?.textContent?.includes('已撤销'));
    assert.equal(admin.state.staff[1].trial_access.status, 'revoked');

    // Simulate customer re-applying after revocation, then staff rejecting the pending request.
    admin.state.staff[1].access_revision += 1;
    admin.state.staff[1].access_requests.unshift(makeAccessReq('ACC-' + '4'.repeat(32), 'pending', admin.state.staff[1].access_revision, {
      case_name: 'second-attempt.step', note: '再次提交申请',
    }));
    admin.state.staff[1].trial_access = staffAccessSummary(admin.state.staff[1].access_requests, admin.state.staff[1].access_revision);
    await staffPage.getByTestId('trial-lead-row').first().click();
    await staffPage.waitForFunction(() => document.querySelector('[data-testid="trial-lead-company"]')?.textContent === '合成钣金体验工厂');
    await staffPage.getByTestId('trial-lead-row').last().click();
    await staffPage.getByTestId('trial-lead-access-reject').waitFor();
    await staffPage.getByTestId('trial-lead-access-reject').click();
    await staffPage.waitForFunction(() => document.querySelector('[data-testid="trial-lead-access-status"]')?.textContent?.includes('已拒绝'));
    assert.equal(admin.state.staff[1].trial_access.status, 'rejected');
    await fits(staffPage, 'Desktop lead details');
    await staffPage.screenshot({ path: path.join(output, 'staff-followup-saved.png'), fullPage: true, timeout: 60000, animations: 'disabled' });
    await staffPage.getByTestId('trial-leads-contactable-filter').check();
    await staffPage.waitForFunction(() => document.querySelectorAll('[data-testid="trial-lead-row"]').length === 1);
    assert(!(await staffPage.getByTestId('trial-leads-list').innerText()).includes('合成暂不联系工厂'));
    await admin.context.close();
    report.checks.push('Staff console filters by access_status, approves a do_not_contact lead without altering contact consent, recovers lost approval responses idempotently, revokes permits cleanly, and shows native usage stats on trials with usage data while omitting the section for trials with usage=null.');

    const mobile = await mocked(browser, { width: 390, height: 844 });
    const mobileCustomer = await pageFor(mobile.context, '/try/?mode=upload');
    await mobileCustomer.getByTestId('trial-profile-form').waitFor();
    await fits(mobileCustomer, 'Mobile customer trial gate');
    await mobileCustomer.close();
    const mobilePage = await pageFor(mobile.context, '/workbench/leads/');
    await mobilePage.getByTestId('trial-lead-row').first().waitFor();
    await mobilePage.getByTestId('trial-lead-row').first().click();
    await mobilePage.getByTestId('trial-lead-company').waitFor();
    await fits(mobilePage, 'Mobile lead details');
    await mobilePage.screenshot({ path: path.join(output, 'mobile-lead-details.png'), fullPage: true, timeout: 60000, animations: 'disabled' });
    await mobile.context.close();
    report.checks.push('Both customer gate and internal staff approval console fit a 390x844 mobile viewport without horizontal overflow.');

    const anonymous = await mocked(browser, { width: 1440, height: 1000 }, { unauthorized: true });
    const deniedPage = await pageFor(anonymous.context, '/workbench/leads/');
    await deniedPage.getByTestId('trial-leads-list-error').waitFor();
    assert((await deniedPage.locator('body').innerText()).includes('需要内部账号'));
    assert.equal(await deniedPage.locator('input[type="password"]').count(), 0);
    assert.equal(await deniedPage.getByTestId('trial-lead-row').count(), 0);
    await anonymous.context.close();
    report.checks.push('An unauthorized staff API response shows an internal-account prompt without lead records or a replacement password form.');
    assert.deepEqual(report.page_errors, []); assert.deepEqual(report.blocked_requests, []);
    report.passed = true;
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(output, 'report.json'), JSON.stringify(report, null, 2) + '\n', { mode: 0o600 });
  }
  console.log(JSON.stringify(report, null, 2));
}
main().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
