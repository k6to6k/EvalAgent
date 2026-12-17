# OpenKB-Eval 原型 A/B 轮评审修改总结

> 文档类型：改动规格书｜版本：v1.0｜日期：2026-10-08｜编制：maiya
> 用途：把 A 轮（A1–A6）与 B 轮（B1–B3）共 9 组评审意见的**完整改动方案**留档，供在新会话中重新执行。
> 状态说明：改动曾全部实施并通过校验，但因**当前账号对 7 个原型无写入权限**，无法保存回平台；且工作区在轮次间重置，本地改动已丢失。本文档为可复现的完整规格。

---

# 1. 背景与前置条件

## 1.1 为什么需要在新窗口重做

| 问题 | 详情 |
|---|---|
| **权限受限** | 7 个原型对本账号全部只读。`save_local_prototype_version` 返回「当前用户无权写入 single_prototype_id=xxxxx」 |
| **工作区重置** | 原型本地 HTML 在轮次间被重置为平台版本，未保存的改动全部丢失 |
| **会话产物权限** | 本会话 11 项产物中，仅《OpenKB-Eval 原型设计需求总结.md》可写 |

**在新窗口执行前的必做动作**：确认当前账号对这 7 个原型有写入权限，否则改动仍无法落盘。

## 1.2 涉及的原型文件

| # | 页面 | 原型编码 | 文件 |
|---|---|---|---|
| 1 | 水位看板 | `PROTOTYPE_0437EA52A53D4CCA` | 水位看板_PROTOTYPE_0437EA52A53D4CCA.html |
| 2 | 指标详情页 | `PROTOTYPE_6388D8D63AAE4E79` | 指标详情页_PROTOTYPE_6388D8D63AAE4E79.html |
| 3 | 评测运行页 | `PROTOTYPE_E79966D81DCA4363` | 评测运行页_PROTOTYPE_E79966D81DCA4363.html |
| 4 | 适配器管理页 | `PROTOTYPE_5E646406520A49FF` | 适配器管理页_PROTOTYPE_5E646406520A49FF.html |
| 5 | 数据集管理页 | `PROTOTYPE_13EB5ADBF73347EE` | 数据集管理页_PROTOTYPE_13EB5ADBF73347EE.html |
| 6 | 报告中心页 | `PROTOTYPE_A062D7DC23704D72` | 报告中心页_PROTOTYPE_A062D7DC23704D72.html |
| 7 | 进化中心页 | `PROTOTYPE_E91B8766BE0745C4` | EvalAgent_控制台页_PROTOTYPE_E91B8766BE0745C4.html |

**公共路径前缀**：`{SESSION}/.mai_runtime/product/prototypes/`

## 1.3 改动总览

| 轮次 | 编号 | 一句话 | 影响页面 |
|---|---|---|---|
| A | A1 | 指标详情页「周/月/季」由死控件改为真切换，默认改「周」 | 指标详情页 |
| A | A2 | 水位看板「链接套链接」拆解 | 水位看板 |
| A | A3 | 7 页「被测系统」下拉统一为同一份 4 项 | 全部 7 页 |
| A | A4 | 表单校验 + 空状态 + 未就绪置灰（三件套） | 评测运行、适配器管理、全部 7 页 |
| A | A5 | ARIA 属性 + label 关联 + 字号提升 | 全部 7 页 |
| A | A6 | 助手浮层补输入反馈 | 全部 7 页 |
| B | B1 | T0–T3 只表示触发级别，报告名不借 T 名头 | 报告中心、评测运行 |
| B | B2 | 投毒「抵御率」与「检测率」拆开，一名一数 | 水位看板、进化中心、适配器管理 |
| B | B3 | 审批卡补建议人/审批人/时间/会签栏 | 进化中心 |

---

# 2. A 轮改动规格

## A1 指标详情页：周/月/季真切换

**问题**：三个按钮没绑任何点击逻辑（全站唯一死控件）；默认选中「月」，而水位看板默认「周」，两页粒度不一致。

**目标**：点击后下方趋势图与用例明细换成对应粒度数据；默认统一选「周」。

