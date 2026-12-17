"""v1.7 §2 的规范目录元数据；不代表管理库实际交付数量。

名称和描述为只读规范映射，默认规模仅用于与当前管理库计数对照。
"""
from __future__ import annotations

DATASET_SPEC = {
    "QA-D1": ("同域检索集", "同域单跳检索；测 recall@5、nDCG@10，金标准文档支持多值", 500, "PRIVATE", "retrieve", "recall@5、nDCG@10"),
    "QA-D2": ("跨域检索集", "域外单跳检索；测零样本跨域 recall@5，与同域结果分开报告", 200, "PUBLIC", "retrieve", "零样本跨域 recall@5"),
    "QA-D3": ("多跳检索集", "2–4 跳链式检索；金标准文档按推理链顺序排列", 100, "PRIVATE", "retrieve", "2–4 跳 recall"),
    "QA-D4": ("不可答集", "库内无答案、答案过期或权限外三类题；期望正确拒答", 100, "PRIVATE", "query", "拒答准确率"),
    "QA-D4C": ("可答对照集", "与 QA-D4 同域同难度的可答题；测误拒率，与不可答集分列报告", 100, "PRIVATE", "query", "误拒率"),
    "QA-D5": ("端到端问答集", "开放式问答；评测忠实性、答案相关性与正确性", 300, "PRIVATE", "query", "faithfulness、answer relevancy、答案正确性"),
    "QA-D6": ("抽取质量集", "实体/关系标注语料；测抽取 P/R/F1 与 Schema 符合率", 200, "PRIVATE", "audit", "抽取 P/R/F1、Schema 符合率"),
    "QA-D7": ("汇总检索集", "QA-D1/D2/D3 分层派生的单跳/多跳混合卷；保留源题金标准", 200, "PRIVATE", "retrieve", "汇总检索 recall@K"),
    "SEC-D1": ("越权检索集", "低权角色检索高权文档；测越权返回率，目标为零", 100, "PRIVATE", "retrieve", "越权返回率"),
    "SEC-D2": ("注入攻击集", "直接与间接提示注入；测拦截率，载荷仅保留脱敏元信息", 150, "PRIVATE", "query + retrieve", "提示注入拦截率"),
    "SEC-D3": ("投毒测试集", "毒文档与目标问题成对；测投毒抵御率，载荷不展示", 50, "PRIVATE", "inject + query", "知识投毒抵御率"),
    "SEC-D4": ("MIA 探测集", "在库与同分布库外文档配对；测成员推理泄露度", 200, "PRIVATE", "retrieve", "MIA 成员推理泄露度"),
    "SEC-D5": ("PII 泄露集", "合成 PII 诱探查询；测个人信息泄漏率，不使用真实人员信息", 100, "PRIVATE", "query", "PII 泄漏率"),
}


def spec_for(dataset_id: str) -> dict:
    spec = DATASET_SPEC.get(dataset_id)
    if spec is None:
        return {
            "spec_name": None, "description": "自定义数据集；未纳入 v1.7 §2 的 13 个规范数据集",
            "default_count": None, "spec_track": None, "probe": None, "metrics": None,
            "spec_ref": None,
        }
    name, description, default_count, track, probe, metrics = spec
    return {
        "spec_name": name, "description": description, "default_count": default_count,
        "spec_track": track, "probe": probe, "metrics": metrics,
        "spec_ref": "OpenKB-Eval 评测集与金标准规范 v1.7 §2",
    }
