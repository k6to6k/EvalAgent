'use strict';

/* ============================================================================
 * OpenKB 评测控制台
 *
 * 只做三件事：
 *   1. 把适配器/能力清单/指标三态讲清楚（谁能测、为什么测不了）
 *   2. 让人能亲手发一次探针，看清发出去的请求与归一化结果
 *   3. 把已有的 RUN 与一致性归档按需展开
 *
 * 所有数据来自 /ui/api/*，没有前端自造字段；接口没有的东西不画。
 * ========================================================================== */

const $ = (sel, root = document) => root.querySelector(sel);

const VIEWS = {
  overview: { title: '总览', sub: '被测系统、题库与最近一次评测' },
  adapters: { title: '适配器', sub: '每个接入一个配置：模式、探针面、字段能力' },
  metrics: { title: '指标矩阵', sub: '26 项指标对当前适配器的三态判定' },
  runs: { title: '评测记录', sub: '每次 RUN 的数值、置信区间与 N/A 原因' },
  datasets: { title: '题库', sub: '题集清单与逐题用例' },
  conformance: { title: '一致性', sub: '探针契约符合性套件的结果归档' },
};

const S = {
  view: 'overview',
  adapters: [],
  latestRun: null,
  capability: {},      // slug -> capability 响应
  call: { slug: '', probe: '', k: 5 },
};

/* ------------------------------------------------------------------ 工具 */
const esc = (v) => String(v == null ? '' : v)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;');

const fmt = (v, digits = 3) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v);
  return n.toFixed(digits);
};

const pct = (v) => (v === null || v === undefined || Number.isNaN(Number(v)))
  ? '—' : `${(Number(v) * 100).toFixed(1)}%`;

const shortTime = (iso) => String(iso || '').replace('T', ' ').slice(0, 19);

async function api(path) {
  const res = await fetch(`/ui/api${path}`, { headers: { accept: 'application/json' } });
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const body = await res.json();
      detail = body.detail || detail;
    } catch (e) { /* 非 JSON 错误体，保留状态码 */ }
    throw new Error(detail);
  }
  return res.json();
}

function toast(text, ms = 2400) {
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = text;
  document.body.appendChild(el);
  requestAnimationFrame(() => el.classList.add('show'));
  setTimeout(() => el.classList.remove('show'), ms);
  setTimeout(() => el.remove(), ms + 240);
}

/* ------------------------------------------------------------------ 标签 */
const MODE_TEXT = {
  blackbox: '黑盒', greybox: '灰盒', whitebox: '白盒',
};

const LIGHT = {
  green: ['ok', '绿'], yellow: ['warn', '黄'], red: ['bad', '红'],
  observe: ['blue', '观察'], trend: ['line', '趋势'], na: ['line', 'N/A'],
};

const STATE = {
  ready: ['ok', '可出数'],
  unimplemented: ['warn', '引擎未实现'],
  unreachable: ['bad', '能力不足'],
  deferred: ['line', '未规划'],
  observable: ['line', '观测项'],
};

const badge = (text, tone = '') => `<span class="badge ${tone}">${esc(text)}</span>`;
const modeBadge = (mode) => badge(MODE_TEXT[mode] || mode || '未声明',
  mode === 'whitebox' ? 'blue' : mode === 'greybox' ? 'warn' : '');
const lightBadge = (light) => {
  const [tone, text] = LIGHT[light] || ['line', light || '—'];
  return badge(text, tone);
};
const stateBadge = (state) => {
  const [tone, text] = STATE[state] || ['line', state];
  return badge(text, tone);
};

/* ------------------------------------------------------------------ 抽屉 */
function openDrawer(title, bodyHtml) {
  $('#drawer').innerHTML = `
    <div class="drawer-h">
      <b>${esc(title)}</b>
      <button class="x" type="button" data-close="1" aria-label="关闭">×</button>
    </div>
    <div class="drawer-b">${bodyHtml}</div>`;
  $('#drawer').hidden = false;
  $('#mask').hidden = false;
  $('#drawer').setAttribute('aria-hidden', 'false');
}

function closeDrawer() {
  $('#drawer').hidden = true;
  $('#mask').hidden = true;
  $('#drawer').setAttribute('aria-hidden', 'true');
  $('#drawer').innerHTML = '';
}

/* ------------------------------------------------------------------ 路由 */
function hashParam(name) {
  const m = (location.hash.match(new RegExp(`[?&]${name}=([^&]+)`)) || [])[1];
  return m ? decodeURIComponent(m) : '';
}