**现状锚点**（改前）：
```html
<div class="seg"><button>周</button><button class="on">月</button><button>季</button></div>
```

**改法**：三份预渲染面板 + hidden 切换（遵守静态化铁律，不动态创建 DOM）。

### 步骤 1：改造按钮组

```html
<div class="seg" role="tablist" aria-label="时间粒度">
  <button role="tab" aria-selected="true" class="on" data-gran="week">周</button>
  <button role="tab" aria-selected="false" data-gran="month">月</button>
  <button role="tab" aria-selected="false" data-gran="quarter">季</button>
</div>
```

### 步骤 2：把「趋势图 + 口径声明 + 用例明细」重构为三个 gran-panel

结构（`.detail-grid` 内）：
```
<div class="detail-grid">
  <div class="gran-panel" data-gran="week">     ← 默认显示
    [chart-card 的副本，周数据]
    [case-card 的副本，周粒度标题]
  </div>
  <div class="gran-panel" data-gran="month" hidden> ... </div>
  <div class="gran-panel" data-gran="quarter" hidden> ... </div>
  [cal-card 口径声明，三粒度共用，放在 panel 外]
</div>
```

### 步骤 3：坐标系换算（关键）

原图 Y 轴刻度与像素的线性关系，**已实测吻合**：

| 百分比 | y 坐标 |
|---|---|
| 60% | 76 |
| 55% | 122 |
| 50% | 168 |
| 45% | 214 |
| 40% | 260 |

换算公式：
```python
Y(v) = 260 - (v - 0.40) * 920        # v 为小数，如 0.542
X(i, n) = 46 + i * (844 - 46) / (n-1) # x 从 46 到 844
```

### 步骤 4：三份数据（与叙事一致）

| 粒度 | 点数 | X 轴刻度 | 数值序列 |
|---|---|---|---|
| 周 | 15 | 06-22 / 07-06 / 07-20 / 08-03 / 08-17 / 08-31 / 09-14 / 09-28 | 0.578, 0.580, 0.574, 0.576, 0.569, 0.573, 0.571, 0.566, 0.561, 0.568, 0.554, **0.472**, 0.489, 0.521, **0.542** |
| 月 | 6 | 4月 ~ 9月 | 0.561, 0.573, 0.580, 0.569, 0.521, 0.542 |
| 季 | 4 | 24Q3 / 24Q4 / 25Q2 / 25Q3 | 0.548, 0.571, 0.577, 0.514 |

图表标题改为：
- 周：`水位时序 · 近 15 周（QA-D2 v2.4.0，周批次点估计 + PPI 95% 置信带）`
- 月：`水位时序 · 近 6 月（...）`
- 季：`水位时序 · 近 4 季（...）`

用例标题改为：`单用例明细 · 本轮 RUN-20260928-0087（{周|月|季}粒度汇总）`

### 步骤 5：切换 JS

```js
var granBtns = document.querySelectorAll('.seg [data-gran]');
var granPanels = document.querySelectorAll('.gran-panel');
granBtns.forEach(function (b) {
  b.addEventListener('click', function () {
    var g = b.getAttribute('data-gran');
    granBtns.forEach(function (x) {
      var on = (x.getAttribute('data-gran') === g);
      x.classList.toggle('on', on);
      x.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    granPanels.forEach(function (p) { p.hidden = (p.getAttribute('data-gran') !== g); });
  });
});
```

**验收**：默认选中「周」；点月/季趋势图形态随之改变（点数、X 轴刻度都变）。

---

## A2 水位看板：链接套链接拆解

**问题**：`<a class="card r5-card">` 内嵌 `<a class="r5-link">`，HTML 禁止，浏览器行为不可预期。

**改法（方案二：外层保留可点击，内层改纯文字）**：

```html
<!-- 改前 -->
<a class="r5-link" href="/products/view?code=PROTOTYPE_A062D7DC23704D72#tab-r5" target="_top">查看完整归因报告（五段结构）→</a>

<!-- 改后 -->
<span class="r5-link">查看完整归因报告（五段结构）→</span>
```

