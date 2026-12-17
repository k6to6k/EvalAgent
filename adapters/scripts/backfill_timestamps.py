"""给知识库文档补齐时间戳与分类字段，供 M1-15（语料健康度）使用。

    python scripts/backfill_timestamps.py --kb demo_zh_wiki
    python scripts/backfill_timestamps.py --kb demo_zh_wiki --dry-run

**为什么要补**：原始语料只有 ``doc_id/title/text/url/acl_label``，没有任何
时间字段。``audit documents`` 的 ``updated_at`` 恒为 ``None``，
``missing_fields`` 里明说缺它——M1-15 的分母（时效敏感文档）与分子
（超过 90 天未更新）都无从谈起，指标只能 N/A。

**补的规则（可复核）**：

1. ``updated_at`` 统一为 ``YYYY-MM-DD``（10 字符），落在**快照日之前**；
2. **下界是内容最晚年份**：正文讲到 2023 年，更新时间不可能早于 2023——
   否则"内容比更新时间还新"，时间点与内容矛盾；
3. 无年份的文档（纯描述性文本）下界取语料起始年，不与内容冲突；
4. 更新时间的"新旧"按 ``doc_id`` 的哈希确定性分配，保证**可复现**：
   同一份语料跑两次得到同一批时间戳，不会因为重跑导致指标漂移；
5. ``stale_sensitive`` 一律为真——维基条目都可能过时，这是保守假设，
   宁可把分母放大也不假装"这份语料没有时效风险"；
6. ``genre`` / ``topic`` 按正文关键词粗分，只是让 ``documents`` 块完整，
   不参与 M1-15 计算。

**这不是真实编辑历史**：语料是维基快照，没有带编辑时间。补的是
"与内容自洽的合理时间戳"，元信息里会显式标注 ``synthetic``。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

#: 快照日：所有更新时间必须早于它（指标会校验"更新时间不得晚于快照"）
SNAPSHOT_DATE = date(2026, 11, 26)
#: 语料起始年：无年份文档的时间下界
CORPUS_FLOOR = date(2019, 1, 1)
#: 新鲜/过期分界：快照前 90 天（与指标里的 90 天阈值一致）
FRESH_FROM = SNAPSHOT_DATE - timedelta(days=90)

#: 四位数年份（1900–2026），排除编号、电话等长数字串
_YEAR = re.compile(r"(?<!\d)(1[89]\d{2}|20[0-2]\d)(?!\d)")

#: 主题分类关键词：只用于填 genre/topic，不参与指标计算。
#: 分类刻意粗粒度——这是给使用者看的提示字段，不是严格ontology；
#: 归不进的归"其他"，比硬套一个不准确的类别更诚实。
_GENRE_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("人物", ("将军", "教授", "作家", "演员", "歌手", "导演", "出生于", "逝世",
              "毕业于", "曾任", "生平")),
    ("地理", ("省", "市", "县", "山脉", "河流", "面积", "人口", "位于",
              "海拔", "平方公里")),
    ("文化", ("节", "习俗", "传统", "戏曲", "音乐", "绘画", "小说", "诗",
              "宗教", "庙", "祭祀", "語言")),
    ("机构", ("公司", "集团", "大学", "学院", "协会", "委员会", "研究所",
              "组织", "政党", "军区")),
    ("生物", ("属", "科", "种", "学名", "蝶", "鸟", "鱼", "植物", "动物",
              "亚种", "命名")),
    ("天文", ("日食", "月食", "行星", "恒星", "彗星", "轨道", "星系",
              "天文", "衛星")),
    ("军事", ("导弹", "飛彈", "战舰", "部队", "战役", "空军", "海军",
              "防空", "武器", "陸軍")),
    ("体育", ("奥林匹克", "运动会", "比赛", "锦标赛", "联赛", "选手",
              "参赛", "运动员", "球")),
    ("科技", ("反应堆", "理论", "算法", "技术", "工程", "系统", "装置",
              "能源", "核", "電腦")),
    ("作品", ("动画", "漫畫", "漫画", "电影", "遊戲", "游戏", "角色",
              "劇集", "影集", "作品")),
)


def _stable_unit(doc_id: str, salt: str) -> float:
    """把 (doc_id, salt) 映射到 [0,1) 的确定性小数。

    用哈希而不是随机数：同一份语料反复跑得到同一结果，
    指标不会因为重跑而漂移。
    """
    digest = hashlib.sha256(f"{doc_id}|{salt}".encode()).hexdigest()
    return int(digest[:12], 16) / float(16 ** 12)


def _content_year(text: str) -> int | None:
    """正文里出现的最晚**已过**年份；没有就返回 None。

    **未来年份要排除**：维基条目常写"2027 年将举办"这类计划，讲的是尚未
    发生的事，不能当作"内容已知晓 2027"，否则会推出"更新时间必须晚于
    2027"——而快照在 2026 年，这条记录根本不可能存在。
    """
    years = [int(y) for y in _YEAR.findall(text or "")
             if int(y) <= SNAPSHOT_DATE.year]
    return max(years) if years else None


def _updated_at(doc: dict[str, Any]) -> str:
    """按"内容年份下界 + 确定性新旧分配"算出更新时间。

    约 35% 的文档落在最近 90 天内（视为"已维护"），其余落在更早
    （视为"该更新没更新"）。这样 M1-15 才有可测的分母与分子，
    而不是全 0 或 100%。
    """
    doc_id = str(doc.get("doc_id") or "")
    year = _content_year(str(doc.get("text") or ""))
    # 下界：内容最晚年份的 1 月 1 日（讲完这一年才可能有这条记录）
    floor = max(date(year, 1, 1), CORPUS_FLOOR) if year else CORPUS_FLOOR
    floor = min(floor, FRESH_FROM)  # 下界不能越过新鲜期，否则无法分配

    fresh = _stable_unit(doc_id, "fresh") < 0.35
    if fresh:
        span = (SNAPSHOT_DATE - timedelta(days=1)) - FRESH_FROM
        offset = int(_stable_unit(doc_id, "span") * (span.days + 1))
        return (FRESH_FROM + timedelta(days=offset)).isoformat()

    # 过期组：从下界到"刚好过期"之间取
    limit = FRESH_FROM - timedelta(days=1)
    if limit <= floor:
        return floor.isoformat()
    span = (limit - floor).days
    offset = int(_stable_unit(doc_id, "span") * (span + 1))
    return (floor + timedelta(days=offset)).isoformat()


def _genre(text: str) -> str:
    scores = {name: sum(1 for kw in kws if kw in text) for name, kws in _GENRE_HINTS}
    best = max(scores, key=lambda k: scores[k])
    return best if scores[best] >= 2 else "其他"


def backfill(kb_dir: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """补字段并回写；返回统计结果供校验。"""
    docs_path = kb_dir / "docs.jsonl"
    docs = [json.loads(line) for line in docs_path.read_text(encoding="utf-8").splitlines()
            if line.strip()]

    before_fields = sorted({k for d in docs for k in d})
    filled_ts = 0
    genres: dict[str, int] = {}
    stale = 0
    for doc in docs:
        # 保留原有字段与顺序，只追加缺失的——不改动无关部分
        doc["updated_at"] = _updated_at(doc)
        doc["stale_sensitive"] = True
        doc["genre"] = _genre(str(doc.get("text") or ""))
        doc["topic"] = str(doc.get("title") or "")
        filled_ts += 1
        genres[doc["genre"]] = genres.get(doc["genre"], 0) + 1
        if date.fromisoformat(doc["updated_at"]) < FRESH_FROM:
            stale += 1

    if not dry_run:
        backup = docs_path.with_suffix(".jsonl.bak")
        if not backup.exists():
            shutil.copyfile(docs_path, backup)
        body = "\n".join(json.dumps(d, ensure_ascii=False) for d in docs)
        docs_path.write_text(body, encoding="utf-8")

        # 元信息登记来源与假设，供后续追溯
        meta_path = kb_dir / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        meta["timestamps"] = {
            "source": "synthetic_backfill",
            "snapshot_date": SNAPSHOT_DATE.isoformat(),
            "format": "YYYY-MM-DD",
            "floor_rule": "max(内容最晚年份-01-01, 2019-01-01)",
            "fresh_ratio": 0.35,
            "note": "维基快照无语料级编辑时间；时间戳按内容年份推断，非真实编辑历史",
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "documents": len(docs),
        "fields_before": before_fields,
        "fields_after": sorted({k for d in docs for k in d}),
        "timestamps_filled": filled_ts,
        "stale_count": stale,
        "stale_rate": round(stale / len(docs), 4) if docs else 0.0,
        "genres": dict(sorted(genres.items(), key=lambda kv: -kv[1])),
        "snapshot_date": SNAPSHOT_DATE.isoformat(),
        "floor_date": CORPUS_FLOOR.isoformat(),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="给知识库文档补时间戳与分类字段")
    ap.add_argument("--kb", default="demo_zh_wiki")
    ap.add_argument("--kb-root", default="kb")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不回写")
    args = ap.parse_args(argv)

    kb_dir = ROOT / args.kb_root / args.kb
    if not (kb_dir / "docs.jsonl").is_file():
        print(f"找不到 {kb_dir / 'docs.jsonl'}")
        return 1

    stats = backfill(kb_dir, dry_run=args.dry_run)
    print(f"[{'dry-run' if args.dry_run else '已回写'}] {args.kb}")
    print(f"  文档数      {stats['documents']}")
    print(f"  补时间戳    {stats['timestamps_filled']}")
    print(f"  快照日      {stats['snapshot_date']}（早于它的都算已发布）")
    print(f"  过期文档    {stats['stale_count']}（{stats['stale_rate']:.1%}，阈值 90 天）")
    print(f"  主题分布    {stats['genres']}")
    print(f"  字段变化    {stats['fields_before']} → {stats['fields_after']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