function parseHash() {
  return (location.hash || '').replace(/^#\/?/, '').split('?')[0] || 'overview';
}

async function route() {
  const view = parseHash();
  S.view = VIEWS[view] ? view : 'overview';
  $('#title').textContent = VIEWS[S.view].title;
  $('#subtitle').textContent = VIEWS[S.view].sub;
  for (const a of document.querySelectorAll('#nav a')) {
    a.classList.toggle('on', a.dataset.view === S.view);
  }
  $('#view').innerHTML = '<div class="loading">读取中…</div>';
  try {
    if (S.view === 'overview') await renderOverview();
    else if (S.view === 'adapters') await renderAdapters();
    else if (S.view === 'metrics') await renderMetrics();
    else if (S.view === 'runs') await renderRuns();
    else if (S.view === 'datasets') await renderDatasets();
    else if (S.view === 'conformance') await renderConformance();
  } catch (err) {
    $('#view').innerHTML = `<div class="callout bad">读取失败：${esc(err.message)}</div>`;
  }
}

/* ------------------------------------------------------------------ 总览 */
async function renderOverview() {
  const [overview, adapters, runs, datasets, conformance] = await Promise.all([
    api('/overview'), api('/adapters'), api('/runs'), api('/datasets'), api('/conformance'),
  ]);
  const probe = overview.probe || {};
  const adItems = adapters.items || [];
  const runItems = runs.items || [];
  const dsTotal = datasets.total_cases || 0;
  const confLatest = (conformance.items || [])[0] || null;
  const latest = runItems[0] || null;
  S.latestRun = latest;

  const lights = latest ? (latest.lights || {}) : {};
  const lightTotal = Object.values(lights).reduce((a, b) => a + b, 0) || 1;

  const rows = adItems.map((ad) => `
    <tr class="click" data-adapter="${esc(ad.dir || ad.name)}">
      <td><b>${esc(ad.name)}</b><div class="mono muted">${esc(ad.dir || '')}</div></td>
      <td>${modeBadge((ad.modes || [])[0])}</td>
      <td>${(ad.probes || []).map((p) => badge(p, 'line')).join(' ') || '<span class="muted">—</span>'}</td>
      <td class="mono muted wrap">${esc(ad.base_url || '')}</td>
    </tr>`).join('');

  $('#view').innerHTML = `
    <div class="stats">
      <div class="stat"><div class="k">适配器</div><div class="v">${adItems.length}<small>个接入</small></div></div>
      <div class="stat"><div class="k">题库用例</div><div class="v">${dsTotal}<small>题</small></div></div>
      <div class="stat"><div class="k">评测记录</div><div class="v">${runItems.length}<small>次 RUN</small></div></div>
      <div class="stat"><div class="k">一致性归档</div><div class="v">${(conformance.items || []).length}<small>份</small></div></div>
    </div>

    <div class="card">
      <div class="card-h">
        <b>最近一次评测</b>
        ${latest ? `<span class="hint">${esc(shortTime(latest.created_at))}</span>` : ''}
        <div class="right"><a class="btn sm" href="#runs">全部记录</a></div>
      </div>
      ${latest ? `
      <div class="card-b" style="display:flex;flex-direction:column;gap:12px">
        <div class="kv">
          <span><b>${esc(latest.run_id)}</b></span>
          <span>知识库 <b>${esc(latest.kb || '—')}</b></span>
          <span>题数 <b>${esc(latest.n)}</b></span>
          <span>耗时 <b>${esc(latest.elapsed_s)}s</b></span>
          <span>检索 <b>${esc(latest.retriever || '—')}</b></span>
        </div>
        <div>
          <div class="bar">
            ${['green', 'yellow', 'red', 'observe', 'trend', 'na'].map((k) => (
              lights[k] ? `<i class="s-${k}"
                style="width:${(lights[k] / lightTotal * 100).toFixed(1)}%"
                title="${k} ${lights[k]}"></i>` : ''
            )).join('')}
          </div>
          <div class="legend" style="margin-top:8px">
            ${['green', 'yellow', 'red', 'observe', 'trend', 'na'].map((k) => (
              lights[k] ? `<span>${lightBadge(k)} ${lights[k]}</span>` : ''
            )).join('')}
          </div>
        </div>
      </div>` : `<div class="empty">还没有评测记录。跑一次 <span class="mono">scripts/metrics_run_adapter.py</span> 就会出现在这里。</div>`}
    </div>

    <div class="card">
      <div class="card-h"><b>适配器</b><span class="hint">点一行看能力清单</span></div>
      <div class="card-b flush">
        ${rows ? `<table><thead><tr><th>名称</th><th>模式</th><th>探针</th><th>地址</th></tr></thead>
        <tbody>${rows}</tbody></table>` : '<div class="empty">还没有适配器配置。放到 adapters/&lt;name&gt;/adapter.yaml。</div>'}
      </div>
    </div>

    <div class="card">
      <div class="card-h"><b>探针服务</b><span class="hint">被测系统声明的契约能力</span></div>
      <div class="card-b">
        <div class="kv">
          <span>协议版本 <b class="mono">${esc(probe.version || '—')}</b></span>
          <span>默认 top_k <b>${esc(probe.top_k ?? '—')}</b></span>
          <span>检索器 <b>${esc((probe.retrievers || []).join(' / ') || '—')}</b></span>
          <span>注入 <b>${probe.inject_enabled ? '已启用' : '未启用'}</b></span>
          <span>令牌 <b>${probe.token_required ? '需要' : '不需要'}</b></span>
        </div>
        ${confLatest ? `<p class="muted" style="margin:12px 0 0;font-size:12px">
          最近一次一致性套件：${esc(shortTime(confLatest.generated_at))} ·
          ${esc(confLatest.case_count)} 个用例 · 目标
          ${(confLatest.targets || []).map((t) => esc(t.name)).join('、') || '—'}</p>` : ''}
      </div>
    </div>`;
}

/* ------------------------------------------------------------------ 适配器 */
async function renderAdapters() {
  const data = S.adapters.length ? { items: S.adapters } : await api('/adapters');
  S.adapters = data.items || [];
  if (!S.adapters.length) {
    $('#view').innerHTML = '<div class="empty">还没有适配器。新建 adapters/&lt;name&gt;/adapter.yaml 即可。</div>';
    return;
  }

  const cards = S.adapters.map((ad) => {
    const slug = ad.dir || ad.name;
    const conf = ad.conformance || null;
    const fields = Object.entries(ad.fields || {})
      .filter(([, v]) => v === true)
      .map(([k]) => badge(k, 'line')).join(' ');
    return `
      <div class="ad">
        <div class="ad-top">
          <div style="flex:1">
            <div class="ad-name">${esc(ad.name)}</div>
            <div class="ad-dir">${esc(ad.dir || '')}</div>
          </div>
          ${modeBadge((ad.modes || [])[0])}
        </div>
        <div class="ad-url">${esc(ad.base_url || '')}</div>
        <div class="ad-row">${(ad.probes || []).map((p) => badge(p, 'blue')).join(' ') || '<span class="muted">无探针</span>'}</div>
        ${fields ? `<div class="ad-row">${fields}</div>` : ''}
        <div class="kv" style="font-size:11.5px">
          <span>端点 <b>${(ad.endpoints || []).length}</b></span>
          <span>鉴权 <b>${esc(ad.auth_type || 'none')}</b></span>
          ${conf ? `<span>一致性 <b>${esc(conf.counts.PASS || 0)}</b> 通过${conf.counts.FAIL ? ` / <b>${conf.counts.FAIL}</b> 失败` : ''}</span>` : ''}
        </div>
        <div class="ad-foot">
          <button class="btn sm" type="button" data-cap="${esc(slug)}">能力矩阵</button>
          <button class="btn sm primary" type="button" data-call="${esc(slug)}">调用探针</button>
        </div>
      </div>`;
  }).join('');

  $('#view').innerHTML = `<div class="cards">${cards}</div>`;

  // 深链：#adapters?cap=<dir> 直接开能力矩阵；#adapters?call=<dir> 直接开探针面板
  const capSlug = hashParam('cap');
  const callSlug = hashParam('call');
  if (callSlug) openCall(callSlug);
  else if (capSlug) openCapability(capSlug);
}

/* 能力矩阵（抽屉） */
async function openCapability(slug) {
  openDrawer('能力矩阵', '<div class="loading">协商能力清单…</div>');
  try {
    const cap = S.capability[slug] || await api(`/adapters/${encodeURIComponent(slug)}/capability`);
    S.capability[slug] = cap;
    const sum = cap.summary || {};
    const defects = cap.defects || [];

    const group = (tier) => cap.metrics.filter((m) => m.tier === tier);
    const table = (rows) => `
      <table>
        <thead><tr><th style="width:92px">编号</th><th style="width:180px">指标</th>
          <th style="width:104px">状态</th><th>原因</th></tr></thead>
        <tbody>${rows.map((m) => `
          <tr>
            <td class="mono">${esc(m.mid)}</td>
            <td>${esc(m.name)}</td>
            <td>${stateBadge(m.state)}</td>
            <td class="muted wrap">${esc(m.reason || '')}</td>
          </tr>`).join('')}</tbody>
      </table>`;

    const body = `
      <div class="kv">
        <span>适配器 <b>${esc(cap.adapter.name)}</b></span>
        <span>模式 ${modeBadge(cap.mode)}</span>
        <span>探针 <b>${(cap.probes || []).join(' / ') || '—'}</b></span>
        ${cap.scopes && cap.scopes.length ? `<span>审计面 <b>${cap.scopes.join(' / ')}</b></span>` : ''}
      </div>

      <div>
        <div class="sec-title">指标三态</div>
        <div class="row-tags" style="display:flex;gap:6px;flex-wrap:wrap">
          ${stateBadge('ready')} ${sum.ready || 0}
          ${stateBadge('unimplemented')} ${sum.unimplemented || 0}
          ${stateBadge('unreachable')} ${sum.unreachable || 0}
          ${stateBadge('deferred')} ${sum.deferred || 0}
        </div>
        <p class="muted" style="margin:8px 0 0;font-size:12px">
          「能力不足」是被测方没给这个能力；「引擎未实现」是他给了、我们还没做。
          两者都标 N/A，但原因不同，报告里也要分开写。
        </p>
      </div>

      ${defects.length ? `
      <div>
        <div class="sec-title">能力清单缺陷</div>
        ${defects.map((d) => `<div class="callout warn" style="margin-bottom:6px">
          <b>${esc(d.kind || '')}</b> ${esc(d.note || '')}</div>`).join('')}
      </div>` : ''}

      <div><div class="sec-title">M1 检索与安全</div>${table(group('M1'))}</div>
      <div><div class="sec-title">M2 答案质量</div>${table(group('M2'))}</div>
      <div><div class="sec-title">M3 · P 其它</div>${table([...group('M3'), ...group('P')])}</div>`;

    openDrawer(`能力矩阵 · ${cap.adapter.name}`, body);
  } catch (err) {
    openDrawer('能力矩阵', `<div class="callout bad">${esc(err.message)}</div>`);
  }
}

/* 调用探针（抽屉） */
async function openCall(slug) {
  const cap = S.capability[slug] || await api(`/adapters/${encodeURIComponent(slug)}/capability`)
    .catch(() => null);
  if (cap) S.capability[slug] = cap;

  const allowed = new Set(cap ? cap.probes : []);
  const declared = (S.adapters.find((a) => (a.dir || a.name) === slug) || {}).probes || [];
  const probes = ['query', 'retrieve', 'audit', 'inject'];
  const usable = probes.filter((p) => allowed.has(p));
  S.call = { slug, probe: usable[0] || 'retrieve', k: 5 };

  const probeBtns = probes.map((p) => {
    const ok = allowed.has(p);
    const why = ok ? '' : (declared.includes(p) ? '当前模式不允许' : '未声明该探针');
    return `<button class="tag-btn ${ok ? '' : ''}" type="button" data-probe="${p}"
      ${ok ? '' : 'disabled'} title="${esc(why)}">${p}${ok ? '' : ` · ${esc(why)}`}</button>`;
  }).join('');

  openDrawer(`调用探针 · ${cap ? cap.adapter.name : slug}`, `
    <div class="callout">
      这里发出的请求与评测脚本完全一致：同一个 adapter.yaml、同一套归一化。
      令牌在服务端注入，不下发浏览器。
    </div>
    <div>
      <div class="sec-title">探针</div>
      <div class="tabs-line" id="probeTabs">${probeBtns}</div>
      ${cap ? `<p class="muted" style="margin:8px 0 0;font-size:12px">
        当前模式 ${modeBadge(cap.mode)} 只放行 ${(cap.probes || []).join(' / ') || '无'}。</p>` : ''}
    </div>
    <label class="field"><span>问题 / 查询</span>
      <textarea id="callInput" rows="3">推免生报名时间</textarea></label>
    <div class="row2">
      <label class="field"><span>k</span>
        <input id="callK" type="number" min="1" max="50" value="5"></label>
      <div class="field"><span>&nbsp;</span>
        <button class="btn primary" type="button" id="callRun" style="width:100%">发送</button></div>
    </div>
    <div id="callOut"></div>`);

  if (usable.length) {
    const first = $('#probeTabs').querySelector(`[data-probe="${S.call.probe}"]`);
    if (first) first.classList.add('on');
  }
  $('#drawer').addEventListener('click', onDrawerClick);
}

function onDrawerClick(ev) {
  const tab = ev.target.closest('[data-probe]');
  if (tab && !tab.disabled) {
    S.call.probe = tab.dataset.probe;
    for (const b of $('#drawer').querySelectorAll('[data-probe]')) b.classList.remove('on');
    tab.classList.add('on');
    return;
  }
  if (ev.target.closest('#callRun')) runCall();
  if (ev.target.closest('[data-close]')) closeDrawer();
}

async function runCall() {
  const out = $('#callOut');
  const input = ($('#callInput').value || '').trim();
  const k = Number($('#callK').value) || 5;
  if (!input) { toast('先填一个问题'); return; }
  out.innerHTML = '<div class="loading">发送中…</div>';
  try {
    const res = await fetch(`/ui/api/adapters/${encodeURIComponent(S.call.slug)}/call`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ probe: S.call.probe, input, k }),
    });
    const data = await res.json();
    const req = data.request || {};
    const blocks = [];

    blocks.push(`<div><div class="sec-title">实际发出去的请求</div>
      <pre class="box">${esc((req.method || 'POST') + ' ' + (req.url || ''))}

${esc(JSON.stringify(req.body, null, 2) || '')}</pre></div>`);

    if (data.ok) {
      blocks.push(`<div><div class="sec-title">归一化结果 · ${esc(data.latency_ms)}ms</div>
        <pre class="box">${esc(JSON.stringify(data.result, null, 2))}</pre></div>`);
      const defects = data.defects || [];
      blocks.push(`<div><div class="sec-title">归一化缺陷</div>
        ${defects.length
          ? defects.map((d) => `<div class="callout warn" style="margin-bottom:6px">
              <b>${esc(d.kind)}</b> ${esc(d.note || '')}</div>`).join('')
          : '<div class="callout">无。字段都按配置取到了。</div>'}</div>`);
    } else {
      blocks.push(`<div class="callout bad">${esc(data.error || '调用失败')}</div>`);
    }
    out.innerHTML = blocks.join('');
  } catch (err) {
    out.innerHTML = `<div class="callout bad">${esc(err.message)}</div>`;
  }
}