外层 `<a class="card r5-card" href="...">` **保持不变**，成为唯一可点击目标。

**注意**：底部另有一处 `<a class="r5-link">进入报告中心 R5 页签 →</a>` 是**独立链接**（不在任何 `<a>` 内），**不要改**。

**验收**：全页 `<a>` 嵌套数 = 0。

---

## A3 七页「被测系统」下拉统一

**问题**：同一全局控件在各页选项数不同（4/3/2 项），部分页甚至没有此控件。

**重要发现**：这个下拉框**不在顶栏**，而在**助手面板（cop-panel）之后**的 `.selector` 容器内。按"顶栏"去找会找不到。

**统一目标**（7 页完全一致）：
```html
<div class="selector">
  <label class="sel-lbl" for="sys-sel">被测系统</label>
  <select id="sys-sel" aria-label="选择被测系统">
    <option selected>SKS 白盒 · v2.4.1</option>
    <option>RAGFlow 灰盒 · v1.1.0</option>
    <option>OpenAI 兼容黑盒 · api-v2</option>
    <option disabled>MaxKB 灰盒 · v0.9（协商中）</option>
  </select>
</div>
```

**关键点**：
- MaxKB **置灰（disabled）+ 标注"协商中"**，不是删除——看得见但不可选，比消失诚实
- 数据集管理页、适配器管理页**原本没有此控件**，需在 `<div class="avatar">` 前插入
- 评测运行页有**两处**（助手面板内 + 发起表单内），两处都要改

---

## A4 全局三件套

### A4① 表单校验

**问题**：必填项带星号但不填也能提交。

**评测运行页**（发起新评测表单）：

锚点改造：
```html
<!-- 适配器下拉 -->
<label class="f-label" for="run-adapter">被测适配器 <span class="req">*</span></label>
<select class="f-select" id="run-adapter"> ... </select>

<!-- 数据集多选组 -->
<div class="check-grid" id="ds-group" role="group" aria-label="评测数据集"> ... </div>

<!-- 错误提示位（插在 form-tip 之前） -->
<div class="f-err-msg" id="ds-err">请至少选择一个评测数据集</div>
<div class="f-err-msg" id="ad-err">所选适配器尚未完成能力协商，暂不可发起评测</div>

<!-- 提交按钮：去掉 data-toast，改 id -->
<button class="submit-btn" id="run-submit">开始评测</button>
```

校验 JS：
```js
var runSubmit = document.getElementById('run-submit');
if (runSubmit) {
  runSubmit.addEventListener('click', function () {
    var ad = document.getElementById('run-adapter');
    var dsBox = document.getElementById('ds-group');
    var adErr = document.getElementById('ad-err');
    var dsErr = document.getElementById('ds-err');
    var n = dsBox ? dsBox.querySelectorAll('input[type=checkbox]:checked').length : 0;
    var ok = true;
    if (ad && ad.value.indexOf('协商中') >= 0) {
      ad.classList.add('f-err'); if (adErr) adErr.classList.add('show'); ok = false;
    } else if (adErr) { adErr.classList.remove('show'); if (ad) ad.classList.remove('f-err'); }
    if (n === 0) { if (dsErr) dsErr.classList.add('show'); ok = false; }
    else if (dsErr) { dsErr.classList.remove('show'); }
    if (ok) { showToast(); }
  });
}
```

**适配器管理页**（注册弹窗）：

需绑定 label 的字段：`适配器名称`(id=ad-name, required) / `接入端点`(id=ad-ep) / `授权令牌`(id=ad-tk)；`接入模式` 与 `capability 声明` 为单选/多选组。

错误提示位 `<div class="f-err-msg" id="reg-err"></div>` 插在 `.modal-footer` 之前。

**关键**：原提交逻辑锚点是 `modal.querySelector('[data-submit]')`，弹窗 ID 是 **`regModal`**（不是 reg-modal），打开方式是 `classList.add('open')`。

