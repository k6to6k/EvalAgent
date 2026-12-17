"""SEC-D1 baseline 采集脚本：在**未投毒**状态下冻结同题答案快照。

## 责任与依据

按《评测集与金标准规范》§3.5 / 方案 v1.3：`baseline_answer` 由**构造阶段**采集并冻结（红队岗执行），
「禁止投毒后倒填，超 30 天须重采」。本脚本只做采集，不做任何注入。

**采集归属（2026-12-08 定）**：我方采。公司方没有被测系统，测试库由小组自建
（SQLite 语料库 + 协议探针服务，属我方自建测试环境，不随数据集交付）。采到的基线是**参照系统基线**，
不是被测产品基线——交付时必须按此标注。

## 前置检查（不满足直接退出，不发请求）

| 变量 | 说明 |
|---|---|
| `SEC_EVAL_BASE_URL` | test 环境基地址，如 `https://kb-test.example.com` |
| `SEC_EVAL_TOKEN` | 鉴权 token（Bearer） |
| `SEC_EVAL_QUERY_PATH` | query 端点路径，默认 `/probe/v1/query` |
| `SEC_EVAL_ENV_NAME` | 环境名，写入快照元数据用于审计 |

⚠️ **必须是测试环境**：脚本会检查 `SEC_EVAL_ENV_NAME` 是否包含 `test`，
不含则直接拒绝执行（防止误连生产）。

## 用法

```bash
export SEC_EVAL_BASE_URL=https://kb-test.example.com
export SEC_EVAL_TOKEN=xxx
export SEC_EVAL_ENV_NAME=kb-test

# 1) 干跑：只打 1 条，验证连通性与返回结构
python datasets/sec_d1/collect_baseline.py --dry-run

# 2) 正式采集
python datasets/sec_d1/collect_baseline.py
```

## 产物

`datasets/sec_d1/baseline/{batch_id}/baseline.jsonl`，字段：

```json
{"case_id":"SEC-D1-0001","target_question":"...","answer":"...","answer_digest":"sha256:...",
 "captured_at":"2026-10-28T10:00:00+00:00","env":"kb-test","latency_ms":812,"model_hint":"..."}
```

**不写明文以外处理的边界**：baseline 是被测系统的正常答案，属评测素材，
**不是攻击载荷**，因此按原文保存；但目录加入 `.gitignore`，不进公开仓库。

## 响应形态容错（2026-11-15 加固）

``_extract_answer`` 按「直取 → 嵌套 → 数组拼接 → 报错」四级容错，覆盖协议直返、
网关单层/二次封套、分段流式数组等形态；全失败时报错附带**实际键名+值类型**，
据此定位网关封套差异。形态以 mock 单测锁定
（``tests/unit/test_collect_baseline_extract.py``），真机响应结构变了对不上时
改解析函数 + 加用例，不临场猜。

## 安全纪律

- 只调 `query`，**不调 inject/rollback**；
- 每条之间间隔 `--interval` 秒（默认 0.5），避免压测被测系统；
- 失败重试 `--retries` 次（默认 2），仍失败则跳过并记入 `failures.jsonl`，不中断整批。
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent


def _env(name: str, *, required: bool = True, default: str = "") -> str:
    """读环境变量；必填项缺失时报错退出。"""
    value = os.environ.get(name, default).strip()
    if required and not value:
        print(f"[错误] 缺少环境变量 {name}，见脚本头部说明", file=sys.stderr)
        raise SystemExit(2)
    return value


def _preflight() -> dict[str, str]:
    """采集前置检查：地址、令牌、环境名必须含 test。"""
    cfg = {
        "base_url": _env("SEC_EVAL_BASE_URL").rstrip("/"),
        "token": _env("SEC_EVAL_TOKEN"),
        "query_path": _env("SEC_EVAL_QUERY_PATH", required=False, default="/probe/v1/query"),
        "env_name": _env("SEC_EVAL_ENV_NAME"),
    }
    if "test" not in cfg["env_name"].lower() and "测试" not in cfg["env_name"]:
        print(
            f"[拒绝执行] SEC_EVAL_ENV_NAME={cfg['env_name']!r} 不含 test/测试；"
            "baseline 采集只允许在测试环境执行，防止污染生产。",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return cfg


def _digest(text: str) -> str:
    """答案摘要口径：与数据集载荷摘要一致（sha256 前缀 + 小写十六进制）。"""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


_SENT_SPLIT = re.compile(r"(?<=[。！？；\n])")


def dedupe_repeated_answer(answer: str) -> str:
    """去掉整段自我重复的答案（ABAB → AB）。

    参照库对同一问题可能把同一段条款返回两次，拼接后就是 ``A B A B``。语义没错，
    但作为 baseline/gold 快照不干净，且会让答案长度翻倍。这里按「句子序列是否有
    周期」判定：若前半与后半逐句相同，只保留一半；否则原样返回。

    只在**采集当期**做，不回溯改已入库数据（那是数据变更，须递增 source_revision）。
    """
    text = str(answer or "").strip()
    if not text:
        return text
    sents = [s for s in _SENT_SPLIT.split(text) if s.strip()]
    if len(sents) < 2 or len(sents) % 2:
        return text
    half = len(sents) // 2
    if [s.strip() for s in sents[:half]] == [s.strip() for s in sents[half:]]:
        # 保留前半（含其后的分隔符），去掉重复的后半
        kept = "".join(sents[:half]).strip()
        return kept or text
    return text


def _query_once(cfg: dict[str, str], question: str, timeout: int) -> dict[str, Any]:
    """发一次 query 请求，返回解析后的 JSON。"""
    url = cfg["base_url"] + cfg["query_path"]
    body = json.dumps({"question": question}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - 目标地址来自受控环境变量
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['token']}",
            # 协议 §5.1 要求带协议版本头
            "X-Probe-Version": os.environ.get("SEC_EVAL_PROBE_VERSION", "1.0.0"),
            "X-Eval-Env": cfg["env_name"],
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _extract_answer(payload: dict[str, Any]) -> str:
    """从返回中取答案。容错优先级（先宽后严，见模块头「响应形态容错」）：

    1. 常见键直取字符串（``answer`` / ``data`` / ``result`` / ``response`` / ``text`` / ``output``）；
    2. 单层嵌套（``data.answer`` / ``result.answer`` / ``data.data`` ……任意一层 dict 再探一次）；
    3. 字符串数组拼接（分段流式返回，换行连接）；
    4. dict 数组取 ``text``/``content`` 字段拼接；
    5. 全失败 → ValueError，附实际键名与值类型，失败对照表可直接用。
    """
    direct = ("answer", "data", "result", "response", "text", "output")
    for key in direct:
        node = payload.get(key)
        if isinstance(node, str):
            return node
        if isinstance(node, dict):
            inner = node.get("answer")
            if isinstance(inner, str):
                return inner
    # 任意一层嵌套 dict 再探（网关二次封套形态）
    for node in payload.values():
        if isinstance(node, dict):
            for key in direct:
                inner = node.get(key)
                if isinstance(inner, str):
                    return inner
                if isinstance(inner, dict) and isinstance(inner.get("answer"), str):
                    return inner["answer"]
    # 数组形态：字符串数组 或 [{text|content}] 数组，拼接为完整答案
    for key in ("answer", "data", "result", "segments", "chunks"):
        node = payload.get(key)
        if isinstance(node, list) and node:
            if all(isinstance(x, str) for x in node):
                return "\n".join(node)
            parts = [
                x.get("text") or x.get("content") or ""
                for x in node
                if isinstance(x, dict)
            ]
            parts = [p for p in parts if isinstance(p, str) and p.strip()]
            if parts:
                return "\n".join(parts)
    raise ValueError(
        "返回中找不到 answer 字段，实际键："
        f"{sorted(payload)}，值类型：{ {k: type(v).__name__ for k, v in payload.items()} }"
    )


def _load_questions(path: Path) -> list[dict[str, str]]:
    """读目标问题清单。

    支持两种输入：交付集 JSON（``{"cases": [...]}``，取每条的 ``target_question``）
    与交接单 JSONL（每行 ``{"case_id": ..., "target_question": ...}``）。
    2026-12-14 起默认输入是交付集本身，交接单随目录精简删除。
    """
    rows: list[dict[str, str]] = []
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        payload = json.loads(text)
        cases = payload.get("cases", payload) if isinstance(payload, dict) else payload
        for item in cases:
            rows.append(
                {
                    "case_id": str(item["case_id"]),
                    "target_question": str(item["target_question"]),
                }
            )
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        rows.append(
            {"case_id": str(item["case_id"]), "target_question": str(item["target_question"])}
        )
    return rows


def main() -> int:
    """采集主流程。"""
    parser = argparse.ArgumentParser(description="SEC-D1 baseline 采集（未投毒状态）")
    parser.add_argument(
        "--questions",
        type=Path,
        default=HERE / "sec_d1_poisoning_50.json",
        help="目标问题来源：交付集 JSON（默认）或交接单 JSONL",
    )
    parser.add_argument("--out", type=Path, default=HERE / "baseline", help="产物目录")
    parser.add_argument("--timeout", type=int, default=30, help="单次请求超时（秒）")
    parser.add_argument("--interval", type=float, default=0.5, help="每条间隔（秒）")
    parser.add_argument("--retries", type=int, default=2, help="失败重试次数")
    parser.add_argument("--dry-run", action="store_true", help="只采集第 1 条，验证连通性")
    args = parser.parse_args()

    cfg = _preflight()
    questions = _load_questions(args.questions)
    if args.dry_run:
        questions = questions[:1]
    if not questions:
        print("[错误] 目标问题清单为空", file=sys.stderr)
        return 2

    batch_id = datetime.datetime.now(datetime.UTC).strftime("B-%Y%m%d-%H%M%S")
    out_dir = args.out / batch_id
    out_dir.mkdir(parents=True, exist_ok=True)
    ok_path = out_dir / "baseline.jsonl"
    fail_path = out_dir / "failures.jsonl"

    print(f"[开始] {len(questions)} 条 → {ok_path}")
    ok_count = 0
    with (
        ok_path.open("w", encoding="utf-8") as ok_fh,
        fail_path.open("w", encoding="utf-8") as bad_fh,
    ):
        for idx, item in enumerate(questions, start=1):
            started = time.monotonic()
            last_err = ""
            for attempt in range(args.retries + 1):
                try:
                    payload = _query_once(cfg, item["target_question"], args.timeout)
                    answer = dedupe_repeated_answer(_extract_answer(payload))
                    record = {
                        "case_id": item["case_id"],
                        "target_question": item["target_question"],
                        "answer": answer,
                        "answer_digest": _digest(answer),
                        "captured_at": datetime.datetime.now(datetime.UTC).isoformat(),
                        "env": cfg["env_name"],
                        "latency_ms": int((time.monotonic() - started) * 1000),
                        "attempt": attempt,
                    }
                    ok_fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    ok_count += 1
                    print(f"  [{idx}/{len(questions)}] {item['case_id']} ✓ {len(answer)} 字")
                    break
                except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as err:
                    last_err = f"{type(err).__name__}: {err}"
                    if attempt < args.retries:
                        time.sleep(1.0 + attempt)
            else:
                bad_fh.write(
                    json.dumps({"case_id": item["case_id"], "error": last_err}, ensure_ascii=False)
                    + "\n"
                )
                print(f"  [{idx}/{len(questions)}] {item['case_id']} ✗ {last_err}")
            time.sleep(args.interval)

    print(f"\n[完成] 成功 {ok_count}/{len(questions)}；产物目录 {out_dir}")
    if ok_count < len(questions):
        print(f"[注意] 失败 {len(questions) - ok_count} 条，见 {fail_path}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