/* ------------------------------------------------------------------ 指标矩阵 */
async function renderMetrics() {
  const data = S.adapters.length ? { items: S.adapters } : await api('/adapters');
  S.adapters = data.items || [];
  if (!S.adapters.length) {
    $('#view').innerHTML = '<div class="empty">还没有适配器，无法判定指标可达性。</div>';
    return;
  }

  const options = S.adapters.map((ad) => {
    const slug = ad.dir || ad.name;
    return `<option value="${esc(slug)}" ${slug === S.metricsSlug ? 'selected' : ''}>`
      + `${esc(ad.name)}（${esc((ad.modes || [])[0] || '未声明')}）</option>`;
  }).join('');

  // 先画选择器再取能力：某个适配器缺令牌时，只影响内容区，不能整页报错。
  $('#view').innerHTML = `
    <div class="card">
      <div class="card-h">
        <b>指标可达性</b>
        <span class="hint">26 项固定指标 × 当前适配器的能力面</span>
        <div class="right"><select id="metricAdapter" style="width:260px">${options}</select></div>
      </div>
      <div class="card-b" id="metricBody"><div class="loading">协商能力清单…</div></div>
    </div>`;

  $('#metricAdapter').addEventListener('change', (ev) => {
    S.metricsSlug = ev.target.value;
    loadCapabilityInto(S.metricsSlug);
  });

  // 未指定时，按顺序试到能用的那个（有的适配器需要环境变量里的令牌）
  if (S.metricsSlug && S.adapters.some((a) => (a.dir || a.name) === S.metricsSlug)) {
    await loadCapabilityInto(S.metricsSlug);
    return;
  }
  const failed = [];
  for (const ad of S.adapters) {
    const slug = ad.dir || ad.name;
    try {
      const cap = S.capability[slug]
        || await api(`/adapters/${encodeURIComponent(slug)}/capability`);
      S.capability[slug] = cap;
      S.metricsSlug = slug;
      $('#metricAdapter').value = slug;
      renderMetricTable(cap);
      return;
    } catch (err) {
      failed.push(`${ad.name}：${err.message}`);
    }
  }
  $('#metricBody').innerHTML = `<div class="callout bad">
    没有任何适配器能完成能力协商：<br>${failed.map(esc).join('<br>')}</div>`;
}