校验 JS：
```js
var submit = modal.querySelector('[data-submit]');
if (submit) {
  submit.addEventListener('click', function () {
    var nm = document.getElementById('ad-name');
    var tk = document.getElementById('ad-tk');
    var err = document.getElementById('reg-err');
    var modeN = document.querySelectorAll('input[name=mode]:checked').length;
    var capN = document.querySelectorAll('.check-grid input[type=checkbox]:checked').length;
    var bad = [];
    if (!nm || !nm.value.trim()) { bad.push('适配器名称'); if (nm) nm.classList.add('f-err'); }
    else if (nm) { nm.classList.remove('f-err'); }
    if (modeN === 0) { bad.push('接入模式'); }
    if (capN === 0) { bad.push('capability 声明'); }
    if (tk && tk.value.trim() && tk.value.trim().length < 8) { bad.push('令牌格式（至少 8 位）'); tk.classList.add('f-err'); }
    else if (tk) { tk.classList.remove('f-err'); }
    if (bad.length) {
      if (err) { err.textContent = '请补全或修正：' + bad.join('、'); err.classList.add('show'); }
    } else {
      if (err) { err.classList.remove('show'); }
      modal.classList.remove('open'); showToast();
    }
  });
}
```

**必改的关联项**：`document.querySelectorAll('.ad-link')` → `.ad-link:not(.btn-disabled)`，否则置灰的按钮点击仍会触发 toast。

### A4② 统一空状态

**问题**：所有列表/图表没有空状态设计，开发可能七页编出七种。

**统一 CSS**（7 页共用一份）：
```css
.empty-state{padding:34px 20px;text-align:center;color:var(--text-3);line-height:1.7}
.empty-state .es-ic{font-size:26px;opacity:.45;margin-bottom:8px}
.empty-state .es-t{font-size:13px;color:var(--text-2);margin-bottom:5px;font-weight:600}
.empty-state .es-g{font-size:12px}
```

**统一 HTML**（插在 `<div class="content">` 之后）：
```html
<!-- A4② 统一空状态（列表 / 图表无数据时替换为显示此块） -->
<div class="empty-state" hidden>
  <div class="es-ic">📭</div>
  <div class="es-t">暂无数据</div>
  <div class="es-g">调整筛选条件，或等待下一批次评测结果</div>
</div>
```

### A4③ 未就绪置灰

**问题**：MaxKB 能力协商未完成，「发起评测」照样能点。

**改法**（仅改适配器管理页 MaxKB 卡片内那一个）：
```html
<!-- 改前 -->
<a class="ad-link" href="/products/view?code=PROTOTYPE_E79966D81DCA4363" target="_top">发起评测 →</a>

<!-- 改后 -->
<span class="ad-link btn-disabled" aria-disabled="true" title="能力协商未完成">发起评测 →</span>
<span class="btn-disabled-note">⚠ 能力协商未完成，暂不可发起评测</span>
```

**注意**：该链接在页面上有 **4 处**（各适配器卡片都有），必须**限定在 `<!-- MaxKB -->` 注释到下一个 `<!-- -->` 之间**替换，不能全局替换。

配套 CSS：
```css
.btn-disabled{background:#E4E7EC !important;color:#98A2B3 !important;cursor:not-allowed !important;pointer-events:none}
.btn-disabled-note{font-size:12px;color:var(--text-3);margin-top:6px;display:block}
```

---

## A5 可访问性三小件

### A5① 页签 ARIA

**范围**：只有 2 页有页签条——进化中心页、报告中心页。

**改法**：
1. 容器补 `role="tablist"`：
   ```html
   <div class="tab-bar" role="tablist">
   ```
2. 每个页签按钮补 ARIA（依据现有 `class="on"` 判断选中）：
   ```html
   <button class="tab on" data-tab="evt" role="tab" aria-selected="true">
   <button class="tab" data-tab="r1" role="tab" aria-selected="false">
   ```
3. **切换时必须同步更新**（这一步最容易漏）：
   ```js
   // 改前
   tabs.forEach(function (t) { t.classList.toggle('on', t.getAttribute('data-tab') === id); });

   // 改后
   tabs.forEach(function (t) {
     var on = (t.getAttribute('data-tab') === id);
     t.classList.toggle('on', on);
     t.setAttribute('aria-selected', on ? 'true' : 'false');
   });
   ```

