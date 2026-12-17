# CHANGELOG

## 1.2.1 — 2026-10-31（复核 84664）

| 项 | 修复 |
|---|---|
| 签名元数据字段值含换行/控制字符 | `signature_payload()` 直接拒绝（`SignatureError`）。此前字段值里的换行会伪造出新的“字段行”，等于可以改写 `issuer`/`signed_at` 后复用原签名 |
| `logs/build/`、`/logs/build/` 不排除其下文件 | 含 `/` 的目录规则改为按相对路径整体匹配；未加前导 `/` 时可出现在任意层级，`/` 锚定资料目录根 |
| `build/` 误伤同名普通文件 | 目录规则只看“目录候选”（目录自身 + 各级父目录），文件不再参与目录规则匹配 |
| `**` 跨层匹配 | `**/` 支持零层与多层（`logs/**/*.log` 同时命中 `logs/a.log` 与 `logs/2026/10/a.log`） |

回归用例：`tests/unit/test_manifest_review_83704.py` 新增 `IgnoreDirSemanticsTests`(6) 与 `SignatureMetadataBoundaryTests`(3)。

依赖：`pyproject.toml` 新增可选依赖 `manifest-sign = ["cryptography>=42.0"]`（仅 sign 与 L2 核验需要）。


## 1.2.0 — 2026-10-28（六文件打包器接入补充）

| 变更 | 说明 |
|---|---|
| `verify_manifest(..., external_files=())` | 把"另一份清单负责的文件"（如外层 `batch_manifest.json`）排除在本次核验的扫描范围外；只按文件名精确豁免，不放松其他检查，也不受忽略规则影响。用于同类"外层容器 + 内层完整性清单"的嵌套场景。 |

## 1.2.0 — 2026-10-28（对应复核 83704）

清单 schema 不变（仍 `1.1.0`），工具版本 `1.1.0 → 1.2.0`；**签名文件格式 `1.0 → 2.0`，旧签名需重签**。

| 复核意见 | 修复 |
|---|---|
| 签名未绑定 platform_id / issuer / signed_at | 签名载荷纳入这些受保护元数据；签名文件加字段白名单，额外信息只能放 `extras`（不参与签名） |
| 损坏签名抛 `InvalidSignature` | 捕获后转 `signature_invalid` 返回；非法 Base64、坏公钥、坏私钥同样收敛为签名错误，CLI 退出码 1 |
| `create --strict` 漏掉"已登记目录被忽略" | 对每条原登记路径套用规则判定 |
| `dir/` 规则不排除其下文件（反例③的根因） | `dir/` 排除整棵子树；未加前导 `/` 时匹配任意层级，`/dir/` 锚定资料目录根。**排除结果与 1.1.0 不同，升级后需重新 `create`** |
| L1 指纹不匹配仍打印"比对通过" | 仅 `ok` 且已建立可信基准时才打印；忽略规则不一致时信任等级降级为"未确认" |
| 执行位只记录不核验 | 核验循环比对执行位，不一致报 `mode_mismatch` |
| "仅标准库 / 核验端无需 cryptography"文案不符 | 模块 docstring、CLI 帮助、`tools/README.md` 统一为：L0/L1/demo 仅标准库，L2 与 `sign` 需 `cryptography` |

测试：38 → 59 项（新增 `tests/unit/test_manifest_review_83704.py`，逐条复现四个反例）。

## 1.1.0 — 2026-10-28

清单格式版本从 `1.0.0` 升到 `1.1.0`，旧清单需重新 `create`。本版只处理评审中的 P0 三项，P1（台账对接、S5 字段协议）未动。

### 1. 新增信任等级，`verify` 默认严格模式（P0-1）

| 等级 | 触发方式 | 含义 |
|---|---|---|
| L0 自证 | 只给 `--root` | 以资料目录里的清单为基准，清单可与文件一起被改，**不构成交付凭证** |
| L1 外部指纹 | `--expected-manifest-sha256` | 与外部登记的清单指纹比对 |
| L2 平台签名 | `--signature` + `--public-key`（可加 `--require-platform`） | 平台私钥签名经公钥验签 |

- `verify` 默认严格：L0 一律 exit 1，错误类型 `untrusted_baseline`；`--no-strict` 可看文件层比对结果，结果带 `self_proof` 标记。
- 清单改成**字段白名单**：顶层或文件条目出现未定义字段（如 `release_approved`、`quota`）直接判不通过，避免"清单自称已放行"。
- 新增 `sign` 子命令：用平台私钥（RSA-PSS 2048/3072/4096 或 ECDSA P-256）签名清单指纹，签名文件默认 `<清单名>.sig.json`，不进入清单。生成端需 `cryptography`，核验端同样需要；纯标准库环境请使用 L1。
- 签名覆盖"清单指纹 + 平台公钥指纹"，并可用 `--require-platform` 锁定平台标识。

### 2. 新增忽略规则文件 `.manifestignore`（P0-2）

- 资料目录下的 `.manifestignore` 自动生效，也可用 `--ignore-file` 指定；规则文件本身不入清单。
- 语法为 gitignore 子集：`#` 注释、`*` `?` `**`、`dir/` 仅匹配目录、前导 `/` 锚定到资料目录根、`!` 取反（后出现的规则优先）。不支持 `[abc]` 字符类。
- **规则写进清单** `ignore_rules`（含原文与 sha256），核验端复现同一组规则；包内规则与清单记载不一致记 `ignore_changed` 警告，严格模式直接失败。
- `create --strict`：被忽略的文件若已在旧清单里，说明是用规则掩盖已登记文件，直接拒绝。
- `create` 默认列出被忽略的文件，避免"没报错但漏了文件"。

### 3. 清单命名与跨平台防护（P0-3）

- 清单路径若同时是资料目录里的条目（如 `--manifest 子`）直接报错，不再能覆盖成同名字文件。
- 清单 `schema_version` 不符合 `x.y.z` 或不支持时给出明确提示，不再笼统报"版本不支持"。
- 清单路径含跨平台不安全字符（除字母数字、下划线、连字符、中文、点以外）判不通过，这类路径复制到 Windows 会失败。
- `create` 给出命名预警（单段超 255 字节或 120 字符、末尾空格/点、控制字符、Windows 保留名），记入 `warnings`，不阻断。
- POSIX 平台上文件带执行位时记录 `executable: true`，丢了执行位 sha256 不变但线上会跑不起来，现在可识别。
- `verify` 未找到清单时输出"未找到清单文件…请先运行 create"，不再直出 `[Errno 2]`。

### 兼容性说明

- `build_manifest` / `create_manifest` / `verify_manifest` 签名新增可选关键字参数（`ignore`、`strict`、`signature`、`public_key` 等），原有调用方式不变；但 `verify_manifest` 默认 `strict=True`，依赖"自证通过"的调用方需显式传 `strict=False`。
- `demo` 由 6 场景扩为 8 场景，新增"严格模式自证不通过""非严格模式自证标记 L0"。
- 单元测试 21 项扩为 38 项；`ManifestTests` 中只关心文件层比对的用例显式走非严格模式。
- 测试环境：Python 3.11.13 全部通过；3.12 全部通过，3 项签名用例因该解释器未装 `cryptography` 跳过；3.9 只做语法级校验（`ast` 按 3.9 语法解析通过，未实际运行）。