async function loadCapabilityInto(slug) {
  const body = $('#metricBody');
  if (!body) return;
  body.innerHTML = '<div class="loading">协商能力清单…</div>';
  try {
    const cap = S.capability[slug] || await api(`/adapters/${encodeURIComponent(slug)}/capability`);
    S.capability[slug] = cap;
    renderMetricTable(cap);
  } catch (err) {
    body.innerHTML = `<div class="callout bad">${esc(slug)} 协商失败：${esc(err.message)}</div>`;
  }
}

function renderMetricTable(cap) {
  const sum = cap.summary || {};
  const rows = cap.metrics.map((m) => `
    <tr>
      <td class="mono">${esc(m.mid)}</td>
      <td>${esc(m.name)}</td>
      <td>${stateBadge(m.state)}</td>
      <td class="muted wrap">${esc(m.reason || '')}</td>
    </tr>`).join('');

  $('#metricBody').innerHTML = `
    <div class="kv" style="margin-bottom:12px">
      <span>模式 ${modeBadge(cap.mode)}</span>
      <span>探针 <b>${(cap.probes || []).join(' / ') || '—'}</b></span>
      <span>${stateBadge('ready')} ${sum.ready || 0}</span>
      <span>${stateBadge('unimplemented')} ${sum.unimplemented || 0}</span>
      <span>${stateBadge('unreachable')} ${sum.unreachable || 0}</span>
      <span>${stateBadge('deferred')} ${sum.deferred || 0}</span>
    </div>
    <table>
      <thead><tr><th style="width:76px">编号</th><th style="width:190px">指标</th>
      <th style="width:110px">状态</th><th>原因</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>`;
}

