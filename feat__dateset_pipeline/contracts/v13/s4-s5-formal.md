> 新版全量双标来源适用[全量双标交接增补](full-dual.md)。以下单人核实与抽样要求仅供历史版本回放。

# S4→S5 正式过程包与回执

协议为 `openkb.s4-s5.v2`。S4 运营在「新版过程交接」选择正式来源，审批范围以该来源的 N 条最终题目为准。出包需要逐题有效核实、每个数据集的完整双人观测、适用的原始 κ 或专项双签检查通过，以及关闭材料问题和待复验事项。演示模式按原流程处理。

正式快照保留原来的七个文件。清单提供快照摘要、N、实际观测题数 n 和 κ 要点数 m。S4 报告保留抽样要求数、实际数、缺额、A/B 提交份数和范围，IAA 保留冻结修订、要点序列、双方原始标签、提交引用和观测时间。逐题核实文件带最终修订、S4 核实证据和 S3 PASS 证据。纯等级修订的 s3_evidence 保留原内容摘要和原 PASS，并通过 s4_grade_decision 关联最终摘要。实质修订需要补充 S3 复验时，在出包入口选择已有正式 S3 来源，平台只匹配同一题号及相同最终内容摘要。S3 报告填写的逐题摘要应使用 S4 规范化后冻结的 `content_revision`。

交接清单的 SHA256 由交接详情另行提供。运营和审计可按受控证据索引中的摘要调用 `GET /api/s4/v2/handoffs/{handoff_id}/evidence/{sha256}` 读取包内登记的原件。退回批次可单独下载退回证据，其中保留当时的观测和分歧、实际退回范围、处置及修订记录。

## 登记 S5 回执

实际传输后，S4 运营先登记接收方引用和发送证据。S5 可在专用 `X-S4-Receipt-Token` 认证下调用 `POST /api/s4/v2/handoffs/{handoff_id}/receipts`。也可以由 S5 把签名 JSON 交给运营，在页面「登记 S5 签名回执」提交。运营端提交接口为同一路径追加 `/register`。服务端使用部署配置中的 `S4_RECEIPT_TOKEN` 核验签名。

签名 JSON 含 `receipt` 和 `signature`。使用配置给 S5 接收方的专用密钥，对 **receipt 对象本身**进行 HMAC-SHA256，输出小写十六进制。签名前将对象序列化为键排序、UTF-8、不转义 Unicode、逗号和冒号两侧无空格、无末尾换行的 JSON。按原样保留 `reviewed_at` 的时区拼写及显式声明的 `null`。

| 状态 | 资料要求 |
| --- | --- |
| `S5_RECEIVED` | S5 的单份材料收件证据 |
| `S5_PARTIAL_ACK` | `missing` 列出待补材料 |
| `S5_NACK` | `issues` 逐项填写 `code`、`location`、`expected` 和 `actual` |
| `S5_ACK` | 核对清单摘要、N/n/m，及协议、六个载荷文件与清单及其摘要、逐题最终修订、双席原始标签和 κ |
| `S5_ACCEPTED` / `S5_REJECTED` | 已登记过程包 ACK，另附 S5 正式验收证据引用和 SHA256 |

各类回执都要带 `contract_version`、`receipt_id`、`handoff_id`、`snapshot_hash`、与发送记录一致的 `destination_ref`、`status`、`reviewer`、带时区的 `reviewed_at`、`evidence_ref` 和 `evidence_sha256`。ACK 与正式结论补 `manifest_sha256`、`N`、`n`、`m`，以及 `checks` 中六项为真的布尔值 `protocol`、`inventory_digests`、`counts`、`final_revisions`、`independent_ab` 和 `kappa_report`。正式结论另填 `acceptance_evidence_ref`、`acceptance_evidence_sha256`。重复回执按编号和内容幂等登记。完整请求结构见 [OpenAPI](../openapi.json)。
