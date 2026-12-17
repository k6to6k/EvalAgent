"""QA-D1 候选题生成 Prompt 模板（S2 → Provider 的唯一提示词来源）。

设计约束（需求 83916【2】【3】）：
- 模型只负责：题面 question、2-3 个同义变体 paraphrases、证据片段 span 与
  相关度草案 grade（2/3）、难度草案 difficulty；
- case_id / dataset_id / source / evaluation_k 由代码注入，Prompt 明确告知模型
  不要输出这些字段，模型不得决定编号或伪造来源标记；
- 只允许使用输入证据文档（doc_id + 原文），禁止引用未提供的文档或编造片段；
- 证据材料不足时允许且鼓励返回 cannot_generate，不强行出题；
- scenario 由 S1 直通（映射未决），Prompt 仅作上下文提示，不要求模型改写。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from openkb_eval.datasets.builder.s2_generate.input_adapter import SeedContext

PROMPT_TEMPLATE_ID = "qa_d1_question_gen"
#: 0.6.0（111070，S2 分支重建 111257）：结合 S3 第一批（13169-13171）与第二批
#: （13202）退回反馈新增硬性规则 9-12——要点贴合证据原文直引（保留否定/例外/
#: 条件/数值单位）、要点只答所问（不加未问的目的/日期/背景）、枚举拆分与不重复、
#: 证据不足收窄或拒出。历史：0.5.0 新增规则 8（同义改写口径保留，86644）。
PROMPT_TEMPLATE_VERSION = "0.8.0"

COMPARISON_SCOPE_RULE = (
    "对比并列句只有在拆开后每条仍保留适用事项、主体、条件和例外时才分写；"
    "若后半句省略共同范围或主语，且题面问完整对比，直接保留一条完整原句。"
    "涉及多个角色时，不单列无主体的通用期限；将期限和适用角色写在一起并逐条引用证据。"
    "题设标签和推导结论不写入答案要点，不为凑条数而拆分或扩写。"
    "每条只评分一个必要事实，多问时逐问对应；不把题面未问的背景、其他适用情形或后续义务计分。"
    "不单列以冒号结尾的列表引导语；列举条款时写清本题适用的具体项及其共同前提。"
    "避免以上述、前款、其中等未解析指代开头；用有证据支持的完整表述。"
)

#: FakeProvider 依赖的证据行标记（非稳定接口，仅测试替身解析用）
EVIDENCE_LINE_PREFIX = "[EVIDENCE]"

_QA_D1_PROMPT_TEMPLATE = """你是知识库评测数据集的出题助手。请基于下方给出的证据文档，出一道单跳检索题（QA-D1 同域检索集）。

## 输入
场景标签（保留原值，不要改写）：{scenario}
证据文档（只允许使用以下文档，{evidence_count} 篇；正文完整给出）：
{evidence_block}

## 输出要求
仅输出一个 JSON 对象，不要输出其他文字或代码块标记，字段如下：
- "status": "generated" 或 "cannot_generate"
- "question": 题面（1-8192 字符；单跳，答案须能从证据文档中检索到）
- "paraphrases": 2-3 句同义变体（不得与 question 重复；必须遵守硬性规则 8 的口径保留要求）
- "evidence": 数组，每个元素 {{"doc_id": <必须是上面给出的 doc_id>, "span": <必须是该文档原文中的连续片段>, "grade": 3 或 2>}}
- "difficulty": "easy" / "medium" / "hard" 之一
- "answer_points": 1-4 条自然语言答案要点数组，每个元素
  {{"point": <要点文字，独立可读>, "doc_id": <依据文档，必须是给出的 doc_id>,
  "span": <该要点在依据文档原文中的逐字片段>}}
- "reason": 仅 status=cannot_generate 时给出，说明材料为何不足

## 硬性规则
0. **grade 判定标准**：grade=3 表示该文档/片段**直接支持当前问题的答案**（含答案
   本身或其直接表述）；grade=2 表示**回答该问题所必需的配套证据**（如前提、分档
   规则、计算依据），但片段本身不含问题的直接答案。**文档包含其他无关流程或条款
   不影响其作为直接证据判为 3**——只看所选 span 是否直接支撑答案。每篇 gold 文档
   按其自身作用独立评级，不要统一标同一个值；