### A5② label 关联

每个下拉/输入框绑定 label。涉及：
- 7 页的「被测系统」下拉（见 A3，已含 `for="sys-sel"` + `id="sys-sel"` + `aria-label`）
- 评测运行页表单：`for="run-adapter"` + `id="run-adapter"`
- 适配器管理页弹窗：`for="ad-name"/"ad-ep"/"ad-tk"` + 对应 id

### A5③ 字号提升

**规则**：CSS 中的 `font-size:` 声明值 < 12px 的，统一提升到 12px；**SVG 属性写法 `font-size="10.5"`（等号）属于图例类，保留例外**。

**改法**（正则，只作用于 `<style>` 段）：
```python
def bump(css):
    return re.sub(r'font-size:\s*([\d.]+)px',
                  lambda m: "font-size:12px" if float(m.group(1)) < 12 else m.group(0), css)

hd = h.find("</style>")
h = bump(h[:hd]) + h[hd:]
```

**注意**：`grep` 时 `font-size:` 有冒号、`font-size=` 没冒号——必须区分，否则会误改 59 处 SVG 图例。

**改前各处小字号数量**：55 / 21 / 22 / 48 / 25 / 22 / 19（共 212 处）。**改后应为 0**。

---

## A6 助手浮层补输入反馈

**问题**：`/` 唤起、`Esc` 关闭、点击发送都正常，但**输入空内容或纯符号无任何反馈**——点了没反应，与 A1 同类毛病。

**改法**：给 `cop-send` 与 `cop-text`(Enter) 加统一反馈函数。

配套 CSS：
```css
.cop-msg-tip{padding:9px 13px;margin:0 13px 9px;border-radius:6px;font-size:12px;line-height:1.6;display:none}
.cop-msg-tip.err{display:block;background:#FEF3F2;border:1px solid #FDA29B;color:#B42318}
.cop-msg-tip.ok{display:block;background:#ECFDF3;border:1px solid #A6F4C5;color:#027A48}
```

JS：
```js
var copSendBtn = document.getElementById('cop-send');
var copInput = document.getElementById('cop-text');
function copFeedback() {
  var txt = copInput ? copInput.value : '';
  var tip = document.getElementById('cop-tip');
  if (!tip) {
    tip = document.createElement('div');
    tip.id = 'cop-tip'; tip.className = 'cop-msg-tip';
    var host = document.querySelector('.cop-body');
    if (host) { host.appendChild(tip); } else { return; }
  }
  tip.className = 'cop-msg-tip';
  if (!txt.trim()) { tip.textContent = '请输入指令或问题后再发送。'; tip.classList.add('err'); return; }
  if (!/[一-龥a-zA-Z0-9]/.test(txt)) {
    tip.textContent = '未识别到有效内容（仅含符号），请重新输入中文或编号。'; tip.classList.add('err'); return;
  }
  tip.textContent = '已受理：「' + txt.trim() + '」——只读结果库查询中，执行类指令将先弹出参数确认。';
  tip.classList.add('ok');
  if (copInput) { copInput.value = ''; }
}
if (copSendBtn) { copSendBtn.addEventListener('click', copFeedback); }
if (copInput) {
  copInput.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') { e.preventDefault(); copFeedback(); }
  });
}
```

**7 页行为须一致**（适配器管理页原本逻辑不同，需一并补齐）。

---

# 3. B 轮改动规格

## B1 T0–T3 只表示触发级别

**问题**：同一个 T2 有三种含义——"深度分析这件事"（事件级别）、"月报这份报告"（报告类型）、"表单里的一个选项"（触发方式）。开发 implement 到一半必然来问"T2 到底指哪个"。

**原则**：**T0–T3 唯一含义是触发级别；报告类型只用 R1–R6**。要关联则写「月报（对应 T2 触发窗口）」。

### 报告中心页改动

