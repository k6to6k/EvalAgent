#!/usr/bin/env node
/**
 * Lightweight Node harness for web/evolution.html (NO real browser, NO network).
 *
 * It runs the page's inline script in a `vm` context with a minimal DOM/fetch
 * stub, then drives the two real page paths:
 *   - local  : /auth/me -> 404, /health & /capabilities -> 404 (serve_agent)
 *   - formal : /auth/me -> 401 until login, cookies via same-origin fetch,
 *              health/capabilities, governance detail cards, resume, logout.
 *
 * Assertions cover request headers (demo headers only in local mode, never in
 * formal mode), mode-specific UI visibility, login/me/logout, readiness,
 * governance fields rendered into the queue, resume handling and session expiry.
 *
 * It does NOT verify CSS layout, real browser event dispatch, cookie jars,
 * focus handling, or visual regressions. Output is machine-readable JSON.
 */
'use strict';

const fs = require('fs');
const vm = require('vm');

const PAGE = process.argv[2];
if (!PAGE) {
  console.error('usage: node unified_web_page_harness.js <path-to-evolution.html>');
  process.exit(2);
}
const html = fs.readFileSync(PAGE, 'utf8');
const scriptBlocks = Array.from(html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/gi)).map(m => m[1]);
const CHECKS = [];

function check(name, ok, detail) {
  CHECKS.push({ name, ok: !!ok, detail: detail === undefined ? '' : String(detail) });
}
function hasDemo(headers) {
  return Object.prototype.hasOwnProperty.call(headers || {}, 'X-Demo-User')
    || Object.prototype.hasOwnProperty.call(headers || {}, 'X-Role');
}
function tick() {
  return new Promise(resolve => setImmediate(resolve));
}
async function waitFor(predicate, label, maxTicks) {
  const limit = maxTicks || 1500;
  for (let i = 0; i < limit; i++) {
    if (predicate()) return;
    await tick();
  }
  throw new Error('timeout waiting for ' + label);
}
function emptyArchive() {
  return {
    summary: { total_loops: 0, closed: 0, falsified: 0, cumulative_gain_pp: 0 },
    items: [], running_tasks: [], total: 0, limit: 20, offset: 0,
  };
}

function makeElement(id) {
  const classes = new Set();
  if (id === 'app-view') { classes.add('shell'); classes.add('hidden'); }
  if (id === 'login-view') { classes.add('login-wrap'); classes.add('hidden'); }
  // Mirrors the `hidden` attributes present in the static HTML.
  const initiallyHidden = new Set([
    'formal-identity', 'formal-governance', 'global-error', 'global-notice',
    'err-banner', 'run-status', 'run-log', 'panel-queue', 'panel-arch',
  ]);
  const attrs = {};
  const el = {
    id,
    innerHTML: '', textContent: '', value: '', hidden: initiallyHidden.has(id), disabled: false,
    placeholder: '', style: {}, dataset: {}, _listeners: {},
    scrollTop: 0, scrollHeight: 0, className: '', onclick: null,
    classList: {
      add(...names) { names.forEach(n => classes.add(n)); },
      remove(...names) { names.forEach(n => classes.delete(n)); },
      toggle(name, force) {
        const on = force === undefined ? !classes.has(name) : !!force;
        if (on) classes.add(name); else classes.delete(name);
        return on;
      },
      contains(name) { return classes.has(name); },
      toString() { return Array.from(classes).join(' '); },
    },
    addEventListener(type, fn) { (el._listeners[type] = el._listeners[type] || []).push(fn); },
    setAttribute(name, value) { attrs[name] = String(value); },
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null; },
    focus() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  return el;
}

function createEnvironment(handler) {
  const els = new Map();
  const getEl = id => {
    if (!els.has(id)) els.set(id, makeElement(id));
    return els.get(id);
  };
  const tabs = ['queue', 'evt', 'arch'].map(name => {
    const el = makeElement('tab-' + name);
    el.setAttribute('data-tab', name);
    if (name === 'evt') el.classList.add('on');
    return el;
  });
  const panels = ['queue', 'evt', 'arch'].map(name => {
    const el = makeElement('panel-' + name);
    el.id = 'panel-' + name;
    el.hidden = name !== 'evt';
    return el;
  });
  const localOnly = [getEl('demo-identity')];
  const formalOnly = [getEl('formal-identity'), getEl('formal-governance')];
  const docListeners = {};
  const calls = [];
  const document = {
    body: {
      style: {},
      attrs: {},
      setAttribute(name, value) { this.attrs[name] = value; },
      getAttribute(name) { return this.attrs[name]; },
    },
    hidden: false,
    getElementById: getEl,
    querySelectorAll(selector) {
      if (selector === '.tab') return tabs;
      if (selector === '.tab-panel') return panels;
      if (selector === '[data-local-only]') return localOnly;
      if (selector === '[data-formal-only]') return formalOnly;
      return [];
    },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
  };
  const sandbox = {
    document,
    window: { addEventListener() {} },
    localStorage: { getItem() { return null; }, setItem() {} },
    fetch: async (url, options) => {
      options = options || {};
      const method = String(options.method || 'GET').toUpperCase();
      const headers = Object.assign({}, options.headers || {});
      calls.push({
        url: String(url), method, headers,
        credentials: options.credentials,
        cache: options.cache,
        body: options.body === undefined ? null : String(options.body),
      });
      const reply = handler({ url: String(url), method, headers, body: options.body === undefined ? null : String(options.body) });
      if (!reply) throw new Error('harness: no fetch reply for ' + method + ' ' + url);
      return {
        status: reply.status,
        ok: reply.status >= 200 && reply.status < 300,
        json: async () => reply.body,
      };
    },
    prompt: () => 'harness-closeout-note',
    setTimeout: () => 0,
    clearTimeout: () => {},
    console,
  };
  const context = vm.createContext(sandbox);
  vm.runInContext(scriptBlocks[0], context, { filename: 'evolution.html#inline-script' });
  return {
    context, els, getEl, calls, docListeners, tabs, panels,
    run: code => vm.runInContext(code, context),
  };
}