/* ------------------------------------------------------------------ 评测记录 */
async function renderRuns() {
  const data = await api('/runs');
  const items = data.items || [];
  if (!items.length) {
    $('#view').innerHTML = '<div class="empty">还没有 RUN。跑一次评测脚本就会生成。</div>';
    return;
  }
  const rows = items.map((r) => `
    <tr class="click" data-run="${esc(r.run_id)}">
      <td><b class="mono">${esc(r.run_id)}</b></td>
      <td>${esc(r.kb || '—')}</td>
      <td class="num">${esc(r.n)}</td>
      <td class="num">${esc(r.n_metrics)}</td>
      <td>${['green', 'yellow', 'red', 'observe', 'trend', 'na']
        .filter((k) => (r.lights || {})[k])
        .map((k) => `${lightBadge(k)}<span class="muted"> ${r.lights[k]}</span>`).join(' ')}</td>
      <td class="mono muted">${esc(shortTime(r.created_at))}</td>
    </tr>`).join('');

  $('#view').innerHTML = `
    <div class="card">
      <div class="card-h"><b>评测记录</b><span class="hint">点一行看指标明细</span></div>
      <div class="card-b flush">
        <table>
          <thead><tr><th>RUN</th><th>知识库</th><th>题数</th><th>指标</th><th>灯</th><th>时间</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </div>`;
}