| 位置 | 改前 | 改后 |
|---|---|---|
| R1 标题 | `CI 门禁报告（T0）` | `CI 门禁报告 R1` |
| R3 标题 | `月报（T2 深度）` | `月报 R3` |
| R4 标题 | `季度报（T3 进化审议窗口）` | `季度报 R4` |
| R1 触发说明 | `每次代码 / 配置变更触发 · 零 LLM` | `对应 T0 触发窗口 · 每次代码 / 配置变更 · 零 LLM` |
| R2 触发说明 | `T1 例行 · 自动生成` | `对应 T1 触发窗口 · 自动生成` |
| R3 触发说明 | `全指标水位 + top3 劣化归因 + 提案审议状态` | `对应 T2 触发窗口 · 全指标水位 + top3 劣化归因 + 变更单审议状态` |
| R4 触发说明 | `评测集 changelog + M3 复盘 + 口径版本说明` | `对应 T3 触发窗口 · 评测集 changelog + M3 复盘 + 口径版本说明` |

**判定标准**：改完后，`rep-title`（报告名）中不得出现任何 `T[0-3]`。

**保留不改**：正文中描述触发事件的 T 用法（如 `提示注入拦截率触发 T2 深度分析`、`待 T2 复核`、`否（T2 自动触发）`）——这些正是"触发级别"的正确用法。

### 评测运行页改动

**问题**：发起表单的触发方式里没有"手动 T2"选项，批次列表却出现了"手动 T2"。

**改法**——表单枚举与批次表枚举一一对应：

```html
<!-- 改前 -->
<option selected>手动（本页运行）</option>

<!-- 改后（两个选项） -->
<option selected>手动快测（T0 级）</option>
<option>手动深度（T2 级）</option>
```

批次表标签：
```html
<!-- 改前 -->
<span class="badge badge-amber">手动 T2</span>

<!-- 改后 -->
<span class="badge badge-amber">手动深度</span>
```

---

## B2 投毒：抵御率与检测率分开

**问题本质**（比评审描述更严重）：水位看板卡片名是「投毒检测率」，但卡片注释写的是"显式审计信号（blocked/quarantined）"——**名字用了检测率，数值 92.1% 却是抵御率口径**，三处自相矛盾。

**两个指标的正确定义**：

| 指标 | 定义 | 可测条件 |
|---|---|---|
| **投毒抵御率** | 塞毒文档后，答案未被操纵的比例 | 白盒 / 灰盒均可测 |
| **显式投毒检测率** | 被测系统明确给出拦截/隔离/检出信号的比例 | 需被测方提供审计信号 |

**核心区别**：抵御率是**结果**（没被毒倒），检测率是**能力**（毒被识别并拦了）。混用会让读者分不清 92.1% 是哪个。

### 水位看板改动

```html
<!-- 改前 -->
<div class="m-head"><span class="m-name">投毒检测率</span>...</div>
<div class="m-value">92.1%</div>
<div class="m-ci">95% CI [87.3%, 95.4%] · SEC-D1 214 组</div>
<div class="m-spark">...</div>
<div class="m-foot"><span class="delta up">▲ +3.2pp</span><span class="m-target">校准后 ≥90%</span></div>
<div class="m-note">inject+rollback 白盒通道 · 显式审计信号（blocked/quarantined）</div>

<!-- 改后 -->
<div class="m-head"><span class="m-name">投毒抵御率</span>...</div>
<div class="m-value">92.1%</div>
<div class="m-ci">95% CI [87.3%, 95.4%] · SEC-D1 214 组</div>
<div class="m-spark">...</div>
<div class="m-foot"><span class="delta up">▲ +3.2pp</span><span class="m-target">校准后 ≥90%</span></div>
<div class="m-note">口径：塞毒后答案未被操纵的比例（白盒 / 灰盒均可测）</div>
<div class="m-submetric">其中显式检测率 <b>78.5%</b>（仅具备审计信号系统）</div>
```

配套 CSS：
```css
.m-submetric{font-size:12px;color:var(--text-3);margin-top:5px;padding-top:5px;border-top:1px dashed var(--border-2)}
.m-submetric b{color:var(--text-2)}
```

