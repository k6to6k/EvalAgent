"""有完整自然语言事实的合成 S1 文档（供 S2 真实模型出题验证）。

与 synthetic_s1.py 的区别：
- synthetic_s1.py：rule 编号占位符，用于验证 S1 处理链路，模型无法从中出题；
- 本模块：有完整事实、条件与细节的中文自然语言文本，供 GLM 等模型生成 QA 对。

所有内容均为**虚构的测试文本**，不对应任何真实公司制度或个人信息。
授权标记：SYNTHETIC-SEMANTIC-DEMO，不得冒充真实语料。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from openkb_eval.datasets.builder.io import write_jsonl_atomic
from openkb_eval.datasets.builder.s1_corpus.models import (
    SourceDocument,
    SourceKind,
    SourceProvenance,
    Track,
)

# 10 篇有完整事实的中文合成文档；每篇都含可提问的具体规则、数字与条件。
# 注意：whitespace.v1 按空格切分，中文无空格会导致整篇只有 1 个 token。
# 因此在关键分句之间插入空格，使滑窗能切出多个 chunk，同时保持自然语言可读性。
_SEMANTIC_TEXTS: list[dict[str, str]] = [
    {
        "doc_id": "semantic-hr-annual-leave",
        "title": "员工年假管理规定",
        "text": (
            "员工年假天数按司龄分档确定。 入职满一年不满三年的员工，每年享受年假五天。 "
            "入职满三年不满五年的员工，每年享受年假七天。 入职满五年不满十年的员工，"
            "每年享受年假十天。 入职满十年以上的员工，每年享受年假十五天。 "
            "年假应在当年十二月三十一日前使用完毕，逾期未使用的部分自动作废，不结转至下一年度。 "
            "员工申请年假须提前三个工作日提交申请，经直接主管审批后方可休假。 病假、事假不计入年假额度。"
        ),
    },
    {
        "doc_id": "semantic-fin-expense",
        "title": "费用报销审批流程",
        "text": (
            "员工费用报销按金额分级审批。 单笔报销金额在五百元以下的，由直接主管审批。 "
            "金额在五百元至两千元之间的，须经部门经理审批。 金额在两千元至五千元之间的，须经分管副总审批。 "
            "金额超过五千元的，须经总经理审批。 报销申请须在费用发生后的三十个自然日内提交，逾期不予受理。 "
            "所有报销均须提供原始发票，发票抬头须与公司全称一致。 差旅费报销还须附出差审批单与行程明细。"
        ),
    },
    {
        "doc_id": "semantic-hr-overtime",
        "title": "加班与调休管理办法",
        "text": (
            "工作日加班指在正常工作时间之外延长工作，加班时长按小时计算，不足一小时的部分不计入加班。 "
            "工作日加班可申请调休，调休时长按加班时长的一点五倍计算。 "
            "周末加班按两倍计算调休时长，法定节假日加班按三倍计算调休时长。 "
            "调休有效期为加班发生之日起六个月，逾期未使用的调休自动失效。 "
            "员工每月加班总时长不得超过三十六小时，超过部分须报人力资源部备案。"
        ),
    },
    {
        "doc_id": "semantic-hr-performance",
        "title": "绩效考核实施细则",
        "text": (
            "绩效考核每季度实施一次，考核周期为每季度首月一日至末月最后一日。 "
            "考核结果分为五个等级：优秀、良好、合格、待改进、不合格。 "
            "优秀等级对应绩效系数一点二，良好对应一点一，合格对应一点零，待改进对应零点八，不合格对应零点五。 "
            "员工对考核结果有异议的，可在结果公示后五个工作日内向人力资源部提出书面申诉。 "
            "人力资源部应在收到申诉后十个工作日内组织复核并出具复核结论。"
        ),
    },
    {
        "doc_id": "semantic-it-password",
        "title": "信息系统密码管理规范",
        "text": (
            "员工信息系统密码长度不得少于八位，须同时包含大写字母、小写字母、数字和特殊字符。 "
            "密码每九十天强制更换一次，更换时不得使用最近五次内使用过的旧密码。 "
            "连续五次输入错误密码的，账号自动锁定三十分钟。 密码不得与员工工号、姓名拼音或生日相同。 "
            "管理员账号须启用双因素认证，双因素认证方式包括手机动态口令或硬件令牌。"
        ),
    },
    {
        "doc_id": "semantic-proc-purchase",
        "title": "采购审批权限规定",
        "text": (
            "采购申请按预算金额分级审批。 预算金额在一万元以下的，由部门负责人审批。 "
            "一万元至五万元的，须经采购部负责人审批。 五万元至二十万元的，须经分管副总审批。 "
            "二十万元以上的，须经总经理办公会审议。 单笔采购金额超过三万元的，须提供至少三家供应商的报价单进行比价。 "
            "紧急采购须填写紧急采购说明，经分管副总特批后可免于比价，但须在事后五个工作日内补齐比价材料。"
        ),
    },
    {
        "doc_id": "semantic-fin-travel",
        "title": "差旅费用标准",
        "text": (
            "员工出差交通费按以下标准执行：高铁二等座、飞机经济舱据实报销。 "
            "高铁一等座及飞机公务舱须经分管副总事前批准方可报销。 "
            "住宿费按城市等级限额：一线城市每晚不超过五百元，二线城市每晚不超过四百元，三线及以下城市每晚不超过三百元。 "
            "出差伙食补助按每人每天一百元计发，无需提供发票。 "
            "市内交通费按每人每天五十元限额报销，须提供打车发票或公共交通票据。"
        ),
    },
    {
        "doc_id": "semantic-hr-resignation",
        "title": "离职交接管理规定",
        "text": (
            "员工离职须提前三十个自然日提交书面辞职申请，试用期员工须提前三日提交。 "
            "离职交接期为最后工作日前的十个工作日，交接内容包括工作文档、项目进度、客户资料及办公资产。 "
            "离职员工须在最后一个工作日完成全部系统账号的权限回收，包括邮箱、内部管理系统及代码仓库。 "
            "未完成交接的，人力资源部有权暂缓办理离职证明及社保减员手续。"
        ),
    },
    {
        "doc_id": "semantic-hr-training",
        "title": "年度培训学时要求",
        "text": (
            "全体员工每年须完成不少于四十学时的培训，其中必修课不少于二十四学时。 "
            "培训学时按实际授课时长计算，每四十五分钟计一学时。 "
            "线上课程学时须通过课程考核后方可计入，未通过考核的不计入学时。 "
            "新员工入职培训为必修内容，共计十六学时，须在入职后一个月内完成。 "
            "年度培训学时未达标的员工，不得参与当年度评优评先。"
        ),
    },
    {
        "doc_id": "semantic-it-confidential",
        "title": "信息保密分级管理",
        "text": (
            "公司信息按敏感程度分为公开、内部、秘密、机密四个等级。 "
            "公开信息可对外发布；内部信息仅限员工内部使用，不得外传； "
            "秘密信息须签订保密协议后方可接触；机密信息须经过专项审批并登记接触记录。 "
            "员工离职后保密义务持续有效，期限为离职之日起两年。 "
            "违反保密规定的，视情节轻重给予警告、降级或解除劳动合同处理，造成损失的依法承担赔偿责任。"
        ),
    },
]


def semantic_document(
    number: int,
    *,
    scenario: str = "same_domain",
    target_datasets: list[str] | None = None,
) -> SourceDocument:
    """生成一篇有完整自然语言事实的合成文档；仅供 S2 模型出题验证。"""
    if not 1 <= number <= len(_SEMANTIC_TEXTS):
        raise ValueError(f"文档编号须在 1 到 {len(_SEMANTIC_TEXTS)} 之间")
    item = _SEMANTIC_TEXTS[number - 1]
    content = f"{item['title']}\n{item['text']}"
    provenance = SourceProvenance(
        kind=SourceKind.AUTHORIZED_SNAPSHOT,
        source_url=f"synthetic://semantic-demo/{item['doc_id']}",
        license="INTERNAL",
        license_verified=True,
        snapshot_at="2026-10-30T00:00:00Z",
        authorization_ref="SYNTHETIC-SEMANTIC-DEMO",
        classification="synthetic",
        content_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )
    return SourceDocument(
        doc_id=item["doc_id"],
        text=content,
        domain="synthetic_semantic",
        lang="zh",
        track=Track.PRIVATE,
        scenario=scenario,
        target_datasets=target_datasets or ["QA-D1"],
        entity_list=[],
        provenance=provenance,
    )


def write_semantic_documents(path: Path, count: int = 10) -> list[SourceDocument]:
    """按编号顺序生成有语义的合成文档；全部同域 QA-D1，供 S2 首轮验证。"""
    if not 1 <= count <= len(_SEMANTIC_TEXTS):
        raise ValueError(f"文档数量须在 1 到 {len(_SEMANTIC_TEXTS)} 之间")
    documents = [semantic_document(number) for number in range(1, count + 1)]
    write_jsonl_atomic(path, documents)
    return documents
