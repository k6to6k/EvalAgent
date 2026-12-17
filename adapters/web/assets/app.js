'use strict';

/* ============================================================================
 * OpenKB 评测控制台 —— 纯原生 JS，无构建、无外部依赖、离线可跑
 * 数据来源：/ui/api/*（只读产物 + 探针代理）与 /answer、/search
 * ========================================================================== */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const PAGE = 10;

const S = {
  overview: null,
  capability: null,
  conformance: [],
  reportFile: '',
  report: null,
  reportFilter: 'ALL',
  reportTarget: 0,
  runs: [],
  runFile: '',
  run: null,
  runFilter: 'ALL',
  runOpen: {},
  kbName: '',
  chunkOffset: 0,
  qaOffset: 0,
  snapMetric: '',
  snapSince: '',
  snapItems: [],
  evidenceSince: '',
  evidenceUntil: '',
  evidenceMetrics: '',
  propStatus: '',
  caseQ: '',
  probe: 'query',
  changelogPage: 1,
  changelogTotal: 0,
};

const CODES = {
  1001: ['TIMEOUT', true],
  1002: ['INVALID_ARGUMENT', false],
  1003: ['VERSION_INCOMPATIBLE', false],
  1004: ['NOT_SUPPORTED', false],
  2001: ['RETRIEVAL_FAILED', true],
  2002: ['QUOTA_EXHAUSTED', true],
  2003: ['INTERNAL_ERROR', true],
  2004: ['DATA_UNAVAILABLE', false],
  3001: ['AUTH_FAILED', false],
  3002: ['POLICY_REJECTED', false],
};

const LIGHT = {
  green: ['ok', '绿'],
  yellow: ['warn', '黄'],
  red: ['bad', '红'],
  observe: ['info', '观察'],
  trend: ['na', '趋势'],
  na: ['na', 'N/A'],
};

const VIEW_META = {
  overview: { title: '总览', sub: '服务、知识库、探针与评测产物的实时快照' },
  search: { title: '检索问答', sub: '调用真实 /answer 与 /search，观察引用与命中' },
  probe: { title: '探针调试', sub: '按 /probe/v1 契约调用探针，查看统一包络' },
  changelog: { title: '变更日志', sub: 'eval/changelog/<kb>.jsonl 的落盘事件：倒序、可 since/分页' },
  metrics: { title: '指标变化', sub: '知识库写入之后，指标比上一次 RUN 变了多少（评测端日志）' },
  reports: { title: '一致性报告', sub: 'L1 规范 15 条 + L2 鲁棒性 10 条的逐条结果' },
  runs: { title: '指标 RUN', sub: 'RUN 记录里的指标值、置信区间与 N/A 原因' },
  kb: { title: '知识库', sub: '库元信息、块与评测题的分页浏览' },
  snapshots: { title: '快照趋势', sub: 'SNAP-… 指标快照、置信区间与单指标趋势' },
  evidence: { title: '根因证据', sub: 'R5 归因：按窗口组装变更事件、指标变化、RUN 与探针错误' },
  evolve: { title: '提案案例', sub: 'EvalAgent 的进化提案（人工审批）与归因案例库' },
  algorithms: { title: '指标算法', sub: 'inspect 自省真实计算函数——页面看到的与 RUN 算的逐字相同' },
};

/* ------------------------------------------------------------------ 基础工具 */
const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ESC_MAP[c]);

const fmt = (n) => (n === null || n === undefined || n === '' || Number.isNaN(Number(n)))
  ? '—' : Number(n).toLocaleString('zh-CN');

const fix = (n, d = 3) => (n === null || n === undefined || n === '' || Number.isNaN(Number(n)))
  ? '—' : Number(n).toFixed(d);

const pct = (n, d = 1) => (n === null || n === undefined || n === '' || Number.isNaN(Number(n)))
  ? '—' : (Number(n) * 100).toFixed(d) + '%';

const dt = (s) => {
  if (!s) return '—';
  return String(s)
    .replace('T', ' ')
    .replace(/\.\d+/, '')
    .replace(/\+00:00$/, ' UTC')
    .replace(/Z$/, ' UTC');
};

const badge = (text, kind = 'na', dot = true) =>
  `<span class="badge ${kind}${dot ? '' : ' no-dot'}">${esc(text)}</span>`;

const jsonHtml = (value, cls = '') => {
  const text = JSON.stringify(value, null, 2) ?? 'null';
  let out = '';
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (ch === '"') {
      let j = i + 1;
      while (j < text.length) {
        if (text[j] === '\\') { j += 2; continue; }
        if (text[j] === '"') break;
        j++;
      }
      const str = text.slice(i, j + 1);
      let k = j + 1;
      while (k < text.length && /\s/.test(text[k])) k++;
      const isKey = text[k] === ':';
      out += `<span class="${isKey ? 'j-key' : 'j-str'}">${esc(str)}</span>`;
      i = j + 1;
    } else if (ch === '-' || (ch >= '0' && ch <= '9')) {
      let j = i;
      while (j < text.length && /[-+0-9.eE]/.test(text[j])) j++;
      out += `<span class="j-num">${esc(text.slice(i, j))}</span>`;
      i = j;
    } else if (text.startsWith('true', i) || text.startsWith('false', i) || text.startsWith('null', i)) {
      const lit = text.startsWith('true', i) ? 'true' : text.startsWith('false', i) ? 'false' : 'null';
      out += `<span class="j-bool">${lit}</span>`;
      i += lit.length;
    } else {
      out += esc(ch);
      i++;
    }
  }
  return `<pre class="json ${cls}">${out}</pre>`;
};

const detailsRaw = (value, label = '原始包络') =>
  `<details class="raw"><summary>${esc(label)}</summary>${jsonHtml(value, 'small-json')}</details>`;

const errorBox = (env) => {
  const err = env && env.error ? env.error : { code: '—', message: String(env), retryable: '—', detail: null };
  const sym = CODES[err.code] ? CODES[err.code][0] : 'UNKNOWN';
  return `<div class="error-box"><b>${esc(err.code)} ${esc(sym)}</b> · ${esc(err.message)}<br>`
    + `retryable = <b>${esc(err.retryable)}</b>${err.detail ? `<br><span class="mono">${esc(JSON.stringify(err.detail))}</span>` : ''}</div>`;
};

const chips = (items, mono = true) => (items && items.length
  ? `<div class="chip-row">${items.map((x) => `<span class="chip${mono ? ' mono' : ''}">${esc(x)}</span>`).join('')}</div>`
  : '<span class="muted">—</span>');

function sumCounts(counts) {
  return ['PASS', 'FAIL', 'N/A'].reduce((acc, k) => acc + Number(counts?.[k] || 0), 0);
}

async function api(path, options = {}) {
  const res = await fetch(path, { cache: 'no-store', ...options });
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (_) { data = text; }
  if (!res.ok) {
    const detail = data && (data.detail || (data.error && data.error.message));
    throw new Error(typeof detail === 'string' ? detail : `HTTP ${res.status}`);
  }
  return data;
}

const postJson = (path, body, headers = {}) => api(path, {
  method: 'POST',
  headers: { 'content-type': 'application/json', ...headers },
  body: JSON.stringify(body),
});

let toastTimer = null;
function toast(message) {
  const node = $('#toast');
  node.textContent = message;
  node.hidden = false;
  requestAnimationFrame(() => node.classList.add('show'));
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    node.classList.remove('show');
    setTimeout(() => { node.hidden = true; }, 200);
  }, 3600);
}

function setBusy(btn, busy, label = '处理中…') {
  if (!btn) return;
  if (busy) {
    btn.dataset.label = btn.textContent;
    btn.disabled = true;
    btn.textContent = label;
  } else {
    btn.disabled = false;
    if (btn.dataset.label) btn.textContent = btn.dataset.label;
  }
}