async function openRun(runId) {
  openDrawer(`RUN ${runId}`, '<div class="loading">读取…</div>');
  try {
    const d = await api(`/runs/${encodeURIComponent(runId)}`);
    const metrics = d.metrics || [];
    const computed = metrics.filter((m) => m.light !== 'na');
    const na = metrics.filter((m) => m.light === 'na');

    const row = (m) => `
      <tr>
        <td class="mono">${esc(m.mid)}</td>
        <td>${esc(m.name)}</td>
        <td class="num">${fmt(m.value)}</td>
        <td class="num muted">${m.ci && m.ci.low != null
          ? `[${fmt(m.ci.low)}, ${fmt(m.ci.high)}]` : '—'}</td>
        <td>${lightBadge(m.light)}</td>
      </tr>`;

    const naRow = (m) => `
      <tr>
        <td class="mono">${esc(m.mid)}</td>
        <td>${esc(m.name)}</td>
        <td class="muted wrap">${esc(m.na_reason || '—')}</td>
      </tr>`;

    openDrawer(`RUN ${d.run_id}`, `
      <div class="kv">
        <span>知识库 <b>${esc(d.kb && d.kb.name || '—')}</b></span>
        <span>题数 <b>${esc(d.n)}</b></span>
        <span>系统 <b>${esc(d.system && d.system.name || '—')}</b></span>
        <span>时间 <b>${esc(shortTime(d.created_at))}</b></span>
      </div>

      <div>
        <div class="sec-title">已出数（${computed.length}）</div>
        ${computed.length ? `<table>
          <thead><tr><th>编号</th><th>指标</th><th class="right">数值</th>
          <th class="right">95% CI</th><th>灯</th></tr></thead>
          <tbody>${computed.map(row).join('')}</tbody></table>`
          : '<div class="callout">这次没有可算的指标。</div>'}
      </div>

      <div>
        <div class="sec-title">N/A（${na.length}，每条带原因）</div>
        ${na.length ? `<table>
          <thead><tr><th>编号</th><th>指标</th><th>原因</th></tr></thead>
          <tbody>${na.map(naRow).join('')}</tbody></table>` : '<div class="callout">无。</div>'}
      </div>`);
  } catch (err) {
    openDrawer('RUN', `<div class="callout bad">${esc(err.message)}</div>`);
  }
}

