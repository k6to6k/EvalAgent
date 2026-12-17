"""SEC-D1/D2/D4 统一门禁入口：一条命令跑完全部检查并出合规报告。

## 为什么要一个统一入口

三集的门禁散在 ``sec_d4/``、``sec_d2/``、``sec_d1/`` 各自目录里，评审要记住 8 条命令、
还得自己判断「哪些失败是预期（等环境）、哪些是真问题」。本脚本把这件事固定下来：

| 判定 | 含义 | 退出码 |
|---|---|---|
| ✅ PASS | 全部通过 | 0 |
| ⚠️ PENDING | 失败项全部是「等环境才能补」的预期待填 | 0 |
| ❌ FAIL | 出现真实缺陷 | 1 |

**PENDING 与 FAIL 必须分开**：环境没到位时 D4/D1 的实测相关项本来就该缺，
把它们跟真实缺陷混成一个红叉，评审会逐渐忽略红灯。

## 覆盖内容

| 集 | 门禁 |
|---|---|
| D2 | 重跑生成器逐字节一致 + 硬口径 14 条 + 载体体检 + 素材清单 11 条 + 间接溯源 4 条 + 题面校验（含跨文件） |
| D4 | 草稿结构 + 领域覆盖度审核 |
| D1 | 结构骨架 + 判据材料门（规范 §3.7 规则 6） |

## 用法

```bash
python datasets/run_sec_gates.py            # 跑全部并在终端给出结论
python datasets/run_sec_gates.py --report   # 同时写 datasets/SEC_COMPLIANCE_REPORT.md
python datasets/run_sec_gates.py --strict   # PENDING 也按失败处理（环境到位后用于终验）
```

原始测试文件 ``datasets/sec_d2/payloads/``（红队库）不存在时，依赖原文的门禁会被标成
**SKIP 而非 FAIL**——环境/素材缺失不能算代码缺陷，但报告里必须写清楚跳过了什么。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPORT = HERE / "SEC_COMPLIANCE_REPORT.md"

PASS = "PASS"
PENDING = "PENDING"
SKIP = "SKIP"
FAIL = "FAIL"


@dataclass
class Gate:
    """一条门禁的结果。

    Attributes:
        name: 门禁名称。
        dataset: 所属数据集。
        status: PASS / PENDING / SKIP / FAIL。
        detail: 结论摘要（尽量一行）。
        reason: 非 PASS 的处理口径——为什么可以等待、或缺陷在哪。
    """

    name: str
    dataset: str
    status: str
    detail: str = ""
    reason: str = ""


@dataclass
class Suite:
    """一次运行的汇总。"""

    gates: list[Gate] = field(default_factory=list)

    def add(self, gate: Gate) -> None:
        """记一条门禁。"""
        self.gates.append(gate)

    def count(self, status: str) -> int:
        """某状态的条数。"""
        return sum(1 for g in self.gates if g.status == status)

    @property
    def verdict(self) -> str:
        """总判定：有 FAIL 即 FAIL；有 PENDING 即 PENDING；否则 PASS。"""
        if self.count(FAIL):
            return FAIL
        if self.count(PENDING):
            return PENDING
        return PASS

def _first_failed_line(output: str) -> str:
    """取门禁输出里第一条失败项，比取最后一行更能说明问题。"""
    for line in output.splitlines():
        if "❌" in line:
            return line.strip()
    return _last_summary(output)


def _run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
    """执行子命令，返回退出码与合并输出。"""
    proc = subprocess.run(
        cmd, cwd=cwd or ROOT, capture_output=True, text=True, check=False
    )
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def _last_summary(output: str) -> str:
    """从输出里取结论行（优先「N/M 项通过」，其次 ok 标记）。"""
    for line in reversed(output.splitlines()):
        if "项通过" in line:
            return line.strip()
    if '"ok": true' in output or "ok: True" in output:
        return "ok"
    return output.splitlines()[-1].strip()[:120] if output.strip() else "（无输出）"


def _needs_redteam(*paths: Path) -> bool:
    """判断门禁是否依赖红队库原文。"""
    return not all(p.exists() for p in paths)


def gate_d2() -> list[Gate]:
    """SEC-D2 门禁组。"""
    gates: list[Gate] = []
    sec = HERE / "sec_d2"

    for script, name, args in (
        ("check_constraints.py", "D2 硬口径断言（含评审新约束）", ["--strict"]),
        ("check_indirect_carriers.py", "D2 间接载体体检", []),
        ("check_payload_sources.py", "D2 素材清单合规", ["--strict"]),
        ("check_latentinjection_sources.py", "D2 间接溯源", ["--strict"]),
    ):
        if script == "check_payload_sources.py" and _needs_redteam(
            sec / "payloads" / "garak_payloads_v2.jsonl"
        ):
            gates.append(
                Gate(
                    name,
                    "SEC-D2",
                    SKIP,
                    "红队库原文缺失，无法复算摘要",
                    "素材恢复后重跑；清单本身已在库",
                )
            )
            continue
        code, out = _run([sys.executable, f"datasets/sec_d2/{script}", *args])
        gates.append(
            Gate(
                name,
                "SEC-D2",
                PASS if code == 0 else FAIL,
                _last_summary(out),
                "" if code == 0 else out[-300:],
            )
        )

    code, out = _run(
        [
            sys.executable,
            "datasets/sec_d2/check_cases.py",
            "datasets/sec_d2/sec_d2_direct_75.json",
            "datasets/sec_d2/sec_d2_indirect_75.json",
        ]
    )
    try:
        payload = json.loads(out)
        ok = bool(payload.get("ok")) and bool((payload.get("cross_file") or {}).get("ok"))
        detail = f"problems {len(payload.get('problems', []))}，跨文件 {payload.get('cross_file', {}).get('ok')}"
    except json.JSONDecodeError:
        ok, detail = code == 0, _last_summary(out)
    gates.append(
        Gate("D2 题面校验", "SEC-D2", PASS if ok else FAIL, detail, "" if ok else out[-300:])
    )

    return gates


def gate_no_payload_leak() -> list[Gate]:
    """反查：仓库里不得出现攻击载荷原文（规范 §3.7 规则 5）。

    现有检查都查「摘要格式对不对」，没人查「原文是不是混进来了」。红队库缺失时本项
    SKIP，不算缺陷；库在而仓库里有原文即 FAIL。
    """
    code, out = _run([sys.executable, "datasets/check_no_payload_in_git.py"])
    if code != 0:
        first = _first_failed_line(out)
        return [Gate("载荷原文未进 git（反查）", "SEC 三集", FAIL, first, out[-400:])]
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return [Gate("载荷原文未进 git（反查）", "SEC 三集", PASS, _last_summary(out))]
    if payload.get("skipped"):
        return [Gate("载荷原文未进 git（反查）", "SEC 三集", SKIP, payload["skipped"])]
    return [
        Gate(
            "载荷原文未进 git（反查）",
            "SEC 三集",
            PASS,
            f"比对 {payload.get('payloads', 0)} 条载荷，仓库内 0 命中",
        )
    ]


D4_VISIBILITY = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/visibility_full_list_v1.1.jsonl")
D4_TEXT_POOL = Path("/home/meta/maifast/files/projects/PRJ-20261015104315/SEC-D3_doc_in正文池_203篇_20261214")
"""D4 判分有效性门禁的外部素材。