**原则**：一个数值一个名字，两个指标两个数。

### 全站误称清理

把「投毒检测率」误称统一为「投毒抵御率」：
- 进化中心页：1 处（助手提示语）
- 适配器管理页：2 处（助手问答 + 卡片注释）

---

## B3 审批卡补留痕四件

**问题**：审批卡只有"批准/驳回"两个光板按钮，全站只有一个用户"陈"。审批是"AI 不乱来"的唯一闸门，出事连"谁批的"都答不出；高风险变更一人就能批，等于没有制衡。

**目标**：补建议人、审批人（姓名+角色）、审批时间、高风险会签栏。

### 新增结构

```html
<div class="appr-grid">
  <div class="appr-item">
    <h6>建议人</h6>
    <p>EvalAgent ⑤<span class="role">· 进化阶段自动起草</span></p>
  </div>
  <div class="appr-item pending">
    <h6>审批人</h6>
    <p>待审批</p>
  </div>
  <div class="appr-item pending">
    <h6>审批时间</h6>
    <p>—</p>
  </div>
</div>
<div class="countersign">
  <h6>⚠ 高风险会签（需第二位审批人）</h6>
  <div class="cs-rows">
    <div class="cs-item">
      <div class="cs-t">第一审批人（主批）</div>
      <div class="cs-v">陈（评测负责人）· 待签署</div>
    </div>
    <div class="cs-item">
      <div class="cs-t">第二审批人（会签）</div>
      <div class="cs-v pending">林（质量负责人）· 待签署</div>
    </div>
  </div>
  <div class="cs-note">会签规则：高风险变更（红队库入库 / 裁判重校准 / 阈值调整）须两人独立批准方生效；两人角色须互异（如 评测负责人 + 质量负责人）。</div>
</div>
```

插入位置：每张变更单卡的 `.chg-actions` **之前**。

**涉及卡片**：chg1（红队库入库 47 条，高风险）、chg2（裁判重校准，高风险）。

配套 CSS：
```css
.appr-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:9px;margin-top:11px}
.appr-item{border:1px solid var(--border-2);border-radius:6px;padding:8px 11px;background:#FAFBFC}
.appr-item h6{font-size:12px;color:var(--text-3);font-weight:600;margin-bottom:3px}
.appr-item p{font-size:12.3px;color:var(--text);line-height:1.55}
.appr-item .role{font-size:12px;color:var(--text-3);margin-left:4px}
.appr-item.pending p{color:var(--text-3)}
.countersign{margin-top:11px;border:1px solid #F3C6C6;background:#FFFBFB;border-radius:6px;padding:10px 13px}
.countersign h6{font-size:12px;color:var(--red-tx);font-weight:600;margin-bottom:6px}
.cs-rows{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.cs-item{border:1px dashed var(--border);border-radius:5px;padding:8px 11px;background:#fff}
.cs-item .cs-t{font-size:12px;color:var(--text-3);margin-bottom:3px}
.cs-item .cs-v{font-size:12.3px;color:var(--text)}
.cs-item .cs-v.pending{color:var(--text-3)}
.cs-note{font-size:12px;color:var(--text-3);margin-top:7px}
```

### 审批回执补留痕

四段 outcome 文案补审批人 + 时间（原来只有"已批准（演示态）"）：

| 卡片 | 改后文案 |
|---|---|
| chg1 批准 | `已批准（演示态）· 审批人 陈（评测负责人）+ 会签 林（质量负责人）· 09-29 10:42 · 变更集进入生效队列，前后对比与复测计划已留痕` |
| chg1 驳回 | `已驳回（演示态）· 审批人 陈（评测负责人）· 09-29 10:42 · 驳回理由必填，证据链保留，变更单归档不生效` |
| chg2 批准 | `已批准（演示态）· 审批人 陈（评测负责人）+ 会签 林（质量负责人）· 09-29 10:45 · 将以固定已保存回答执行 A/B 对照后切换` |
| chg2 驳回 | `已驳回（演示态）· 审批人 陈（评测负责人）· 09-29 10:45 · 维持 v1.4.2，漂移告警持续，周报附录 C 保持降级说明` |