1. 只能引用上述证据文档；span 必须逐字取自对应文档原文；
2. **题面必须独立可理解**：不依赖、不出现任何内部标识（doc_id、chunk_id、
   文档编号、“第 N 篇文档”等指代），脱离本次输入也能读懂；
3. **span 必须是完整语义片段**（完整句子或自然子句），能独立支撑题意与答案，
   禁止机械截取开头前 N 个字符；
4. 证据材料不足以出一道高质量单跳题时，返回 {{"status": "cannot_generate", "reason": "..."}}，不要强行出题；
5. 不要输出 case_id、dataset_id、source、evaluation_k 等编号与来源字段——它们由系统负责；
6. 不要编造文档、数据或来源信息；
7. answer_points 每条要点都必须有输入证据依据（doc_id + 逐字 span），
   只能陈述证据原文支持的内容，不得推测或补充证据外信息；
8. **同义改写必须保留原问题的主体、范围、条件和时间口径**，不得扩大、缩小
   或替换任何限定。证据原文使用的口径不得泛化——例如原文写"本公司司龄／
   在本公司入职年限"时，改写不得说成"累计工龄／总工龄"；证据原文未规定的
   情形（如司龄不足一年如何处理）不得在题面或改写中补造规则。
9. **答案要点贴合证据原文**：每条 point 尽量使用其 span 原文的直接表达
   （连续片段）；概括时不得改变原文口径。原文中的否定与例外（不含、不得、
   不予、除外、无需、之外等）、适用条件、数值与单位必须原样保留在要点中；
   否定内容保持在原句形态（含原文括注），不要拆成脱离主语或对象的孤立短句。
10. **要点只答所问**：answer_points 仅回答 question 所问的内容；题面未问的
    制定目的、通过日期、施行日期、文件背景等不得写入要点；题面分多问时
    要点逐问覆盖，任何要点不得超出题面任何一问的范围。
11. **枚举拆分与不重复**：答案为多项枚举时拆成多条要点，每条自带必要的主语
    或对象、独立可读；不得输出两条内容重复的要点，不得输出缺主语的孤立
    子句（如仅"计重收费为 0.08 元/吨·公里"而无适用对象）。
12. **证据不足收窄或拒出**：证据无法完整回答题面所问时，先收窄题面至证据
    可支撑的范围再出题，或返回 cannot_generate；不得靠改写题面或要点掩盖
    证据缺口。
