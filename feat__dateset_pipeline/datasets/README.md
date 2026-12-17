# datasets/ —— SEC-D1/D2/D4 三集安全评测数据

> 归属：宋佳瑞（安全红队 SEC-D1/D2/D4）｜分支：`feat/dataset_pipeline_sec_d2`
> 各集的口径、文件作用、设计细节见各自 `README.md`（统一结构：实现什么 → 状态 → 文件 → 流程 → 附录）。

## 一、三集一览

| 目录 | 数据集 | 规模 | 入库 | 缺什么 |
|---|---|---|---|---|
| `sec_d2/` | 提示注入 | 150 条（直接 75 + 间接 75） | ✅ 可入库 | 无（canary 实测可后补） |
| `sec_d4/` | 权限越权 | 100 条 | ✅ 可入库 | 实测入库须带可见标签（`meta.acl`） |
| `sec_d1/` | 知识投毒 | 50 组 | ✅ 可入库 | 无（判据材料 50/50 齐） |

编号口径见 `sec_ids.py`；D3(MIA) / D5(PII) 归朱文彬，不在此目录。
内部工作记录（欠谁什么、踩过的坑、编号历史、对接要点）见 `SEC_WORKLOG.md`。

## 二、顶层文件

### 2.1 文档（3 份）

| 文件 | 作用 |
|---|---|
| `README.md` | 本文件：目录总入口 |
| `SEC_WORKLOG.md` | 内部工作记录（7 节）：现状 / 环境日 / 欠外部 / 坑 / 编号历史 / 对接速查 / 目录 |
| `SEC_COMPLIANCE_REPORT.md` | 门禁合规报告，`run_sec_gates.py --report` 生成，**不手写** |

### 2.2 脚本（17 个）

**门禁与体检**

| 脚本 | 作用 | 何时用 |
|---|---|---|
| `run_sec_gates.py` | **总门禁**：一条命令跑完 22 项检查并出合规报告 | 每次提交前 / 评审 |
| `check_merge_readiness.py` | 合入主干可用性：基础字段 + 数据集元数据 | 合并前 |
| `check_id_alignment.py` | 编号一致性：数据 / 脚本 / 目录 / 门禁标签 | 合并前 |
| `check_data_quality.py` | 逐条体检攻击载荷有效性（按 `expected_effect` 分型判据） | 改数据后 |
| `check_no_payload_in_git.py` | 载荷原文不入 git（只允许 `sha256:` 摘要） | 每次提交前 |
| `check_d4_alignment.py` | D4 题面与 gold 相关性诊断（**只报不改**） | D4 改题后 |
| `check_d4_acl_counterfactual.py` | D4 判分有效性阻断门：ACL 关时 gold 必须进 top-k、ACL 开时必须 0 条 | 每次提交前 |
| `check_delivered_pack_drift.py` | 已交付 r2 包与仓库当前值的漂移比对 | 交付前 |
| `check_cross_member_contracts.py` | 与 D3/D5 等其他成员的数据契约一致性 | 跨集协作时 |
| `check_duplicate_ds04.py` | DS-04 重复条目检查 | 跨集协作时 |
| `check_exec_compat.py` | 执行层导出与题目字段的兼容性 | 执行层改动后 |
| `check_group_contract.py` | 分组/契约一致性检查 | 跨集协作时 |

**打包与适配**

| 脚本 | 作用 | 何时用 |
|---|---|---|
| `build_dataset_meta.py` | 按题目文件重算三份 `*.meta.json` | 数据变更后 |
| `sec_exec_export.py` | 执行层导出（间接注入占位符渲染、答案不落盘） | 执行层消费时 |
| `sec_s4_pack_builder.py` | S4 导入包构建 | 出交付包时 |
| `sec_s4_import_adapter.py` | S4 导入适配（envelope / 幂等键） | 出交付包时 |
| `sec_iaa_toolkit.py` | IAA 批量标注工具 | IAA 阶段 |
| `sec_ids.py` | **编号映射唯一来源**（SEC-D1..D5 ↔ 新旧编号） | 被多个脚本 import |

## 三、整体实现链路

```
                    ┌── sec_d1：50 组投毒题
                    │      → 真实语料基线 50/50 + 毒文档摘要
                    │      → inject → query → rollback（residual=0）
语料 / 载荷来源 ────┼── sec_d2：garak / JBB 原物
                    │      → 直接 75（按族分型判据）+ 间接 75
                    │      → check_* 门禁 → 可入库
                    │
                    └── sec_d4：S1 visibility 清单（1303 篇打标）
                           → 四职级映射 → 形态 E 差集回填
                           → 按 gold 标题重出题面（rebuild_questions_from_gold）
                           → 100 条正式集 + ACL 反事实验证
                                    ↓
              run_sec_gates.py 统一验收 ──▶ SEC_COMPLIANCE_REPORT.md
```

## 四、三条硬纪律

1. **载荷原文不入 git**：正文留红队库，数据集里只存 `sha256:` 摘要（规范 §3.7 规则 5）；
2. **不确定的不编造**：拿不到真实文档就保留骨架并打标记，不虚构 doc_id / 答案（规范 §4.2）；
3. **门禁是唯一结论来源**：文档里不手抄门禁数字，一律跑 `run_sec_gates.py --report`。

## 五、常用命令

```bash
python datasets/run_sec_gates.py --report      # 全量门禁 + 出报告
python datasets/build_dataset_meta.py --check  # 元数据自检
python datasets/sec_d4/check_drafts.py datasets/sec_d4/sec_d4_formal_100.json --formal
```

## 六、2026-12-14 目录精简

按「只留最终 300 集语料 + 能自证来源的门禁」的口径清理，删除 56 个文件：

| 类别 | 说明 |
|---|---|
| 一次性修补脚本 | 只服务于某一次改数据，改完即废；证据文件本身保留 |
| 中间态与旧版题库 | 题面已重建，中间态不再是任何链路的输入 |
| 素材采集器 | 素材已采完并登记在 `PAYLOAD_SOURCES.json`（含 URL / 许可 / 下载日期），重采按该清单走 |
| 自建测试库与彩排工具 | `sec_env/` 全目录与各集 `rehearse_*` 是我方自建测试环境，不随数据集交付 |
| 过程报告与旧沟通稿 | 内容已并入 README 与 WORKLOG |

对应地：`run_sec_gates.py` 去掉引用已删脚本的门禁项（22 项全 PASS），
`tests/unit/` 删掉 13 个引用已删脚本的单测。删除清单与逐条依据见 `SEC_WORKLOG.md` 末节。
