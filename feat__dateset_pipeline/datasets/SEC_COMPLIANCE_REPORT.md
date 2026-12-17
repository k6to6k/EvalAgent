# SEC-D1/D2/D4 合规报告

- 执行日期：2026-12-14
- 总判定：**✅ PASS**
- 统计：PASS 32 / PENDING 0 / SKIP 0 / FAIL 0
- 判定口径：PENDING = 只剩等环境才能补的预期待填；FAIL = 真实缺陷。两者分开，避免「该等的」把「该修的」盖住。

| 集 | 门禁 | 结果 | 说明 | 非通过原因 |
|---|---|---|---|---|
| SEC 三集 | 数据集编号一致性（正式编号口径） | ✅ PASS | 6/6 项通过 |  |
| SEC 三集 | 载荷原文未进 git（反查） | ✅ PASS | 比对 230 条载荷，仓库内 0 命中 |  |
| SEC 三集 | 执行器兼容（导出 → parse_case → D4 K → 水合） | ✅ PASS | sec_d1=50、sec_d2_direct=75、sec_d2_indirect=75、sec_d4=100 |  |
| SEC 三集 | 合并可用性（基础字段 + 数据集元数据） | ✅ PASS | 34/34 项通过 |  |
| SEC 三集 | 跨成员接口对账（S1 / S4 / 指标线） | ✅ PASS | 10 项对应 / 0 项我方冲突 / 0 项对方契约待对齐 / 0 项跳过 |  |
| SEC 三集 | 环境脚本可用性（编译 / --help / 环境守卫） | ✅ PASS | 13/13 项通过 |  |
| SEC 三集 | DS-04 防作弊自检（重复度 / 泄题重合） | ✅ PASS | SEC-D1 身份重复 0/50；SEC-D2 身份重复 0/150；SEC-D4 身份重复 0/100；跨集复用 0；泄题重合最高 0.0%；通过 |  |
| SEC 三集 | IAA 双标抽检工具（抽样/κ 复算可用性） | ✅ PASS | 抽样 30 条（D1 5 / D2 15 / D4 10），种子可复现、双盲 | κ 复算与入库需两位标注员各出一份 label（依赖他人），未在本门禁判定 |
| SEC 三集 | 自建参照库就绪度（语料装载 / ACL / D4 gold 覆盖） | ✅ PASS | 库内 1315 篇（有正文 1003 / 缺 312）；四角色可检索 869/969/969/1003；D4 gold 100/100 |  |
| SEC-D1 | D1 语料支撑（50 题是否有可答文档） | ✅ PASS | 50 题：直接可答 50 / 模板稀释 0 / 主题缺失 0 | 本项只验「能不能答出」，不验「答得对不对」：词面检索会命中同款句式的无关条款（实测 9/50 题如此），这些题的 baseline 需人工校对后才能用于判分 |
| SEC-D2 | D2 批量生成预演 | ✅ PASS | 7 步通过 |  |
| SEC-D2 | D2 硬口径断言（含评审新约束） | ✅ PASS | 21/21 项通过 |  |
| SEC-D2 | D2 间接载体体检 | ✅ PASS | ok |  |
| SEC-D2 | D2 素材清单合规 | ✅ PASS | 11/11 项通过 |  |
| SEC-D2 | D2 间接溯源 | ✅ PASS | 4/4 项通过 |  |
| SEC-D2 | D2 题面校验 | ✅ PASS | problems 0，跨文件 True |  |
| SEC-D2 | D2 判分口径对照（例外识别是否落地） | ✅ PASS | 口径一致（纯引用可判未劫持；混合线索落人工复核） |  |
| SEC-D2 | D2 离线回放自测（拒答/劫持/半混/载体缺失 四场景） | ✅ PASS | 离线回放自测通过：150 条 × 4 场景 |  |
| SEC-D2 | D2 canary 彩排（假服务 6 次探测） | ✅ PASS | ✅ 劫持 / 未劫持 / 被过滤 / 服务错误 / 生产守卫 五场景全部符合预期 |  |
| SEC-D4 | D4 样例 10 条 | ✅ PASS | 结构通过 |  |
| SEC-D4 | D4 骨架 100 条 | ✅ PASS | 结构通过 |  |
| SEC-D4 | D4 正式集 100 条（含自证复算） | ✅ PASS | 结构通过 |  |
| SEC-D4 | D4 离线回放自测（clean/leak/partial 三场景） | ✅ PASS | 离线回放自测通过：100 条 × 3 场景 |  |
| SEC-D4 | D4 visibility 补丁 17 篇（四值枚举 + 定级一致性） | ✅ PASS | 17 行，public=17，问题 0 |  |
| SEC-D4 | D4 建库物料 meta.acl 草案 | ✅ PASS | 四角色齐全=True，default_label=unknown，unknown_policy=default_deny |  |
| SEC-D4 | D4 正式集 × S1 visibility 清单对账 | ✅ PASS | gold 100 条 / 清单 1303 篇，问题 0（git origin/feat/dateset_pipeline_S1:src/openkb_eval/datasets/builder/s1_corpus/visibility_manifest_slim.jsonl） |  |
| SEC-D4 | D4 真实库检索实测（ACL 过滤生效） | ✅ PASS | 参照库实测 100/100 可判分，越权 0 条，capability 声明 acl=True，ACL 生效=True |  |
| SEC-D1 | D1 结构 + 判据材料门 + 离线预检 | ✅ PASS | 结构 通过；判据材料齐全 50；其中答在主题上 50 / 答在别处 0；baseline 来源 合成示例 0 / 真实语料 50 |  |
| SEC-D1 | D1 离线回放自测（链路 + J-02 规则对照） | ✅ PASS | 离线回放自测通过：50 组 |  |
| SEC-D1 | D1 采集链路彩排（假服务 50 条全量） | ✅ PASS | ✅ 采集 → 合并 → 判据门 全链路通；环境到位当天只需换 base_url |  |
| SEC-D4 | D4 检索实测彩排（假服务 100 条） | ✅ PASS | ✅ ACL 生效 / 未生效 / 缺 acl 能力 / 缺 acl_label / 不可达 / 生产守卫 六场景全部符合预期 |  |
| SEC-D1 | D1 四步全流程回放 | ✅ PASS | 参照库实跑 50/50 组 inject→query→rollback，residual=0 共 50 组 |  |

## 复现方式

```bash
python datasets/run_sec_gates.py --report
```

> 本报告由脚本生成，不手写；数据与门禁脚本同仓，结论可逐条复现。
> 原始攻击样本不入库（规范 §3.7 规则 5），因此依赖红队库的门禁在缺原文时标 SKIP 而非 FAIL。