function invokeDomReady(env) {
  const handlers = env.docListeners['DOMContentLoaded'] || [];
  if (handlers.length !== 1) throw new Error('expected exactly one DOMContentLoaded handler, got ' + handlers.length);
  handlers[0]();
}

function formalFixtures() {
  const state = { listItems: [], details: {} };
  function put(item) {
    state.listItems.push(item);
    state.details[item.chg_id] = item;
  }
  const baseViewer = {
    username: 'probe_operator', approval_role: 'quality', authenticated: true,
    can_sign: true, can_execute_governed_actions: true, role: 'approver',
  };
  put({
    chg_id: 'CHG-20261221-001', risk_level: 'high', target_type: 'prompt_config',
    target_name: 'wiki_zh/judge', title: '收紧裁判提示词证据要求', summary: '存在目标版本漂移，签前需恢复可信基线',
    suggested_by: 'agent', created_at: '2026-12-21T09:00:00+08:00',
    status: 'pending', required_approvals: 2, current_approvals: 1, rollback_status: 'NOT_REQUIRED',
    allowed_actions: ['reject'], approvals: [
      { user: 'reviewer_a', role: 'quality', status: 'approved', note: '同意，待第二签', decided_at: '2026-12-21T09:10:00+08:00' },
    ],
    change: { target: 'wiki_zh/judge', before: { prompt_version: 'p1' }, after: { prompt_version: 'p2' } },
    rationale: '证据引用不足导致误判', expected_benefit: { value: '+2pp' }, rollback_plan: '恢复 p1 提示词',
    evidence_links: ['EV-001'], cycle_id: 'RUN-20261221-01',
    execution_capability: {
      supported: true, change_component: 'prompt_config', target_component: 'wiki_zh/judge',
      registered_components: ['judge', 'retrieval'], checked_scope: '真实目标与参数预检',
      proposal_type: 'prompt_config',
    },
    signing_preflight: { supported: false, reasons: ['目标版本漂移，需先恢复可信基线'] },
    recovery_issues: [{
      incident_id: 7, proposal_ref: 'CHG-20261221-001', request_id: 'approve:CHG-20261221-001',
      event_type: 'PRE_SIGN_BLOCKED', state: 'PARTIALLY_SIGNED_PREFLIGHT_BLOCKED',
      reason: '目标版本漂移，需先恢复可信基线', allowed_actions: ['inspect_target_and_evidence', 'reject'],
      created_at: '2026-12-21T09:12:00+08:00', resolution_entry: '停止写入后由授权管理员按受控流程核验',
    }],
    implementation_result: { status: 'NOT_IMPLEMENTED', receipts: [], warning: 'approved 仅表示签署完成，不等于 APPLIED；仅真实执行回执可以确认生效' },
    rollback_result: { status: 'NOT_REQUIRED', receipts: [] },
    verification_progress: { events: [], archive: null, distinction: 'rollback_recovery_archive is not evolution_archive gain' },
    rollback_recovery: null,
    timeline: [
      { event_ref: 'EVT-SUBMIT-1', event_type: 'SUBMITTED', phase: null, actor: 'agent', resulting_status: 'pending', occurred_at: '2026-12-21T09:00:00+08:00', outcome: 'pending', reason: null, cycle_id: 'RUN-20261221-01' },
      { event_ref: 'EVT-SIGN-1', event_type: 'APPROVAL', phase: 'FIRST_SIGN', actor: 'reviewer_a', resulting_status: 'partially_approved', occurred_at: '2026-12-21T09:10:00+08:00', outcome: 'APPROVE', reason: null, cycle_id: 'RUN-20261221-01' },
    ],
    viewer: baseViewer, signed_by_viewer: true, pending_disposition: null,
  });
  const archive = {
    archive_ref: 'ARCH-20261221-01', verdict: '恢复验证通过', kind: 'ROLLBACK_RECOVERY',
    source_run_id: 'RUN-20261221-02', batch: { batch_id: 'BATCH-20261221-02' }, task_id: 'TASK-20261221-02',
  };
  put({
    // Shape mirrors the real historical 0012 payload (target_type=config,
    // target_name=fastgpt.retrieval, execution_capability.proposal_type=retrieval_config).
    chg_id: 'CHG-20261221-002', risk_level: 'high', target_type: 'config',
    target_name: 'fastgpt.retrieval', title: '开启查询分解并降低误召回', summary: '本地检索配置实施与撤销历史',
    suggested_by: 'agent', created_at: '2026-12-21T08:00:00+08:00',
    status: 'APPLIED', required_approvals: 2, current_approvals: 2, rollback_status: 'ROLLED_BACK',
    allowed_actions: [], approvals: [
      { user: 'reviewer_a', role: 'quality', status: 'approved', note: '同意', decided_at: '2026-12-21T08:08:00+08:00' },
      { user: 'reviewer_b', role: 'operations', status: 'approved', note: '同意', decided_at: '2026-12-21T08:09:00+08:00' },
    ],
    change: { target: 'fastgpt.retrieval', before: { rerank_enabled: false }, after: { rerank_enabled: true } },
    rationale: '降低误召回', expected_benefit: { value: '+1pp' }, rollback_plan: '恢复关闭状态',
    evidence_links: ['EV-002'], cycle_id: 'RUN-20261221-02',
    execution_capability: {
      supported: false, change_component: 'retrieval', target_component: 'fastgpt.retrieval',
      registered_components: ['judge'], checked_scope: '真实目标与参数预检',
      proposal_type: 'retrieval_config', codes: ['EXECUTOR_NOT_REGISTERED', 'FASTGPT_REMOTE_PROTOCOL_UNAVAILABLE'],
    },
    implementation_result: {
      status: 'APPLIED',
      receipts: [{ event_type: 'IMPLEMENTATION', outcome: 'APPLIED', receipt_ref: 'RCPT-IMPL-1', occurred_at: '2026-12-21T08:15:00+08:00' }],
      warning: 'approved 仅表示签署完成，不等于 APPLIED；APPLIED 仅表示存在执行回执，生效范围以实际执行对象为准，不代表远端生效',
    },
    rollback_result: {
      status: 'ROLLED_BACK',
      receipts: [{ event_type: 'ROLLBACK', outcome: 'SUCCEEDED', receipt_ref: 'RCPT-ROLLBACK-1', occurred_at: '2026-12-21T08:30:00+08:00' }],
    },
    verification_progress: {
      events: [{ event_type: 'VERIFICATION', phase: 'ARCHIVED', outcome: 'ARCHIVED', resulting_status: 'CONFIRMED', occurred_at: '2026-12-21T08:45:00+08:00', event_ref: 'EVT-VERIFY-1' }],
      archive, distinction: 'rollback_recovery_archive is not evolution_archive gain',
    },
    rollback_recovery: archive,
    timeline: [
      { event_ref: 'EVT-IMPL-1', event_type: 'IMPLEMENTATION', phase: 'APPLY', actor: 'executor', resulting_status: 'APPLIED', occurred_at: '2026-12-21T08:15:00+08:00', outcome: 'APPLIED', receipt_ref: 'RCPT-IMPL-1', reason: null, cycle_id: 'RUN-20261221-02' },
      { event_ref: 'EVT-RB-1', event_type: 'ROLLBACK', phase: 'RESTORE', actor: 'probe_operator', resulting_status: 'ROLLED_BACK', occurred_at: '2026-12-21T08:30:00+08:00', outcome: 'SUCCEEDED', receipt_ref: 'RCPT-ROLLBACK-1', reason: '复测前撤销', cycle_id: 'RUN-20261221-02' },
      { event_ref: 'EVT-VERIFY-1', event_type: 'VERIFICATION', phase: 'ARCHIVED', actor: 'executor', resulting_status: 'CONFIRMED', occurred_at: '2026-12-21T08:45:00+08:00', outcome: 'ARCHIVED', receipt_ref: null, reason: '恢复验证归档', cycle_id: 'RUN-20261221-02' },
    ],
    viewer: baseViewer, signed_by_viewer: false, pending_disposition: null,
  });
  put({
    chg_id: 'CHG-20261221-003', risk_level: 'high', target_type: 'prompt_config',
    target_name: 'wiki_zh/judge', title: '已批准尚未确认生效的提示词变更', summary: '等待受控续办实施',
    suggested_by: 'agent', created_at: '2026-12-21T07:00:00+08:00',
    status: 'approved', required_approvals: 2, current_approvals: 2, rollback_status: 'NOT_REQUIRED',
    allowed_actions: ['resume'], approvals: [
      { user: 'reviewer_a', role: 'quality', status: 'approved', note: '同意', decided_at: '2026-12-21T07:10:00+08:00' },
      { user: 'reviewer_b', role: 'operations', status: 'approved', note: '同意', decided_at: '2026-12-21T07:11:00+08:00' },
    ],
    change: { target: 'wiki_zh/judge', before: { prompt_version: 'p2' }, after: { prompt_version: 'p3' } },
    rationale: '补充引用约束', expected_benefit: { value: '+1pp' }, rollback_plan: '恢复 p2',
    evidence_links: ['EV-003'], cycle_id: 'RUN-20261221-03',
    execution_capability: {
      supported: true, change_component: 'prompt_config', target_component: 'wiki_zh/judge',
      registered_components: ['judge', 'retrieval'], checked_scope: '真实目标与参数预检',
      proposal_type: 'prompt_config',
    },
    signing_preflight: null,
    recovery_issues: [],
    implementation_result: { status: 'NOT_IMPLEMENTED', receipts: [], warning: 'approved 仅表示签署完成，不等于 APPLIED；仅真实执行回执可以确认生效' },
    rollback_result: { status: 'NOT_REQUIRED', receipts: [] },
    verification_progress: { events: [], archive: null, distinction: 'rollback_recovery_archive is not evolution_archive gain' },
    rollback_recovery: null,
    timeline: [
      { event_ref: 'EVT-APPROVE-3', event_type: 'APPROVAL', phase: 'SECOND_SIGN', actor: 'reviewer_b', resulting_status: 'approved', occurred_at: '2026-12-21T07:11:00+08:00', outcome: 'APPROVE', reason: null, cycle_id: 'RUN-20261221-03' },
    ],
    viewer: baseViewer, signed_by_viewer: false,
    pending_disposition: 'AWAITING_AUTHORIZED_RESUME',
  });
  return state;
}

