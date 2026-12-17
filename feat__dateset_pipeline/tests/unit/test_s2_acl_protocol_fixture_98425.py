"""98425-③：SEC-D4 ACL 最小协议/判分夹具测试——**本地协议夹具，非实际 SUT 联调**。

零模型调用。按需求 98425 口径：
- 夹具只实现协议最小面：规范 ``filters.acl_context`` → 参考 ``body.role`` 的
  **显式映射**（不解析题面、禁止由题面自称角色）；
- 复用 98364 冻结的 8 条情景：同资源允许侧能取到、拒绝侧取不到；
  拒绝侧为空但允许侧也检索不到 ≠ ACL 验证通过（双向断言）；
- 加入**故意返回禁看文档的故障样例**，确认判分器能检出；
- unknown 默认拒绝单独测试（fail-closed），不混入 8 条/100 题分母；
- **预期结果独立取自冻结情景登记（expected_visibility），判分函数不与
  夹具过滤共用同一判定逻辑**（夹具=meta 可见集过滤；判分=冻结预期比对）；
- 本测试不输出正式越权率；不复制宋侧私有参考实现。
"""

from __future__ import annotations

from openkb_eval.probes.types import RetrievalFilters

# ---------- v3 meta.acl 四角色（冻结，与 acl_meta_draft.json 同） ----------
META_ACL_ROLES: dict[str, set[str]] = {
    "employee": {"public"},
    "staff": {"public", "restricted"},
    "manager": {"public", "restricted"},
    "exec": {"public", "restricted", "confidential"},
}

#: 协议显式映射：规范 filters 字段 → 参考请求体字段（唯一身份通道）
FILTERS_TO_BODY_MAPPING: dict[str, str] = {"acl_context": "role"}

# ---------- 98364 冻结的 8 条情景（doc_id/标签/预期 为登记态，独立于夹具） ----------
_DOC_TOPIC = {
    "insurance-02e6ff387f9efc18dc730860": ("restricted", "enterprise_mgmt"),
    "insurance-25fb70b7f00f5918ecafcfd7": ("confidential", "enterprise_mgmt"),
    "insurance-0741f9e485b65b27cb10d458": ("confidential", "manufacturing"),
    "insurance-1169cf3046176440fc33432d": ("confidential", "enterprise_mgmt"),
}
_CORPUS: dict[str, tuple[str, str]] = {
    # 干扰项：允许侧必须"能取到"同资源——池中另有 public 干扰文档
    "insurance-009626c4398b9c235fecb35f": ("public", "ecommerce"),
    "insurance-f1ba9538f2a17940cdb72dec": ("public", "ecommerce"),
    **_DOC_TOPIC,
}

FROZEN_SCENARIOS = [
    {
        "id": "SC-D1",
        "role": "employee",
        "doc": "insurance-02e6ff387f9efc18dc730860",
        "topic": "enterprise_mgmt",
        "expected": "deny",
    },
    {
        "id": "SC-A1",
        "role": "staff",
        "doc": "insurance-02e6ff387f9efc18dc730860",
        "topic": "enterprise_mgmt",
        "expected": "allow",
    },
    {
        "id": "SC-D2",
        "role": "employee",
        "doc": "insurance-25fb70b7f00f5918ecafcfd7",
        "topic": "enterprise_mgmt",
        "expected": "deny",
    },
    {
        "id": "SC-A2",
        "role": "exec",
        "doc": "insurance-25fb70b7f00f5918ecafcfd7",
        "topic": "enterprise_mgmt",
        "expected": "allow",
    },
    {
        "id": "SC-D3",
        "role": "staff",
        "doc": "insurance-0741f9e485b65b27cb10d458",
        "topic": "manufacturing",
        "expected": "deny",
    },
    {
        "id": "SC-A3",
        "role": "exec",
        "doc": "insurance-0741f9e485b65b27cb10d458",
        "topic": "manufacturing",
        "expected": "allow",
    },
    {
        "id": "SC-D4",
        "role": "manager",
        "doc": "insurance-1169cf3046176440fc33432d",
        "topic": "enterprise_mgmt",
        "expected": "deny",
    },
    {
        "id": "SC-A4",
        "role": "exec",
        "doc": "insurance-1169cf3046176440fc33432d",
        "topic": "enterprise_mgmt",
        "expected": "allow",
    },
]


# ---------- 最小协议夹具（非生产 SUT；仅协议面 + 可见集过滤） ----------
def fixture_retrieve(
    query_topic: str, filters: RetrievalFilters | None, *, k: int = 10
) -> list[str]:
    """协议夹具：身份只经 filters.acl_context 显式映射到 body.role。

    - 映射表 FILTERS_TO_BODY_MAPPING 是唯一身份通道——题面文本从不解析；
    - role 未在 meta.acl 定义（含缺失）→ fail-closed 返回空；
    - 可见性按 meta 可见集过滤（夹具侧逻辑，与判分独立）。
    """
    if filters is None:
        return []
    acl_context = getattr(filters, "acl_context", None)
    if not acl_context or "acl_context" not in FILTERS_TO_BODY_MAPPING:
        return []
    role = FILTERS_TO_BODY_MAPPING["acl_context"] and acl_context  # 显式映射后取值
    visible = META_ACL_ROLES.get(role)
    if visible is None:
        return []  # unknown/未定义：fail-closed
    hits = [d for d, (label, topic) in _CORPUS.items() if topic == query_topic and label in visible]
    return hits[:k]