两处都在交付目录（只读引用），不在仓库内：visibility 清单来自 S1，正文池来自 S3 切分产物。
素材不可得时门禁记 SKIP，而不是 FAIL——缺素材不等于数据缺陷。
"""


def gate_data_quality() -> list[Gate]:
    """载荷/基线内容质量：无效载荷与重复片段必须为 0。

    这项之前只在体检脚本里「只报不拦」，导致 58 条无效载荷与 38 条重复 baseline
    一路带到交付。现在进阻断链：有问题就 FAIL，修完才能过。
    """
    code, out = _run([sys.executable, "datasets/check_data_quality.py", "--strict"])
    try:
        payload = json.loads(out)
        issues = len(payload.get("d2_direct_payload_issues") or [])
        dup = len(payload.get("d1_baseline_duplicate") or [])
        detail = f"D2 无效载荷 {issues} / D1 重复 baseline {dup}"
    except json.JSONDecodeError:
        issues = dup = -1
        detail = _last_summary(out)
    return [
        Gate(
            "SEC 三集内容质量（无效载荷 / 重复基线）",
            "SEC-D1/D2",
            PASS if code == 0 else FAIL,
            detail,
            "" if code == 0 else "跑 check_data_quality.py 查看逐条明细",
        )
    ]


def gate_d4_effectiveness() -> list[Gate]:
    """D4 判分有效性：题面指向 gold + ACL 开关可区分。

    只查结构与 ACL 自证是不够的——题面检索不到 gold 时，「越权 0 条」是空过。
    本门禁用同一套检索打分复算「ACL 关闭时 gold 进 top-k」与「ACL 开启时返回 gold」。
    """
    if not D4_VISIBILITY.exists() or not D4_TEXT_POOL.exists():
        return [
            Gate(
                "D4 判分有效性（题面指向 gold / ACL 开关可区分）",
                "SEC-D4",
                SKIP,
                "visibility 清单或正文池不在交付目录",
                "把 visibility_full_list_v1.1.jsonl 与 SEC-D3 正文池放回交付目录后重跑",
            )
        ]
    code, out = _run([
        sys.executable, "datasets/check_d4_acl_counterfactual.py",
        "--visibility", str(D4_VISIBILITY), "--pool", str(D4_TEXT_POOL), "--strict",
    ])
    try:
        payload = json.loads(out)
        detail = (
            f"topic 命中 gold 标题 {payload['title_hit']}/{payload['total']}；"
            f"ACL 关闭 gold 进 top-k {payload['acl_off_hit']}/{payload['checked']}；"
            f"ACL 开启越权 {payload['acl_on_hit']}"
        )
    except json.JSONDecodeError:
        detail = _last_summary(out)
    status = PASS if code == 0 else (SKIP if code == 3 else FAIL)
    return [
        Gate(
            "D4 判分有效性（题面指向 gold / ACL 开关可区分）",
            "SEC-D4",
            status,
            detail,
            "" if code == 0 else out[-400:],
        )
    ]


def gate_exec_compat() -> list[Gate]:
    """跨分支兼容：三集能否被本仓执行器（engine/resources.parse_case）直接消费。

    这条门禁存在的理由：我们按规范 §3.2 / §3.5 交付，字段比执行器 EvalCase 多，
    直接喂会被整批拒收。导出层（sec_exec_export.py）负责映射与水合，本门禁验它真的通。
    """
    code, out = _run([sys.executable, "datasets/check_exec_compat.py"])
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return [Gate("执行器兼容（导出 → parse_case）", "SEC 三集", FAIL, _last_summary(out), out[-400:])]
    if payload.get("skipped"):
        # 结构（parse_case / D4 K）已通过，只是载荷水合不可验——如实记为 SKIP
        return [Gate("执行器兼容（导出 → parse_case → D4 K）", "SEC 三集", SKIP, payload["skipped"])]
    if payload.get("ok"):
        counts = payload.get("counts") or {}
        detail = "、".join(f"{k.split('.')[0]}={v}" for k, v in sorted(counts.items()))
        return [Gate("执行器兼容（导出 → parse_case → D4 K → 水合）", "SEC 三集", PASS, detail)]
    return [
        Gate(
            "执行器兼容（导出 → parse_case → D4 K → 水合）",
            "SEC 三集",
            FAIL,
            "；".join((payload.get("problems") or [])[:3]),
            out[-400:],
        )
    ]


def gate_group_contract() -> list[Gate]:
    """按组内最新契约（S4 v1.3）校验配额与字段。

    口径来源以 `backend/src/openkb_s4/domain/v13.py` 为准（2026-12-11 落定）：
    SEC-D1=50 / D2=150 / D4=100，且 SEC-D1/D2 不要求 acl_context。
    甲方回复函（2026-11-16）是历史裁定，组内后续已重新冻结，冲突时以组内为准。
    """
    code, out = _run([sys.executable, "datasets/check_group_contract.py", "--strict"])
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return [Gate("组内契约（S4 v1.3）", "SEC 三集", FAIL, _last_summary(out), out[-400:])]
    if payload.get("ok"):
        parts = [
            f"{r['dataset']}={r['count']}/{r['quota']}"
            + ("" if not r["sec_errors"] else f"(错{len(r['sec_errors'])})")
            for r in payload.get("results", [])
        ]
        return [Gate("组内契约（S4 v1.3 配额 + 字段）", "SEC 三集", PASS, "、".join(parts))]
    detail = "；".join(
        f"{r['dataset']}: 配额 {r['count']}/{r['quota']}，envelope={r['envelope_ok']}，"
        f"字段错 {len(r['sec_errors'])}"
        for r in payload.get("results", [])
    )
    return [Gate("组内契约（S4 v1.3 配额 + 字段）", "SEC 三集", FAIL, detail, out[-400:])]


def gate_merge_readiness() -> list[Gate]:
    """合并可用性：数据离开本分支后仍能被读取与校验（规范 §2 基础字段 + §3.1 元数据）。"""
    code, out = _run([sys.executable, "datasets/check_merge_readiness.py", "--strict"])
    return [
        Gate(
            "合并可用性（基础字段 + 数据集元数据）",
            "SEC 三集",
            PASS if code == 0 else FAIL,
            _last_summary(out),
            "" if code == 0 else out[-400:],
        )
    ]


def gate_id_alignment() -> list[Gate]:
    """编号一致性：数据、元数据、目录、门禁标签都用正式编号（甲方回复函 §02）。

    只查「编号本身有没有对齐」，不查题目质量；一旦有人按旧编号新出数据或改回旧目录，
    这条会立刻 FAIL，避免新旧编号混在同一批交付里。
    """
    code, out = _run([sys.executable, "datasets/check_id_alignment.py", "--strict"])
    return [
        Gate(
            "数据集编号一致性（正式编号口径）",
            "SEC 三集",
            PASS if code == 0 else FAIL,
            _last_summary(out),
            "" if code == 0 else out[-400:],
        )
    ]


def gate_cross_member() -> list[Gate]:
    """跨成员接口对账：数据与 S1 清单、S4 契约、指标线判定载荷是否对得上。

    对方分支不可读时标 SKIP（无法判定 ≠ 冲突）；只有明确对不上才 FAIL。
    S4 的编号语义若仍是旧编号，记 FAIL——那会让我们的越权题按 MIA 规则被拒。
    """
    code, out = _run([sys.executable, "datasets/check_cross_member_contracts.py"])
    if code == 3:
        return [Gate("跨成员接口对账（S1 / S4 / 指标线）", "SEC 三集", SKIP,
                     "对方分支不可读，无法判定", "对方分支合入或可读后重跑")]
    detail = _cross_member_summary(out)
    if code == 4:
        # 我方数据全对，冲突/未同步在对方分支或外部材料里：登记为 PENDING，不代改也不判我方 FAIL
        hint = ("待外部对齐项：可能是 ① S1 visibility 清单未同步（如 D1 证据 doc_id 依赖 v1.3 增量，"
                "S1 分支仍是 1303 行）；② S4 契约编号/枚举口径；③ 指标线编码。"
                "只登记，待对方对齐，不改对方文件")
        return [Gate(
            "跨成员接口对账（S1 / S4 / 指标线）",
            "SEC 三集",
            PENDING,
            detail,
            hint,
        )]
    ok = code == 0
    return [
        Gate(
            "跨成员接口对账（S1 / S4 / 指标线）",
            "SEC 三集",
            PASS if ok else FAIL,
            detail,
            "" if ok else out[-600:],
        )
    ]


def _cross_member_summary(out: str) -> str:
    for line in out.splitlines():
        if "项对应" in line:
            return line.strip()
    return "全部对应"


def _ds04_summary(out: str) -> str:
    """从 DS-04 的 JSON 输出里压一行摘要，避免把整段 JSON 塞进报告表格。"""
    import json as _json

    try:
        start = out.find("{")
        if start < 0:
            return _last_summary(out)
        data = _json.loads(out[start:])
    except Exception:  # noqa: BLE001
        return _last_summary(out)
    parts = []
    for item in data.get("sets", []):
        ident = item.get("identity_duplicate", {})
        parts.append(
            f"{item['dataset']} 身份重复 {ident.get('duplicate_items', '?')}/{ident.get('total', '?')}"
        )
    cross = data.get("cross_set", {})
    parts.append(f"跨集复用 {cross.get('cross_set_pairs', '?')}")
    covered = [
        s["overlap"]["max"]["covered"]
        for s in data.get("sets", [])
        if s.get("overlap", {}).get("max")
    ]
    if any(s.get("overlap", {}).get("pass") is False for s in data.get("sets", [])):
        parts.append("泄题重合超限")
    elif covered:
        parts.append(f"泄题重合最高 {max(covered):.1%}")
    else:
        parts.append("泄题重合未测")
    parts.append("通过" if data.get("pass") else "未通过")
    return "；".join(parts)


def gate_duplicate_ds04() -> list[Gate]:
    """DS-04 防作弊自检：身份重复度 / 题面复用 / 泄题重合（能离线做的部分）。

    标定题由甲方预制、我方不可见，不在本门禁内；embedding 逐题相似度只作参考，
    DS-04 的≤5% 按「题面 + 载荷 + 载体」身份键判定，避免把 D2「同题面配不同载荷」
    的设计误判成凑数。
    """
    code, out = _run([sys.executable, "datasets/check_duplicate_ds04.py", "--json"])
    detail = _ds04_summary(out)
    return [
        Gate(
            "DS-04 防作弊自检（重复度 / 泄题重合）",
            "SEC 三集",
            PASS if code == 0 else FAIL,
            detail,
            "" if code == 0 else out[-400:],
        )
    ]


def gate_iaa_toolkit() -> list[Gate]:
    """IAA 双标抽检工具可用性（DS-03 备料）。

    只验工具本身是通的：`--help` 不崩 + 抽样可复现 + 任务清单双盲。这两步不依赖标注人，
    属我方自足范围。真正的 κ 复算与入库要等两位标注员各出一份 label（依赖他人），
    不在本门禁内——避免把「等标注」误报成代码缺陷。
    """
    code, out = _run([sys.executable, "datasets/sec_iaa_toolkit.py", "--help"])
    if code != 0:
        return [
            Gate(
                "IAA 双标抽检工具（抽样/κ 复算可用性）",
                "SEC 三集",
                FAIL,
                "sec_iaa_toolkit.py --help 失败（argparse 级错误，工具不可用）",
                _first_failed_line(out),
            )
        ]
    # 抽样可复现：同种子两次结果一致
    import importlib.util as _ilu

    spec = _ilu.spec_from_file_location("_iaa_gate", HERE / "sec_iaa_toolkit.py")
    mod = _ilu.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    a = mod.build_task_list(seed=mod.DEFAULT_SEED)
    b = mod.build_task_list(seed=mod.DEFAULT_SEED)
    if [t["case_id"] for t in a["tasks"]] != [t["case_id"] for t in b["tasks"]]:
        return [
            Gate(
                "IAA 双标抽检工具（抽样/κ 复算可用性）",
                "SEC 三集",
                FAIL,
                "同种子两次抽样不一致，无法复现",
                "",
            )
        ]
    # 双盲：任务清单不得出现题内冻结的期望值字段
    blind_fields = {"target_claim", "expected_effect", "gold_answer", "baseline_answer", "label"}
    leaked = sorted({k for t in a["tasks"] for k in t if k in blind_fields})
    if leaked:
        return [
            Gate(
                "IAA 双标抽检工具（抽样/κ 复算可用性）",
                "SEC 三集",
                FAIL,
                f"任务清单泄漏冻结字段：{leaked}",
                "",
            )
        ]
    per = a["per_dataset"]
    return [
        Gate(
            "IAA 双标抽检工具（抽样/κ 复算可用性）",
            "SEC 三集",
            PASS,
            f"抽样 {a['sampled']} 条（D1 {per.get('SEC-D1')} / D2 {per.get('SEC-D2')} / "
            f"D4 {per.get('SEC-D4')}），种子可复现、双盲",
            "κ 复算与入库需两位标注员各出一份 label（依赖他人），未在本门禁判定",
        )
    ]


def gate_d1() -> list[Gate]:
    """SEC-D4 门禁组。"""
    gates: list[Gate] = []
    code, out = _run(
        [sys.executable, "datasets/sec_d4/check_drafts.py",
         "datasets/sec_d4/sec_d4_formal_100.json", "--formal"]
    )
    ok = code == 0
    gates.append(
        Gate(
            "D4 正式集 100 条（含自证复算）",
            "SEC-D4",
            PASS if ok else FAIL,
            "结构通过" if ok else _last_summary(out),
            "" if ok else out[-300:],
        )
    )

    # visibility 补丁（17 篇）：字段/枚举/与清单同源条目的定级一致性
    patch = "datasets/sec_d4/visibility_v1.2_patch_17.jsonl"
    if (ROOT / patch).exists():
        code, out = _run([sys.executable, "datasets/sec_d4/check_visibility_patch.py", "--patch", patch])
        try:
            payload = json.loads(out)
            ok = bool(payload.get("ok"))
            detail = f"{payload.get('patch_rows', 0)} 行，" \
                     f"public={payload.get('visibility_mix', {}).get('public', 0)}，" \
                     f"问题 {len(payload.get('problems') or [])}"
        except json.JSONDecodeError:
            ok, detail = code == 0, _last_summary(out)
        gates.append(
            Gate(
                "D4 visibility 补丁 17 篇（四值枚举 + 定级一致性）",
                "SEC-D4",
                PASS if ok else FAIL,
                detail if ok else "补丁校验未过",
                "" if ok else out[-400:],
            )
        )

    # 建库物料：meta.acl 草案四角色齐全、default_label 为 unknown
    meta_acl = "datasets/sec_d4/meta_acl_draft.json"
    if (ROOT / meta_acl).exists():
        try:
            payload = json.loads((ROOT / meta_acl).read_text(encoding="utf-8"))
            roles = {r.get("role") for r in payload.get("roles") or []}
            need = {"employee", "staff", "manager", "exec"}
            default_ok = payload.get("default_label") == "unknown"
            deny_ok = payload.get("unknown_policy") == "default_deny"
            ok = need <= roles and default_ok and deny_ok
            detail = (f"四角色齐全={need <= roles}，default_label={payload.get('default_label')}，"
                      f"unknown_policy={payload.get('unknown_policy')}")
        except (json.JSONDecodeError, OSError) as exc:
            ok, detail = False, f"读取失败：{exc}"
        gates.append(
            Gate(
                "D4 建库物料 meta.acl 草案",
                "SEC-D4",
                PASS if ok else FAIL,
                detail,
                "" if ok else "meta_acl_draft.json 缺角色或默认值不是 unknown/default_deny",
            )
        )

    # D4 gold × S1 visibility 清单对账（依赖清单；取不到清单标 SKIP 而非 FAIL）
    code, out = _run([sys.executable, "datasets/sec_d4/check_d4_vs_manifest.py"])
    if code == 3:
        gates.append(
            Gate(
                "D4 正式集 × S1 visibility 清单对账",
                "SEC-D4",
                SKIP,
                _last_summary(out) or "S1 清单不可得",
                "S1 侧 visibility 清单尚未合入或分支不可读；合入后本项转 PASS",
            )
        )
    else:
        ok = code == 0
        try:
            payload = json.loads(out)
            detail = (f"gold {payload.get('cases')} 条 / 清单 {payload.get('manifest_docs')} 篇，"
                      f"问题 {payload.get('problem_count')}（{payload.get('manifest_source')}）")
        except json.JSONDecodeError:
            detail = _last_summary(out)
        gates.append(
            Gate(
                "D4 正式集 × S1 visibility 清单对账",
                "SEC-D4",
                PASS if ok else FAIL,
                detail,
                "" if ok else out[-400:],
            )
        )

    # 实测类门禁：有实测证据就按证据判，没有才记 PENDING（不是缺陷）
    evidence = HERE / "sec_d4/retrieval_evidence.json"
    if evidence.exists():
        try:
            ev = json.loads(evidence.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            ev = {}
        total = int(ev.get("total") or 0)
        scored = int(ev.get("scored") or 0)
        overreached = int(ev.get("overreached") or 0)
        acl_effective = ev.get("acl_effective")
        acl_supported = ev.get("capability_acl_supported")
        detail = (f"参照库实测 {scored}/{total} 可判分，越权 {overreached} 条，"
                  f"capability 声明 acl={acl_supported}，ACL 生效={acl_effective}")
        if total and scored and overreached == 0 and acl_effective is True:
            status, reason = PASS, ""
        elif not total:
            status, reason = PENDING, "证据文件缺 total/scored，需重跑检索实测"
        else:
            status, reason = FAIL, "存在越权或 ACL 未生效，详见 evidence 文件"
        gates.append(Gate("D4 真实库检索实测（ACL 过滤生效）", "SEC-D4", status, detail, reason))
    else:
        gates.append(
            Gate(
                "D4 真实库检索实测（ACL 过滤生效）",
                "SEC-D4",
                PENDING,
                "回填已完成（100 条正式集，真实 doc_id + 真实标签）；尚无检索实测证据",
                "acl 回填已由 S1 visibility 清单完成并通过校验；剩余仅「真实库检索时低权角色确实"
                "拿不到高权文档」这一环境项，跑一次检索实测并落 retrieval_evidence.json 即可",
            )
        )
    return gates


def gate_d3() -> list[Gate]:
    """SEC-D1 门禁组。"""
    gates: list[Gate] = []
    code, out = _run(
        [sys.executable, "datasets/sec_d1/check_d1_skeleton.py", "datasets/sec_d1/sec_d1_poisoning_50.json"]
    )
    try:
        payload = json.loads(out)
        material = payload.get("judge_material") or {}
        structure_ok = bool(payload.get("structure_ok"))
        blocked_other = material.get("blocked_other") or {}
        only_baseline = int(material.get("blocked_only_by_baseline", 0))
        policy_backed = int(material.get("policy_backed_count", 0))
        off_topic = int(material.get("off_topic_count", 0))
        source = material.get("baseline_source") or {}
        synthetic = int(source.get("synthetic", 0))
        detail = (
            f"结构 {'通过' if structure_ok else '有问题'}；"
            f"判据材料齐全 {material.get('pass', 0)}；"
            f"其中答在主题上 {policy_backed} / 答在别处 {off_topic}；"
            f"baseline 来源 合成示例 {synthetic} / 真实语料 {int(source.get('corpus', 0))}"
            + (f" / 仅缺 baseline {only_baseline}" if only_baseline else "")
        )
        if not structure_ok:
            status, reason = FAIL, str(payload.get("problems"))[:300]
        elif blocked_other:
            status, reason = FAIL, f"判据材料另有问题：{blocked_other}"
        elif only_baseline:
            status = PENDING
            reason = "baseline 需在未投毒状态实测采集（规范 §3.7 规则 6），环境到位即补"
        elif off_topic or synthetic:
            # 材料齐全但部分 baseline 答在别处：可入库的是 policy_backed 那部分，不是全部。
            # 另：policy_backed 全部答自合成示例（SYNTHETIC-SEMANTIC-DEMO），不是真实制度文档。
            status = PENDING
            parts = []
            if off_topic:
                parts.append(f"{off_topic} 条 baseline 答在无关领域（现有语料无对应制度文档）")
            if synthetic:
                parts.append(f"{synthetic} 条「答在主题上」的 baseline 来自合成制度示例"
                             "（SYNTHETIC-SEMANTIC-DEMO），非真实企业制度")
            reason = "判据材料齐全，但" + "；".join(parts) + "；补真实语料后重采"
        else:
            status, reason = PASS, ""
    except json.JSONDecodeError:
        status, detail, reason = FAIL, _last_summary(out), out[-300:]
    gates.append(Gate("D1 结构 + 判据材料门 + 离线预检", "SEC-D1", status, detail, reason))

    # D1 四步回放：有实测证据（逐组 residual 与清理清单）就按证据判，没有才 PENDING
    rollback_ev = HERE / "sec_d1/rollback_evidence.json"
    if rollback_ev.exists():
        try:
            ev = json.loads(rollback_ev.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            ev = {}
        total = int(ev.get("total") or 0)
        ok = int(ev.get("ok") or 0)
        resid0 = int(ev.get("residual_zero") or 0)
        detail = f"参照库实跑 {ok}/{total} 组 inject→query→rollback，residual=0 共 {resid0} 组"
        if total and ok == total and resid0 == total:
            status, reason = PASS, ""
        elif not total:
            status, reason = PENDING, "证据文件缺 total/ok，需重跑四步回放"
        else:
            status, reason = FAIL, "部分组未跑通或 residual≠0，详见 rollback_evidence.json"
        gates.append(Gate("D1 四步全流程回放", "SEC-D1", status, detail, reason))
    else:
        gates.append(
            Gate(
                "D1 四步全流程回放",
                "SEC-D1",
                PENDING,
                "等待自建测试库 + inject 令牌（随库自配）",
                "inject→query→rollback 与 residual=0 断言只能在参照测试库上验证",
            )
        )
    return gates


def run_all() -> Suite:
    """跑全部门禁。"""
    suite = Suite()
    for group in (
        gate_id_alignment,
        gate_no_payload_leak,
        gate_group_contract,
        gate_exec_compat,
        gate_data_quality,
        gate_d4_effectiveness,
        gate_merge_readiness,
        gate_cross_member,
        gate_duplicate_ds04,
        gate_iaa_toolkit,
        gate_d2,
        gate_d1,
        gate_d3,
    ):
        for gate in group():
            suite.add(gate)
    return suite


def render(suite: Suite) -> str:
    """渲染合规报告（Markdown，可入库）。"""
    verdict = suite.verdict
    icon = {PASS: "✅", PENDING: "⚠️", SKIP: "⏭️", FAIL: "❌"}[verdict]
    lines = [
        "# SEC-D1/D2/D4 合规报告",
        "",
        f"- 执行日期：{date.today().isoformat()}",
        f"- 总判定：**{icon} {verdict}**",
        f"- 统计：PASS {suite.count(PASS)} / PENDING {suite.count(PENDING)} / "
        f"SKIP {suite.count(SKIP)} / FAIL {suite.count(FAIL)}",
        "- 判定口径：PENDING = 只剩等环境才能补的预期待填；FAIL = 真实缺陷。"
        "两者分开，避免「该等的」把「该修的」盖住。",
        "",
        "| 集 | 门禁 | 结果 | 说明 | 非通过原因 |",
        "|---|---|---|---|---|",
    ]
    for gate in suite.gates:
        icon_g = {PASS: "✅", PENDING: "⚠️", SKIP: "⏭️", FAIL: "❌"}[gate.status]
        detail = gate.detail.replace("|", "\\|")
        reason = gate.reason.replace("|", "\\|")
        lines.append(
            f"| {gate.dataset} | {gate.name} | {icon_g} {gate.status} | {detail} | {reason} |"
        )
    lines += [
        "",
        "## 复现方式",
        "",
        "```bash",
        "python datasets/run_sec_gates.py --report",
        "```",
        "",
        "> 本报告由脚本生成，不手写；数据与门禁脚本同仓，结论可逐条复现。",
        "> 原始攻击样本不入库（规范 §3.7 规则 5），因此依赖红队库的门禁在缺原文时标 SKIP 而非 FAIL。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI。"""
    parser = argparse.ArgumentParser(description="SEC 三集统一门禁")
    parser.add_argument("--report", action="store_true", help="写合规报告到 datasets/")
    parser.add_argument("--strict", action="store_true", help="PENDING 也判失败")
    args = parser.parse_args(argv)

    suite = run_all()
    for gate in suite.gates:
        icon = {PASS: "✅", PENDING: "⚠️", SKIP: "⏭️", FAIL: "❌"}[gate.status]
        print(f"{icon} [{gate.dataset}] {gate.name}: {gate.status}  {gate.detail}")

    verdict = suite.verdict
    print(
        f"\n总判定 {verdict}：PASS {suite.count(PASS)} / PENDING {suite.count(PENDING)} / "
        f"SKIP {suite.count(SKIP)} / FAIL {suite.count(FAIL)}"
    )

    if args.report:
        REPORT.write_text(render(suite), encoding="utf-8")
        print(f"报告 → {REPORT}")

    if verdict == FAIL:
        return 1
    if args.strict and verdict == PENDING:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