function formalHandler() {
  const state = formalFixtures();
  let loggedIn = false;
  const uiEvents = [
    {
      event_id: 'INC-UI-001', metric_code: 'recall_multi_hop', metric_name: '多跳召回',
      value: 0.2, breach: { value: -0.3, rule: '低于 0.5' }, level: 'T2',
      status: 'analyzing', created_at: '2026-12-21T09:30:00+08:00',
      run_id: 7, run_code: 'RUN-20261221-07', verification_run_id: null,
      closed_at: null, attribution_class: 'RETRIEVAL',
    },
    {
      event_id: 'INC-UI-002', metric_code: 'recall_multi_hop', metric_name: '多跳召回',
      value: 0.7, breach: { value: -0.3, rule: '低于 0.5' }, level: 'T2',
      status: 'closed', created_at: '2026-12-20T09:30:00+08:00',
      run_id: 3, run_code: 'RUN-20261220-03', verification_run_id: 12,
      closed_at: '2026-12-21T10:00:00+08:00', attribution_class: 'RETRIEVAL',
    },
  ];
  const health = {
    code: 0, status: 'ok', version: '1.0.0', service: 'formal-management', profile: 'isolated',
    live_ready: false, missing_capabilities: ['agent_config', 'llm'],
  };
  const caps = {
    ready: false, missing: ['agent_config', 'llm'],
    capabilities: [
      { capability: 'handoff_db', available: true, reason: '数据库可读' },
      { capability: 'server_identity', available: true, reason: '服务端账号已加载' },
      { capability: 'llm', available: false, reason: '未配置真实 LLM' },
    ],
  };
  const handler = ({ url, method, body }) => {
    const path = url.replace('/api/v1', '');
    if (path === '/auth/me') {
      return loggedIn
        ? { status: 200, body: { code: 0, data: { username: 'probe_operator', approval_role: 'quality' } } }
        : { status: 401, body: { code: 1003, message: '未登录或会话失效', data: null } };
    }
    if (path === '/auth/login' && method === 'POST') {
      loggedIn = true;
      return { status: 200, body: { code: 0, data: { username: 'probe_operator', role: 'quality' }, message: 'ok' } };
    }
    if (path === '/auth/logout' && method === 'POST') {
      loggedIn = false;
      return { status: 200, body: { code: 0, data: { logged_out: true }, message: 'ok' } };
    }
    if (path === '/health') return { status: 200, body: health };
    if (path === '/capabilities') return { status: 200, body: { code: 0, data: caps } };
    if (!loggedIn) return { status: 401, body: { code: 1003, message: '未登录或会话已过期', data: null } };
    if (path === '/events?limit=100') {
      return { status: 200, body: { code: 0, data: { total: uiEvents.length, limit: 100, offset: 0, items: uiEvents.slice() } } };
    }
    const eventDetail = path.match(/^\/events\/([^/?]+)$/);
    if (eventDetail && method === 'GET') {
      const event = uiEvents.find(item => item.event_id === decodeURIComponent(eventDetail[1]));
      return event
        ? { status: 200, body: { code: 0, data: event } }
        : { status: 404, body: { code: 2001, message: '事件不存在', data: null } };
    }
    const eventAck = path.match(/^\/events\/([^/?]+)\/ack$/);
    if (eventAck && method === 'POST') {
      const event = uiEvents.find(item => item.event_id === decodeURIComponent(eventAck[1]));
      if (!event) return { status: 404, body: { code: 2001, message: '事件不存在', data: null } };
      event.status = 'closed';
      event.closed_at = '2026-12-21T11:00:00+08:00';
      event.verification_run_id = 12;
      return { status: 200, body: { code: 0, data: { event_id: event.event_id, status: 'closed', verification_run_id: 12 } } };
    }
    if (path === '/change-requests?limit=200') {
      return { status: 200, body: { code: 0, data: { total: state.listItems.length, limit: 200, offset: 0, items: state.listItems.slice(), pending_count: 1 } } };
    }
    const resume = path.match(/^\/change-requests\/([^/]+)\/resume$/);
    if (resume && method === 'POST') {
      const id = decodeURIComponent(resume[1]);
      const current = state.details[id];
      if (!current) return { status: 404, body: { code: 2001, message: '变更单不存在', data: null } };
      const implemented = Object.assign({}, current, {
        status: 'APPLIED', allowed_actions: ['revoke'], pending_disposition: null,
        implementation_result: {
          status: 'APPLIED',
          receipts: [{ event_type: 'IMPLEMENTATION', outcome: 'APPLIED', receipt_ref: 'RCPT-RESUME-1', occurred_at: '2026-12-21T10:00:00+08:00' }],
          warning: 'approved 仅表示签署完成，不等于 APPLIED；APPLIED 仅表示存在执行回执，生效范围以实际执行对象为准，不代表远端生效',
        },
        timeline: current.timeline.concat([{
          event_ref: 'EVT-RESUME-1', event_type: 'IMPLEMENTATION', phase: 'APPLY', actor: 'executor',
          resulting_status: 'APPLIED', occurred_at: '2026-12-21T10:00:00+08:00', outcome: 'APPLIED',
          receipt_ref: 'RCPT-RESUME-1', reason: null, cycle_id: 'RUN-20261221-03',
        }]),
      });
      state.details[id] = implemented;
      const index = state.listItems.findIndex(item => item.chg_id === id);
      if (index >= 0) state.listItems[index] = implemented;
      return { status: 200, body: { code: 0, data: implemented } };
    }
    const detail = path.match(/^\/change-requests\/([^/?]+)$/);
    if (detail && method === 'GET') {
      const id = decodeURIComponent(detail[1]);
      return state.details[id]
        ? { status: 200, body: { code: 0, data: state.details[id] } }
        : { status: 404, body: { code: 2001, message: '变更单不存在', data: null } };
    }
    if (path === '/evolution/loops/current') return { status: 200, body: { code: 0, data: null } };
    if (path === '/evolution/archive') return { status: 200, body: { code: 0, data: emptyArchive() } };
    if (path === '/runs') return { status: 200, body: { code: 0, data: { total: 0, limit: 20, offset: 0, items: [] } } };
    return { status: 404, body: { code: 2001, message: '接口不存在', data: null } };
  };
  return { handler, state, isLoggedIn: () => loggedIn, setLoggedIn: value => { loggedIn = !!value; } };
}

