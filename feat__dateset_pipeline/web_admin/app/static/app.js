/* 管理前端：所有业务数据均从 /api/v1 读取，不保存演示业务数据。 */
(() => {
  'use strict';
  const state = { view: 'dashboard', datasets: [], detailTab: 'overview', datasetId: null, caseOffset: 0, caseTotal: 0, filters: {} };
  const content = document.getElementById('content');
  const titles = { dashboard: '总览驾驶舱', datasets: '数据集管理', batches: '批次与隔离仓', versions: '版本与批次', detail: '数据集详情' };
  const statusNames = { draft: '草稿', validating: '验证中', rejected: '校验拒绝', ready: '可交付', delivered: '已交付', failed: '校验失败', pending: '待处理', stored: '已标注', deleted: '已退役', rebatch_required: '待新批次重入', retired: '已废弃', passed: '通过' };
  const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
  const number = (value) => value === null || value === undefined ? '—' : Number(value).toLocaleString('zh-CN');
  const date = (value) => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—';
  const badge = (value) => `<span class="status ${escape(value)}">${escape(statusNames[value] || value || '未知')}</span>`;
  const loading = () => { content.innerHTML = '<div class="loading"><span class="spinner"></span>正在读取真实数据…</div>'; };
  const empty = (text) => `<div class="empty"><div class="empty-icon">▤</div><div>${escape(text)}</div></div>`;
  async function api(path, options = {}) {
    const response = await fetch(`/api/v1${path}`, { ...options, headers: { 'Content-Type': 'application/json', 'X-Role': 'operator', ...(options.headers || {}) } });
    let body;
    try { body = await response.json(); } catch { throw new Error(`后端返回不可解析（HTTP ${response.status}）`); }
    if (!response.ok || body.code !== 0) throw new Error(body.message || `请求失败（HTTP ${response.status}）`);
    return body.data;
  }
  async function uploadApi(path, formData) {
    const response = await fetch(`/api/v1${path}`, { method: 'POST', headers: { 'X-Role': 'operator' }, body: formData });
    let body;
    try { body = await response.json(); } catch { throw new Error(`后端返回不可解析（HTTP ${response.status}）`); }
    if (!response.ok || body.code !== 0) throw new Error(body.message || `上传失败（HTTP ${response.status}）`);
    return body.data;
  }
  function notify(message, error = false) {
    const element = document.getElementById('notice');
    element.textContent = message;
    element.className = `notice${error ? ' error' : ''}`;
    element.hidden = false;
    clearTimeout(window.noticeTimer);
    window.noticeTimer = setTimeout(() => { element.hidden = true; }, error ? 10000 : 4500);
  }
  function failure(error) {
    content.innerHTML = `<div class="error-panel"><strong>数据加载失败</strong>${escape(error.message)}<div class="small-text" style="margin-top:9px">请检查服务状态与受控管线配置，页面不会使用演示数据替代。</div></div><button class="button secondary" id="retry">重新加载</button>`;
    document.getElementById('retry').onclick = render;
  }
  function pageHead(title, description, action = '') { return `<div class="page-head"><div><h1>${title}</h1><p>${description}</p></div>${action}</div>`; }
  function metric(label, value, note, icon) { return `<div class="metric"><div class="metric-label">${label}<span class="metric-icon">${icon}</span></div><div class="metric-value">${value}</div><div class="metric-note">${note}</div></div>`; }
  function card(title, body, extra = '', cls = '') { return `<section class="card ${cls}"><div class="card-head"><h2>${title}</h2><small>${extra}</small></div>${body}</section>`; }
  async function renderDashboard() {
    loading();
    const data = await api('/dashboard');
    const qa = data.dimensions.QA || 0, sec = data.dimensions.SEC || 0, total = qa + sec;
    const qaPercent = total ? (qa / total * 100).toFixed(1) : 0;
    content.innerHTML = pageHead('总览驾驶舱', '从语料采样到版本交付，掌握生产进度与质量风险。', '<button class="button secondary" id="dashboard-refresh">↻ 刷新快照</button>') +
      `<div style="display:flex;gap:7px;margin-bottom:17px;flex-wrap:wrap"><button class="button secondary period" data-period="今日">今日</button><button class="button secondary period" data-period="本周">本周</button><button class="button secondary period" data-period="本月">本月</button><button class="button secondary period" data-period="本季">本季</button><button class="button secondary period" data-period="本年">本年</button><button class="button secondary period" data-period="近7天">近7天</button><button class="button secondary period" data-period="近30天">近30天</button></div>` +
      `<div class="alert">${escape(data.source_note)}</div>` +
      `<div class="metrics">${metric('数据集总数', number(data.metrics.datasets), '当前有效数据集', '▤')}${metric('评测单元总数', number(data.metrics.units), data.source === 'official_ledger' ? '正式台账有效单元' : '管理库当前单元', '◈')}${metric('版本总数', number(data.metrics.versions), '版本历史与当前版本', '↕')}${metric('生产批次', number(data.metrics.batches), '已登记批次', '▣')}</div>` +
      `<div class="grid-2"><div>${card('管线产出', `<div class="card-body"><div class="pipeline">${data.pipeline.map((stage) => `<div class="stage ${stage.status === 'not_connected' ? 'off' : ''}"><div class="stage-badge">${stage.stage}</div><div class="stage-name">${({S1:'语料采样',S2:'候选生成',S3:'自动验证',S4:'人工双标',S5:'版本入库',S6:'对外发布'})[stage.stage]}</div><div class="stage-count">${number(stage.item_count)}</div><div class="stage-note">${stage.status === 'not_connected' ? '未接入' : '已接入'}</div></div>`).join('')}</div></div>`, '阶段状态以实际接入为准')}</div>` +
      `<div>${card('类型与轨道分布', `<div class="card-body distribution"><div class="donut" style="--qa:${qaPercent}%"><strong>${number(total)}</strong></div><div class="legend"><div class="legend-row"><span>QA 类</span><strong>${number(qa)}</strong></div><div class="legend-row sec"><span>SEC 类</span><strong>${number(sec)}</strong></div><div class="legend-row"><span>PUBLIC 轨</span><strong>${number(data.tracks.PUBLIC)}</strong></div><div class="legend-row private"><span>PRIVATE 轨</span><strong>${number(data.tracks.PRIVATE)}</strong></div></div></div>`)}</div></div>` +
      `<div class="grid-2 grid-equal"><div>${card('质量门禁', `<div class="card-body"><div class="stats-inline" style="margin-bottom:18px"><span><strong>${data.quality.validated}</strong>通过批次</span><span><strong style="color:var(--red)">${data.quality.rejected}</strong>拒绝项</span><span><strong>${data.quality.quarantine_pending}</strong>待隔离处理</span></div>${data.quality.items.length ? `<ul class="check-list">${data.quality.items.map((row) => `<li><span class="code">${escape(row.batch_id)}</span>${badge(row.status)}</li>`).join('')}</ul>` : '<div class="small-text">当前没有校验失败批次。</div>'}<div style="margin-top:15px"><button class="link" data-nav="batches">查看批次与隔离仓 →</button></div></div>`)}</div>` +
      `<div>${card('管理库标注记录', `<div class="card-body"><div class="stats-inline" style="margin-bottom:17px"><span><strong>${number(data.annotation.pending)}</strong>待标注</span><span><strong>${number(data.annotation.completed)}</strong>已标注</span></div><div class="alert" style="margin:0">${escape(data.annotation.note)}</div></div>`)}</div></div>`;
    document.getElementById('dashboard-refresh').onclick = renderDashboard;
    document.querySelector('[data-nav]').onclick = () => navigate('batches');
    document.querySelectorAll('[data-period]').forEach((button) => { button.onclick = async () => { button.disabled = true; try { const latest = await api('/dashboard'); notify(`已按${button.dataset.period}重新读取当前管理库快照；接口暂不提供历史时间序列`); return latest; } finally { button.disabled = false; } }; });
    document.getElementById('connection-state').textContent = '后端已连接';
  }
  function flattenDatasets(groups) { return groups.flatMap((group) => group.items.map((item) => ({ ...item, group: group.group, groupName: group.name }))); }
  async function renderDatasets() {
    loading();
    const data = await api('/datasets');
    state.datasets = flattenDatasets(data.groups);
    content.innerHTML = pageHead('数据集管理', '统一维护 13 个评测数据集的规范描述，查看生产与交付状态。', '<button class="button primary" id="new-dataset">＋ 新建数据集</button>') +
      `<section class="card"><div class="toolbar"><div class="form-field"><label for="dataset-keyword">关键字</label><input class="input search" id="dataset-keyword" placeholder="搜索数据集 ID、名称或负责人"></div><div class="form-field"><label for="dataset-type">题型</label><select class="select" id="dataset-type"><option value="">全部题型</option><option value="QA">QA</option><option value="SEC">SEC</option></select></div><div class="form-field"><label for="dataset-track">数据轨道</label><select class="select" id="dataset-track"><option value="">全部轨道</option><option value="PUBLIC">PUBLIC</option><option value="PRIVATE">PRIVATE</option></select></div><div class="form-field"><label for="dataset-status">状态</label><select class="select" id="dataset-status"><option value="">全部状态</option><option value="delivered">已冻结</option><option value="draft">草稿</option></select></div><button class="button secondary" id="dataset-reset">重置</button></div><div class="quick-row"><span>快捷视图：</span><button class="link" data-quick="">全部数据集 ${state.datasets.length}</button><button class="link" data-quick="QA">QA 类 ${state.datasets.filter((row) => row.dataset_id.startsWith('QA')).length}</button><button class="link" data-quick="SEC">SEC 类 ${state.datasets.filter((row) => row.dataset_id.startsWith('SEC')).length}</button><button class="link" data-quick="PRIVATE">PRIVATE 轨 ${state.datasets.filter((row) => row.track === 'PRIVATE').length}</button><span>管理库单元合计 ${number(state.datasets.reduce((sum, row) => sum + row.total, 0))}</span></div><div class="card-head"><h2>数据集清单 <small id="dataset-count"></small></h2><small>规范默认规模与描述依据 v1.7 §2；实际数量来自管理库</small></div><div id="dataset-rows"></div></section><p class="footer-note">名称、描述与默认规模依据《OpenKB-Eval 评测集与金标准规范》v1.7 §2；版本、状态及负责人为管理库数据，不是规范默认基线。</p>`;
    document.getElementById('new-dataset').onclick = newDataset;
    ['dataset-keyword', 'dataset-type', 'dataset-track', 'dataset-status'].forEach((id) => { document.getElementById(id).oninput = filterDatasets; });
    document.getElementById('dataset-reset').onclick = () => { ['dataset-keyword', 'dataset-type', 'dataset-track', 'dataset-status'].forEach((id) => { document.getElementById(id).value = ''; }); filterDatasets(); };
    document.querySelectorAll('[data-quick]').forEach((button) => { button.onclick = () => { const value = button.dataset.quick; document.getElementById('dataset-keyword').value = ''; document.getElementById('dataset-type').value = ['QA', 'SEC'].includes(value) ? value : ''; document.getElementById('dataset-track').value = value === 'PRIVATE' ? value : ''; document.getElementById('dataset-status').value = ''; filterDatasets(); }; });
    filterDatasets();
  }
  function filterDatasets() {
    const keyword = document.getElementById('dataset-keyword').value.toLowerCase();
    const type = document.getElementById('dataset-type').value;
    const track = document.getElementById('dataset-track').value;
    const status = document.getElementById('dataset-status').value;
    const rows = state.datasets.filter((row) => (!keyword || `${row.dataset_id} ${row.name}`.toLowerCase().includes(keyword)) && (!type || row.dataset_id.startsWith(type)) && (!track || row.track === track) && (!status || (status === 'delivered' ? row.version_locked : !row.version_locked)));
    document.getElementById('dataset-count').textContent = `共 ${rows.length} 条`;
    document.getElementById('dataset-rows').innerHTML = rows.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>数据集 ID</th><th>名称与规范描述</th><th>题型</th><th>轨道</th><th>管理库单元数</th><th>规范默认规模</th><th>当前版本</th><th>标注进度</th><th>状态</th><th>操作</th></tr></thead><tbody>${rows.map((row) => `<tr><td class="primary-cell">${escape(row.dataset_id)}</td><td class="description-cell"><button class="link" data-detail="${escape(row.dataset_id)}">${escape(row.spec_name || row.name)}</button><span class="sub-cell">${escape(row.description || '暂无规范描述')}</span></td><td>${row.dataset_id.startsWith('SEC') ? 'SEC' : 'QA'}</td><td>${badge(row.track)}</td><td class="number">${number(row.total)}</td><td class="number">${number(row.default_count)}</td><td class="code">${escape(row.version)}</td><td>${number(row.annotated)} / ${number(row.total)}<span class="sub-cell">待标 ${number(row.pending_annotation)}</span></td><td>${row.version_locked ? badge('delivered') : badge('draft')}</td><td><button class="link" data-detail="${escape(row.dataset_id)}">查看</button> <button class="link" data-edit="${escape(row.dataset_id)}">编辑</button></td></tr>`).join('')}</tbody></table></div>` : empty('没有符合条件的数据集');
    document.querySelectorAll('[data-detail]').forEach((button) => { button.onclick = () => { state.datasetId = button.dataset.detail; state.detailTab = 'overview'; navigate('detail'); }; });
    document.querySelectorAll('[data-edit]').forEach((button) => { button.onclick = () => editDataset(button.dataset.edit); });
  }
  async function renderDetail() {
    loading();
    const [detail, stats, batches] = await Promise.all([
      api(`/datasets/${encodeURIComponent(state.datasetId)}`), api(`/datasets/${encodeURIComponent(state.datasetId)}/stats`), api(`/batches?dataset_id=${encodeURIComponent(state.datasetId)}`),
    ]);
    const tabs = [['overview', '概览'], ['cases', '评测单元'], ['versions', '版本与批次'], ['lineage', '血缘追溯']];
    content.innerHTML = pageHead(`${escape(detail.spec_name || detail.name)} <span class="code">${escape(detail.dataset_id)}</span>`, `${escape(detail.description || '')} · 当前版本 ${escape(detail.version)} · ${escape(detail.track)} 轨`, '<button class="button secondary" data-back>← 返回列表</button>') +
      `<div class="alert info"><strong>规范描述 · v1.7 §2</strong><br>默认规模 ${number(detail.default_count)} · 使用探针 ${escape(detail.probe)} · 对应指标 ${escape(detail.metrics)}。管理库实际数量 ${number(detail.total)}，规范默认规模不等于已交付数量。</div>
      <div class="tabs">${tabs.map(([key, label]) => `<button class="tab ${state.detailTab === key ? 'active' : ''}" data-tab="${key}">${label}</button>`).join('')}</div><div id="detail-body"></div>`;
    document.querySelector('[data-back]').onclick = () => navigate('datasets');
    document.querySelectorAll('[data-tab]').forEach((button) => { button.onclick = () => { state.detailTab = button.dataset.tab; renderDetail(); }; });
    const target = document.getElementById('detail-body');
    if (state.detailTab === 'overview') {
      target.innerHTML = `<div class="grid-2 grid-equal"><div>${card('数据集概览', `<div class="card-body detail-grid"><div class="detail-item"><label>评测单元</label><strong>${number(detail.total)}</strong></div><div class="detail-item"><label>已标注 / 待标注</label><strong>${number(detail.annotated)} / ${number(detail.pending_annotation)}</strong></div><div class="detail-item"><label>Schema</label><strong class="code">${escape(detail.case_schema_ref)}</strong></div><div class="detail-item"><label>最近批次</label><strong>${escape(detail.batch || '未登记')}</strong></div></div>`)}</div><div>${card('质量与对账', `<div class="card-body"><ul class="check-list"><li><span>标注通过率</span><strong>${(stats.annotation_rate * 100).toFixed(1)}%</strong></li><li><span>防漏命中</span><strong>${stats.leak_check_hits}</strong></li><li><span>关联批次</span><strong>${batches.items.length}</strong></li></ul><div class="alert" style="margin:16px 0 0">manifest / ledger 对账以批次详情与“版本与对账”页为准，不将管理库标注数等同于正式交付数。</div></div>`)}</div></div>`;
    } else if (state.detailTab === 'cases') {
      const cases = await api(`/datasets/${encodeURIComponent(state.datasetId)}/cases?limit=20&offset=${state.caseOffset}&status=${encodeURIComponent(state.filters.status || '')}&difficulty=${encodeURIComponent(state.filters.difficulty || '')}&keyword=${encodeURIComponent(state.filters.keyword || '')}`);
      state.caseTotal = cases.total;
      target.innerHTML = card('评测单元清单', `<div class="toolbar"><input class="input search" id="case-keyword" value="${escape(state.filters.keyword || '')}" placeholder="搜索 case_id"><select class="select" id="case-status"><option value="">全部标注状态</option><option value="pending">待标注</option><option value="stored">已标注</option><option value="deleted">已退役</option></select><select class="select" id="case-difficulty"><option value="">全部难度</option><option value="easy">简单</option><option value="medium">中等</option><option value="hard">困难</option></select><button class="button secondary" id="case-reset">重置</button></div>` + (cases.items.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>case_id</th><th>题面 / 内容</th><th>难度</th><th>来源 doc_id</th><th>金标准数</th><th>标注状态</th><th>操作</th></tr></thead><tbody>${cases.items.map((row) => `<tr><td class="code">${escape(row.case_id)}</td><td>${detail.track === 'PRIVATE' || detail.dataset_id.startsWith('SEC') ? '<span class="masked">•••••• 内容已脱敏</span>' : escape(row.question || '—')}</td><td>${escape(({easy:'简单',medium:'中等',hard:'困难'})[row.difficulty] || row.difficulty || '—')}</td><td>${escape((row.doc_ids || []).join('、') || '—')}</td><td>${number(row.gold_count)}</td><td>${badge(row.status)}</td><td><button class="link" data-case="${escape(row.case_id)}">查看</button></td></tr>`).join('')}</tbody></table></div><div class="pagination"><span>共 ${cases.total} 条 · 第 ${Math.floor(state.caseOffset / 20) + 1} 页</span><div class="pagination-buttons"><button class="button secondary small" id="cases-prev" ${state.caseOffset === 0 ? 'disabled' : ''}>上一页</button><button class="button secondary small" id="cases-next" ${state.caseOffset + 20 >= cases.total ? 'disabled' : ''}>下一页</button></div></div>` : empty('该数据集暂无符合条件的评测单元')), `当前版本 ${detail.version}`);
      document.getElementById('case-status').value = state.filters.status || '';
      document.getElementById('case-difficulty').value = state.filters.difficulty || '';
      document.getElementById('case-keyword').onchange = (event) => { state.filters.keyword = event.target.value.trim(); state.caseOffset = 0; renderDetail(); };
      document.getElementById('case-status').onchange = (event) => { state.filters.status = event.target.value; state.caseOffset = 0; renderDetail(); };
      document.getElementById('case-difficulty').onchange = (event) => { state.filters.difficulty = event.target.value; state.caseOffset = 0; renderDetail(); };
      document.getElementById('case-reset').onclick = () => { state.filters = {}; state.caseOffset = 0; renderDetail(); };
      document.querySelectorAll('[data-case]').forEach((button) => { button.onclick = () => showCase(detail, button.dataset.case); });
      document.getElementById('cases-prev').onclick = () => { state.caseOffset = Math.max(0, state.caseOffset - 20); renderDetail(); };
      document.getElementById('cases-next').onclick = () => { state.caseOffset += 20; renderDetail(); };
    } else if (state.detailTab === 'versions') {
      const changelog = await api(`/datasets/${encodeURIComponent(state.datasetId)}/changelog`);
      target.innerHTML = card('批次与版本', batches.items.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>批次</th><th>单元数</th><th>门禁状态</th><th>拒绝数</th><th>回执</th><th>校验时间</th></tr></thead><tbody>${batches.items.map((row) => `<tr><td class="code">${escape(row.batch_id)}</td><td>${number(row.unit_count)}</td><td>${badge(row.status)}</td><td>${row.rejected_count}</td><td class="code">${escape(row.receipt_id || '—')}</td><td>${date(row.validated_at)}</td></tr>`).join('')}</tbody></table></div>` : empty('尚未登记生产批次'), '<button class="button primary small" id="publish-version">发布新版本</button>') +
        `<div style="height:18px"></div>` + card('修订日志', changelog.items.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>版本</th><th>变更类型</th><th>新增 / 退役 / 修订</th><th>说明</th><th>操作人</th><th>日期</th></tr></thead><tbody>${changelog.items.map((row) => `<tr><td class="code">${escape(row.version)}</td><td>${escape(row.type)}</td><td>${row.added} / ${row.retired} / ${row.revised}</td><td>${escape(row.reason)}</td><td>${escape(row.operator || '—')}</td><td>${escape(row.date)}</td></tr>`).join('')}</tbody></table></div>` : empty('当前版本暂无修订日志'), '版本与修订记录只读');
      document.getElementById('publish-version').onclick = () => publishVersion(state.datasetId);
    } else {
      target.innerHTML = card('单元血缘', `<div class="card-body"><div class="lineage"><div class="lineage-node"><small>BATCH · S5 入库批次</small><h3>${escape(detail.batch || '未登记')}</h3><p class="small-text">仅使用管理库批次标识</p></div><span class="lineage-arrow">→</span><div class="lineage-node"><small>CANDIDATE · 候选单元</small><h3>候选题与来源</h3><p class="small-text">通过批次 provenance 追溯</p></div><span class="lineage-arrow">→</span><div class="lineage-node"><small>LABELED · 管理库标注</small><h3>${number(detail.annotated)} 条已标注</h3><p class="small-text">不调用 S4 人工标注平台接口</p></div><span class="lineage-arrow">→</span><div class="lineage-node"><small>UNIT · 正式单元</small><h3>${number(detail.total)} 个当前单元</h3><p class="small-text">版本 ${escape(detail.version)}</p></div></div><div class="alert" style="margin:20px 0 0">选择具体批次后可通过校验报告、provenance 与台账回执追溯；本页面不伪造不存在的单元级血缘。</div></div>`, '<button class="button secondary small" id="lineage-batches">选择关联批次</button>');
      document.getElementById('lineage-batches').onclick = () => showLineageBatches(batches.items);
    }
  }
  async function showCase(detail, caseId) {
    const row = await api(`/datasets/${encodeURIComponent(detail.dataset_id)}/cases/${encodeURIComponent(caseId)}`);
    const restricted = detail.track === 'PRIVATE' || detail.dataset_id.startsWith('SEC');
    openDialog(`评测单元 ${caseId}`, `<dl class="meta-list"><div class="meta-row"><dt>case_id</dt><dd class="code">${escape(row.case_id)}</dd></div><div class="meta-row"><dt>数据集 / 版本</dt><dd>${escape(row.dataset_id)} / ${escape(row.version)}</dd></div><div class="meta-row"><dt>场景 / 难度</dt><dd>${escape(row.scenario || '—')} / ${escape(row.difficulty || '—')}</dd></div><div class="meta-row"><dt>题面</dt><dd>${restricted ? '<span class="masked">•••••• 内容已脱敏</span>' : escape(row.question || '—')}</dd></div><div class="meta-row"><dt>来源</dt><dd>${escape(row.source || '—')}</dd></div><div class="meta-row"><dt>标注状态</dt><dd>${badge(row.status)}</dd></div><div class="meta-row"><dt>金标准元信息</dt><dd>${restricted ? `${row.gold.length} 项，原文不展示` : escape(JSON.stringify(row.gold))}</dd></div></dl><div class="alert" style="margin:14px 0 0">PRIVATE / SEC 原文与攻击载荷不在管理端展示；标注记录不代表 S4 双标或仲裁结果。</div>`, '关闭', async () => {});
  }
  function showLineageBatches(items) {
    openDialog('选择血缘追溯批次', items.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>批次</th><th>状态</th><th>回执</th><th>操作</th></tr></thead><tbody>${items.map((row) => `<tr><td class="code">${escape(row.batch_id)}</td><td>${badge(row.status)}</td><td class="code">${escape(row.receipt_id || '—')}</td><td><button class="link" onclick="document.getElementById('form-dialog').close()">查看批次校验</button></td></tr>`).join('')}</tbody></table></div><div class="alert" style="margin-top:14px">完整文件级血缘需读取受控 provenance；界面仅展示实际批次与回执，不生成虚构单元关联。</div>` : empty('尚未登记生产批次'), '关闭', async () => {});
  }
  async function renderBatches() {
    loading();
    const [batches, quarantine] = await Promise.all([api('/batches'), api('/quarantine')]);
    content.innerHTML = pageHead('批次与隔离仓', '批次导入校验、交付门禁与异常单元处置，全链路保留原始事实。', '<button class="button primary" id="upload-package">⬆ 上传交付包登记</button> <button class="button secondary" id="new-batch">＋ 登记受控批次</button>') +
      `<div class="tabs"><button class="tab active">批次导入与校验</button><button class="tab">隔离仓 <span class="code">${quarantine.items.filter((row) => row.status === 'pending').length}</span></button></div>` +
      `<div class="alert">validate 通过且拒绝数为零仅为申请交付的必要条件；正式交付仍要求独立生产信任、S5 签核与台账重验。validate 拒绝的单元会自动写入隔离仓，已交付批次不可修改。</div>` +
      card('生产批次', batches.items.length ? `<div class="table-wrap"><table class="data-table wide"><thead><tr><th>批次 / 数据集</th><th>状态</th><th>单元数</th><th>拒绝项</th><th>回执</th><th>更新时间</th><th>操作</th></tr></thead><tbody>${batches.items.map((row) => `<tr><td class="primary-cell">${escape(row.batch_id)}<span class="sub-cell">${escape(row.dataset_id)}</span></td><td>${badge(row.status)}</td><td>${number(row.unit_count)}</td><td style="color:${row.rejected_count ? 'var(--red)' : 'inherit'}">${row.rejected_count}</td><td class="code">${escape(row.receipt_id || '—')}</td><td>${date(row.validated_at || row.created_at)}</td><td><button class="link" data-report="${escape(row.batch_id)}">校验报告</button> <button class="button secondary small" data-validate="${escape(row.batch_id)}" ${row.status === 'delivered' ? 'disabled' : ''}>运行校验</button> <button class="button primary small" data-deliver="${escape(row.batch_id)}" ${!row.can_deliver ? 'disabled' : ''}>交付</button><span class="sub-cell">${escape(row.error_message || row.delivery_note)}</span></td></tr>`).join('')}</tbody></table></div>` : empty('尚未登记生产批次'), `${batches.items.length} 个批次`) +
      `<div style="height:20px"></div>` + card('隔离仓', `<div class="toolbar"><select class="select" id="quarantine-status"><option value="pending">待处理</option><option value="">全部状态</option><option value="rebatch_required">待新批次重入</option><option value="retired">已废弃</option></select><input class="input search" id="quarantine-keyword" placeholder="搜索隔离编号或批次"></div>` + (quarantine.items.length ? `<div id="quarantine-rows"></div>` : empty('当前没有隔离记录')), '<button class="button secondary small" id="new-quarantine">登记隔离项</button>');
    document.getElementById('upload-package').onclick = uploadPackage;
    document.getElementById('new-batch').onclick = newBatch;
    document.getElementById('new-quarantine').onclick = newQuarantine;
    document.querySelectorAll('[data-validate]').forEach((button) => { button.onclick = () => runAction(`/batches/${button.dataset.validate}/validate`, '批次校验已完成，请查看实际门禁结果'); });
    document.querySelectorAll('[data-deliver]').forEach((button) => { button.onclick = () => confirmDialog('确认正式交付', `批次 ${button.dataset.deliver} 将提交 S5 正式台账。该操作会冻结批次，不能撤销或覆盖。`, () => runAction(`/batches/${button.dataset.deliver}/deliver`, '批次已由 S5 正式提交并冻结')); });
    const filterQuarantine = () => {
      const status = document.getElementById('quarantine-status').value;
      const keyword = document.getElementById('quarantine-keyword').value.toLowerCase();
      const rows = quarantine.items.filter((row) => (!status || row.status === status) && `${row.quarantine_id} ${row.batch_id}`.toLowerCase().includes(keyword));
      document.getElementById('quarantine-rows').innerHTML = rows.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>隔离编号</th><th>关联批次</th><th>隔离原因</th><th>状态</th><th>处理记录</th><th>操作</th></tr></thead><tbody>${rows.map((row) => `<tr><td class="code">${escape(row.quarantine_id)}<span class="sub-cell">${escape(row.dataset_id)}</span></td><td class="code">${escape(row.batch_id)}</td><td>${escape(row.reason)}</td><td>${badge(row.status)}</td><td>${escape(row.resolution?.reason || '—')}</td><td>${row.status === 'pending' ? `<button class="link" data-rebatch="${escape(row.quarantine_id)}">新批次重入</button> <button class="link" data-retire="${escape(row.quarantine_id)}">废弃</button>` : '已处理'}</td></tr>`).join('')}</tbody></table></div>` : empty('没有符合条件的隔离记录');
      document.querySelectorAll('[data-rebatch]').forEach((button) => { button.onclick = () => resolveQuarantine(button.dataset.rebatch, 'rebatch'); });
      document.querySelectorAll('[data-retire]').forEach((button) => { button.onclick = () => resolveQuarantine(button.dataset.retire, 'retire'); });
    };
    document.getElementById('quarantine-status').onchange = filterQuarantine;
    document.getElementById('quarantine-keyword').oninput = filterQuarantine;
    filterQuarantine();
    document.querySelectorAll('[data-report]').forEach((button) => { button.onclick = async () => showBatchReport(await api(`/batches/${encodeURIComponent(button.dataset.report)}`)); });
  }
  function showBatchReport(row) {
    const checks = row.checks || [];
    openDialog(`批次校验报告 · ${row.batch_id}`, `<dl class="meta-list"><div class="meta-row"><dt>数据集</dt><dd>${escape(row.dataset_id)}</dd></div><div class="meta-row"><dt>validate</dt><dd>${badge(row.validate_status || row.status)}</dd></div><div class="meta-row"><dt>rejected_count</dt><dd style="color:${row.rejected_count ? 'var(--red)' : 'var(--green)'}">${row.rejected_count}</dd></div><div class="meta-row"><dt>回执</dt><dd class="code">${escape(row.receipt_id || '—')}</dd></div><div class="meta-row"><dt>交付状态</dt><dd>${badge(row.status)}</dd></div></dl>${checks.length ? `<h3>逐项校验结果</h3><div class="table-wrap"><table class="data-table"><thead><tr><th>校验项</th><th>结果</th><th>拒绝数</th><th>说明</th></tr></thead><tbody>${checks.map((check) => `<tr><td>${escape(check.layer || check.stage || check.name || '校验项')}</td><td>${badge(check.status || 'unknown')}</td><td>${number(check.rejected_count)}</td><td>${escape(check.detail || check.basis || '—')}</td></tr>`).join('')}</tbody></table></div>` : '<div class="alert" style="margin-top:15px">尚未运行 validate；报告只读，不允许在界面修改。</div>'}${row.reconciliation ? `<h3>manifest / ledger 对账</h3><pre class="code" style="display:block;white-space:pre-wrap;max-height:200px;overflow:auto">${escape(JSON.stringify(row.reconciliation, null, 2))}</pre>` : ''}<div class="alert" style="margin-top:15px">${escape(row.delivery_note)}</div>`, '关闭', async () => {});
  }
  async function renderVersions() {
    loading();
    const [ledger, datasets, batches] = await Promise.all([api('/ledger'), api('/datasets'), api('/batches')]);
    const items = ledger.versions || [];
    content.innerHTML = pageHead('版本与批次', '版本冻结留痕、门禁校验、修订记录与单元血缘统一追溯。') +
      (ledger.available ? `<div class="alert">已连接正式 S5 台账。历史版本只读，任何修正须创建新版本并记录修订原因。</div>` : `<div class="alert">当前未配置可用的正式台账，页面不生成模拟版本历史。可通过批次详情执行 manifest 对账。</div>`) +
      `<div class="grid-2 grid-equal"><div>${card('正式版本时间线', items.length ? `<div class="card-body"><div class="timeline">${items.map((row) => `<div class="timeline-item"><h3>${escape(row.dataset)} · ${escape(row.version)} ${badge(row.change_kind)}</h3><p>上一版本 ${escape(row.previous_version || '初始版本')} · 批次 ${escape(row.batch_id)}</p><p>${escape(row.reason || '未填写修订说明')} · ${date(row.created_at)}</p></div>`).join('')}</div></div>` : empty('正式台账暂无版本记录'), `${items.length} 个版本`)}</div><div>${card('批次校验与交付', batches.items.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>批次</th><th>数据集</th><th>validate</th><th>拒绝数</th><th>操作</th></tr></thead><tbody>${batches.items.map((row) => `<tr><td class="code">${escape(row.batch_id)}</td><td>${escape(row.dataset_id)}</td><td>${badge(row.status)}</td><td>${row.rejected_count}</td><td><button class="link" data-version-report="${escape(row.batch_id)}">校验报告</button></td></tr>`).join('')}</tbody></table></div>` : empty('尚未登记生产批次'), '<button class="button secondary small" id="versions-batches">进入批次管理</button>')}</div></div>` +
      card('管理库当前版本', `<div class="table-wrap"><table class="data-table"><thead><tr><th>数据集</th><th>名称</th><th>版本</th><th>轨道</th><th>管理库单元数</th><th>规范默认规模</th><th>当前状态</th></tr></thead><tbody>${flattenDatasets(datasets.groups).map((row) => `<tr><td class="code">${escape(row.dataset_id)}</td><td>${escape(row.spec_name || row.name)}</td><td>${escape(row.version)}</td><td>${badge(row.track)}</td><td>${number(row.total)}</td><td>${number(row.default_count)}</td><td>${row.version_locked ? badge('delivered') : badge('draft')}</td></tr>`).join('')}</tbody></table></div>`, '管理库与正式台账分开展示');
    document.querySelectorAll('[data-version-report]').forEach((button) => { button.onclick = async () => showBatchReport(await api(`/batches/${encodeURIComponent(button.dataset.versionReport)}`)); });
    document.getElementById('versions-batches').onclick = () => navigate('batches');
  }
  function openDialog(title, fields, submitLabel, onSubmit) {
    const dialog = document.getElementById('form-dialog');
    document.getElementById('dialog-title').textContent = title;
    document.getElementById('dialog-body').innerHTML = fields;
    document.getElementById('dialog-submit').textContent = submitLabel;
    document.getElementById('form-error').hidden = true;
    const form = document.getElementById('dialog-form');
    form.onsubmit = async (event) => {
      event.preventDefault();
      const submit = document.getElementById('dialog-submit');
      submit.disabled = true;
      try { await onSubmit(); dialog.close(); } catch (error) { const errorElement = document.getElementById('form-error'); errorElement.textContent = error.message; errorElement.hidden = false; } finally { submit.disabled = false; }
    };
    dialog.showModal();
  }
  function confirmDialog(title, description, onConfirm) { openDialog(title, `<div class="alert">${escape(description)}</div>`, '确认执行', onConfirm); }
  const input = (name, label, placeholder = '', required = true) => `<div class="form-field"><label for="field-${name}">${label}</label><input class="input" id="field-${name}" name="${name}" placeholder="${placeholder}" ${required ? 'required' : ''}></div>`;
  const BATCH_ID_PATTERN = /^B-\d{4}-\d{2}-\d{2}(-\d{2})?$/;
  const BATCH_ID_HINT = '格式：B-YYYY-MM-DD 或 B-YYYY-MM-DD-NN（同日多批次序号，两位数字）';
  const batchInput = (name, label, placeholder) => `<div class="form-field"><label for="field-${name}">${label}</label><input class="input" id="field-${name}" name="${name}" placeholder="${placeholder}" required pattern="B-\\d{4}-\\d{2}-\\d{2}(-\\d{2})?" title="${BATCH_ID_HINT}"></div>`;
  const ensureBatchId = (value, label) => { if (!BATCH_ID_PATTERN.test(value)) throw new Error(`${label}${BATCH_ID_HINT}`); return value; };
  const field = (name) => document.getElementById(`field-${name}`).value.trim();
  function newDataset() {
    openDialog('新建数据集', input('code', '数据集 ID', 'QA-D1') + input('name', '数据集名称', '检索与问答') + input('version', '初始版本', 'v0.1.0') + `<div class="form-field"><label>类型</label><select class="select" id="field-dimension"><option value="quality">QA / 知识质量</option><option value="security">SEC / 安全攻防</option></select></div><div class="form-field"><label>轨道</label><select class="select" id="field-track"><option>PRIVATE</option><option>PUBLIC</option></select></div><div class="form-field"><label>分组</label><select class="select" id="field-group"><option value="retrieval_qa">检索与回答</option><option value="security">安全攻防</option><option value="quality">知识质量</option></select></div>`, '创建草稿', async () => {
      await api('/datasets', { method: 'POST', body: JSON.stringify({ dataset_code: field('code'), name: field('name'), version: field('version'), dimension: field('dimension'), track: field('track'), group_name: field('group') }) });
      notify('数据集草稿已创建'); await renderDatasets();
    });
  }
  function editDataset(id) {
    openDialog(`编辑 ${id} 元信息`, input('name', '数据集名称', '', true), '保存修改', async () => {
      await api(`/datasets/${id}`, { method: 'PATCH', body: JSON.stringify({ name: field('name') }) });
      notify('数据集元信息已更新'); await renderDatasets();
    });
  }
  const fileInput = (name, label, required = true, accept = '.jsonl,.json') => `<div class="form-field"><label for="field-${name}">${label}</label><input class="input" type="file" id="field-${name}" name="${name}" accept="${accept}" ${required ? 'required' : ''}></div>`;
  const DELIVERY_FILE_FIELDS = [
    ['questions', 'questions.jsonl（题目）'], ['gold', 'gold.jsonl（金标）'],
    ['metadata', 'metadata.jsonl（元数据）'], ['provenance', 'provenance.jsonl（来源）'],
    ['validation_report', 'validation_report.json（审核汇总）'], ['manifest', 'manifest.json（清单）'],
  ];
  function uploadPackage() {
    openDialog('上传交付包登记批次', batchInput('batch', '批次编号', 'B-2026-12-01-01') + input('dataset', '数据集 ID', 'QA-D2') +
      DELIVERY_FILE_FIELDS.map(([name, label]) => fileInput(name, label)).join('') +
      fileInput('plan', 'plan.json（批次计划，可选；提供后自动登记）', false, '.json') +
      fileInput('policy', 'policy.json（审核策略，可选；提供后自动登记）', false, '.json') +
      `<div class="alert">六文件交付包将写入服务端受控目录 deliveries/{批次编号}，manifest 的 batch_id、dataset 会与登记信息核对。plan/policy 一并提供时自动完成批次登记，否则需由受控流程补齐后再登记。</div>`, '上传并登记', async () => {
      ensureBatchId(field('batch'), '批次编号：');
      const form = new FormData();
      form.append('dataset_code', field('dataset'));
      const pick = (name) => document.getElementById(`field-${name}`).files[0];
      [...DELIVERY_FILE_FIELDS.map(([name]) => name), 'plan', 'policy'].forEach((name) => {
        const picked = pick(name);
        if (picked) form.append(name, picked, picked.name);
      });
      const result = await uploadApi(`/batches/${encodeURIComponent(field('batch'))}/delivery-package`, form);
      notify(result.registered ? '交付包已写入受控目录并完成批次登记，请运行真实校验' : (result.note || '交付包已上传'));
      await renderBatches();
    });
  }
  function newBatch() {
    openDialog('登记生产批次', batchInput('batch', '批次编号', 'B-2026-12-01-01') + input('dataset', '数据集 ID', 'QA-D2') + input('plan', '受控计划文件（相对路径）', 'plan.json') + input('policy', '受控策略文件（相对路径）', 'policy.json') + `<div class="alert">批次编号${BATCH_ID_HINT}。文件必须已存在于服务端受控管线目录中。登记不会自动创建或通过证据。</div>`, '登记批次', async () => {
      ensureBatchId(field('batch'), '批次编号：');
      await api('/batches', { method: 'POST', body: JSON.stringify({ batch_id: field('batch'), dataset_code: field('dataset'), plan_file: field('plan'), policy_file: field('policy') }) });
      notify('生产批次已登记，请运行真实校验'); await renderBatches();
    });
  }
  function newQuarantine() {
    openDialog('登记隔离项', batchInput('batch', '关联批次', 'B-2026-12-01-01') + input('dataset', '数据集 ID', 'QA-D2') + input('units', '关联单元（逗号分隔，可选）', 'QA-D2-0001', false) + `<div class="form-field"><label>隔离原因</label><textarea class="textarea" id="field-reason" required></textarea></div>`, '登记隔离', async () => {
      ensureBatchId(field('batch'), '关联批次：');
      await api('/quarantine', { method: 'POST', body: JSON.stringify({ batch_id: field('batch'), dataset_code: field('dataset'), unit_refs: field('units') ? field('units').split(',').map((item) => item.trim()).filter(Boolean) : [], reason: field('reason') }) });
      notify('隔离项已登记'); await renderBatches();
    });
  }
  function resolveQuarantine(id, action) {
    const extra = action === 'rebatch' ? batchInput('newbatch', '新批次编号（不得与原批次相同）', 'B-2026-12-02-01') : '';
    openDialog(action === 'rebatch' ? '修复后新批次重入' : '确认废弃隔离项', `${extra}<div class="form-field"><label>处理说明</label><textarea class="textarea" id="field-reason" required></textarea></div><div class="alert">${action === 'rebatch' ? '新批次编号同批次编号规则，支持同日序号（B-YYYY-MM-DD-NN）。仅登记重入要求；新批次必须重新登记受控计划并通过 validate，不能恢复原隔离工件。' : '废弃隔离记录不删除历史版本，不修改正式台账。'}</div>`, '确认处理', async () => {
      if (action === 'rebatch') ensureBatchId(field('newbatch'), '新批次编号：');
      await api(`/quarantine/${id}/actions`, { method: 'POST', body: JSON.stringify({ action, new_batch_id: action === 'rebatch' ? field('newbatch') : null, reason: field('reason') }) });
      notify('隔离项处理结果已保存'); await renderBatches();
    });
  }
  function publishVersion(id) {
    openDialog('发布新版本', `<div class="form-field"><label>变更类型</label><select class="select" id="field-change"><option value="patch">patch · 等量替换/退役</option><option value="minor">minor · 扩容</option><option value="major">major · 金标或 Schema 重大修订</option></select></div><div class="form-field"><label>修订说明（必填）</label><textarea class="textarea" id="field-reason" required></textarea></div><div class="form-field"><label>审批人</label><input class="input" id="field-approver"></div><div class="form-field"><label><input type="checkbox" id="field-approval" style="width:auto;margin-right:6px">已完成双人审批（重大变更必需）</label></div><div class="alert">将调用现有版本发布规则，冻结当前版本并写入修订日志。</div>`, '确认发布', async () => {
      await api(`/datasets/${id}/versions`, { method: 'POST', body: JSON.stringify({ change_type: field('change'), cases_add: [], cases_retire: [], cases_revise: [], reason: field('reason'), approver: field('approver') || null, has_double_approval: document.getElementById('field-approval').checked }) });
      notify('新版本已按现有规则发布'); await renderDetail();
    });
  }
  async function runAction(path, success) {
    try { const result = await api(path, { method: 'POST', body: '{}' }); notify(result.status === 'rejected' || result.status === 'failed' ? `校验未通过：${(result.reasons || []).join('；') || result.error_message || '请查看门禁明细'}` : success, ['rejected', 'failed'].includes(result.status)); await renderBatches(); } catch (error) { notify(error.message, true); }
  }
  async function render() {
    document.querySelectorAll('.nav-item').forEach((button) => button.classList.toggle('active', button.dataset.nav === state.view || (state.view === 'detail' && button.dataset.nav === 'datasets')));
    document.getElementById('breadcrumb').textContent = `工作区 / ${titles[state.view]}`;
    try {
      if (state.view === 'dashboard') {
      const pending = data.quality.quarantine_pending;
      const badgeElement = document.getElementById('quarantine-badge');
      badgeElement.textContent = pending;
      badgeElement.hidden = !pending;
      await renderDashboard();
    }
      else if (state.view === 'datasets') await renderDatasets();
      else if (state.view === 'detail') await renderDetail();
      else if (state.view === 'batches') await renderBatches();
      else await renderVersions();
    } catch (error) { document.getElementById('connection-state').textContent = '后端连接异常'; failure(error); }
  }
  function navigate(view) { state.view = view; if (view !== 'detail') state.filters = {}; render(); }
  document.querySelectorAll('.nav-item').forEach((button) => { button.onclick = () => navigate(button.dataset.nav); });
  document.getElementById('mobile-menu').onclick = () => document.getElementById('sidebar').classList.toggle('open');
  document.querySelector('.brand').onclick = () => navigate('dashboard');
  document.getElementById('refresh').onclick = render;
  ['dialog-close', 'dialog-cancel'].forEach((id) => { document.getElementById(id).onclick = () => document.getElementById('form-dialog').close(); });
  render();
})();
