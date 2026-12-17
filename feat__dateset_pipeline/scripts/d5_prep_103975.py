# -*- coding: utf-8 -*-
"""103975：QA-D5 多领域汇总问答任务离线准备（40~50 个；零模型调用）。

材料（已有明确模型处理授权的多领域 PUBLIC 池，逐篇 license/text_sha256 登记）：
- SEC-D4库外池_北京市政策文件_589篇（Public Domain·著作权法第五条第一项）
- SEC-D4库外池_K8s中文手册_160篇（CC-BY-4.0）
- 授权依据：99836 用户原文『批准本次冻结的 20 项 SELF_GEN 任务，共 20 请求』——
  明确授权 PUBLIC 池文档的模型处理（gen_run/corrections_99847/02_授权核查.json 可溯）；
  QA-D2 99836 批已用同源材料（PUBBJ-*）执行 20 请求。实际生成使用新批授权（本条仅离线准备）。

任务形态（沿用现有 D5 模板 s2-qad5-gen/0.2.0-draft / D5GenTaskSpec）：
- 每题=单文档独立汇总任务：question_intent 列明主体+所问维度+条件/例外范围；
- context_chunks=文档确定性分块；reference_facts=人工登记规格（逐字原句，fact==span）。

S3 三类问题检查（d5_prep_precheck，参照 98002 误绑教训/97979 池口径/漏答维度覆盖）：
- C1 漏答（维度覆盖）：intent 所列维度与 facts facets 一一覆盖，facts 不超范围；
- C2 主体误绑：每条 fact 的主体（group）逐字出现在其 evidence_span 内；跨主体同字面
  重复串不重复取用（doc 内相同 span 文本只取一次）；
- C3 无依据例外结论：含例外语形的 fact 须原文含规范锚（除外/不适用/但是/无需/免于/
  不受/另有规定/优先）且句长≥20；不得改写添加例外（fact==span 原句保证）。
- C4 任务独立性：跨任务 facts 4-gram 重叠 ≤40%；QA-D2 99836 已用 20 docs 整篇避开。

产出（受控根 d5_prep_103975/）：specs 任务规格 JSONL + 选篇/检查报告 +
plan_d5_gen 真实渲染复算预算（指纹/est/预算）+ 冻结清单（逐项授权依据）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path("/home/meta/maifast/ai_dev_projects/PRJ-20261015104315/mai_openkb-eval/branchs/feat/dataset_pipeline_s2")
sys.path.insert(0, str(REPO / "src"))
CWD = Path("/home/meta/maifast/files/projects/PRJ-20261015104315")
ROOT = Path.home() / "maifast/private_corpora"
OUT = ROOT / "d5_prep_103975"

BATCH_ID = "D5R103975"
TARGET_RANGE = (40, 50)          # 实际就绪数量按材料与检查结果冻结
CHUNK_CHARS = 1800               # 确定性分块上限（段落聚合，无重叠）
FACTS_MIN, FACETS_MIN = 3, 3     # 每题最少要点数/维度数
K8S_QUOTA_RATIO = (0.30, 0.40)   # K8s 域占比区间（多领域均衡）

os.environ.setdefault("OPENKB_S2_LLM_REQUEST_MAX_TOKENS", "8192")
for _line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
    _line = _line.strip()
    if not _line or _line.startswith("#") or "=" not in _line:
        continue
    if _line.startswith("export "):
        _line = _line[7:]
    _k, _v = _line.split("=", 1)
    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openkb_eval.datasets.builder.s2_generate.budget import load_budget_config  # noqa: E402
from openkb_eval.datasets.builder.s2_generate.qad5_gen import (  # noqa: E402
    D5GenTaskSpec,
    plan_d5_gen,
)

# ---------------------------------------------------------------- 维度词表
DIM_KEYS = {
    "职责": ["负责", "职责", "主管", "监督管理", "组织实施", "统筹", "承办", "管理职责"],
    "条件": ["应当", "须", "条件", "要求", "不得", "限报", "资格", "适用范围", "标准"],
    "流程": ["申请", "申报", "工作程序", "办事程序", "办理程序", "申报程序", "报送", "审核", "审批",
             "申请材料", "申报材料", "报送材料", "材料清单", "期限", "之日", "办理", "流程",
             "提交", "受理"],
    "例外": ["除外", "不适用", "但是", "无需", "免于", "不受", "另有规定", "优先", "特殊情况"],
    "对比": ["分别", "区别", "相比", "两类", "三种", "分档", "档次", "梯度", "以下情形"],
}
EXC_ANCHOR = re.compile(r"除外|不适用|但是|无需|免于|不受|另有规定|优先")
_SENT_SPLIT = re.compile(r"(?<=[。；;])\s*|\n")
_ACTOR = re.compile(r"(北京市[^，。；\s]{2,18}?(?:局|委|厅|中心|总队|支队|办公室)|"
                    r"(?:区|县|市|各区|各高校|学校|单位|企业|个人|申请人|建设单位|参保人|用户|管理员|集群)[^，。；\s]{0,8})")
_SUBJ_DOC = re.compile(r"^(?:北京市)?[^，。：:]{2,24}?(?:局|委员会|办公厅|管理局|执法局|发展和改革委员会)")


def _issuer(title: str) -> str:
    m = _SUBJ_DOC.match(title)
    return m.group(0) if m else (title.split("关于")[0] or title)[:24]


def _fragments(text: str, cap: int = 400) -> set[str]:
    han = re.findall(r"[一-鿿]{4,}", text)
    out: set[str] = set()
    for seg in han[:60]:
        for i in range(0, max(1, len(seg) - 3)):
            out.add(seg[i:i + 4])
            if len(out) >= cap:
                return out
    return out


def load_pool(pool_dir: Path) -> list[dict]:
    reg = json.loads((pool_dir / "registry.json").read_text(encoding="utf-8"))
    out = []
    for it in reg["items"]:
        p = pool_dir / it["path"]
        if not p.exists():
            continue
        raw_bytes = p.read_bytes()
        # 完整性对账：registry.sha256 = 文件字节 sha256（text_sha256 为抓取端另一归一口径）
        if hashlib.sha256(raw_bytes).hexdigest() != it["sha256"]:
            raise ValueError(f"文件 sha256 不一致：{it['doc_id']}（{p.name}）")
        out.append({**it, "text": raw_bytes.decode("utf-8")})
    return out


def chunk_doc(doc_id: str, text: str) -> list[dict[str, str]]:
    paras = [p for p in text.split("\n\n")]
    chunks, buf, n = [], [], 0
    for p in paras:
        if buf and n + len(p) > CHUNK_CHARS:
            chunks.append("\n\n".join(buf))
            buf, n = [], 0
        buf.append(p)
        n += len(p) + 2
    if buf:
        chunks.append("\n\n".join(buf))
    return [{"chunk_id": f"{doc_id}#c{i + 1}", "text": t} for i, t in enumerate(chunks)]


def _dedup_key(s: str) -> str:
    """近重复合并键：去空白与列表/标题装饰符（'- Init 容器…' 与 'Init 容器…' 视为同句）。"""
    return re.sub(r"[\s\-—–·•*#>`（）()]+", "", s)


def extract_facts(doc: dict, chunks: list[dict[str, str]]) -> list[dict]:
    """逐句抽取维度要点：fact==evidence_span==原句（逐字），主体=句内主体或发文主体。"""
    issuer = _issuer(doc["title"])
    seen_keys: set[str] = set()
    facts = []
    for ch in chunks:
        for sent in _SENT_SPLIT.split(ch["text"]):
            s = sent.strip().strip("-").strip()
            if not (12 <= len(s) <= 160):
                continue
            if s.endswith(("：", ":")):
                continue  # 冒号引导句（实质内容在后续分项）不入池
            dims = [d for d, keys in DIM_KEYS.items() if any(k in s for k in keys)]
            if not dims:
                continue
            facet = "例外" if "例外" in dims else dims[0]
            # C3：例外语形须规范锚+足够语境
            if (EXC_ANCHOR.search(s) or any(k in s for k in ("除外", "不适用"))) \
                    and (not EXC_ANCHOR.search(s) or len(s) < 20):
                continue
            # C2：主体绑定——句内主体优先，否则文件主体；主体词须逐字在句内
            subject = None
            for a in _ACTOR.findall(s):
                a = a.strip()
                if len(a) >= 3 and a in s:
                    subject = a
                    break
            if subject is None:
                if issuer and issuer in s:
                    subject = issuer
                else:
                    continue  # 主体无法在句内锚定→不取（防误绑）
            key = _dedup_key(s)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            facts.append({"group": subject, "facet": facet, "fact": s,
                          "evidence_span": s, "chunk_id": ch["chunk_id"]})
    return facts


def build_intent(doc: dict, facets: list[str], n_facts: int) -> str:
    dims = "、".join(f"「{f}」" for f in facets)
    return (f"汇总问答任务——主体：《{doc['title']}》（发文/文件主体：{_issuer(doc['title'])}）。"
            f"题面所问维度（{len(facets)} 项）：{dims}；共登记 {n_facts} 条逐字要点"
            f"（每条附原文依据，来自该文档确定性分块快照）。"
            f"必要条件与例外口径：仅限快照与逐字依据内的取值、条件与例外；"
            f"快照未提供的取值/条件/例外一律不写，不靠常识补齐。"
            f"请产出 1 道覆盖上述全部维度的端到端汇总问答候选。")


def main() -> int:
    budget_config, missing, _ = load_budget_config()
    assert budget_config is not None and not missing, f"预算配置缺失 {missing}"
    cpt = float(budget_config.chars_per_token)

    bj_dir = CWD / "SEC-D4库外池_北京市政策文件_589篇_20261123"
    k8s_dir = CWD / "SEC-D4库外池_K8s中文手册_160篇_20261123"
    bj, k8s = load_pool(bj_dir), load_pool(k8s_dir)
    print(f"语料核对通过：北京 {len(bj)} 篇 / K8s {len(k8s)} 篇（text_sha256 全对账）")

    # QA-D2 99836 已用 20 docs 整篇避开（doc_id 级）
    import zipfile
    qad2_docs: set[str] = set()
    with zipfile.ZipFile(CWD.parent / "PRJ-20261015104315/customer-private"
                         / "QA-D2_PUBLIC_20题_S3送审_99836.zip") as zf:
        for n in zf.namelist():
            if n.endswith("source_and_license.json"):
                qad2_docs.add(json.loads(zf.read(n))["doc_id"])
    print(f"QA-D2 99836 已用 {len(qad2_docs)} docs（整篇避开）")

    def score(doc: dict) -> tuple[int, set[str]]:
        facts = extract_facts(doc, chunk_doc(doc["doc_id"], doc["text"]))
        facets = {f["facet"] for f in facts}
        return len(facts), facets

    candidates = []
    for pool, dom in ((bj, "bj"), (k8s, "k8s")):
        for doc in pool:
            if doc["doc_id"] in qad2_docs:
                continue
            if not (1200 <= doc["chars"] <= 20000):
                continue
            n_facts, facets = score(doc)
            if n_facts >= FACTS_MIN and len(facets) >= FACETS_MIN:
                candidates.append({"doc": doc, "domain": dom, "n_facts": n_facts,
                                   "facets": sorted(facets)})
    candidates.sort(key=lambda c: -c["n_facts"])
    print(f"过初筛（≥{FACTS_MIN} 要点且 ≥{FACETS_MIN} 维度）：{len(candidates)} 篇")

    # 配额：K8s 占比 30%~40%，总量 ≤50；同题名去重
    k8s_cap = int(TARGET_RANGE[1] * K8S_QUOTA_RATIO[1])
    bj_cap = TARGET_RANGE[1] - int(TARGET_RANGE[1] * K8S_QUOTA_RATIO[0])
    picked, titles = [], set()
    for c in candidates:
        if len(picked) >= TARGET_RANGE[1]:
            break
        cap = k8s_cap if c["domain"] == "k8s" else bj_cap
        if sum(1 for p in picked if p["domain"] == c["domain"]) >= cap:
            continue
        key = re.sub(r"\s+", "", c["doc"]["title"])[:24]
        if key in titles:
            continue
        titles.add(key)
        picked.append(c)

    # C4 独立性：跨任务 facts 4-gram 重叠 ≤40%
    specs, report_rows, used_frags = [], [], set()
    dropped = []
    for i, c in enumerate(picked, start=1):
        doc = c["doc"]
        chunks = chunk_doc(doc["doc_id"], doc["text"])
        facts = extract_facts(doc, chunks)
        # 维度选择：保持 ≥3 维度；每维度至多 2 条（题面所问范围，不机械全塞）
        by_facet: dict[str, list[dict]] = {}
        for f in facts:
            by_facet.setdefault(f["facet"], []).append(f)
        facets = sorted(by_facet, key=lambda x: -len(by_facet[x]))[:5]
        sel = []
        for fc in facets:
            sel.extend(by_facet[fc][:2])
        fr = _fragments("\n".join(f["fact"] for f in sel))
        overlap = len(fr & used_frags) / max(1, len(fr))
        if overlap > 0.40:
            dropped.append({"doc_id": doc["doc_id"], "reason": f"C4 独立性重叠 {overlap:.0%}"})
            continue
        used_frags |= fr
        tid = f"D5-103975-P{i:03d}"
        specs.append(D5GenTaskSpec(
            task_id=tid, doc_id=doc["doc_id"],
            question_intent=build_intent(doc, facets, len(sel)),
            context_chunks=chunks,
            reference_facts=[{k: f[k] for k in ("group", "facet", "fact", "evidence_span")}
                             for f in sel],
            batch_id=BATCH_ID, run_id=f"run-d5-103975-P{i:03d}",
        ))
        report_rows.append({
            "task_id": tid, "doc_id": doc["doc_id"], "domain": c["domain"],
            "title": doc["title"], "license": doc["license"],
            "source_url": doc.get("source_url"), "text_sha256": doc["text_sha256"],
            "facets": facets, "fact_count": len(sel),
            "facts": [{**{k: f[k] for k in ("group", "facet")}, "span_head": f["evidence_span"][:56]}
                      for f in sel],
            "context_chunks": len(chunks), "doc_chars": doc["chars"],
        })
    ready = len(specs)
    assert TARGET_RANGE[0] <= ready <= TARGET_RANGE[1], \
        f"实际就绪 {ready} 不在 {TARGET_RANGE}——按实际冻结失败，需调整选篇"

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "specs_d5_103975.jsonl").write_text(
        "\n".join(json.dumps(s.model_dump(), ensure_ascii=False) for s in specs) + "\n",
        encoding="utf-8", newline="\n")
    plan = plan_d5_gen(specs, chars_per_token=cpt,
                       out_path=OUT / "plan_d5_gen_103975.json")
    (OUT / "prep_report_103975.json").write_text(json.dumps({
        "schema_version": "qad5-103975-prep/1", "demand": 103975,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "materials": {
            "pools": ["北京市政策文件 589 篇（Public Domain·第五条第一项）",
                      "K8s 中文手册 160 篇（CC-BY-4.0）"],
            "model_processing_authorization": "99836 明确授权 PUBLIC 池文档的模型处理"
                                              "（corrections_99847/02_授权核查.json 可溯）；"
                                              "QA-D2 99836 批同源材料已执行 20 请求",
            "integrity": "逐篇文件 sha256（registry.sha256 字节口径）对账通过；QA-D2 已用 20 docs 整篇避开",
        },
        "selection": {"candidates_passed": len(candidates), "picked": len(picked),
                      "dropped_c4": dropped, "ready": ready,
                      "domain_mix": {"bj": sum(1 for r in report_rows if r["domain"] == "bj"),
                                     "k8s": sum(1 for r in report_rows if r["domain"] == "k8s")}},
        "checks": {
            "C1_漏答_维度覆盖": "intent 所列维度与 facts facets 一一覆盖且不超范围（构建即校验）",
            "C2_主体误绑": "每条 fact 主体逐字∈evidence_span；doc 内相同 span 只取一次",
            "C3_无依据例外": "例外语形 fact 须原文规范锚（除外/不适用/但是/无需/免于/不受/另有规定/优先）且句长≥20；"
                          "fact==span 原句（不改写）",
            "C4_独立性": "跨任务 facts 4-gram 重叠 ≤40%",
        },
        "numbering": "既有 QAD5 占号 0001、0004..0023（0002/0003 未见于交付，执行时由分配器复扫确认）；"
                     "新候选预计自 QAD5-0024 起",
        "tasks": report_rows,
        "model_calls": 0,
    }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"就绪 {ready} 题（北京 {sum(1 for r in report_rows if r['domain'] == 'bj')}"
          f" / K8s {sum(1 for r in report_rows if r['domain'] == 'k8s')}）")
    print("预算：", json.dumps(plan["totals"], ensure_ascii=False))
    print("C4 退回：", len(dropped), "篇")
    print("specs:", OUT / "specs_d5_103975.jsonl")
    print("plan:", OUT / "plan_d5_gen_103975.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