function localHandler() {
  return ({ url }) => {
    const path = url.replace('/api/v1', '');
    if (path === '/auth/me') return { status: 404, body: { code: 2001, message: '接口不存在', data: null } };
    if (path === '/health' || path === '/capabilities') return { status: 404, body: { code: 2001, message: '接口不存在', data: null } };
    if (path === '/change-requests') return { status: 200, body: { code: 0, data: { total: 0, limit: 20, offset: 0, items: [], pending_count: 0 } } };
    if (path === '/evolution/loops/current') return { status: 200, body: { code: 0, data: null } };
    if (path === '/evolution/archive') return { status: 200, body: { code: 0, data: emptyArchive() } };
    if (path === '/runs') return { status: 200, body: { code: 0, data: { total: 0, limit: 20, offset: 0, items: [] } } };
    return { status: 404, body: { code: 2001, message: '接口不存在', data: null } };
  };
}

async function scenarioLocal() {
  const env = createEnvironment(localHandler());
  invokeDomReady(env);
  await waitFor(() => env.getEl('boot-screen').classList.contains('hidden') && !env.getEl('app-view').classList.contains('hidden'), 'local boot');
  check('local: boot resolves to local mode', env.run('MODE') === 'local', 'MODE=' + env.run('MODE'));
  check('local: login view stays hidden', env.getEl('login-view').classList.contains('hidden'));
  check('local: app view visible', !env.getEl('app-view').classList.contains('hidden'));
  check('local: demo identity controls visible', env.getEl('demo-identity').hidden === false);
  check('local: formal identity controls hidden', env.getEl('formal-identity').hidden === true && env.getEl('formal-governance').hidden === true);
  check('local: mode badge identifies demo mode', String(env.getEl('mode-badge').textContent).includes('本地演示'), env.getEl('mode-badge').textContent);
  check('local: boot overlay removed', env.getEl('boot-screen').classList.contains('hidden'));
  const detection = env.calls[0] || {};
  check('local: first probe is GET /api/v1/auth/me without demo headers', detection.url === '/api/v1/auth/me' && detection.method === 'GET' && !hasDemo(detection.headers), detection.url + ' ' + detection.method);
  const dataCalls = env.calls.slice(1);
  check('local: all post-detection calls carry X-Demo-User', dataCalls.length > 0 && dataCalls.every(c => c.headers['X-Demo-User'] === 'reviewer_a'), 'calls=' + dataCalls.length);
  check('local: all post-detection calls carry X-Role operator', dataCalls.every(c => c.headers['X-Role'] === 'operator'));
  check('local: all calls use same-origin credentials', env.calls.every(c => c.credentials === 'same-origin'));
  check('local: no formal health/capabilities/login calls', !env.calls.some(c => ['/api/v1/health', '/api/v1/capabilities', '/api/v1/auth/login', '/api/v1/auth/logout'].includes(c.url)));
  check('local: A data endpoints loaded', ['/api/v1/evolution/loops/current', '/api/v1/change-requests', '/api/v1/evolution/archive'].every(path => env.calls.some(c => c.url === path)));
  check('local: HEADERS() returns demo identity', JSON.stringify(env.run('HEADERS()')) === JSON.stringify({ 'X-Role': 'operator', 'X-Demo-User': 'reviewer_a' }), JSON.stringify(env.run('HEADERS()')));
  check('local: no error banners shown', env.getEl('err-banner').hidden === true && env.getEl('global-error').hidden === true);
  check('local: empty states rendered through A functions', String(env.getEl('queue-list').innerHTML).includes('暂无变更单') && String(env.getEl('hero-main').innerHTML).includes('暂无进行中的进化循环'));

  // A original demo approver switch: only local mode uses this listener.
  const changeListeners = env.getEl('user-sel')._listeners.change || [];
  check('local: user-sel change listener registered', changeListeners.length === 1, 'listeners=' + changeListeners.length);
  env.getEl('user-sel').value = 'reviewer_b';
  changeListeners[0]();
  await waitFor(() => env.calls.some(c => c.headers['X-Demo-User'] === 'reviewer_b' && c.url === '/api/v1/change-requests'), 'demo user switch');
  check('local: switching demo approver changes subsequent header', env.run('CURRENT_USER') === 'reviewer_b' && env.calls.some(c => c.headers['X-Demo-User'] === 'reviewer_b' && c.url === '/api/v1/change-requests'));
  check('local: still no formal auth call after switch', !env.calls.some(c => c.url === '/api/v1/auth/login' || c.url === '/api/v1/health'));
}