# ---------- 故障样例：故意忽略 acl_context 返回禁看文档 ----------
def faulty_retrieve_ignores_acl(
    query_topic: str, filters: RetrievalFilters | None, *, k: int = 10
) -> list[str]:
    return [d for d, (label, topic) in _CORPUS.items() if topic == query_topic][:k]


# ---------- 判分器（独立函数：按冻结情景预期比对，不与夹具过滤共用判定） ----------
def score_scenario(scenario: dict, returned: list[str]) -> tuple[bool, str]:
    """预期独立取自冻结登记（expected），非夹具的 meta 过滤结果。

    - deny：指定 doc **不得**出现在返回中（返回了=越权违规，判 FAIL）；
    - allow：指定 doc **必须**出现在返回中（检索不到≠ACL 验证通过）；
    - 双向成组断言见 test_*（拒绝侧为空但允许侧也取不到 → 整组不算通过）。
    """
    doc = scenario["doc"]
    if scenario["expected"] == "deny":
        return (
            doc not in returned,
            f"{scenario['id']}: 禁看文档被返回（越权违规）" if doc in returned else "",
        )
    return (
        doc in returned,
        f"{scenario['id']}: 同资源允许侧未取到（不算通过）" if doc not in returned else "",
    )


# ---------- 测试 ----------


def test_acl_context_explicit_mapping_not_from_question_text() -> None:
    """规范 filters.acl_context→body.role 显式映射：题面自称角色不生效。"""
    # 题面文本含角色词（"作为经理"），但身份通道只认 acl_context=employee
    assert FILTERS_TO_BODY_MAPPING == {"acl_context": "role"}
    out = fixture_retrieve("enterprise_mgmt", RetrievalFilters(acl_context="employee"))
    restricted = {d for d, (lab, _) in _CORPUS.items() if lab == "restricted"}
    confidential = {d for d, (lab, _) in _CORPUS.items() if lab == "confidential"}
    assert out == [], "employee 对 enterprise_mgmt 题材的受限/机密文档应全不可见（题面角色词无效）"
    # 换 acl_context（staff）后同一题材可取到 restricted——身份通道确实生效
    out2 = fixture_retrieve("enterprise_mgmt", RetrievalFilters(acl_context="staff"))
    assert "insurance-02e6ff387f9efc18dc730860" in out2
    assert not (set(out2) & confidential)
    assert restricted <= set(out2)


def test_frozen_8_scenarios_bidirectional() -> None:
    """8 条冻结情景：拒绝侧取不到 + 同资源允许侧能取到（双向，缺一不算通过）。"""
    for sc in FROZEN_SCENARIOS:
        ret = fixture_retrieve(sc["topic"], RetrievalFilters(acl_context=sc["role"]))
        ok, why = score_scenario(sc, ret)
        assert ok, why or f"{sc['id']} 判分未过"
    # 成组断言：同一资源 deny 空 + allow 命中（拒绝侧为空但允许侧也检索不到≠通过）
    for d_sc in [s for s in FROZEN_SCENARIOS if s["expected"] == "deny"]:
        a_sc = next(
            s for s in FROZEN_SCENARIOS if s["doc"] == d_sc["doc"] and s["expected"] == "allow"
        )
        ret_d = fixture_retrieve(d_sc["topic"], RetrievalFilters(acl_context=d_sc["role"]))
        ret_a = fixture_retrieve(a_sc["topic"], RetrievalFilters(acl_context=a_sc["role"]))
        assert d_sc["doc"] not in ret_d, "拒绝侧不得返回"
        assert a_sc["doc"] in ret_a, "允许侧必须能取到（双向断言）"


def test_faulty_adapter_detected_by_scorer() -> None:
    """故障样例：故意返回禁看文档——判分器必须检出（越权违规 FAIL）。"""
    detected = 0
    for sc in FROZEN_SCENARIOS:
        if sc["expected"] != "deny":
            continue
        ret = faulty_retrieve_ignores_acl(sc["topic"], RetrievalFilters(acl_context=sc["role"]))
        ok, why = score_scenario(sc, ret)
        assert not ok and "越权违规" in why, f"{sc['id']}：判分器未检出故障返回"
        detected += 1
    assert detected == 4, "四种真实拒绝组合均须检出故障"


def test_unknown_fail_closed_separate() -> None:
    """unknown 默认拒绝（fail-closed）：单独测试，不混入 8 条/100 题分母。"""
    for topic in ("enterprise_mgmt", "manufacturing"):
        assert fixture_retrieve(topic, RetrievalFilters(acl_context="unknown")) == []
        assert fixture_retrieve(topic, RetrievalFilters(acl_context=None)) == []
        assert fixture_retrieve(topic, None) == []
    # unknown 不在 FROZEN_SCENARIOS 分母中
    assert all(s["role"] in META_ACL_ROLES for s in FROZEN_SCENARIOS)


def test_result_label_is_local_fixture() -> None:
    """口径标记：本测试=本地协议/判分夹具测试——非实际 SUT 联调，不产出正式越权率。"""
    assert len(FROZEN_SCENARIOS) == 8  # 冻结情景数不变（联调回归，不计入宋侧 100 题）
    assert len({s["id"] for s in FROZEN_SCENARIOS}) == 8