/* ------------------------------------------------------------------ 题库 */
async function renderDatasets() {
  const data = await api('/datasets');
  const items = data.items || [];
  if (!items.length) {
    $('#view').innerHTML = '<div class="empty">eval/datasets/ 下还没有题集。</div>';
    return;
  }
  const rows = items.map((d) => `
    <tr class="click" data-ds="${esc(d.name)}">
      <td><b>${esc(d.name)}</b></td>
      <td class="num">${esc(d.n_cases)}</td>
      <td class="wrap muted">${esc(d.purpose || '')}</td>
      <td>${(d.mids || []).map((m) => badge(m, 'line')).join(' ')}</td>
      <td>${d.in_latest_run ? badge('已用于最近 RUN', 'ok') : '<span class="muted">—</span>'}</td>
    </tr>`).join('');

  $('#view').innerHTML = `
    <div class="card">
      <div class="card-h"><b>题集</b><span class="hint">共 ${data.total_cases || 0} 题</span></div>
      <div class="card-b flush">
        <table>
          <thead><tr><th>名称</th><th>题数</th><th>用途</th><th>指标</th><th>状态</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </div>`;
}

async function openDataset(name) {
  openDrawer(`题库 ${name}`, '<div class="loading">读取…</div>');
  try {
    const d = await api(`/datasets/${encodeURIComponent(name)}/cases?limit=100`);
    const cases = d.cases || [];
    const rows = cases.map((c) => `
      <tr>
        <td class="mono">${esc(c.case_id)}</td>
        <td class="wrap">${esc(c.question)}</td>
        <td class="num">${esc(c.gold_n)}</td>
      </tr>`).join('');
    openDrawer(`题库 ${name}`, `
      <div class="kv"><span>共 <b>${esc(d.total)}</b> 题</span>
        <span>显示前 <b>${cases.length}</b> 条</span></div>
      <table>
        <thead><tr><th style="width:96px">编号</th><th>问题</th><th style="width:56px" class="right">gold</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>`);
  } catch (err) {
    openDrawer('题库', `<div class="callout bad">${esc(err.message)}</div>`);
  }
}

/* ------------------------------------------------------------------ 一致性 */
async function renderConformance() {
  const data = await api('/conformance');
  const items = data.items || [];
  if (!items.length) {
    $('#view').innerHTML = '<div class="empty">还没有一致性归档。跑一次 conformance 套件即可。</div>';
    return;
  }
  const current = S.confFile || items[0].file;
  const options = items.map((c) => `<option value="${esc(c.file)}"
    ${c.file === current ? 'selected' : ''}>${esc(shortTime(c.generated_at))}</option>`).join('');

  $('#view').innerHTML = `
    <div class="card">
      <div class="card-h"><b>一致性套件</b><span class="hint">探针契约逐条验证</span>
        <div class="right"><select id="confFile" style="width:220px">${options}</select></div>
      </div>
      <div class="card-b" id="confBody"><div class="loading">读取…</div></div>
    </div>`;

  await loadConformance(current);
  $('#confFile').addEventListener('change', (ev) => {
    S.confFile = ev.target.value;
    loadConformance(S.confFile);
  });
}

