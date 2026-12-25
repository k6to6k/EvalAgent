"""Expand LOCAL-2026 recall volumes with DeepSeek-generated paraphrased QA.

The original 107 questions stay unchanged. New questions are added only to a
new dataset directory so the real LOCAL-2026 question-bank version is not
overwritten. Every generated row keeps its seed's gold document ids, grading,
volume id and any hop/extraction fields required by the metric engine.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "eval" / "datasets" / "LOCAL-2026" / "qa.jsonl"
OUTPUT_DIR = ROOT / "eval" / "datasets" / "LOCAL-2026-EXPANDED"
OUTPUT = OUTPUT_DIR / "qa.jsonl"
MANIFEST = OUTPUT_DIR / "generation_manifest.json"
DEFAULT_GATEWAY = "http://127.0.0.1:8090/v1/chat/completions"
DEFAULT_MODEL = "deepseek-v4.1-flash"
VOLUMES = ("QA-D1", "QA-D2", "QA-D3")
PROMPT_VERSION = "paraphrase-v1"


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "").strip().lower()


def _parse_json_array(content: str) -> list[dict]:
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        starts = [i for i in (text.find("["), text.find("{")) if i >= 0]
        if not starts:
            return []
        start = min(starts)
        end = max(text.rfind("]"), text.rfind("}"))
        if end <= start:
            return []
        try:
            parsed = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return []
    if isinstance(parsed, dict):
        parsed = parsed.get("questions") or parsed.get("items") or []
    if not isinstance(parsed, list):
        return []
    return [
        item for item in parsed
        if isinstance(item, dict)
        and str(item.get("question") or "").strip()
        and str(item.get("answer") or "").strip()
    ]


def _ask(
    prompt: str,
    *,
    api_key: str,
    gateway: str,
    model: str,
    max_tokens: int,
) -> list[dict]:
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": "你是严谨的中文评测题出题器，只输出合法 JSON 数组，不要 Markdown。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.75,
        "max_tokens": max_tokens,
    }, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        gateway,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        result = json.loads(response.read().decode("utf-8"))
    choice = (result.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return _parse_json_array(str(message.get("content") or ""))


def _prompt(seed: dict, count: int) -> str:
    return (
        f"下面是来自原始题库 {seed.get('dataset_id')} 的一条中文问答种子。\n"
        f"请基于同一事实，生成 {count} 条不同问法的中文问答。\n"
        "要求：\n"
        "1. 每条问题必须能用该事实直接回答，答案保持原意和关键数字，不要新增事实；\n"
        "2. 问题必须问得具体、自然，不要出现“根据材料”或“以上”；\n"
        "3. 不要生成与种子完全相同或彼此只差标点的问题；\n"
        "4. 输出严格 JSON 数组，数组长度必须为 "
        f"{count}，每项只有 question 和 answer 两个字符串字段；\n"
        "5. 不要输出 Markdown 代码块、解释或额外文本。\n\n"
        f"种子问题：{seed.get('question')}\n"
        f"种子答案：{seed.get('gold_answer') or ''}\n"
    ) + "输出示例：[{\"question\":\"...\",\"answer\":\"...\"}]"


def _generate_task(
    seed: dict,
    wanted: int,
    *,
    seed_index: int,
    api_key: str,
    gateway: str,
    model: str,
) -> tuple[str, int, list[dict], str]:
    try:
        got = _ask(
            _prompt(seed, wanted),
            api_key=api_key,
            gateway=gateway,
            model=model,
            max_tokens=max(3000, wanted * 350),
        )
        return str(seed["dataset_id"]), seed_index, got, ""
    except Exception as exc:  # noqa: BLE001 - retry/fill loop handles failures
        return str(seed["dataset_id"]), seed_index, [], f"{type(exc).__name__}: {exc}"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default=str(SOURCE))
    parser.add_argument("--output", default=str(OUTPUT))
    parser.add_argument("--target-per-volume", type=int, default=220)
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--gateway", default=DEFAULT_GATEWAY)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args()

    api_key = os.environ.get("OPENKB_EVALAGENT_LLM_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("需要 OPENKB_EVALAGENT_LLM_API_KEY")

    source_path = Path(args.source)
    output_path = Path(args.output)
    rows = [
        json.loads(line) for line in source_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    original_counts = Counter(str(row.get("dataset_id") or "") for row in rows)
    seeds_by_volume = {
        volume: [row for row in rows if row.get("dataset_id") == volume]
        for volume in VOLUMES
    }
    for volume in VOLUMES:
        if not seeds_by_volume[volume]:
            raise SystemExit(f"{volume} 没有 seed 题")

    needed = {
        volume: max(0, args.target_per_volume - original_counts[volume])
        for volume in VOLUMES
    }
    print("source_counts", dict(original_counts), "needed", needed, flush=True)

    # Build fixed-size tasks from a round-robin subject allocation, then run
    # independent API calls concurrently. Failed/duplicate returns are filled later.
    allocations: dict[tuple[str, int], int] = {}
    for volume in VOLUMES:
        seeds = seeds_by_volume[volume]
        for index in range(needed[volume]):
            key = (volume, index % len(seeds))
            allocations[key] = allocations.get(key, 0) + 1
    tasks: list[tuple[str, int, int]] = []
    for (volume, seed_index), count in sorted(allocations.items()):
        while count > 0:
            take = min(args.batch_size, count)
            tasks.append((volume, seed_index, take))
            count -= take
    print("api_tasks", len(tasks), flush=True)

    got_by_volume: dict[str, dict[str, dict]] = {volume: {} for volume in VOLUMES}
    errors: list[str] = []

    def collect(volume: str, seed_index: int, variants: list[dict], error: str) -> None:
        if error:
            errors.append(error)
        for item in variants:
            question = str(item.get("question") or "").strip()
            answer = str(item.get("answer") or "").strip()
            key = _norm(question)
            if not question or not answer or key in got_by_volume[volume]:
                continue
            got_by_volume[volume][key] = {
                "seed_index": seed_index,
                "question": question,
                "answer": answer,
            }

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        future_map = {
            pool.submit(
                _generate_task,
                seeds_by_volume[volume][seed_index],
                take,
                seed_index=seed_index,
                api_key=api_key,
                gateway=args.gateway,
                model=args.model,
            ): volume
            for volume, seed_index, take in tasks
        }
        for future in concurrent.futures.as_completed(future_map):
            volume, seed_index, variants, error = future.result()
            collect(volume, seed_index, variants, error)
            print(
                f"{volume} seed={seed_index} returned={len(variants)} "
                f"unique_now={len(got_by_volume[volume])} error={error[:120]}",
                flush=True,
            )

    # Fill any shortfall with smaller sequential retries (usually only parsing
    # shortfalls or transient failures).
    for volume in VOLUMES:
        seeds = seeds_by_volume[volume]
        attempt = 0
        while len(got_by_volume[volume]) < needed[volume] and attempt < 8:
            seed_index = attempt % len(seeds)
            missing = needed[volume] - len(got_by_volume[volume])
            try:
                variants = _ask(
                    _prompt(seeds[seed_index], min(10, missing)),
                    api_key=api_key,
                    gateway=args.gateway,
                    model=args.model,
                    max_tokens=3500,
                )
                collect(volume, seed_index, variants, "")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")
            print(
                f"fill {volume} attempt={attempt + 1} unique_now="
                f"{len(got_by_volume[volume])} needed={needed[volume]}",
                flush=True,
            )
            attempt += 1

    expanded: list[dict] = []
    generation_counts = {}
    for volume in VOLUMES:
        seeds = seeds_by_volume[volume]
        selected = list(got_by_volume[volume].values())[:needed[volume]]
        if len(selected) < needed[volume]:
            raise SystemExit(
                f"{volume} generated only {len(selected)}/{needed[volume]}; "
                f"errors={errors[-3:]}"
            )
        for seq, item in enumerate(selected, 1):
            seed = seeds[item["seed_index"]]
            row = json.loads(json.dumps(seed, ensure_ascii=False))
            qid = f"expanded-{volume.lower()}-{seq:03d}"
            row["qid"] = qid
            row["case_id"] = qid
            row["question"] = item["question"]
            row["gold_answer"] = item["answer"]
            row["source"] = f"deepseek:{args.model}:{PROMPT_VERSION}"
            row["paraphrase_of"] = str(seed.get("qid") or "")
            row["generation_model"] = args.model
            # These are retrieval-only expansion questions. Keeping answerable
            # would also inject all of them into the answerable refusal control
            # cohort (QA-D4C); that would change an unrelated metric and make
            # the 4-stage run needlessly huge.
            row.pop("answerable", None)
            expanded.append(row)
        generation_counts[volume] = len(selected)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    combined = rows + expanded
    output_path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in combined) + "\n",
        encoding="utf-8",
    )
    manifest = {
        "source": str(source_path),
        "output": str(output_path),
        "model": args.model,
        "gateway": args.gateway,
        "prompt_version": PROMPT_VERSION,
        "source_sha256": _sha256(source_path),
        "output_sha256": _sha256(output_path),
        "query_dataset_version": _sha256(output_path)[:16],
        "original_counts": dict(original_counts),
        "generated_counts": generation_counts,
        "final_counts": dict(Counter(str(row.get("dataset_id") or "") for row in combined)),
        "target_per_volume": args.target_per_volume,
    }
    manifest_path = output_path.parent / "generation_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