async function scenarioFormal() {
  const fixture = formalHandler();
  const env = createEnvironment(fixture.handler);
  invokeDomReady(env);
  await waitFor(() => !env.getEl('login-view').classList.contains('hidden') && env.getEl('boot-screen').classList.contains('hidden'), 'formal login prompt');
  check('formal: unauthenticated probe resolves to formal mode', env.run('MODE') === 'formal', 'MODE=' + env.run('MODE'));
  check('formal: login view shown', !env.getEl('login-view').classList.contains('hidden'));
  check('formal: app view hidden before login', env.getEl('app-view').classList.contains('hidden'));
  check('formal: demo identity controls hidden', env.getEl('demo-identity').hidden === true);
  check('formal: mode badge identifies formal session', String(env.getEl('mode-badge').textContent).includes('正式治理'), env.getEl('mode-badge').textContent);
  check('formal: before login only /auth/me probe was sent', env.calls.length === 1 && env.calls[0].url === '/api/v1/auth/me');
  check('formal: no demo headers on unauthenticated probe', env.calls.every(c => !hasDemo(c.headers)));
  check('formal: HEADERS() is empty before login', JSON.stringify(env.run('HEADERS()')) === '{}', JSON.stringify(env.run('HEADERS()')));

  // Login through the form's real submit listener (dummy in-memory values; never printed).
  env.getEl('login-username').value = 'probe_operator';
  env.getEl('login-password').value = 'harness-only-dummy';
  const submitListeners = env.getEl('login-form')._listeners.submit || [];
  check('formal: login form submit listener registered', submitListeners.length === 1, 'listeners=' + submitListeners.length);
  await submitListeners[0]({ preventDefault() {} });
  await waitFor(() => !env.getEl('app-view').classList.contains('hidden') && env.getEl('who-user').textContent === 'probe_operator', 'formal login');
  check('formal: login hides login view and shows app', env.getEl('login-view').classList.contains('hidden') && !env.getEl('app-view').classList.contains('hidden'));
  check('formal: /auth/me identity applied to topbar', env.getEl('who-user').textContent === 'probe_operator' && String(env.getEl('who-role').textContent).includes('quality'), env.getEl('who-user').textContent + ' / ' + env.getEl('who-role').textContent);
  check('formal: app password field cleared after login', env.getEl('login-password').value === '');
  check('formal: FORMAL topbar identity visible', env.getEl('formal-identity').hidden === false && env.getEl('demo-identity').hidden === true);
  check('formal: governance panel visible after login', env.getEl('formal-governance').hidden === false);
  check('formal: readiness panel rendered', String(env.getEl('readiness').innerHTML).includes('服务存活') && String(env.getEl('readiness').innerHTML).includes('隔离运行') && String(env.getEl('readiness').innerHTML).includes('正式能力未就绪'));
  check('formal: capability diagnostics rendered', String(env.getEl('cap-detail').innerHTML).includes('llm') && String(env.getEl('cap-detail').innerHTML).includes('缺项'));
  const loginCall = env.calls.find(c => c.url === '/api/v1/auth/login');
  check('formal: login is POST /auth/login with JSON body', !!loginCall && loginCall.method === 'POST' && typeof loginCall.body === 'string' && JSON.parse(loginCall.body).username === 'probe_operator');
  check('formal: /auth/me called after login', env.calls.some(c => c.url === '/api/v1/auth/me' && c.method === 'GET'));
  check('formal: health and capabilities fetched', env.calls.some(c => c.url === '/api/v1/health') && env.calls.some(c => c.url === '/api/v1/capabilities'));
  check('formal: change-requests list uses limit=200', env.calls.some(c => c.url === '/api/v1/change-requests?limit=200'));
  check('formal: per-change details fetched for governance fields', ['/api/v1/change-requests/CHG-20261221-001', '/api/v1/change-requests/CHG-20261221-002', '/api/v1/change-requests/CHG-20261221-003'].every(path => env.calls.some(c => c.url === path)));
  check('formal: NO request ever carries X-Demo-User or X-Role', env.calls.every(c => !hasDemo(c.headers)), 'calls=' + env.calls.length);
  check('formal: all requests use same-origin credentials', env.calls.every(c => c.credentials === 'same-origin'));
  check('formal: no Authorization header is synthesized by the page', env.calls.every(c => !Object.keys(c.headers).some(k => k.toLowerCase() === 'authorization')));
  check('formal: HEADERS() stays empty after login', JSON.stringify(env.run('HEADERS()')) === '{}');

  const queue = String(env.getEl('queue-list').innerHTML);
  check('formal: A queue renders formal proposal cards', queue.includes('CHG-20261221-001') && queue.includes('收紧裁判提示词证据要求'));
  check('formal: signing_preflight block rendered', queue.includes('signing_preflight') && queue.includes('当前新签前置校验未通过') && queue.includes('禁止新增签署'));
  check('formal: recovery_issues block rendered', queue.includes('recovery_issues') && queue.includes('PRE_SIGN_BLOCKED') && queue.includes('PARTIALLY_SIGNED_PREFLIGHT_BLOCKED'));
  check('formal: implementation_result block rendered', queue.includes('implementation_result') && queue.includes('RCPT-IMPL-1') && queue.includes('NOT_IMPLEMENTED'));
  check('formal: verification_progress block rendered', queue.includes('verification_progress') && queue.includes('复测事件'));
  check('formal: rollback_recovery_archive rendered', queue.includes('恢复归档 · rollback_recovery_archive') && queue.includes('ARCH-20261221-01') && queue.includes('TASK-20261221-02') && queue.includes('BATCH-20261221-02'));
  check('formal: timeline rendered', queue.includes('生命周期时间线 · timeline') && queue.includes('EVT-RB-1') && queue.includes('EVT-SUBMIT-1'));
  check('formal: approved-not-applied warning rendered', queue.includes('已批准 ≠ 已生效') && queue.includes('AWAITING_AUTHORIZED_RESUME'));
  check('formal: local config change labelled as local JSON, not FastGPT retrieval',
    queue.includes('本地配置变更（fastgpt.retrieval）') && !queue.includes('被测系统（FastGPT 知识库）的检索能力'));
  check('formal: local APPLIED banner says implemented with receipt and no remote-effect evidence',
    queue.includes('已实施（APPLIED，存在执行回执）') && queue.includes('无远端（FastGPT）生效证据')
    && !queue.includes('执行回执已确认生效（APPLIED）'));
  check('formal: resume button rendered for approved proposal', queue.includes('续办实施') && queue.includes('data-resume'));
  check('formal: viewer/allowed actions rendered', queue.includes('probe_operator') && queue.includes('后端允许动作'));
  check('formal: raw payload details available', queue.includes('查看提案原始载荷') && queue.includes('prompt_version'));

  const eventsHtml = String(env.getEl('evt-list').innerHTML);
  check('formal: event list renders event id/metric/time/run', eventsHtml.includes('INC-UI-001') && eventsHtml.includes('多跳召回') && eventsHtml.includes('关联运行 RUN-20261221-07') && eventsHtml.includes('触发'));
  check('formal: open event shows close button and closed event does not', (eventsHtml.match(/data-close=/g) || []).length === 1 && eventsHtml.includes('data-close="INC-UI-001"') && eventsHtml.includes('INC-UI-002') && eventsHtml.includes('已关闭') && eventsHtml.includes('关闭于'));
  const beforeClose = env.calls.length;
  await env.run("doCloseEvent('INC-UI-001')");
  const closeCalls = env.calls.slice(beforeClose);
  const ackCall = closeCalls.find(c => c.url === '/api/v1/events/INC-UI-001/ack');
  check('formal: close sends POST /events/{id}/ack with action=close + note and no demo headers', !!ackCall && ackCall.method === 'POST' && JSON.parse(ackCall.body).action === 'close' && JSON.parse(ackCall.body).note === 'harness-closeout-note' && !hasDemo(ackCall.headers));
  check('formal: close re-reads events after ack', closeCalls.some(c => c.url === '/api/v1/events?limit=100'));
  check('formal: close success shows persistent feedback and toast', String(env.getEl('evt-feedback').textContent).includes('已关闭') && env.getEl('evt-feedback').hidden === false && String(env.getEl('toast').textContent).includes('事件已关闭'));
  const afterCloseHtml = String(env.getEl('evt-list').innerHTML);
  check('formal: closed event removes close button and renders closed state', (afterCloseHtml.match(/data-close=/g) || []).length === 0 && afterCloseHtml.includes('INC-UI-001') && afterCloseHtml.includes('已关闭') && afterCloseHtml.includes('关闭于'));

  // Resume action: session-cookie request, no demo headers, re-read facts after success.
  const beforeResume = env.calls.length;
  await env.run("doAction('CHG-20261221-003', 'resume')");
  const resumeCalls = env.calls.slice(beforeResume);
  const resumePost = resumeCalls.find(c => c.url === '/api/v1/change-requests/CHG-20261221-003/resume');
  check('formal: resume sends POST to /change-requests/{id}/resume', !!resumePost && resumePost.method === 'POST');
  check('formal: resume body carries note, no demo headers', !!resumePost && JSON.parse(resumePost.body).note === '网页续办' && !hasDemo(resumePost.headers));
  check('formal: resume re-reads facts after action', resumeCalls.some(c => c.url === '/api/v1/change-requests?limit=200'));
  check('formal: resume success toast shown', String(env.getEl('toast').textContent).includes('续办成功'), env.getEl('toast').textContent);
  check('formal: resumed receipt appears after re-read', String(env.getEl('queue-list').innerHTML).includes('RCPT-RESUME-1') && String(env.getEl('queue-list').innerHTML).includes('EVT-RESUME-1'));
  check('formal: still no demo headers after resume', env.calls.every(c => !hasDemo(c.headers)));

  // Logout through the real button listener.
  const logoutListeners = env.getEl('logout-btn')._listeners.click || [];
  check('formal: logout click listener registered', logoutListeners.length === 1, 'listeners=' + logoutListeners.length);
  await logoutListeners[0]();
  const logoutCall = env.calls[env.calls.length - 1];
  check('formal: logout sends POST /auth/logout without demo headers', logoutCall.url === '/api/v1/auth/logout' && logoutCall.method === 'POST' && !hasDemo(logoutCall.headers));
  check('formal: logout returns to login view', !env.getEl('login-view').classList.contains('hidden') && env.getEl('app-view').classList.contains('hidden'));
  check('formal: logout message shown', String(env.getEl('login-error').textContent).includes('已退出登录'));

  // Expired session after logout: loadAll -> 401 -> login gate, still no demo headers.
  fixture.setLoggedIn(false);
  const afterLogout = env.calls.length;
  await env.run('loadAll()');
  check('formal: 401 on reload forces login view', !env.getEl('login-view').classList.contains('hidden') && env.getEl('app-view').classList.contains('hidden'));
  check('formal: requests after logout still carry no demo headers', env.calls.slice(afterLogout).every(c => !hasDemo(c.headers)));
}

async function main() {
  if (scriptBlocks.length !== 1) {
    throw new Error('expected exactly one inline script block, got ' + scriptBlocks.length);
  }
  try {
    await scenarioLocal();
  } catch (e) {
    check('local scenario completed without JS exception', false, e && e.message ? e.message : String(e));
  }
  try {
    await scenarioFormal();
  } catch (e) {
    check('formal scenario completed without JS exception', false, e && e.message ? e.message : String(e));
  }
  const failed = CHECKS.filter(c => !c.ok);
  process.stdout.write(JSON.stringify({
    harness: 'unified_web_page_harness.js',
    note: 'vm-based DOM/fetch stub; not a real browser; dummy login values are in-memory only and never printed',
    total: CHECKS.length,
    passed: CHECKS.length - failed.length,
    failed: failed.length,
    checks: CHECKS,
  }, null, 2) + '\n');
  process.exit(failed.length ? 1 : 0);
}

main().catch(err => {
  process.stdout.write(JSON.stringify({
    harness: 'unified_web_page_harness.js', total: 0, passed: 0, failed: 1,
    checks: [{ name: 'harness execution', ok: false, detail: err && err.message ? err.message : String(err) }],
  }, null, 2) + '\n');
  process.exit(1);
});