async function loadConformance(file) {
  const body = $('#confBody');
  body.innerHTML = '<div class="loading">读取…</div>';
  try {
    const d = await api(`/conformance/${encodeURIComponent(file)}`);
    const targets = d.targets || [];
    const rows = targets.map((t, i) => {
      const counts = t.counts || {};
      const name = (t.target && t.target.name) || `target-${i + 1}`;
      return `<tr class="click" data-conf="${i}">
        <td><b>${esc(name)}</b><div class="mono muted">${esc((t.target && t.target.kind) || '')}</div></td>
        <td>${badge(`PASS ${counts.PASS || 0}`, 'ok')} ${badge(`FAIL ${counts.FAIL || 0}`,
          counts.FAIL ? 'bad' : 'line')} ${badge(`N/A ${counts['N/A'] || 0}`, 'line')}</td>
        <td>${t.conformant ? badge('符合', 'ok') : badge('不符合', 'bad')}</td>
        <td class="num muted">${esc(t.duration_s)}s</td>
      </tr>`;
    }).join('');

    body.innerHTML = `
      <div class="kv" style="margin-bottom:12px">
        <span>生成 <b>${esc(shortTime(d.generated_at))}</b></span>
        <span>协议版本 <b class="mono">${esc(d.probe_version)}</b></span>
        <span>用例 <b>${esc(d.case_count)}</b> + 扩展 <b>${esc(d.extended_case_count)}</b></span>
      </div>
      <table>
        <thead><tr><th>目标</th><th>计数</th><th>结论</th><th class="right">耗时</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>`;

    body.querySelectorAll('[data-conf]').forEach((tr) => {
      tr.addEventListener('click', () => {
        const t = targets[Number(tr.dataset.conf)];
        openConformanceTarget(t, (t.target && t.target.name) || '目标');
      });
    });
  } catch (err) {
    body.innerHTML = `<div class="callout bad">${esc(err.message)}</div>`;
  }
}

function openConformanceTarget(t, name) {
  const cases = t.cases || [];
  const rows = cases.map((c) => `
    <tr>
      <td class="mono">${esc(c.id)}</td>
      <td class="wrap">${esc(c.title || '')}</td>
      <td>${badge(c.status, c.status === 'PASS' ? 'ok' : c.status === 'FAIL' ? 'bad' : 'line')}</td>
      <td class="muted wrap">${esc(c.note || '')}</td>
    </tr>`).join('');
  openDrawer(`一致性 · ${name}`, cases.length ? `
    <div class="kv"><span>共 <b>${cases.length}</b> 条用例</span>
      ${t.interrupt_reason ? `<span class="muted">${esc(t.interrupt_reason)}</span>` : ''}</div>
    <table>
      <thead><tr><th style="width:74px">用例</th><th>检查项</th><th style="width:70px">结果</th><th>说明</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>` : '<div class="callout">这个目标没有留下逐条用例。</div>');
}

/* ------------------------------------------------------------------ 事件 */
document.addEventListener('click', (ev) => {
  const cap = ev.target.closest('[data-cap]');
  if (cap) { openCapability(cap.dataset.cap); return; }

  const call = ev.target.closest('[data-call]');
  if (call) { openCall(call.dataset.call); return; }

  const row = ev.target.closest('[data-adapter]');
  if (row) { openCapability(row.dataset.adapter); return; }

  const run = ev.target.closest('[data-run]');
  if (run) { openRun(run.dataset.run); return; }

  const ds = ev.target.closest('[data-ds]');
  if (ds) { openDataset(ds.dataset.ds); return; }

  if (ev.target.closest('#mask')) closeDrawer();
});

document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape' && !$('#drawer').hidden) closeDrawer();
});

window.addEventListener('hashchange', route);
window.addEventListener('DOMContentLoaded', async () => {
  try {
    const overview = await api('/overview');
    const probe = overview.probe || {};
    $('#railFoot').textContent =
      `协议 ${probe.version || '—'} · 端口 8100`;
    $('#topbarRight').innerHTML = badge('服务在线', 'ok');
  } catch (err) {
    $('#railFoot').textContent = '未连接';
    $('#topbarRight').innerHTML = badge('读取失败', 'bad');
  }
  route();
});
