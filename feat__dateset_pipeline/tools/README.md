# tools/ —— 数据集建设期工具

## manifest_tool.py（文件清单与 SHA256）

S5 入库前的文件完整性组件：生成清单、核验文件是否被改动/丢失/新增。**不判定题目质量、配额、S3/S4 结论或 S5 放行**（工程规划 §6.3、评测集与金标准规范 §6）。

```bash
# 1. 校验资料目录并生成清单 + 外部指纹
python tools/manifest_tool.py create --root datasets/QA-D1/1.2.0

# 2. 核验（默认严格：必须给外部指纹或签名，否则判 L0 自证不通过）
python tools/manifest_tool.py verify --root datasets/QA-D1/1.2.0 \
  --expected-manifest-sha256 "<上一步输出的64位指纹>"

# 本地只看文件层差异
python tools/manifest_tool.py verify --root <目录> --no-strict
```

| 信任等级 | 触发 | 用途 | 依赖 |
|---|---|---|---|
| L0 自证 | 只给 `--root` | 仅证明"与包内清单一致"，不是交付凭证 | 仅标准库 |
| L1 外部指纹 | `--expected-manifest-sha256` | 台账/工单登记的清单指纹 | 仅标准库 |
| L2 平台签名 | `--signature` + `--public-key`（签发用 `sign`） | 平台私钥签名，核验方只需公钥 | **需安装 `cryptography`** |

- **标准库范围**：`create`、`verify` 的 L0/L1、`demo` 全程只用标准库；只有 `sign` 与 L2 核验需要 `cryptography`，未安装时这两条路径返回明确报错并建议改用 L1。
- **签名覆盖内容**：清单指纹、平台公钥指纹、`platform_id`、`issuer`、`signed_at`、`algorithm`。改任一项签名即失效；额外信息只能放 `extras`，不参与签名。
- 忽略规则：资料目录下放 `.manifestignore`（gitignore 子集），规则会写进清单；`dir/` 形式同时排除该目录及其全部内容。
- `create --strict` 拒绝用忽略规则掩盖已经登记过的文件（含被整目录规则覆盖的情况）。
- 核验同时比对大小、SHA256 与 POSIX 执行位（执行位变化报 `mode_mismatch`，Windows 无此语义）。
- 底层流程仍是 `指纹 + 必过项`，不替代 S5 字段协议（changelog/semver 由版本管理器负责）。

测试：`pytest tests/unit/test_manifest_tool.py tests/unit/test_manifest_review_83704.py`。变更记录见 `MANIFEST_TOOL_CHANGELOG.md`。