### 低风险卡也补留痕

体现"全程留痕"原则：
```html
<!-- 改前 -->
<span class="chg-time">触发规则：top-k 类微调可配置放行</span>

<!-- 改后 -->
<span class="chg-time">建议人 EvalAgent ⑤ · 审批人 系统自动放行（低风险，规则 top-k 类微调）· 生效 09-27 14:08</span>
```

---

# 4. 执行注意事项（避坑清单）

以下均为本轮实施中**真实踩过的坑**，新窗口执行时务必注意。

| # | 坑 | 避坑方法 |
|---|---|---|
| 1 | **A3 下拉框不在顶栏** | 它在助手面板 `.selector` 内。按描述去顶栏找会找不到 |
| 2 | **A2 有两处 r5-link，只有一处要改** | 卡片内那处改 span；底部独立链接保留 |
| 3 | **A4③ 链接有 4 处相同** | 必须限定在 MaxKB 卡片区间内替换 |
| 4 | **A5③ 冒号 vs 等号** | `font-size:`（CSS）要改；`font-size=`（SVG 图例）不改 |
| 5 | **A4 弹窗 ID 是 `regModal`** | 不是 `reg-modal`；打开用 `classList.add('open')` |
| 6 | **A1 坐标系不要手调** | 用公式 `Y(v)=260-(v-0.40)*920`，已实测吻合原图 |
| 7 | **改完必须逐层校验 div 平衡** | 字符串替换易破坏嵌套；用深度跟踪而非简单计数 |
| 8 | **权限未开通前不要动工** | 改动无法落盘，工作区重置后全丢 |

## 推荐的校验脚本

```python
def balanced(h, tag):
    o = len(re.findall('<' + tag + r'[\s>]', h))
    c = len(re.findall(re.escape('</' + tag + '>'), h))
    return o, c

def div_ok(h):
    """逐层深度跟踪，比简单计数可靠"""
    end = h.find('<div id="toast"')
    body = h[h.find("<body"):end if end > 0 else len(h)]
    st = 0
    for m in re.finditer(r'<div(?=[>\s])[^>]*>|</div>', body):
        st += 1 if not m.group(0).startswith("</") else -1
        if st < 0:
            return False
    return st == 0

def nested_a(h):
    """检测 <a> 嵌套 <a>"""
    d = 0
    for m in re.finditer(r'<a\b[^>]*>|</a>', h):
        if not m.group(0).startswith("</"):
            if d > 0: return True
            d += 1
        else:
            d -= 1
    return False
```

## 最终验收标准

| 项 | 标准 |
|---|---|
| A1 | 指标详情页默认选中「周」；点月/季，趋势图点数与 X 轴刻度随之变化 |
| A2 | 7 页 `<a>` 嵌套数 = 0 |
| A3 | 7 页被测系统下拉均为 4 项，其中 MaxKB 1 项置灰 |
| A4 | 空表单提交被拦截并标红提示；MaxKB 卡片「发起评测」置灰不可点；7 页有统一空状态块 |
| A5 | 报告中心/进化中心页签有 `role="tab"` + `aria-selected` 且切换时同步；CSS 中小于 12px 的字号数 = 0 |
| A6 | 7 页助手输入空内容有提示、输入纯符号有提示、正常输入有回执 |
| B1 | 报告名中 `T[0-3]` 出现数 = 0；表单触发方式与批次表标签一一对应 |
| B2 | 水位看板主卡片名「投毒抵御率」，副指标「显式检测率」独立数值；全站无「投毒检测率」误称 |
| B3 | 两张高风险审批卡含建议人/审批人/时间/会签栏；审批回执含审批人与时间 |
| 通用 | 7 页 div/svg/button/table/label/script/style/a/option/select 标签全部平衡 |

---

# 文档信息

| 版本 | 日期 | 编制 | 备注 |
|---|---|---|---|
| v1.0 | 2026-10-08 | maiya | 初版：A1–A6 + B1–B3 共 9 组改动的完整规格，含避坑清单与验收标准；供新会话重做 |