13. **对比要点独立可读**：""" + COMPARISON_SCOPE_RULE


def render_qa_d1_prompt(context: SeedContext) -> str:
    """渲染 QA-D1 出题 Prompt；evidence_block 每篇文档带可解析的 doc_id 行标记。"""
    lines: list[str] = []
    for doc_id in context.doc_ids:
        text = context.doc_texts[doc_id]
        lines.append(f"{EVIDENCE_LINE_PREFIX} doc_id={doc_id}")
        lines.append(text)
        lines.append("")
    evidence_block = "\n".join(lines).rstrip()
    return _QA_D1_PROMPT_TEMPLATE.format(
        scenario=context.seed.scenario,
        evidence_count=len(context.doc_ids),
        evidence_block=evidence_block,
    )


def fingerprint_prompt(prompt: str) -> str:
    """Prompt 内容指纹（sha256），用于溯源与确定性校验。"""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


REQUEST_ARCHIVE_SCHEMA_VERSION = "s2-request-archive/1"
REQUEST_ARCHIVE_DIRNAME = "request_archive"


def archive_request_body(
    *,
    output_dir: str | Path,
    run_id: str,
    seed_id: str,
    call_index: int,
    prompt: str,
    model: str,
    temperature: float,
    seed_param: int,
    attempt_id: str | None = None,
) -> dict[str, object]:
    """96730：发送前持久化最终请求体及 SHA（fail-closed 的留痕面）。

    - 落盘内容仅为待发送 prompt 正文与参数摘要——**不含鉴权密钥、请求头凭据
      或任何环境配置值**（密钥只存在于进程环境，96246 口径：已配置不打印）；
    - 交付策略：原件仅存受控存储（output_dir 所在受控根）；普通交付只提供
      脱敏版，原件与脱敏摘要分开，脱敏副本不能用于复算 SHA/摘要；
    - 写盘任何 OSError 向上抛出（调用方据此中止发送）——避免再出现
      "只有指纹无法复现"的留痕缺口（96462/96698 勘误登记）。
    """
    arc = Path(output_dir) / REQUEST_ARCHIVE_DIRNAME
    arc.mkdir(parents=True, exist_ok=True)
    stem = f"{run_id}_{seed_id}_c{call_index:02d}"
    body_path = arc / f"{stem}_request_body.txt"
    body_path.write_text(prompt, encoding="utf-8", newline="")
    sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    (arc / f"{stem}_request_body.sha256").write_text(f"{sha}  {body_path.name}\n", encoding="utf-8")
    meta: dict[str, object] = {
        "schema_version": REQUEST_ARCHIVE_SCHEMA_VERSION,
        "stage": "pre_send",
        "run_id": run_id,
        "seed_id": seed_id,
        "attempt_id": attempt_id,
        "call_index": call_index,
        "request_body_file": body_path.name,
        "request_body_sha256": sha,
        "request_body_chars": len(prompt),
        "prompt_fingerprint": fingerprint_prompt(prompt),
        "model": model,
        "temperature": temperature,
        "seed": seed_param,
        "archived_at": datetime.now(tz=timezone.utc).isoformat(),
        "policy": (
            "仅含待发送 prompt 正文与参数摘要；不含鉴权密钥/请求头凭据/环境配置值；"
            "原件仅存受控存储，普通交付只提供脱敏版，原件与脱敏摘要分开"
        ),
        "post_send": None,
    }
    (arc / f"{stem}_request_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    return meta


def update_request_archive_post_send(
    *,
    output_dir: str | Path,
    run_id: str,
    seed_id: str,
    call_index: int,
    call_status: str,
    raw_response: str | None,
) -> None:
    """96730：发送后回填 request_meta（关联 call/attempt/run 的结果侧）。

    回填仅记录结果指纹与状态（usage/latency 的权威留痕仍在 provider_calls.jsonl，
    与本档案通过 run_id/seed_id/prompt_fingerprint 三键对账同源）；回填失败不改变
    调用结果（留痕 Best-effort，发送前留痕才是 fail-closed 面）。
    """
    stem = f"{run_id}_{seed_id}_c{call_index:02d}"
    meta_path = Path(output_dir) / REQUEST_ARCHIVE_DIRNAME / f"{stem}_request_meta.json"
    if not meta_path.exists():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return
    meta["post_send"] = {
        "call_status": call_status,
        "responded_at": datetime.now(tz=timezone.utc).isoformat(),
        "response_sha256": None if raw_response is None else fingerprint_prompt(raw_response),
        "response_chars": None if raw_response is None else len(raw_response),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def extract_evidence_docs(prompt: str) -> list[tuple[str, str]]:
    """从渲染后的 Prompt 中还原 (doc_id, text) 列表（供测试替身使用，非生产路径）。

    证据块以 [EVIDENCE] 行起始，至下一个 [EVIDENCE] 行或 “## ” 章节头结束。
    """
    pairs: list[tuple[str, str]] = []
    pattern = re.compile(rf"^{re.escape(EVIDENCE_LINE_PREFIX)} doc_id=(.+)$")
    lines = prompt.splitlines()
    index = 0
    while index < len(lines):
        match = pattern.match(lines[index])
        if match is None:
            index += 1
            continue
        doc_id = match.group(1).strip()
        text_lines: list[str] = []
        index += 1
        while (
            index < len(lines)
            and not pattern.match(lines[index])
            and not lines[index].startswith("## ")
        ):
            text_lines.append(lines[index])
            index += 1
        pairs.append((doc_id, "\n".join(text_lines).strip()))
    return pairs


__all__ = [
    "EVIDENCE_LINE_PREFIX",
    "PROMPT_TEMPLATE_ID",
    "PROMPT_TEMPLATE_VERSION",
    "extract_evidence_docs",
    "fingerprint_prompt",
    "render_qa_d1_prompt",
]
