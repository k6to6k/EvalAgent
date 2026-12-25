# 麦芽平台 adapters 分支 src 对账报告

- 日期：2026-12-13 20:39（GMT+8）
- 平台：maiya.myaifast.com，项目 436 / 系统项目 1144
- 分支：**adapters**（branch_id **2082**，session `SESSION_20261115_154159_4128aa70`）
- 本地：`D:/openkb-eval/_gitee/openkb-eval-main/src`

## 结论

| 检查项 | 结果 |
|---|---|
| 本地 `src/` 文件数 | 152 |
| 平台对应文件读取成功 | **152 / 152** |
| 内容逐字一致（strip 后比较） | **152 / 152，0 差异** |
| 平台多出的 `src/` 文件 | **0** |
| 平台缺失的文件 | 0 |

**没有多余文件，也没有与本地不同的文件。**

## 方法

1. 用 `scripts/upload_to_maiya.py` 的 `collect()` 枚举本地 `src/` 下 152 个待传文件（排除 `__pycache__`、`.pyc` 等）。
2. 对每个文件调用平台只读接口 `POST /api/dev/system_project/get_branch_structure` 同族的
   `get_file_content`，参数：
   `{"branch_id": 2082, "system_project_id": 1144, "file_path": "src/<相对路径>"}`。
3. 取响应的 `data.file_content`，与本地 `Path.read_text(encoding="utf-8")` 做 `strip()` 后逐字比较。
4. 平台侧“多余文件”用 `working_tree_files` 的 `src/` 路径集合减去本地 152 个路径得到。

## 说明

- 平台 `working_tree_files` 显示 93 个 `src/` 变更文件（相对旧基线有改动），
  与“152/152 一致”不矛盾：前者指**相对旧版本被改过**，后者指**改后内容与本地一致**。
- 曾有一次对账报“152 个全都不同”，原因是脚本路径漏带 `src/` 前缀（读成了根目录同名文件），
  属工具脚本错误；修正后结果如上。原始输出见 `eval/_audit2.log`。
- 上传使用接口 `/api/dev/project/branch/update-code`，152 个文件全部写入成功，
  写入日志见 `eval/_upload3.log`。

## 鉴权与边界

- 全程仅对 branch_id **2082（adapters）** 做读写，未触碰任何其他分支。
- 上传范围仅限 `src/`，远端路径统一为 `src/openkb_eval/...`。