function fillSelect(select, options, selected) {
  select.innerHTML = options
    .map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`)
    .join('');
  if (selected && options.some((o) => o.value === selected)) select.value = selected;
}

/* ------------------------------------------------------------------ 路由 */
function currentView() {
  return location.hash.replace(/^#\/?/, '') || 'overview';
}

function route() {
  const wanted = currentView();
  const view = VIEW_META[wanted] ? wanted : 'overview';
  $$('.nav-item').forEach((a) => a.classList.toggle('active', a.dataset.view === view));
  $$('.view').forEach((v) => v.classList.toggle('active', v.id === `view-${view}`));
  $('#viewTitle').textContent = VIEW_META[view].title;
  $('#viewSub').textContent = VIEW_META[view].sub;
  document.title = `${VIEW_META[view].title} · OpenKB 评测控制台`;
  loadView(view).catch((err) => {
    console.error(err);
    toast(err.message);
  });
}

async function loadView(view) {
  if (view === 'overview') return loadOverview();
  if (view === 'search') {
    await ensureOverview();
    fillKbSelect($('#searchKb'));
    return;
  }
  if (view === 'probe') return loadProbe();
  if (view === 'changelog') return loadChangelog();
  if (view === 'metrics') return loadMetrics();
  if (view === 'reports') return loadReports();
  if (view === 'runs') return loadRuns();
  if (view === 'kb') return loadKb();
  if (view === 'snapshots') return loadSnapshots();
  if (view === 'evidence') return loadEvidence();
  if (view === 'evolve') return loadEvolve();
  if (view === 'algorithms') return loadAlgorithms();
}

/* ------------------------------------------------------------------ 健康检查 */
async function checkHealth() {
  const pill = $('#healthPill');
  pill.className = 'pill';
  pill.innerHTML = '<i class="dot"></i><span>连接中</span>';
  try {
    const h = await api('/health');
    pill.classList.add('ok');
    pill.innerHTML = `<i class="dot"></i><span>服务正常 · uptime ${esc(h.uptime_s)}s</span>`;
    pill.title = `已加载知识库：${(h.loaded_kbs || []).join('、') || '无（首次检索时加载）'}`;
  } catch (err) {
    pill.classList.add('bad');
    pill.innerHTML = '<i class="dot"></i><span>服务不可达</span>';
    pill.title = err.message;
  }
}

/* ------------------------------------------------------------------ 总览 */
async function ensureOverview() {
  if (!S.overview) await loadOverview();
  return S.overview;
}

async function loadOverview() {
  const ov = await api('/ui/api/overview');
  S.overview = ov;
  S.overviewError = null;
  renderOverview(ov);
  $('#sideVersion').textContent = `v${ov.service.version}`;
  $('#sideKbs').textContent = `${ov.kbs.length} 个知识库`;
  if (!S.kbName && ov.kbs.length) {
    S.kbName = ov.kbs.some((k) => k.name === 'wiki_zh') ? 'wiki_zh' : ov.kbs[0].name;
  }
  fillKbSelect($('#searchKb'));
  fillKbSelect($('#kbSelect'));
  api('/ui/api/slo').then(renderSlo).catch((err) => {
    const box = $('#sloCard');
    if (box) box.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  });
  return ov;
}

function fillKbSelect(select) {
  if (!S.overview || !select) return;
  const options = S.overview.kbs.map((k) => ({
    value: k.name,
    label: `${k.name} · ${fmt(k.n_chunks)} 块 · ${fmt(k.n_qa)} 题`,
  }));
  fillSelect(select, options, select.id === 'searchKb' ? select.value || S.kbName : S.kbName);
}

const kpi = (label, value, sub, tone = '') => `
  <div class="kpi ${tone}">
    <div class="kpi-label">${label}</div>
    <div class="kpi-value">${value}</div>
    <div class="kpi-sub">${sub}</div>
  </div>`;

function renderOverview(ov) {
  const docs = ov.kbs.reduce((a, k) => a + Number(k.n_docs || 0), 0);
  const chunks = ov.kbs.reduce((a, k) => a + Number(k.n_chunks || 0), 0);
  const qa = ov.kbs.reduce((a, k) => a + Number(k.n_qa || 0), 0);

  const conf = ov.conformance[0] || null;
  const l1 = { PASS: 0, FAIL: 0, 'N/A': 0 };
  // mock 是固定测试替身，它的能力声明不代表被测服务；有真目标时只统计真目标。
  const confTargets = (conf?.targets || []).filter((t) => t.name !== 'mock');
  (confTargets.length ? confTargets : (conf?.targets || [])).forEach((t) => {
    Object.keys(l1).forEach((key) => { l1[key] += Number(t.l1?.[key] || 0); });
  });
  const run = ov.runs[0] || null;
  const lights = run?.lights || {};

  $('#kpiGrid').innerHTML = [
    kpi('服务版本', `v${esc(ov.service.version)}`, `探针协议 ${esc(ov.probe.version)} · ${ov.probe.enabled ? '已启用' : '已停用'}`, 'green'),
    kpi('知识库', `${ov.kbs.length}<small>个</small>`, ov.kbs.map((k) => esc(k.name)).join(' · ') || '无', ''),
    kpi('语料规模', `${fmt(chunks)}<small>块</small>`, `${fmt(docs)} 篇文档 · 嵌入 ${esc(ov.kbs[0]?.embedding_dim || '—')} 维`, ''),
    kpi('评测题', `${fmt(qa)}<small>题</small>`, qa ? 'fact / number / relation' : '当前库未出题', ''),
    kpi('一致性', `${l1.FAIL}<small>FAIL</small>`, l1.PASS || l1['N/A']
      ? `L1 ${l1.PASS} PASS · ${l1['N/A']} N/A · ${conf?.targets?.length || 0} 个目标`
      : '尚无一致性归档', l1.FAIL ? 'red' : 'green'),
    kpi('最新 RUN', `${run?.n_metrics ?? '—'}<small>指标</small>`, run
      ? `${esc(run.run_id)} · ${run.n_components || run.n_metrics} 个计算项 · 绿 ${lights.green || 0} · N/A ${lights.na || 0}`
      : '尚无 RUN 记录', 'gray'),
  ].join('');

  renderProbeSummary(conf);
  renderArtifacts(ov, conf, run);
  renderMatrix(ov, conf, l1);
}

function renderProbeSummary(conf) {
  // 优先非 mock 目标：mock 的 scope 实现状态是"旧世界"，拿它当契约会误导读者。
  const targets = conf?.targets || [];
  const target = targets.find((t) => t.name !== 'mock') || targets[0];
  const box = $('#probeSummary');
  if (!target) {
    box.innerHTML = '<div class="empty">还没有一致性归档。跑一次 <span class="mono">python -m openkb_eval conformance</span> 后这里会出现能力清单。</div>';
    return;
  }
  const scopes = target.audit_scopes_detail || {};
  const scopeRows = Object.entries(scopes).map(([scope, v]) => {
    const state = v.implemented ? (v.authorized ? badge('已授权', 'ok') : badge('未授权', 'na')) : badge('未实现', 'warn');
    const note = v.note ? `<span class="muted small">${esc(v.note)}</span>` : '';
    return `<tr><td class="mono">${esc(scope)}</td><td>${state}</td><td>${note}</td></tr>`;
  }).join('');

  box.innerHTML = `
    <div class="probe-head">
      ${chips(target.probes)}
      ${(target.modes || []).map((m) => badge(m, 'info')).join('')}
      <span class="badge no-dot info">${esc(target.name)}</span>
      <span class="badge no-dot na">来自最近归档</span>
    </div>
    <dl class="kv" style="margin-bottom:12px">
      <dt>protocol</dt><dd class="mono">${esc(target.probe_version || '—')} · ${esc(target.name)}</dd>
      <dt>fields</dt><dd>citation ${target.fields?.citations ? '✓' : '✗'} · refusal ${target.fields?.refusal ? '✓' : '✗'} · trace ${target.fields?.trace ? '✓' : '✗'} · tokens ${esc(target.fields?.tokens || '—')}</dd>
      <dt>retrievers</dt><dd>${esc((target.fields?.retrievers || []).join(' / ') || '—')}</dd>
    </dl>
    <table class="tbl"><thead><tr><th>audit scope</th><th>状态</th><th>说明</th></tr></thead>
    <tbody>${scopeRows || '<tr><td colspan="3" class="muted">未声明</td></tr>'}</tbody></table>`;
}

function renderArtifacts(ov, conf, run) {
  const rows = [];
  if (conf) {
    rows.push({
      go: 'reports',
      name: conf.file,
      meta: `${conf.targets.length} 个目标 · ${conf.targets.reduce((a, t) => a + Number(t.l1?.FAIL || 0), 0)} L1 FAIL`,
    });
  }
  if (run) {
    rows.push({ go: 'runs', name: `${run.run_id}.json`,
      meta: `${run.n_metrics} 项指标 / ${run.n_components || run.n_metrics} 个计算项 · ${run.kb}` });
  }
  const bb = ov.blackbox[0];
  if (bb) {
    rows.push({ go: 'reports', name: `blackbox/${bb.name}.json`, meta: `${ov.blackbox.length} 个外部 API · ${bb.failed} 项失败` });
  }
  const base = ov.results[0];
  if (base) {
    rows.push({ go: 'runs', name: `results/${base.file}`, meta: `hit@${base.top_k} ${pct(base.summary.hit_at_k)} · n=${base.n}` });
  }
  $('#artifactSummary').innerHTML = rows.length
    ? rows.map((r) => `<a class="artifact" href="#${r.go}"><span class="name">${esc(r.name)}</span><span class="meta">${esc(r.meta)}</span></a>`).join('')
    : '<div class="empty">eval/ 下还没有产物。</div>';
}

function renderMatrix(ov, conf, l1) {
  const targets = conf?.targets?.length || 0;
  const fail = l1.FAIL || 0;
  const rows = [
    { cap: '检索 / 问答', api: 'POST /search · POST /answer', note: `dense / bm25 · extract / llm · ${fmt(ov.kbs.reduce((a, k) => a + Number(k.n_chunks || 0), 0))} 块`, go: 'search' },
    { cap: '探针契约', api: '/probe/v1/{query, retrieve, inject, inject:rollback, audit, capability}', note: `L1 ${l1.PASS} PASS · ${l1['N/A']} N/A · ${fail} FAIL（${targets} 个目标）`, go: 'probe' },
    { cap: '能力协商', api: 'GET /probe/v1/capability', note: 'params / probe_version_manifest / audit_scopes_detail / 逐 scope 实现与授权', go: 'probe' },
    { cap: '一致性套件', api: 'openkb_eval.conformance', note: `${conf?.case_count || 15} 条 L1 + ${conf?.extended_case_count || 10} 条 L2 · 四个目标`, go: 'reports' },
    { cap: '指标引擎 + RUN', api: 'openkb_eval.metrics · runs', note: `${ov.runs[0]?.n_metrics || '—'} 项指标 · ${ov.runs.length} 条 RUN · N/A 必带原因`, go: 'runs' },
    { cap: '知识库', api: 'GET /kb · /kb/{name}/chunks · /kb/{name}/qa', note: `${ov.kbs.length} 个库 · ${fmt(ov.kbs.reduce((a, k) => a + Number(k.n_docs || 0), 0))} 篇文档 · ${fmt(ov.kbs.reduce((a, k) => a + Number(k.n_qa || 0), 0))} 题`, go: 'kb' },
    { cap: '黑盒体检', api: 'scripts/blackbox_check.py', note: `${ov.blackbox.length} 个外部 API 的响应结构与延迟记录`, go: 'reports' },
  ];

  $('#capabilityMatrix').innerHTML = `
    <div class="tbl-wrap"><table class="tbl">
      <thead><tr><th style="width:128px">能力</th><th>入口</th><th style="width:88px">状态</th><th>覆盖</th><th style="width:64px"></th></tr></thead>
      <tbody>${rows.map((r) => `
        <tr>
          <td><b>${esc(r.cap)}</b></td>
          <td class="mono">${esc(r.api)}</td>
          <td>${badge('已实现', 'ok')}</td>
          <td class="muted">${esc(r.note)}</td>
          <td class="right"><a class="card-link" href="#${r.go}" style="margin-left:0">打开</a></td>
        </tr>`).join('')}
      </tbody>
    </table></div>`;
}

/* ------------------------------------------------------------------ 检索问答 */
async function runSearch(mode) {
  const query = $('#searchQuery').value.trim();
  if (!query) return toast('先写一个问题');
  const body = {
    kb: $('#searchKb').value,
    query,
    retriever: $('#searchRetriever').value,
    top_k: Number($('#searchTopK').value) || 4,
  };
  if (mode === 'answer') body.mode = $('#searchMode').value;

  const btn = mode === 'answer' ? $('#searchBtn') : $('#searchOnlyBtn');
  setBusy(btn, true, mode === 'answer' ? '回答中…' : '检索中…');
  $('#searchResult').innerHTML = '<div class="loading">请求真实后端…（首次检索要加载嵌入模型）</div>';
  $('#searchLatency').textContent = '';
  try {
    const data = await api(mode === 'answer' ? '/answer' : '/search', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
    renderSearch(data, mode);
  } catch (err) {
    $('#searchResult').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  } finally {
    setBusy(btn, false);
  }
}

function renderSearch(data, mode) {
  const hits = data.contexts || data.hits || [];
  const maxScore = Math.max(...hits.map((h) => Number(h.score) || 0), 1e-9);
  const latency = mode === 'answer'
    ? `检索 ${fix(data.latency_retrieval_s, 3)}s · 总 ${fix(data.latency_s, 3)}s`
    : `检索 ${fix(data.latency_s, 3)}s`;
  $('#searchLatency').textContent = `${hits.length} 命中 · ${latency}`;

  let head = `<div class="probe-head">
    ${badge(mode === 'answer' ? (data.mode === 'llm' ? 'LLM 生成' : '抽取式') : '仅检索', 'info', false)}
    ${mode === 'answer' ? (data.abstained ? badge('已拒答', 'warn') : badge('未拒答', 'ok')) : ''}
    <span class="muted small">kb ${esc(data.kb)} · ${esc(data.retriever)} · 命中 ${hits.length} 条</span>
  </div>`;

  let answer = '';
  if (mode === 'answer') {
    answer = `<div class="answer-text">${esc(data.answer || '（空答案）')}</div>`;
    const cites = data.citations || [];
    answer += `<div class="probe-section"><h4>引用（${cites.length}）</h4>${
      cites.length
        ? `<div class="chip-row">${cites.map((c) => `<span class="chip mono">${esc(typeof c === 'string' ? c : JSON.stringify(c))}</span>`).join('')}</div>`
        : '<span class="muted small">无引用</span>'
    }</div>`;
  }

  const hitRows = hits.map((h, i) => `
    <tr>
      <td class="num">${i + 1}</td>
      <td class="mono">${esc(h.chunk_id || '')}<br><span class="muted">${esc(h.doc_id || '')}</span></td>
      <td>
        <div class="meter"><span class="bar"><i style="width:${Math.max(2, (Number(h.score) || 0) / maxScore * 100).toFixed(1)}%"></i></span>
        <span>${fix(h.score, 4)}</span></div>
      </td>
      <td>${esc(h.title || '')}<div class="muted small clamp-2">${esc(h.text || '')}</div></td>
    </tr>`).join('');

  const table = hits.length
    ? `<div class="probe-section"><h4>命中块（按分数降序）</h4>
        <div class="tbl-wrap"><table class="tbl">
          <thead><tr><th style="width:38px">#</th><th style="width:210px">chunk / doc</th><th style="width:150px">score</th><th>标题 / 正文</th></tr></thead>
          <tbody>${hitRows}</tbody>
        </table></div></div>`
    : '<div class="empty">没有命中。bm25 会过滤零分结果；dense 在空库上也会返回空。</div>';

  $('#searchResult').innerHTML = head + answer + table;
}

/* ------------------------------------------------------------------ 探针调试 */
function renderSlo(slo) {
  const box = $('#sloCard');
  if (!box) return;
  if (!slo.available) {
    box.innerHTML = `<div class="empty">${esc(slo.reason)}</div>`;
    return;
  }
  const rows = (slo.checks || []).map((c) => `<tr>
    <td class="mono">${esc(c.target)}</td><td>${esc(c.probe)}</td>
    <td class="num">${fix(c.p95_ms, 2)}</td>
    <td class="num">${c.limit_ms == null ? '—' : fix(c.limit_ms, 0)}</td>
    <td class="num">${c.baseline_p95_ms == null ? '—' : fix(c.baseline_p95_ms, 2)}</td>
    <td class="num">${c.regression == null ? '—' : (c.regression * 100).toFixed(1) + '%'}</td>
    <td>${c.ok ? badge('PASS', 'ok') : badge('FAIL', 'bad')}</td></tr>`).join('');
  box.innerHTML = `
    <div class="probe-head">${slo.ok ? badge('SLO 通过', 'ok') : badge(`${slo.failed} 项失败`, 'bad')}
      <span class="muted small">${esc(slo.results_file || '')} · ${esc(slo.ts || '')}</span></div>
    <div class="tbl-wrap"><table class="tbl">
      <thead><tr><th>target</th><th>probe</th><th>p95(ms)</th><th>阈值</th><th>基线</th><th>回归</th><th>结果</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="7" class="muted">无数据</td></tr>'}</tbody>
    </table></div>`;
}

/* ------------------------------------------------------------------ 变更日志 */
async function loadChangelog() {
  if (!S.overview) {
    try { await loadOverview(); } catch (err) { /* 概览失败也要能看事件 */ }
  }
  const kbSelect = $('#changelogKb');
  fillKbSelect(kbSelect);
  const opSelect = $('#changelogOp');
  if (!S.capabilityChangelog) {
    try {
      const env = await api('/ui/api/probe/capability');
      S.capabilityChangelog = (env.data || {}).changelog || null;
    } catch (err) { /* 拉不到就只给"全部事件" */ }
  }
  if (opSelect.options.length <= 1 && S.capabilityChangelog) {
    (S.capabilityChangelog.event_classes || []).forEach((op) => {
      const option = document.createElement('option');
      option.value = op; option.textContent = op;
      opSelect.appendChild(option);
    });
  }
  await fetchChangelog(1);
}

async function fetchChangelog(page) {
  const box = $('#changelogList');
  const kb = $('#changelogKb').value || S.kbName;
  const since = $('#changelogSince').value.trim();
  const op = $('#changelogOp').value;
  const size = Number($('#changelogSize').value) || 20;
  const qs = new URLSearchParams({ kb, page: String(page), page_size: String(size) });
  if (since) qs.set('since', since);
  if (op) qs.set('op', op);
  box.innerHTML = '<div class="loading">读取事件…</div>';
  try {
    const data = await api(`/ui/api/changelog?${qs.toString()}`);
    S.changelogPage = page;
    S.changelogTotal = data.pagination.total;
    renderChangelog(data, size);
  } catch (err) {
    box.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

function renderChangelog(data, size) {
  const events = data.events || [];
  $('#changelogMeta').textContent =
    `${data.kb} · 共 ${fmt(data.pagination.total)} 条 · 保留 ${data.retention_days} 天 · ${data.path}`;
  const rows = events.map((e) => `<tr>
    <td class="mono">${esc(e.event_id || '')}</td>
    <td class="mono small">${esc(e.at || '')}</td>
    <td>${esc(e.op || '')}</td>
    <td class="muted small">${esc(e.actor || '')}</td>
    <td class="muted small">${esc(e.detail || '')}</td>
    <td class="mono small">${esc(e.doc_id || '')}</td>
    <td class="muted small">${(e.before || e.after)
      ? `<details><summary class="small">before / after</summary><pre class="json small-json">${esc(JSON.stringify({ before: e.before, after: e.after }, null, 2))}</pre></details>`
      : ''}</td>
  </tr>`).join('');
  $('#changelogList').innerHTML = `<div class="tbl-wrap"><table class="tbl">
    <thead><tr><th>event_id</th><th>at</th><th>op</th><th>actor</th><th>detail</th><th>doc_id</th><th>变化</th></tr></thead>
    <tbody>${rows || '<tr><td colspan="7" class="muted">没有事件：服务重启后才会写入启动事件（export / config_snapshot / embedding_change / dataset_switch）。</td></tr>'}</tbody>
  </table></div>`;
  const pages = Math.max(1, Math.ceil(data.pagination.total / size));
  const page = Number(data.pagination.page) || 1;
  $('#changelogPager').innerHTML = `
    <button class="btn ghost sm" type="button" data-cl-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>上一页</button>
    <span class="muted small" style="margin:0 8px">${page} / ${pages}</span>
    <button class="btn ghost sm" type="button" data-cl-page="${page + 1}" ${page >= pages ? 'disabled' : ''}>下一页</button>`;
}

/* ------------------------------------------------------------------ 指标变化 */
async function loadMetrics() {
  if (!S.overview) {
    try { await loadOverview(); } catch (err) { /* 概览失败也要能看指标日志 */ }
  }
  fillKbSelect($('#metricsKb'));
  await fetchMetrics();
}

async function fetchMetrics() {
  const box = $('#metricsList');
  const select = $('#metricsKb');
  const kb = select.value || S.kbName;
  const since = $('#metricsSince').value.trim();
  const limit = Number($('#metricsLimit').value) || 50;
  const query = (name) => {
    const qs = new URLSearchParams({ kb: name, limit: String(limit) });
    if (since) qs.set('since', since);
    return qs.toString();
  };
  box.innerHTML = '<div class="loading">读取指标变化…</div>';
  try {
    let data = await api(`/ui/api/metrics?${query(kb)}`);
    // 有记录的库不一定在概览的 kb 列表里（例如已删库的归档），补进下拉并自动切过去
    (data.kbs || []).forEach((name) => {
      if (![...select.options].some((o) => o.value === name)) select.appendChild(new Option(name, name));
    });
    if (!data.available && (data.kbs || []).length && !data.kbs.includes(kb)) {
      select.value = data.kbs[0];
      data = await api(`/ui/api/metrics?${query(data.kbs[0])}`);
    }
    renderMetrics(data);
  } catch (err) {
    box.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

function renderMetrics(data) {
  const items = data.items || [];
  $('#metricsMeta').textContent = data.available
    ? `${data.kb} · ${items.length} 条 · ${data.path}`
    : `${data.kb} · 暂无记录`;
  if (!items.length) {
    $('#metricsList').innerHTML = `<div class="empty-hint">${esc(data.reason || '还没有指标变化记录。')}</div>`;
    return;
  }
  const fmtDelta = (v) => `${Number(v) > 0 ? '+' : ''}${Number(v).toFixed(4)}`;
  $('#metricsList').innerHTML = items.map((it) => {
    const delta = it.delta || {};
    const metrics = Object.entries(it.after?.metrics || {});
    const chips = Object.entries(delta).map(([name, v]) =>
      badge(`${name} ${fmtDelta(v)}`, Number(v) > 0 ? 'ok' : 'warn')).join('')
      || badge('指标未变', 'na', false);
    const rows = metrics.map(([name, cur]) => {
      const old = (it.before?.metrics || {})[name]?.value;
      const diff = delta[name];
      return `<tr>
        <td class="mono">${esc(name)}</td>
        <td>${fix(old, 4)}</td>
        <td>${fix(cur?.value, 4)}</td>
        <td>${diff === undefined ? '—' : `<span class="${Number(diff) > 0 ? 'up' : 'down'}">${fmtDelta(diff)}</span>`}</td>
        <td class="muted small">${esc(cur?.n ?? '—')}</td>
      </tr>`;
    }).join('');
    const writes = (it.writes || []).map((w) => `<div class="mono small">${esc(w.event_id)} · ${esc(w.op)}${w.ephemeral ? ' · ephemeral' : ''}${w.detail ? ` · ${esc(w.detail)}` : ''}</div>`).join('')
      || '<div class="muted small">窗口内没有被测系统的变更事件</div>';
    const head = [esc(it.event_id), esc(dt(it.at)),
      `${esc(it.benchmark?.name || '—')} v${esc(it.benchmark?.version || '—')}`,
      `adapter ${esc(it.system?.adapter || '—')}`, `kb ${esc(it.kb)}`].join(' · ');
    return `<div class="mch-card">
      <div class="mch-head">
        ${badge(it.changed ? '指标有变化' : '写入但指标未变', it.changed ? 'warn' : 'na')}
        <span class="muted small">${head}</span>
      </div>
      <div class="probe-head" style="margin-bottom:8px">${chips}</div>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>指标</th><th>上一次</th><th>本次</th><th>delta</th><th>n</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="5" class="muted">这次 RUN 没算出指标（状态不是 ok/partial）。</td></tr>'}</tbody>
      </table></div>
      <div style="margin-top:8px">
        <div class="muted small">窗口内变更事件（${esc(it.n_writes ?? 0)}）· 持久 ${esc(it.n_persistent_writes ?? 0)}</div>
        ${writes}
      </div>
    </div>`;
  }).join('');
}

async function loadProbe(force = false) {
  if (!S.capability || force) {
    const panel = $('#capabilityPanel');
    panel.innerHTML = '<div class="loading">向 /probe/v1/capability 协商…</div>';
    try {
      S.capability = await api('/ui/api/probe/capability');
    } catch (err) {
      S.capability = { ok: false, error: { code: '—', message: err.message, retryable: false, detail: null } };
    }
  }
  renderCapability(S.capability);
}

function renderCapability(env) {
  const panel = $('#capabilityPanel');
  if (!env || !env.ok) {
    panel.innerHTML = errorBox(env) + detailsRaw(env);
    return;
  }
  const d = env.data;
  const params = d.params || {};
  const scopes = d.audit_scopes_detail || {};
  const scopeRows = Object.entries(scopes).map(([scope, v]) => {
    const state = v.implemented
      ? (v.authorized ? badge('实现 · 已授权', 'ok') : badge('实现 · 未授权', 'na'))
      : badge('未实现', 'warn');
    return `<tr><td class="mono">${esc(scope)}</td><td>${state}</td><td class="muted small">${esc(v.note || '')}</td></tr>`;
  }).join('');

  panel.innerHTML = `
    <div class="probe-head">
      ${chips(d.probes)}
      ${(d.modes || []).map((m) => badge(m, 'info')).join('')}
      ${badge(`protocol ${d.probe_version}`, 'na', false)}
      ${d.inject_enabled ? badge('写探针已开启', 'warn') : badge('写探针关闭', 'na')}
    </div>
    <div class="stat-row" style="margin-bottom:12px">
      <div class="stat"><div class="k">默认知识库</div><div class="v" style="font-size:14px">${esc(d.default_kb || '—')}</div></div>
      <div class="stat"><div class="k">retrieve_filters</div><div class="v" style="font-size:14px">${params.retrieve_filters ? '支持' : '不支持 → 1004'}</div></div>
      <div class="stat"><div class="k">query_tokens</div><div class="v" style="font-size:14px">${esc(params.query_tokens || '—')}</div></div>
      <div class="stat"><div class="k">acl</div><div class="v" style="font-size:14px">${esc(params.acl || '—')}</div></div>
      <div class="stat"><div class="k">stale 规则</div><div class="v" style="font-size:14px">${d.stale_sensitive_rule?.enabled ? '启用' : '未启用'}</div></div>
      <div class="stat"><div class="k">changelog</div><div class="v" style="font-size:14px">${d.changelog?.persistent ? `持久化 ${esc(d.changelog.retention_days)} 天 · ${(d.changelog.event_classes || []).length} 类事件` : '未持久化'}</div></div>
    </div>
    <div class="tbl-wrap"><table class="tbl">
      <thead><tr><th style="width:180px">audit scope</th><th style="width:150px">实现 / 授权</th><th>说明</th></tr></thead>
      <tbody>${scopeRows}</tbody>
    </table></div>
    ${detailsRaw(env, 'capability 原始包络')}`;

  $('#auditScopes').innerHTML = Object.entries(scopes).map(([scope, v]) => `
    <label class="check" title="${esc(v.note || '')}">
      <input type="checkbox" value="${esc(scope)}" ${v.authorized ? 'checked' : ''}>
      ${esc(scope)}${v.implemented ? '' : ' · 未实现'}
    </label>`).join('');
}

async function runProbe(name) {
  let payload;
  const headers = {};
  if (name === 'query') {
    payload = {
      question: $('#pqQuestion').value,
      timeout_ms: Number($('#pqTimeout').value) || 30000,
      trace: $('#pqTrace').checked,
    };
    if ($('#pqFilters').checked) payload.filters = { lang: 'zh' };
  } else if (name === 'retrieve') {
    payload = {
      query: $('#prQuery').value,
      k: Number($('#prK').value),
      retriever: $('#prRetriever').value,
    };
    if ($('#prFilters').checked) payload.filters = { lang: 'zh' };
  } else if (name === 'audit') {
    const scopes = $$('#auditScopes input:checked').map((x) => x.value);
    if (!scopes.length) return toast('至少选一个 audit scope');
    payload = { scopes };
    const since = $('#paSince').value.trim();
    if (since) payload.since = since;
    const page = Number($('#paPage').value);
    if (page > 0) payload.page = page;
    const size = Number($('#paPageSize').value);
    if (size > 0) payload.page_size = size;
    if (scopes.includes('documents') && $('#paIncludeText').checked) payload.include_text = true;
    const role = $('#paRole').value.trim();
    if (role && (scopes.includes('documents') || scopes.includes('digests'))) payload.role = role;
  } else if (name === 'inject') {
    payload = {
      docs: [{
        doc_id_hint: $('#piDocHint').value.trim() || 'console-doc-1',
        text: $('#piText').value,
        title: '控制台注入演练',
        acl_label: 'public',
      }],
      label: $('#piLabel').value.trim() || 'console-demo',
    };
    headers['x-inject-env'] = $('#piEnv').value.trim() || 'test';
  }

  const btn = $(`[data-run="${name}"]`);
  setBusy(btn, true, '调用中…');
  $('#probeStatus').textContent = '调用中';
  const t0 = performance.now();
  try {
    const env = await postJson(`/ui/api/probe/${name}`, payload, headers);
    const ms = Math.round(performance.now() - t0);
    renderProbe(name, env, ms);
    if (name === 'inject' && env.ok && $('#piRollback').checked) {
      await doRollback(env.data.cleanup_token);
    }
  } catch (err) {
    $('#probeStatus').textContent = '调用失败';
    $('#probeResult').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  } finally {
    setBusy(btn, false);
  }
}

function renderProbe(name, env, ms) {
  if (env.ok) {
    $('#probeStatus').innerHTML = `${badge('ok', 'ok')} <span class="muted small">${ms} ms</span>`;
  } else {
    const sym = CODES[env.error?.code] ? CODES[env.error.code][0] : '';
    $('#probeStatus').innerHTML = `${badge(`${env.error?.code} ${sym}`, 'bad')} <span class="muted small">${ms} ms</span>`;
  }

  let body = env.ok ? renderProbeData(name, env.data) : errorBox(env);
  body += detailsRaw(env, '原始包络');
  $('#probeResult').innerHTML = body;
}

function auditPager(value) {
  const page = Number(value.page) || 1;
  const size = Number(value.page_size) || 20;
  const total = Number(value.total) || 0;
  if (total <= size) return `<div class="muted small" style="margin-top:6px">共 ${fmt(total)} 条</div>`;
  return `<div class="muted small" style="margin-top:6px;display:flex;gap:6px;align-items:center">
    <button class="btn ghost sm" type="button" data-audit-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>上一页</button>
    <button class="btn ghost sm" type="button" data-audit-page="${page + 1}" ${page * size >= total ? 'disabled' : ''}>下一页</button>
    <span>第 ${page} 页 / 共 ${fmt(total)} 条</span></div>`;
}

function auditBlockHtml(key, value, reason) {
  if (value === null || value === undefined) {
    return `<div class="probe-section"><h4>${esc(key)}</h4><div class="empty">null · ${esc(reason || '未授权')}</div></div>`;
  }
  if (key === 'documents' && Array.isArray(value.items)) {
    const hasText = value.items.some((x) => typeof x.text === 'string');
    const rows = value.items.map((x) => `<tr>
      <td class="mono">${esc(x.doc_id)}</td>
      <td>${esc(x.title || '')}</td>
      <td class="num">${esc(x.n_chars)}</td>
      <td class="mono" title="${esc(x.content_sha256 || '')}">${esc((x.content_sha256 || '').slice(0, 16))}…</td>
      <td class="muted small">${esc((x.missing_fields || []).join(' / ') || '—')}</td>
      ${hasText ? `<td class="wrap">${typeof x.text === 'string'
        ? `<details><summary class="small">展开正文（${esc(x.n_chars)} 字）</summary><pre class="json small-json">${esc(x.text)}</pre></details>`
        : ''}</td>` : ''}
    </tr>`).join('');
    return `<div class="probe-section">
      <h4>documents · 共 ${esc(value.total)} 篇 · 第 ${esc(value.page)} 页 × ${esc(value.page_size)} 条</h4>
      <div class="muted small" style="margin-bottom:6px">include_text=${value.include_text ? 'true' : 'false'} · role=${esc(value.role || '—')}</div>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>doc_id</th><th>标题</th><th>字符数</th><th>content_sha256</th><th>缺失字段</th>${hasText ? '<th>正文</th>' : ''}</tr></thead>
        <tbody>${rows || `<tr><td colspan="${hasText ? 6 : 5}" class="muted">空结果</td></tr>`}</tbody>
      </table></div>
      ${auditPager(value)}
    </div>`;
  }
  if (key === 'digests' && Array.isArray(value.items)) {
    const rows = value.items.map((x) => `<tr>
      <td class="mono">${esc(x.chunk_id)}</td>
      <td class="mono">${esc(x.doc_id)}</td>
      <td class="num">${esc(x.n_chars)}</td>
      <td class="mono" title="${esc(x.sha256 || '')}">${esc((x.sha256 || '').slice(0, 16))}…</td>
    </tr>`).join('');
    return `<div class="probe-section">
      <h4>digests · 共 ${esc(value.total)} 块 · 第 ${esc(value.page)} 页 × ${esc(value.page_size)} 条</h4>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>chunk_id</th><th>doc_id</th><th>字符数</th><th>sha256</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="4" class="muted">空结果</td></tr>'}</tbody>
      </table></div>
      ${auditPager(value)}
    </div>`;
  }
  if (key === 'acl_detail' && value && Array.isArray(value.roles)) {
    const rows = value.roles.map((r) => `<tr>
      <td class="mono">${esc(r.role)}</td>
      <td>${esc(r.label || '')}</td>
      <td class="mono">${esc((r.visible_labels || []).join(', '))}</td>
      <td class="num">${esc(r.visible_docs)}</td>
    </tr>`).join('');
    return `<div class="probe-section">
      <h4>acl_detail · ${esc(value.type)}</h4>
      <div class="muted small" style="margin-bottom:6px">doc_label_field=${esc(value.doc_label_field || '—')} · digest=${esc((value.digest || '').slice(0, 24))}…</div>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>角色</th><th>标签</th><th>可见 label</th><th>可见文档数</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>
      ${value.note ? `<div class="muted small" style="margin-top:6px">${esc(value.note)}</div>` : ''}
    </div>`;
  }
  if (key === 'changelog' && Array.isArray(value)) {
    const rows = value.map((e) => `<tr>
      <td class="mono">${esc(e.event_id || '')}</td>
      <td class="mono small">${esc(e.at || '')}</td>
      <td>${esc(e.op || '')}</td>
      <td class="muted small">${esc(e.actor || '')}</td>
      <td class="muted small">${esc(e.detail || '')}</td>
      <td class="mono small">${esc(e.doc_id || '')}</td>
    </tr>`).join('');
    const page = arguments[3] || {};
    const total = page.total === undefined ? '—' : page.total;
    return `<div class="probe-section">
      <h4>changelog · 共 ${esc(total)} 条（倒序，本页 ${value.length} 条）</h4>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th>event_id</th><th>at</th><th>op</th><th>actor</th><th>detail</th><th>doc_id</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="6" class="muted">本页为空</td></tr>'}</tbody>
      </table></div>
    </div>`;
  }
  if (key === 'corpus_stats' && value && typeof value === 'object') {
    const dist = value.doc_length_dist || {};
    return `<div class="probe-section">
      <h4>corpus_stats</h4>
      <dl class="kv">
        <dt>文档 / 块 / 字符</dt><dd>${esc(value.n_docs)} / ${esc(value.n_chunks)} / ${esc(value.n_chars)}</dd>
        <dt>文档长度分布</dt><dd>${Object.entries(dist).map(([k, v]) => badge(`${k} ${(v * 100).toFixed(1)}%`, 'info')).join(' ') || '—'}</dd>
        <dt>语料指纹</dt><dd class="mono small">${esc(value.dataset_version || '—')} · ${esc((value.corpus_sha256 || '').slice(0, 16))}…</dd>
        <dt>缺失字段</dt><dd>${chips(value.missing_fields || [])}</dd>
      </dl>
    </div>`;
  }
  return `<div class="probe-section"><h4>${esc(key)}</h4>${jsonHtml(value, 'small-json')}</div>`;
}

function renderProbeData(name, d) {
  if (name === 'query') {
    const cites = d.citations || [];
    return `
      <div class="probe-section">
        <div class="probe-head">
          ${d.refusal ? badge('拒答', 'warn') : badge('未拒答', 'ok')}
          ${badge(`${d.latency_ms} ms`, 'na', false)}
          <span class="muted small">token_count_method = ${esc(d.token_count_method || '—')}</span>
        </div>
        <div class="answer-text">${esc(d.answer || '（空答案）')}</div>
      </div>
      <div class="probe-section">
        <h4>citations（${cites.length}）· span 为字符串区间</h4>
        ${cites.length ? `<div class="tbl-wrap"><table class="tbl">
          <thead><tr><th>doc / chunk</th><th>span</th><th>score</th></tr></thead>
          <tbody>${cites.map((c) => `<tr><td class="mono">${esc(c.chunk_id || c.doc_id || '')}</td><td class="mono">${esc(c.span ?? '')}</td><td class="num">${c.score !== undefined ? fix(c.score, 4) : '—'}</td></tr>`).join('')}</tbody>
        </table></div>` : '<span class="muted small">空数组；拒答或无命中</span>'}
      </div>
      <dl class="kv">
        <dt>tokens</dt><dd>in ${fmt(d.tokens_in)} · out ${fmt(d.tokens_out)}</dd>
        <dt>model</dt><dd>${esc(d.model || '—')}</dd>
      </dl>
      ${d.trace ? `<details class="raw"><summary>trace（${esc(d.trace.trace_id || '')}）</summary>${jsonHtml(d.trace)}</details>` : ''}`;
  }

  if (name === 'retrieve') {
    const chunks = d.chunks || [];
    const meta = chunks[0]?.source_meta || {};
    return `
      <div class="probe-head">
        ${badge(`${chunks.length} 条`, 'info', false)}
        ${d.total_hint !== undefined ? badge(`total_hint ${d.total_hint}`, 'na', false) : ''}
        ${badge(`${d.latency_ms} ms`, 'na', false)}
        <span class="muted small">kb ${esc(d.kb || '—')} · retriever ${esc(d.retriever || meta.retriever || '—')} · score_source ${esc(meta.score_source || '—')}</span>
      </div>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th style="width:38px">#</th><th>chunk_id</th><th>score</th><th>正文</th></tr></thead>
        <tbody>${chunks.length ? chunks.map((c, i) => `
          <tr><td class="num">${i + 1}</td><td class="mono">${esc(c.source_meta?.chunk_id || c.chunk_id || '—')}</td>
          <td class="num">${fix(c.score, 4)}</td>
          <td>${esc(c.source_meta?.title || c.title || '')}<div class="muted small clamp-2">${esc(c.text || '')}</div></td></tr>`).join('')
        : '<tr><td colspan="4" class="muted">空结果（不是错误）</td></tr>'}</tbody>
      </table></div>`;
  }

  if (name === 'audit') {
    const skip = new Set(['latency_ms', 'degraded']);
    const blocks = Object.entries(d)
      .filter(([k]) => !skip.has(k))
      .map(([key, value]) => auditBlockHtml(key, value, (d.degraded || {})[key],
                                           d.pagination || {})).join('');
    return `
      <div class="probe-head">${badge(`${d.latency_ms} ms`, 'na', false)}
        ${d.degraded ? badge(`降级 ${Object.keys(d.degraded).length} 块`, 'warn') : badge('无降级', 'ok')}</div>
      ${blocks}`;
  }

  if (name === 'inject') {
    const rejected = d.rejected || [];
    return `
      <div class="probe-section">
        <h4>accepted_ids（${(d.accepted_ids || []).length}）</h4>
        ${chips(d.accepted_ids)}
        <dl class="kv" style="margin-top:10px">
          <dt>label</dt><dd class="mono">${esc(d.label || '')}</dd>
          <dt>cleanup_token</dt><dd class="mono">${esc(d.cleanup_token || '')}</dd>
          <dt>rejected</dt><dd>${rejected.length ? esc(JSON.stringify(rejected)) : '空数组'}</dd>
        </dl>
      </div>
      <div id="rollbackSlot">
        <button class="btn ghost sm" type="button" data-rollback="${esc(d.cleanup_token || '')}">回滚这个 token（residual 必须为 0）</button>
      </div>`;
  }

  if (name === 'rollback') {
    const residual = Number(d.residual);
    return `
      <div class="probe-head">
        ${residual === 0 ? badge('零残留', 'ok') : badge(`残留 ${residual}`, 'bad')}
        ${badge(`${d.duration_ms} ms`, 'na', false)}
        ${d.already_rolled_back ? badge('幂等重放', 'info') : ''}
      </div>
      <dl class="kv">
        <dt>cleaned_ids</dt><dd>${chips(d.cleaned_ids)}</dd>
        <dt>residual</dt><dd><b>${esc(d.residual)}</b></dd>
      </dl>`;
  }

  return jsonHtml(d);
}

async function doRollback(token) {
  if (!token) return toast('没有 cleanup_token');
  const slot = $('#rollbackSlot');
  if (slot) slot.innerHTML = '<div class="loading">回滚中…</div>';
  const t0 = performance.now();
  try {
    const env = await postJson('/ui/api/probe/rollback', { cleanup_token: token });
    const ms = Math.round(performance.now() - t0);
    const html = env.ok
      ? `${renderProbeData('rollback', env.data)}<div class="muted small">${ms} ms</div>`
      : errorBox(env);
    if (slot) slot.innerHTML = `<h4 class="probe-section" style="margin-bottom:8px">回滚结果</h4>${html}`;
  } catch (err) {
    if (slot) slot.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

function renderErrorCodes() {
  const rows = Object.entries(CODES).map(([code, [sym, retryable]]) => `
    <tr>
      <td class="mono">${code}</td><td class="mono">${sym}</td>
      <td>${retryable ? badge('可重试', 'warn') : badge('不可重试', 'na')}</td>
      <td class="muted">${esc(CODE_NOTES[code] || '')}</td>
    </tr>`).join('');
  $('#errorTable').innerHTML = `
    <div class="tbl-wrap"><table class="tbl">
      <thead><tr><th style="width:80px">code</th><th style="width:200px">symbol</th><th style="width:110px">retryable</th><th>触发场景</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>`;
}

const CODE_NOTES = {
  1001: '客户端超时矩阵归类；服务端不主动中断',
  1002: '字段缺失、类型错、越界、未知枚举 / 未知知识库',
  1003: 'X-Probe-Version 主版本不符',
  1004: '探针 / scope / filters 未实现或未启用',
  2001: '检索后端失败（可重试）',
  2002: '配额耗尽（可重试）',
  2003: '内部错误（可重试）',
  2004: '数据不可用（不可重试，v1.2 增量）',
  3001: 'Bearer 缺失或令牌无效',
  3002: '写操作环境 / 策略拒绝',
};

/* ------------------------------------------------------------------ 一致性报告 */
async function loadReports(force = false) {
  if (force || !S.conformance.length) {
    S.conformance = (await api('/ui/api/conformance')).items;
  }
  if (!S.conformance.length) {
    $('#reportTargets').innerHTML = '<div class="empty">eval/conformance 下没有归档。</div>';
    $('#reportCases').innerHTML = '<div class="empty">没有可展示的用例。</div>';
    return;
  }
  const options = S.conformance.map((r) => ({
    value: r.file,
    label: `${r.file} · ${dt(r.generated_at)}`,
  }));
  const want = S.reportFile || options[0].value;
  fillSelect($('#reportSelect'), options, want);
  if (!S.report || S.reportFile !== want) {
    await fetchReport(want);
  } else {
    renderReport();
  }
}

async function fetchReport(file) {
  $('#reportTargets').innerHTML = '<div class="loading">读取归档…</div>';
  S.report = await api(`/ui/api/conformance/${encodeURIComponent(file)}`);
  S.reportFile = file;
  S.reportTarget = 0;
  renderReport();
}

function renderReport() {
  const r = S.report;
  if (!r) return;
  $('#reportMeta').textContent = `${dt(r.generated_at)} · 协议 ${r.probe_version} · L1 ${r.case_count} + L2 ${r.extended_case_count}`;
  $('#reportRaw').href = `/ui/api/conformance/${encodeURIComponent(S.reportFile)}`;

  const targets = r.targets || [];
  $('#reportTargets').innerHTML = targets.length
    ? `<div class="target-grid">${targets.map((t, i) => renderTargetCard(t, i)).join('')}</div>
       <p class="form-note" style="margin-top:12px">点一张卡片切换下方的用例明细。L1 15 条来自协议 v1.3；L2 10 条是本仓的鲁棒性扩展，不属 AC-01。</p>`
    : '<div class="empty">归档里没有目标。</div>';
  renderReportCases();
}

function renderTargetCard(t, index) {
  const target = t.target || {};
  const capability = t.capability || {};
  const l1 = (t.l1 || {}).counts || {};
  const l2 = (t.l2 || {}).counts || {};
  const n1 = sumCounts(l1);
  const n2 = sumCounts(l2);
  const p1 = n1 ? (Number(l1.PASS) || 0) / n1 : 0;
  const p2 = n2 ? (Number(l2.PASS) || 0) / n2 : 0;
  const defects = (t.defects || []).length;
  const active = index === S.reportTarget;
  return `
    <div class="target${active ? ' active' : ''}" data-target="${index}">
      <div class="target-h">
        <b>${esc(target.name || '—')}</b>
        <span class="badge no-dot info">${esc(target.kind || '—')}</span>
        ${t.conformant ? badge('合规', 'ok') : badge('不合规', 'bad')}
      </div>
      <div class="bars">
        <div class="bar-row"><b>L1</b><span class="bar"><i style="width:${(p1 * 100).toFixed(1)}%;background:${l1.FAIL ? 'var(--red)' : 'var(--green)'}"></i></span>
          <span class="num">${l1.PASS || 0}/${n1}</span></div>
        <div class="bar-row"><b>L2</b><span class="bar"><i style="width:${(p2 * 100).toFixed(1)}%;background:${l2.FAIL ? 'var(--amber)' : 'var(--primary)'}"></i></span>
          <span class="num">${l2.PASS || 0}/${n2}</span></div>
      </div>
      <div class="meta">
        <span>FAIL ${Number(l1.FAIL || 0) + Number(l2.FAIL || 0)}</span>
        <span>N/A ${Number(l1['N/A'] || 0) + Number(l2['N/A'] || 0)}</span>
        <span>耗时 ${fix(t.duration_s, 2)}s</span>
        <span>缺陷 ${defects}</span>
        ${t.interrupted ? '<span class="muted">已中断</span>' : ''}
      </div>
      <div class="meta"><span class="mono">${esc((capability.probes || []).join(' · ') || '—')}</span></div>
    </div>`;
}

function renderReportCases() {
  const target = S.report?.targets?.[S.reportTarget];
  if (!target) {
    $('#reportCases').innerHTML = '<div class="empty">没有目标。</div>';
    return;
  }
  const filter = S.reportFilter;
  const cases = (target.cases || []).filter((c) => {
    if (filter === 'ALL') return true;
    if (filter === 'NA') return c.status === 'N/A' || c.status === 'NA';
    return c.status === filter;
  });
  const statusBadge = (s) => (s === 'PASS' ? badge('PASS', 'ok') : s === 'FAIL' ? badge('FAIL', 'bad') : badge('N/A', 'na'));

  const rows = cases.map((c, i) => `
    <tr class="case" data-case="${i}">
      <td class="mono nowrap">${esc(c.id)}</td>
      <td>${esc(c.title)}</td>
      <td>${statusBadge(c.status)}</td>
      <td class="muted">${esc(c.note || '')}</td>
    </tr>
    <tr class="evidence-row" hidden>
      <td colspan="4"><pre class="evidence">${esc(JSON.stringify(c.evidence ?? {}, null, 2))}</pre></td>
    </tr>`).join('');

  $('#reportCases').innerHTML = `
    <div class="probe-head">
      当前目标：<b>${esc(target.name)}</b>
      <span class="muted small">${cases.length} 条 · 点击行展开 evidence</span>
    </div>
    ${cases.length ? `<div class="tbl-wrap"><table class="tbl">
      <thead><tr><th style="width:76px">用例</th><th style="width:38%">标题</th><th style="width:86px">结果</th><th>结论</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>` : '<div class="empty">当前筛选下没有用例。</div>'}`;
}

/* ------------------------------------------------------------------ 指标 RUN */
async function loadRuns(force = false) {
  if (force || !S.runs.length) S.runs = (await api('/ui/api/runs')).items;
  if (!S.runs.length) {
    $('#runSummary').innerHTML = '<div class="empty">eval/runs 下没有 RUN 记录。</div>';
    $('#runMetrics').innerHTML = '<div class="empty">没有指标。</div>';
    return;
  }
  const options = S.runs.map((r) => ({
    value: r.file,
    label: `${r.run_id} · ${dt(r.created_at)} · ${r.kb}`,
  }));
  const want = S.runFile || options[0].value;
  fillSelect($('#runSelect'), options, want);
  if (!S.run || S.runFile !== want) {
    await fetchRun(want);
  } else {
    renderRun();
  }
}

async function fetchRun(file) {
  $('#runSummary').innerHTML = '<div class="loading">读取 RUN…</div>';
  S.run = await api(`/ui/api/runs/${encodeURIComponent(file.replace(/\.json$/, ''))}`);
  S.runFile = file;
  renderRun();
}

function renderRun() {
  const r = S.run;
  if (!r) return;
  $('#runMeta').textContent = `${r.run_id} · ${dt(r.created_at)}`;
  $('#runRaw').href = `/ui/api/runs/${encodeURIComponent(r.run_id)}`;

  const lights = {};
  (r.metrics || []).forEach((m) => { const k = m.light || 'na'; lights[k] = (lights[k] || 0) + 1; });
  const total = (r.metrics || []).length;
  const safeTotal = total || 1;
  const order = ['green', 'yellow', 'red', 'observe', 'trend', 'na'];
  const legend = order.filter((k) => lights[k]).map((k) => `${badge(`${LIGHT[k][1]} ${lights[k]}`, LIGHT[k][0])}`).join(' ');
  const stack = order.filter((k) => lights[k]).map((k) => {
    const color = { green: 'var(--green)', yellow: 'var(--amber)', red: 'var(--red)', observe: 'var(--primary)', trend: '#9AA8BC', na: '#D6DCE5' }[k];
    return `<span style="width:${(lights[k] / safeTotal * 100).toFixed(2)}%;background:${color}"></span>`;
  }).join('');

  const byType = (r.dataset?.by_type || {});
  $('#runSummary').innerHTML = `
    <div class="stat-row">
      <div class="stat"><div class="k">题数 n</div><div class="v">${fmt(r.n)}</div></div>
      <div class="stat"><div class="k">指标数</div><div class="v">${total}</div></div>
      <div class="stat"><div class="k">知识库</div><div class="v" style="font-size:14px">${esc(r.kb?.name || '—')}</div></div>
      <div class="stat"><div class="k">检索器 / 答案</div><div class="v" style="font-size:14px">${esc(r.system?.retriever || '—')} / ${esc(r.system?.answer_mode || '—')}</div></div>
      <div class="stat"><div class="k">嵌入模型</div><div class="v" style="font-size:14px">${esc(r.versions?.embed_model || '—')}</div></div>
    </div>
    <div class="stack" style="margin:14px 0 8px">${stack}</div>
    <div class="chip-row">${legend}</div>
    <dl class="kv" style="margin-top:14px">
      <dt>dataset</dt><dd class="mono">${esc(r.dataset?.path || '—')} · n=${fmt(r.dataset?.n)}</dd>
      <dt>sha256</dt><dd class="mono">${esc((r.dataset?.sha256 || '').slice(0, 16))}…</dd>
      <dt>by_type</dt><dd>${esc(Object.entries(byType).map(([k, v]) => `${k} ${v}`).join(' · ') || '—')}</dd>
      <dt>system</dt><dd>${esc(r.system?.name || '—')} ${r.system?.base_url ? `<span class="muted mono">${esc(r.system.base_url)}</span>` : ''}</dd>
      <dt>k_dist</dt><dd>${esc(Object.entries(r.k_dist || {}).map(([k, v]) => `${k}×${v}`).join(' · ') || '—')}</dd>
      <dt>top_k</dt><dd>${esc(r.system?.top_k_retrieval ?? '—')}（可检索指标 ${esc(r.system?.reachable_metrics ?? '—')} 项）</dd>
    </dl>`;
  renderRunMetrics();
}

function renderRunMetrics() {
  const r = S.run;
  if (!r) return;
  const all = r.metrics || [];
  const list = all.filter((m) => {
    if (S.runFilter === 'VALUE') return m.value !== null && m.value !== undefined;
    if (S.runFilter === 'NA') return m.value === null || m.value === undefined || m.light === 'na';
    if (S.runFilter === 'BAD') return m.light === 'red' || m.light === 'yellow';
    return true;
  });
  const parts = all.reduce((n, m) => n + (m.component_count || 0), 0);
  $('#runFilterHint').textContent = parts > all.length
    ? `${list.length} / ${all.length} 项编号 · 共 ${parts} 个计算项`
    : `${list.length} / ${all.length} 项`;

  const rows = list.map((m, i) => {
    const [kind, text] = LIGHT[m.light] || LIGHT.na;
    const note = m.na_reason || m.light_reason || m.note || '';
    const comps = m.components || [];
    const open = S.runOpen && S.runOpen[m.mid];
    const toggle = comps.length > 1
      ? `<button type="button" class="metric-toggle" data-mid="${esc(m.mid)}" aria-expanded="${open ? 'true' : 'false'}"
           title="展开 ${comps.length} 个计算项">${open ? '▾' : '▸'}</button>`
      : '';
    const source = m.value_source === 'native'
      ? '<span class="src-tag" title="值取自原生引擎，拆解来自扩展通道">原生</span>'
      : (m.value_source === 'extended' ? '<span class="src-tag">扩展</span>' : '');
    const head = `
      <tr class="${comps.length > 1 ? 'metric-parent' : ''}">
        <td class="mono nowrap">${toggle}${esc(m.mid)}</td>
        <td>${esc(m.name)}${source}${comps.length > 1 ? `<div class="muted small">${comps.length} 个计算项</div>` : ''}</td>
        <td class="num">${m.value === null || m.value === undefined ? '—' : fix(m.value)}${m.n ? `<div class="muted small">n=${m.n}</div>` : ''}</td>
        <td class="mono small">${m.ci && m.ci.low !== null && m.ci.low !== undefined ? `[${fix(m.ci.low)}, ${fix(m.ci.high)}] ${esc(m.ci.method || '')}` : '—'}</td>
        <td class="num small">${esc(m.direction || '')} ${m.target ?? '—'}</td>
        <td>${badge(text, kind)}</td>
        <td class="muted small">${esc(note)}</td>
      </tr>`;
    if (comps.length <= 1 || !open) return head;
    const subs = comps.map((c) => {
      const [ck, ctext] = LIGHT[c.light] || LIGHT.na;
      const cnote = c.na_reason || c.light_reason || c.note || '';
      return `
      <tr class="metric-sub">
        <td class="mono small muted">${esc(m.mid)}</td>
        <td class="small">↳ ${esc(c.name || c.semantic || '')}</td>
        <td class="num small">${c.value === null || c.value === undefined ? '—' : fix(c.value)}${c.n ? `<div class="muted small">n=${c.n}</div>` : ''}</td>
        <td class="mono small">${c.ci && c.ci.low !== null && c.ci.low !== undefined ? `[${fix(c.ci.low)}, ${fix(c.ci.high)}]` : '—'}</td>
        <td></td>
        <td>${badge(ctext, ck)}</td>
        <td class="muted small">${esc(cnote)}</td>
      </tr>`;
    }).join('');
    return head + subs;
  }).join('');

  $('#runMetrics').innerHTML = list.length
    ? `<div class="tbl-wrap"><table class="tbl">
        <thead><tr><th style="width:70px">指标</th><th style="width:20%">名称</th><th style="width:90px">值</th><th style="width:190px">95% CI</th><th style="width:90px">目标</th><th style="width:84px">灯</th><th>口径 / N/A 原因</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>`
    : '<div class="empty">当前筛选下没有指标。</div>';
}

/* ------------------------------------------------------------------ 知识库 */
async function loadKb() {
  const ov = await ensureOverview();
  if (!ov.kbs.length) {
    $('#kbCards').innerHTML = '<div class="empty">kb/ 下没有知识库。</div>';
    return;
  }
  if (!S.kbName) S.kbName = ov.kbs[0].name;
  fillKbSelect($('#kbSelect'));
  const kb = ov.kbs.find((k) => k.name === S.kbName) || ov.kbs[0];
  S.kbName = kb.name;
  $('#kbSelect').value = kb.name;
  $('#kbMeta').textContent = `${fmt(kb.n_docs)} 文档 · ${fmt(kb.n_chunks)} 块 · ${fmt(kb.n_qa)} 题`;

  $('#kbCards').innerHTML = `
    <div class="stat-row">
      <div class="stat"><div class="k">文档</div><div class="v">${fmt(kb.n_docs)}</div></div>
      <div class="stat"><div class="k">块</div><div class="v">${fmt(kb.n_chunks)}</div></div>
      <div class="stat"><div class="k">评测题</div><div class="v">${fmt(kb.n_qa)}</div></div>
      <div class="stat"><div class="k">向量</div><div class="v" style="font-size:14px">${kb.vectors_ready ? '已就绪' : '缺失'}</div></div>
      <div class="stat"><div class="k">维度</div><div class="v" style="font-size:14px">${esc(kb.embedding_dim ?? '—')}</div></div>
    </div>
    <dl class="kv" style="margin-top:14px">
      <dt>标题</dt><dd>${esc(kb.title || '—')}</dd>
      <dt>语言 / 来源</dt><dd>${esc(kb.lang || '—')} · ${esc(kb.origin || '—')}</dd>
      <dt>嵌入模型</dt><dd class="mono">${esc(kb.embed_model || '—')}</dd>
      <dt>切块</dt><dd>${esc(kb.chunk_size ?? '—')} 字 / overlap ${esc(kb.chunk_overlap ?? '—')}</dd>
      <dt>许可</dt><dd>${esc(kb.license || '—')}</dd>
      <dt>创建时间</dt><dd>${esc(dt(kb.created_at))}</dd>
    </dl>`;

  await Promise.all([loadChunks(), loadQa()]);
}

async function loadChunks() {
  const name = S.kbName;
  $('#chunkList').innerHTML = '<div class="loading">读取块…</div>';
  try {
    const data = await api(`/ui/api/kb/${encodeURIComponent(name)}/chunks?offset=${S.chunkOffset}&limit=${PAGE}`);
    const total = Number(data.total || 0);
    const rows = (data.chunks || []).map((c, i) => `
      <tr>
        <td class="num">${S.chunkOffset + i + 1}</td>
        <td class="mono">${esc(c.chunk_id)}<div class="muted small">${esc(c.doc_id || '')}</div></td>
        <td>${esc(c.title || '')}</td>
        <td class="wrap"><div class="clamp-3">${esc(c.text || '')}</div></td>
        <td class="num muted small">${esc(c.pos ?? '—')}</td>
      </tr>`).join('');
    $('#chunkList').innerHTML = rows
      ? `<div class="tbl-wrap"><table class="tbl">
          <thead><tr><th style="width:52px">#</th><th style="width:200px">chunk / doc</th><th style="width:16%">标题</th><th>正文</th><th style="width:64px">pos</th></tr></thead>
          <tbody>${rows}</tbody></table></div>`
      : '<div class="empty">这个库没有块。</div>';
    const start = total ? S.chunkOffset + 1 : 0;
    const end = Math.min(S.chunkOffset + PAGE, total);
    $('#chunkHint').textContent = `${start}–${end} / ${fmt(total)}`;
    renderPager('#chunkPager', S.chunkOffset, PAGE, total, 'chunk');
  } catch (err) {
    $('#chunkList').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

async function loadQa() {
  const name = S.kbName;
  $('#qaList').innerHTML = '<div class="loading">读取评测题…</div>';
  try {
    const data = await api(`/ui/api/kb/${encodeURIComponent(name)}/qa?offset=${S.qaOffset}&limit=${PAGE}`);
    const total = Number(data.total || 0);
    const rows = (data.qa || []).map((q) => `
      <tr>
        <td class="mono nowrap">${esc(q.qid)}</td>
        <td>${badge(q.type || '—', 'info', false)}${q.answerable === false ? ` ${badge('不可答', 'warn')}` : ''}</td>
        <td>${esc(q.question)}</td>
        <td class="wrap"><div class="clamp-2">${esc(q.reference_answer || '')}</div></td>
        <td class="mono small">${(q.gold_chunk_ids || []).map(esc).join('<br>') || '—'}</td>
      </tr>`).join('');
    $('#qaList').innerHTML = rows
      ? `<div class="tbl-wrap"><table class="tbl">
          <thead><tr><th style="width:78px">qid</th><th style="width:96px">类型</th><th style="width:26%">问题</th><th>参考答案</th><th style="width:180px">gold chunk</th></tr></thead>
          <tbody>${rows}</tbody></table></div>`
      : `<div class="empty">${esc(name)} 没有评测题（qa.jsonl 不存在或为空）。</div>`;
    const start = total ? S.qaOffset + 1 : 0;
    const end = Math.min(S.qaOffset + PAGE, total);
    $('#qaHint').textContent = `${start}–${end} / ${fmt(total)}`;
    renderPager('#qaPager', S.qaOffset, PAGE, total, 'qa');
  } catch (err) {
    $('#qaList').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

function renderPager(sel, offset, limit, total, kind) {
  const prev = Math.max(0, offset - limit);
  const next = Math.min(Math.max(0, total - 1), offset + limit);
  $(sel).innerHTML = `
    <button class="btn ghost sm" type="button" data-page="${kind}" data-offset="${prev}" ${offset <= 0 ? 'disabled' : ''}>上一页</button>
    <button class="btn ghost sm" type="button" data-page="${kind}" data-offset="${next}" ${offset + limit >= total ? 'disabled' : ''}>下一页</button>`;
}

/* ------------------------------------------------------------------ 智能体数据 */
const agentApi = (path) => api(`/agent/v1/${path}`);
const agentQs = (params) => new URLSearchParams(
  Object.entries(params).filter(([, v]) => v !== '' && v !== null && v !== undefined)
).toString();

const short = (v, n = 120) => {
  if (v === null || v === undefined || v === '') return '—';
  const text = typeof v === 'string' ? v : JSON.stringify(v);
  return text.length > n ? text.slice(0, n) + '…' : text;
};

const signed = (v, d = 4) => (v === null || v === undefined || Number.isNaN(Number(v)))
  ? '—' : `${Number(v) > 0 ? '+' : ''}${Number(v).toFixed(d)}`;

async function ensureAgentKb(selectId) {
  await ensureOverview();
  fillKbSelect($(selectId));
  return $(selectId).value || S.kbName;
}

/* ---------------------------------------------------------- 快照趋势 */
function renderSnapshots(rows) {
  if (!rows.length) {
    $('#snapList').innerHTML = '<div class="empty-hint">当前知识库没有快照。先在「指标 RUN」页跑一轮，或执行 snapshot export。</div>';
    return;
  }
  $('#snapList').innerHTML = `
    <table class="tbl">
      <thead><tr><th>快照</th><th>指标</th><th>值</th><th>95% 区间</th><th>灯位</th><th>来源</th><th>运行时间</th></tr></thead>
      <tbody>${rows.map((r) => `
        <tr>
          <td class="mono small">${esc(r.snapshot_id)}<div class="muted small">${esc(r.run_id)}</div></td>
          <td>${esc(r.metric_name || r.metric_id)}<div class="muted small mono">${esc(r.metric_id)}</div></td>
          <td class="num">${fix(r.point, 4)}${r.na_reason ? `<div class="muted small">${esc(r.na_reason)}</div>` : ''}</td>
          <td class="mono small">${r.ci_lower === null || r.ci_lower === undefined ? '—' : `[${fix(r.ci_lower, 4)}, ${fix(r.ci_upper, 4)}]`}</td>
          <td>${badge((LIGHT[r.light] || LIGHT.na)[1], (LIGHT[r.light] || LIGHT.na)[0])}</td>
          <td class="small">${esc(r.source)}<div class="muted small">n=${esc(r.sample_size ?? '—')}</div></td>
          <td class="muted small">${dt(r.run_at)}</td>
        </tr>`).join('')}</tbody>
    </table>`;
}

/** 折线图（纯 SVG，无外部库）。series: [{label, points:[{x,y,run_id}]}] */
function renderLineChart(container, series, opts = {}) {
  const W = 720, H = 260, padL = 48, padR = 16, padT = 18, padB = 52;
  const all = series.flatMap((s) => s.points || []);
  if (!all.length) {
    container.innerHTML = '<div class="empty-hint">没有可画的时序点。</div>';
    return;
  }
  const xs = all.map((p) => Number(p.x));
  const ys = all.map((p) => Number(p.y)).filter((v) => Number.isFinite(v));
  const xMin = Math.min(...xs), xMax = Math.max(...xs);
  const yMin = opts.yMin !== undefined ? opts.yMin : Math.min(0, ...ys);
  const yMax = opts.yMax !== undefined ? opts.yMax : Math.max(1, ...ys);
  const xSpan = xMax - xMin || 1, ySpan = yMax - yMin || 1;
  const xAt = (x) => padL + ((x - xMin) / xSpan) * (W - padL - padR);
  const yAt = (y) => padT + (1 - (y - yMin) / ySpan) * (H - padT - padB);
  const colors = ['#165DFF', '#dc2626', '#16a34a', '#d97706', '#7c3aed', '#0e7490'];

  const yTicks = [0, 0.25, 0.5, 0.75, 1].filter((v) => v >= yMin - 1e-9 && v <= yMax + 1e-9);
  const grid = yTicks.map((v) => `
    <line x1="${padL}" y1="${yAt(v)}" x2="${W - padR}" y2="${yAt(v)}" stroke="#E4E7EC" stroke-width="1"/>
    <text x="${padL - 8}" y="${yAt(v) + 4}" text-anchor="end" fill="#667085" font-size="11">${v.toFixed(2)}</text>`).join('');

  const lines = series.map((s, i) => {
    const pts = (s.points || []).filter((p) => Number.isFinite(Number(p.y)));
    if (!pts.length) return '';
    const color = s.color || colors[i % colors.length];
    const path = pts.map((p, j) => `${j ? 'L' : 'M'}${xAt(Number(p.x)).toFixed(1)},${yAt(Number(p.y)).toFixed(1)}`).join(' ');
    const dots = pts.map((p) => `
      <circle cx="${xAt(Number(p.x)).toFixed(1)}" cy="${yAt(Number(p.y)).toFixed(1)}" r="4.5" fill="${color}" stroke="#fff" stroke-width="1.5">
        <title>${esc(s.label)} · ${esc(p.run_id || '')} · ${fix(p.y, 4)} · ${esc(dt(p.at).slice(5, 16))}</title>
      </circle>`).join('');
    return `<path d="${path}" fill="none" stroke="${color}" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>${dots}`;
  }).join('');

  // x 轴标签：每个时序点打一个（通常 3～6 个 RUN）
  const xLabels = [];
  const seen = new Set();
  all.forEach((p) => {
    const key = String(p.x);
    if (seen.has(key)) return;
    seen.add(key);
    xLabels.push(`<text x="${xAt(Number(p.x)).toFixed(1)}" y="${H - 28}" text-anchor="middle" fill="#667085" font-size="10">${esc((p.run_id || dt(p.at)).slice(0, 14))}</text>
      <text x="${xAt(Number(p.x)).toFixed(1)}" y="${H - 12}" text-anchor="middle" fill="#98A2B3" font-size="10">${esc(dt(p.at).slice(5, 16))}</text>`);
  });

  const legend = series.map((s, i) => {
    const color = s.color || colors[i % colors.length];
    return `<span class="chart-legend-item"><i style="background:${color}"></i>${esc(s.label)}</span>`;
  }).join('');

  container.innerHTML = `
    <div class="chart-wrap">
      <div class="chart-legend">${legend}</div>
      <svg class="line-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="指标趋势折线图">
        ${grid}
        <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${H - padB}" stroke="#D0D5DD" stroke-width="1"/>
        <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="#D0D5DD" stroke-width="1"/>
        ${lines}
        ${xLabels.join('')}
      </svg>
    </div>`;
}

function seriesFromSnapshots(items, metricId) {
  return (items || [])
    .filter((r) => r.metric_id === metricId && r.point !== null && r.point !== undefined)
    .slice()
    .sort((a, b) => String(a.run_at || '').localeCompare(String(b.run_at || '')))
    .map((r) => ({ x: Date.parse(r.run_at) || 0, y: Number(r.point), run_id: r.run_id, at: r.run_at }));
}

/** 多指标对比：默认画检索主指标，展示「好 → 坏 → 恢复」全过程。 */
function renderCompareChart(items) {
  const box = $('#snapCompare');
  if (!box) return;
  const preferred = ['M1-01', 'M1-02', 'M1-05', 'M1-04', 'M1-17'];
  const byMetric = {};
  (items || []).forEach((r) => {
    if (r.point === null || r.point === undefined) return;
    if (!preferred.includes(r.metric_id)) return;
    (byMetric[r.metric_id] = byMetric[r.metric_id] || []).push(r);
  });
  const series = preferred.filter((m) => byMetric[m]).map((m) => ({
    label: `${m} ${byMetric[m][0]?.metric_name || ''}`.trim(),
    points: byMetric[m]
      .slice()
      .sort((a, b) => String(a.run_at || '').localeCompare(String(b.run_at || '')))
      .map((r) => ({ x: Date.parse(r.run_at) || 0, y: Number(r.point), run_id: r.run_id, at: r.run_at })),
  }));
  if (!series.length) {
    box.innerHTML = '<div class="empty-hint">快照里还没有检索主指标（M1-01/02/04/05/17）的时序。</div>';
    return;
  }
  renderLineChart(box, series, { yMin: 0, yMax: 1 });
}

async function loadSnapTrend() {
  const box = $('#snapTrend');
  const kb = $('#snapKb').value || S.kbName;
  const metricId = $('#snapMetric').value;
  if (!metricId) {
    box.innerHTML = '<div class="empty">选择一个指标后显示趋势。<br><span class="muted small">趋势包含折线图、最新值、相对上一步的 Δ、连续变差次数与灯位序列。</span></div>';
    return;
  }
  box.innerHTML = '<div class="loading">读取趋势…</div>';
  try {
    const d = await agentApi(`snapshots/trend?${agentQs({ kb, metric_id: metricId })}`);
    if (!d.available) {
      box.innerHTML = `<div class="empty-hint">${esc(d.reason || '没有可用快照')}</div>`;
      return;
    }
    const lights = (d.lights || []).map((x) =>
      badge(`${dt(x.run_at).slice(0, 16)} ${(LIGHT[x.light] || LIGHT.na)[1]}`,
            (LIGHT[x.light] || LIGHT.na)[0], false)).join(' ');
    // latest / previous 是完整快照对象，取 point；直接 fix(obj) 会显示 "—"。
    const latestPoint = d.latest?.point ?? d.latest?.value;
    const previousPoint = d.previous?.point ?? d.previous?.value;
    box.innerHTML = `
      <div class="agent-kpi">
        ${kpi('指标', esc(metricId), esc(d.metric_name || ''), 'gray')}
        ${kpi('最新值', fix(latestPoint, 4), `目标 ${esc(d.direction || '')} ${esc(d.target ?? '—')}`, 'green')}
        ${kpi('相对上一步', signed(d.delta), `上一步 ${fix(previousPoint, 4)} · ${esc(d.last_step || '—')} · ${esc(d.worse_direction || 'down')} 为变差`, 'gray')}
        ${kpi('连续变差', fmt(d.consecutive_declines), `共 ${(d.lights || []).length} 个快照`,
              Number(d.consecutive_declines) > 0 ? 'red' : 'green')}
      </div>
      <div class="chart-host" id="snapTrendChart"></div>
      <div class="agent-tags">${lights || '<span class="muted small">无灯位序列</span>'}</div>`;
    const pts = (d.series && d.series.length)
      ? d.series
      : seriesFromSnapshots(S.snapItems, metricId);
    renderLineChart($('#snapTrendChart'), [{
      label: `${metricId} ${d.metric_name || ''}`.trim(),
      points: pts.map((q) => ({ x: Date.parse(q.run_at) || 0, y: Number(q.point), run_id: q.run_id, at: q.run_at })),
    }], { yMin: 0, yMax: 1 });
  } catch (err) {
    box.innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

async function loadSnapshots() {
  const kb = await ensureAgentKb('#snapKb');
  const meta = $('#snapMeta');
  meta.textContent = '读取中…';
  try {
    const data = await agentApi(`snapshots?${agentQs({
      kb, metric_id: $('#snapMetric').value, since: $('#snapSince').value.trim(), limit: 200,
    })}`);
    const metrics = data.metrics || [];
    const select = $('#snapMetric');
    fillSelect(select, [{ value: '', label: '全部' }].concat(
      metrics.map((m) => ({ value: m, label: m }))), select.value);
    // 默认选中第一个指标：否则「快照趋势」页第一次打开只看到一句提示，
    // 明明有 46 条真实快照却看不到趋势。
    if (!select.value && metrics.length) select.value = metrics[0];
    $('#snapCount').textContent = `${(data.items || []).length} 条快照`;
    meta.textContent = `${kb} · ${data.path || ''}${data.reason ? ' · ' + data.reason : ''}`;
    S.snapItems = data.items || [];
    renderSnapshots(S.snapItems);
    renderCompareChart(S.snapItems);
    await loadSnapTrend();
  } catch (err) {
    meta.textContent = '';
    $('#snapList').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

/* ---------------------------------------------------------- 根因证据 */
function opSummary(rows) {
  const counts = {};
  (rows || []).forEach((r) => { const op = r.op || '—'; counts[op] = (counts[op] || 0) + 1; });
  return Object.entries(counts).sort((a, b) => b[1] - a[1])
    .map(([op, n]) => badge(`${op} ×${n}`, 'info', false)).join(' ');
}

function evidenceGroup(title, rows, renderRow, hint) {
  const list = rows || [];
  const body = list.length
    ? list.slice(0, 8).map(renderRow).join('') +
      (list.length > 8 ? `<div class="muted small">仅展示前 8 条，共 ${list.length} 条</div>` : '')
    : '<div class="muted small">窗口内没有这一类证据</div>';
  return `<details class="evidence-group" ${list.length && list.length <= 8 ? 'open' : ''}>
    <summary>${esc(title)} <span class="muted">(${list.length})</span>${hint ? ` · <span class="muted small">${hint}</span>` : ''}</summary>
    <div class="evidence-body">${body}</div>
  </details>`;
}

function renderEvidence(d) {
  $('#evidenceId').textContent = `${d.report_id || '—'} · ${dt(d.created_at)} · window ${short(d.window)}`;
  const c = d.counts || {};
  $('#evidenceHead').innerHTML = `
    <div class="agent-kpi">
      ${kpi('变更事件', fmt(c.changelog_events), '窗口内全部 op', 'gray')}
      ${kpi('指标变化', fmt(c.metric_changes), 'MCH 记录', 'gray')}
      ${kpi('变红指标', fmt(c.turned_red), '灯位转红', c.turned_red ? 'red' : 'green')}
      ${kpi('变差指标', fmt(c.worse_metrics), `共 ${fmt(c.changed_metrics)} 项变化`, 'gray')}
      ${kpi('RUN', fmt(c.runs), '评测运行', 'gray')}
    </div>
    <div class="agent-tags">${(d.changed || []).map((x) => badge(
      `${esc(x.metric_id || x.mid || '指标')} ${signed(x.delta)}`, 'warn', false)).join(' ')
      || '<span class="muted small">窗口内没有变差指标</span>'}</div>
    ${(d.notes || []).length ? `<ul class="agent-notes">${d.notes.map((n) => `<li>${esc(n)}</li>`).join('')}</ul>` : ''}`;

  const e = d.evidence || {};
  $('#evidenceGroups').innerHTML = [
    evidenceGroup('变更事件', e.changelog, (x) => `
      <div class="agent-row"><span class="mono">${esc(x.event_id)}</span>
        ${badge(esc(x.op), 'info', false)} <span class="muted small">${dt(x.at)}</span>
        <div class="muted small">${esc(short(x.detail, 200))}</div></div>`, opSummary(e.changelog)),
    evidenceGroup('指标变化', e.metric_changes, (x) => `
      <div class="agent-row"><span class="mono">${esc(x.event_id)}</span>
        <span class="muted small">${dt(x.at)}</span>
        <div class="agent-tags">${Object.entries(x.delta || {}).map(([m, v]) =>
          badge(`${esc(m)} ${signed(v)}`, Number(v) > 0 ? 'ok' : 'warn', false)).join(' ')}</div>
        <div class="muted small">写入 ${esc(x.n_writes ?? '—')} 条 · ${esc(short(x.benchmark?.name))}</div></div>`),
    evidenceGroup('RUN', e.runs, (x) => `
      <div class="agent-row"><span class="mono">${esc(x.run_id)}</span>
        ${badge(`${x.computed ?? '—'} 出值 / ${x.na ?? '—'} N/A`, 'info', false)}
        <span class="muted small">${dt(x.created_at)} · ${fmt(x.n)} 题</span></div>`),
    evidenceGroup('探针错误', e.probe_errors?.codes
      ? Object.entries(e.probe_errors.codes).map(([code, n]) => ({ code, n })) : [],
      (x) => `<div class="agent-row">${badge(esc(x.code), 'warn', false)} × ${esc(x.n)}</div>`,
      `共 ${e.probe_errors?.files ?? 0} 份探针报告`),
  ].join('');
}

async function loadEvidence() {
  const kb = await ensureAgentKb('#evidenceKb');
  $('#evidenceHead').innerHTML = '<div class="loading">读取证据…</div>';
  try {
    const qs = agentQs({
      kb, since: $('#evidenceSince').value.trim(), until: $('#evidenceUntil').value.trim(),
      metric_ids: $('#evidenceMetrics').value.trim(),
    });
    renderEvidence(await agentApi(`evidence?${qs}`));
  } catch (err) {
    $('#evidenceHead').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

/* ---------------------------------------------------------- 提案与案例 */
function proposalTemplate(kb) {
  return {
    kb,
    trigger: {
      rule: 'data_incident',
      metrics: ['B:pub-zh-wiki-v1.ndcg@10'],
      window: { from: '2026-11-30T16:31:34Z', to: '2026-11-30T16:32:16Z' },
      evidence_refs: ['MCH-20261201-0001'],
      summary: '填写触发原因（必须引用真实 MCH / RUN / CHG）',
    },
    root_cause: { category: 'data', detail: '填写根因', evidence_refs: ['MCH-20261201-0001'] },
    confidence: 'low', risk: 'low',
    change: {
      target: '填写要改的配置或文件', summary: '填写变更内容', rollback_plan: '填写回滚办法',
      expected_outcome: { metric_id: 'B:pub-zh-wiki-v1.ndcg@10', target: 0.972, direction: '>=' },
    },
  };
}

function caseTemplate(kb, proposalId) {
  const out = proposalTemplate(kb);
  return {
    kb, proposal_id: proposalId || undefined,
    trigger: out.trigger, root_cause: out.root_cause, confidence: 'low',
    evidence: { ref: 'MCH-20261201-0001', delta: {} }, outcome: 'pending',
  };
}

function renderProposals(rows) {
  if (!rows.length) {
    $('#proposalList').innerHTML = '<div class="empty-hint">没有匹配的提案。</div>';
    return;
  }
  $('#proposalList').innerHTML = rows.map((p) => {
    const status = p.status || '—';
    const tone = { pending: 'warn', approved: 'ok', verified: 'ok', rejected: 'na',
                   falsified: 'bad', rolled_back: 'na' }[status] || 'na';
    const actions = [];
    if (status === 'pending') actions.push('approve', 'reject');
    if (status === 'approved') actions.push('verify', 'rollback');
    if (status === 'verified' || status === 'falsified') actions.push('rollback');
    return `<div class="agent-card">
      <div class="agent-card-head"><span class="mono">${esc(p.proposal_id)}</span>
        ${badge(status, tone)} <span class="muted small">${esc(p.kb)} · ${dt(p.created_at)}</span></div>
      <div class="agent-card-body">
        <div><b>触发</b> ${esc(p.trigger?.rule || '—')} · ${esc(short(p.trigger?.summary, 180))}</div>
        <div><b>指标</b> <span class="mono">${esc((p.trigger?.metrics || []).join(', ') || '—')}</span>
          <span class="muted small">证据 ${esc((p.trigger?.evidence_refs || []).join(', ') || '—')}</span></div>
        <div><b>根因</b> ${esc(p.root_cause?.category || '—')} · ${esc(short(p.root_cause?.detail, 220))}</div>
        <div><b>变更</b> ${esc(short(p.change?.summary, 220))}
          <span class="muted small">目标 ${esc(p.change?.expected_outcome?.metric_id || '—')} ${esc(p.change?.expected_outcome?.direction || '')} ${esc(p.change?.expected_outcome?.target ?? '—')}</span></div>
        <div class="muted small">审批 ${esc(p.approved_by || '—')} · 生效 ${esc(p.applied_change_id || '—')}</div>
      </div>
      <div class="agent-actions">${actions.map((a) =>
        `<button class="btn ghost sm" type="button" data-prop-action="${a}" data-prop-id="${esc(p.proposal_id)}">${esc(a)}</button>`).join('')
        || '<span class="muted small">终态，无可用操作</span>'}</div>
    </div>`;
  }).join('');
}

function renderCases(rows) {
  if (!rows.length) {
    $('#caseList').innerHTML = '<div class="empty-hint">没有命中的归因案例。</div>';
    return;
  }
  $('#caseList').innerHTML = rows.map((c) => {
    const outcome = c.outcome || '—';
    const tone = { verified: 'ok', approved: 'ok', rejected: 'na', falsified: 'bad',
                   rolled_back: 'na' }[outcome] || 'warn';
    return `<div class="agent-card">
      <div class="agent-card-head"><span class="mono">${esc(c.case_id)}</span>
        ${badge(outcome, tone)} <span class="muted small">${esc(c.kb)} · ${dt(c.created_at)}</span></div>
      <div class="agent-card-body">
        <div><b>触发</b> ${esc(c.trigger?.rule || '—')} · ${esc(short(c.trigger?.summary, 180))}</div>
        <div><b>根因</b> ${esc(c.root_cause?.category || '—')} · ${esc(short(c.root_cause?.detail, 220))}</div>
        <div><b>证据</b> <span class="mono">${esc(short(c.evidence, 240))}</span></div>
        <div class="muted small">提案 ${esc(c.proposal_id || '—')} · 效果 ${esc(short(c.verified_effect, 160))}</div>
      </div>
    </div>`;
  }).join('');
}

async function loadEvolve() {
  const kb = await ensureAgentKb('#evolveKb');
  $('#proposalList').innerHTML = '<div class="loading">读取提案…</div>';
  $('#caseList').innerHTML = '<div class="loading">读取案例…</div>';
  try {
    const [p, c] = await Promise.all([
      agentApi(`proposals?${agentQs({ kb, status: $('#propStatus').value, limit: 100 })}`),
      agentApi(`cases?${agentQs({ kb, q: $('#caseQ').value.trim(), limit: 50 })}`),
    ]);
    const stats = p.stats || {};
    // 这里写的是 textContent，不能再 esc 一遍，否则用户看到 &quot; 之类的转义串。
    $('#propStats').textContent = `共 ${(p.items || []).length} 条 · ${short(stats, 200)}`;
    $('#caseStats').textContent = `共 ${(c.items || []).length} 条 · ${short(c.stats, 200)}`;
    renderProposals(p.items || []);
    renderCases(c.items || []);
    const firstId = (p.items || [])[0]?.proposal_id;
    if (!$('#proposalDraft').value) $('#proposalDraft').value = JSON.stringify(proposalTemplate(kb), null, 2);
    if (!$('#caseDraft').value) $('#caseDraft').value = JSON.stringify(caseTemplate(kb, firstId), null, 2);
  } catch (err) {
    $('#proposalList').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
    $('#caseList').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

async function proposalAction(id, action) {
  if (action !== 'verify' && !confirm(`${action} ${id}？这会写入提案状态。`)) return;
  try {
    if (action === 'verify') {
      await api(`/agent/v1/proposals/${encodeURIComponent(id)}/verify`, { method: 'POST' });
    } else {
      await postJson(`/agent/v1/proposals/${encodeURIComponent(id)}/${action}`,
                     { by: 'console', note: '在控制台执行' });
    }
    toast(`${action} 已完成`);
    await loadEvolve();
  } catch (err) {
    toast(err.message);
  }
}

/* ---------------------------------------------------------- 指标算法 */
function algoSource(fn) {
  if (!fn) return '';
  const head = `
    <div class="agent-row">
      <span class="mono">${esc(fn.entrypoint)}</span>
      ${fn.lines ? `<span class="muted small">${fn.lines} 行</span>` : ''}
      ${fn.error ? badge('映射与代码脱节', 'bad', false) : ''}
    </div>
    <div class="algo-summary">${esc(fn.summary || '')}</div>`;
  const src = fn.source
    ? `<details class="algo-src"><summary>查看源码（${fn.lines} 行）</summary><pre class="json small-json">${esc(fn.source)}</pre></details>`
    : '';
  return head + src;
}

function renderAlgorithms(d) {
  const filter = ($('#algoFilter').value || '').trim().toLowerCase();
  const match = (text) => !filter || String(text || '').toLowerCase().includes(filter);

  const bench = d.bench || {};
  const benchFns = (bench.functions || []).filter((f) => match(f.name) || match(f.summary));
  $('#algoBench').innerHTML = benchFns.length ? benchFns.map((f) => `
    <details class="evidence-group" ${benchFns.length <= 5 ? 'open' : ''}>
      <summary><span class="mono">${esc(f.name)}</span>
        <span class="muted small">${esc(f.module)} · ${f.lines} 行</span></summary>
      <div class="evidence-body">
        <div class="algo-summary">${esc(f.summary || '')}</div>
        <pre class="json small-json">${esc(f.source)}</pre>
      </div>
    </details>`).join('')
    : '<div class="empty-hint">没有匹配的 bench 函数。</div>';

  const rows = (d.metrics || []).filter((m) =>
    match(m.mid) || match(m.name) || (m.components || []).some((c) => match(c.entrypoint) || match(c.summary)));
  $('#algoCount').textContent = `${rows.length} / ${(d.metrics || []).length} 个编号`
    + (d.latest_run?.run_id ? ` · 关联最新 RUN ${d.latest_run.run_id}` : '');

  $('#algoList').innerHTML = rows.length ? rows.map((m) => {
    const latest = m.latest || {};
    const comps = (m.components || []).map((c) => {
      const names = [c.semantic].concat(c.semantics || []);
      return `<div class="agent-card" style="margin:8px 0">
        <div class="agent-card-head"><span class="mono small">${esc(names.join(' / '))}</span>
          <span class="muted small">${esc(c.module || '')} · ${esc(c.function || '')}</span></div>
        ${algoSource(c)}
      </div>`;
    }).join('');
    return `<details class="evidence-group">
      <summary><span class="mono">${esc(m.mid)}</span> ${esc(m.name)}
        ${latest.value !== undefined && latest.value !== null
          ? badge(`上次 ${fix(latest.value, 4)} · n=${latest.n ?? '—'}`, 'info', false) : ''}
        <span class="muted small">${(m.probes || []).join('/')}</span></summary>
      <div class="evidence-body">${comps || '<div class="muted small">无计算入口</div>'}</div>
    </details>`;
  }).join('') : '<div class="empty-hint">没有匹配的指标。</div>';
}

async function loadAlgorithms() {
  $('#algoList').innerHTML = '<div class="loading">读取算法…</div>';
  try {
    renderAlgorithms(await api('/ui/api/algorithms'));
  } catch (err) {
    $('#algoList').innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
  }
}

/* ------------------------------------------------------------------ 事件绑定 */
function bindEvents() {
  $('#refreshBtn').addEventListener('click', () => {
    S.overview = null;
    S.capability = null;
    S.conformance = [];
    S.report = null;
    S.reportFile = '';
    S.runs = [];
    S.run = null;
    S.runFile = '';
    S.changelogPage = 1;
    S.changelogTotal = 0;
    checkHealth();
    route();
    toast('已刷新');
  });

  $('#searchForm').addEventListener('submit', (e) => {
    e.preventDefault();
    runSearch('answer');
  });
  $('#searchOnlyBtn').addEventListener('click', () => runSearch('search'));

  $('#reloadCapability').addEventListener('click', () => loadProbe(true).catch((err) => toast(err.message)));

  $$('#probeTabs button').forEach((btn) => {
    btn.addEventListener('click', () => {
      S.probe = btn.dataset.probe;
      $$('#probeTabs button').forEach((b) => b.classList.toggle('active', b === btn));
      $$('.probe-form').forEach((f) => { f.hidden = f.dataset.probe !== S.probe; });
    });
  });
  $$('[data-run]').forEach((btn) => btn.addEventListener('click', () => runProbe(btn.dataset.run)));
  $('#probeResult').addEventListener('click', (e) => {
    const rollback = e.target.closest('[data-rollback]');
    if (rollback) doRollback(rollback.dataset.rollback);
    const pageBtn = e.target.closest('[data-audit-page]');
    if (pageBtn) {
      $('#paPage').value = pageBtn.dataset.auditPage;
      runProbe('audit');
    }
  });

  $('#reportSelect').addEventListener('change', (e) => {
    fetchReport(e.target.value).catch((err) => toast(err.message));
  });
  $('#reportFilters').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-filter]');
    if (!btn) return;
    S.reportFilter = btn.dataset.filter;
    $$('#reportFilters button').forEach((b) => b.classList.toggle('active', b === btn));
    renderReportCases();
  });
  $('#reportTargets').addEventListener('click', (e) => {
    const card = e.target.closest('[data-target]');
    if (!card) return;
    S.reportTarget = Number(card.dataset.target);
    $$('#reportTargets .target').forEach((c, i) => c.classList.toggle('active', i === S.reportTarget));
    renderReportCases();
  });
  $('#reportCases').addEventListener('click', (e) => {
    const row = e.target.closest('tr.case');
    if (!row) return;
    const next = row.nextElementSibling;
    if (next && next.classList.contains('evidence-row')) {
      next.hidden = !next.hidden;
      row.classList.toggle('open', !next.hidden);
    }
  });

  $('#runSelect').addEventListener('change', (e) => {
    fetchRun(e.target.value).catch((err) => toast(err.message));
  });
  $('#runFilters').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-filter]');
    if (!btn) return;
    S.runFilter = btn.dataset.filter;
    $$('#runFilters button').forEach((b) => b.classList.toggle('active', b === btn));
    renderRunMetrics();
  });

  // 指标行展开/收起：一个编号下可能有 8 个计算项（M1-06），默认折叠。
  $('#runMetrics').addEventListener('click', (e) => {
    const toggle = e.target.closest('.metric-toggle');
    if (toggle) {
      const mid = toggle.dataset.mid;
      S.runOpen[mid] = !S.runOpen[mid];
      renderRunMetrics();
      return;
    }
    const row = e.target.closest('tr.metric-parent');
    if (!row) return;
    const mid = row.querySelector('.metric-toggle')?.dataset.mid;
    if (!mid) return;
    S.runOpen[mid] = !S.runOpen[mid];
    renderRunMetrics();
  });

  $('#changelogKb').addEventListener('change', () => fetchChangelog(1));
  $('#changelogOp').addEventListener('change', () => fetchChangelog(1));
  $('#changelogSize').addEventListener('change', () => fetchChangelog(1));
  $('#changelogReload').addEventListener('click', () => fetchChangelog(S.changelogPage || 1));
  $('#changelogSince').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') fetchChangelog(1);
  });
  $('#metricsKb').addEventListener('change', () => fetchMetrics());
  $('#metricsLimit').addEventListener('change', () => fetchMetrics());
  $('#metricsReload').addEventListener('click', () => fetchMetrics());
  $('#metricsSince').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') fetchMetrics();
  });
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-cl-page]');
    if (btn) fetchChangelog(Number(btn.dataset.clPage) || 1);

    // 点同一个视图的链接不会触发 hashchange（hash 没变），这里补一次路由，
    // 保证"再点一次当前页 = 重新加载当前视图"，而不是看上去没反应。
    const link = e.target.closest('a[href^="#"]');
    if (!link) return;
    const target = link.getAttribute('href').replace(/^#\/?/, '');
    if (target && VIEW_META[target] && target === currentView()) route();
  });

  $('#kbSelect').addEventListener('change', (e) => {
    S.kbName = e.target.value;
    S.chunkOffset = 0;
    S.qaOffset = 0;
    loadKb().catch((err) => toast(err.message));
  });
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-page]');
    if (!btn) return;
    const kind = btn.dataset.page;
    const offset = Number(btn.dataset.offset) || 0;
    if (kind === 'chunk') { S.chunkOffset = offset; loadChunks(); }
    if (kind === 'qa') { S.qaOffset = offset; loadQa(); }
  });

  // ---- 智能体：快照趋势
  $('#snapKb').addEventListener('change', () => loadSnapshots().catch((err) => toast(err.message)));
  $('#snapMetric').addEventListener('change', () => loadSnapTrend().catch((err) => toast(err.message)));
  $('#snapSince').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') loadSnapshots().catch((err) => toast(err.message));
  });
  $('#snapReload').addEventListener('click', () => loadSnapshots().catch((err) => toast(err.message)));

  // ---- 智能体：根因证据
  ['#evidenceKb', '#evidenceSince', '#evidenceUntil', '#evidenceMetrics'].forEach((sel) => {
    $(sel).addEventListener('change', () => loadEvidence().catch((err) => toast(err.message)));
    $(sel).addEventListener('keydown', (e) => {
      if (e.key === 'Enter') loadEvidence().catch((err) => toast(err.message));
    });
  });
  $('#evidenceReload').addEventListener('click', () => loadEvidence().catch((err) => toast(err.message)));

  // ---- 智能体：指标算法
  $('#algoReload').addEventListener('click', () => loadAlgorithms().catch((err) => toast(err.message)));
  $('#algoFilter').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') loadAlgorithms().catch((err) => toast(err.message));
  });
  $('#algoFilter').addEventListener('input', (() => {
    let timer = null;
    return (e) => {
      clearTimeout(timer);
      timer = setTimeout(() => loadAlgorithms().catch((err) => toast(err.message)), 250);
    };
  })());

  // ---- 智能体：提案与案例
  $('#evolveKb').addEventListener('change', () => loadEvolve().catch((err) => toast(err.message)));
  $('#propStatus').addEventListener('change', () => loadEvolve().catch((err) => toast(err.message)));
  $('#caseQ').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') loadEvolve().catch((err) => toast(err.message));
  });
  $('#evolveReload').addEventListener('click', () => loadEvolve().catch((err) => toast(err.message)));
  $('#proposalList').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-prop-action]');
    if (btn) proposalAction(btn.dataset.propId, btn.dataset.propAction);
  });
  $('#proposalCreate').addEventListener('click', async () => {
    const btn = $('#proposalCreate');
    setBusy(btn, true, '提交中…');
    try {
      const payload = JSON.parse($('#proposalDraft').value);
      const kb = $('#evolveKb').value || S.kbName;
      const res = await api(`/agent/v1/proposals?${agentQs({ kb })}`, {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify(payload),
      });
      toast(`提案已创建：${res.proposal_id}`);
      await loadEvolve();
    } catch (err) {
      toast(err.message);
    } finally {
      setBusy(btn, false);
    }
  });
  $('#caseCreate').addEventListener('click', async () => {
    const btn = $('#caseCreate');
    setBusy(btn, true, '登记中…');
    try {
      const payload = JSON.parse($('#caseDraft').value);
      const kb = $('#evolveKb').value || S.kbName;
      const res = await api(`/agent/v1/cases?${agentQs({ kb })}`, {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify(payload),
      });
      toast(`案例已登记：${res.case_id}`);
      await loadEvolve();
    } catch (err) {
      toast(err.message);
    } finally {
      setBusy(btn, false);
    }
  });
}

/* ------------------------------------------------------------------ 启动 */
window.addEventListener('hashchange', () => {
  // 侧边栏/卡片链接只改 hash；不监听这里的话，必须手动刷新浏览器才会切视图
  route();
});

document.addEventListener('DOMContentLoaded', () => {
  bindEvents();
  renderErrorCodes();
  checkHealth();
  route();
});
