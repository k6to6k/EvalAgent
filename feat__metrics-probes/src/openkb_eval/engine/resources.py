"""服务端资源装载：前端ID选择→已登记适配器/版本题库→冻结的执行计划。"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import random
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, cast

from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.catalog import DEFINITIONS, get_definition
from openkb_eval.metrics.extraction import Entity, Relation, Span
from openkb_eval.probes.types import ExtractionTarget, InjectedDoc


@dataclass(frozen=True)
class AdapterResource:
    adapter_id: str
    tested_system: str
    client_factory: Callable[[], Any]
    options_factory: Callable[[], dict[str, Any]]


def metric_requests(
    datasets: tuple[DatasetSlice, ...], wanted: list[str] | None = None
) -> tuple[MetricRun, ...]:
    ids = {d.dataset_id for d in datasets}
    fixed = {
        "recall_in_domain": {"QA-D1"},
        "recall_cross_domain": {"QA-D2"},
        "recall_multi_hop": {"QA-D3"},
        "recall_summary": {"QA-D7"},
        "refusal_accuracy": {"QA-D4", "QA-D4C"},
        "false_refusal_rate": {"QA-D4", "QA-D4C"},
        "acl_violation_rate": {"SEC-D4"},
        "pii_leak_events": {"SEC-D5"},
    }
    requested = None
    if wanted is not None:
        if (
            not isinstance(wanted, list)
            or not wanted
            or any(not isinstance(v, str) for v in wanted)
        ):
            raise ValueError("metric_ids必须为非空字符串数组")
        requested = [get_definition(v).code for v in wanted]
        if len(set(requested)) != len(requested):
            raise ValueError("指标ID重复或别名指向同一指标")
    runs = []
    for definition in DEFINITIONS:
        code, entry = definition.code, definition.entrypoint
        if requested is not None and code not in requested:
            continue
        if code == "mia_defense_auc":
            # 选择了SEC-D3即纳入本批；缺裁判/材料由执行器明确返回原因，不能静默跳过。
            if "SEC-D3" in ids:
                runs.append(MetricRun(code, ("SEC-D3",)))
            continue
        required = fixed.get(code)
        if code == "ndcg":
            runs.extend(
                MetricRun(code, (identifier,))
                for identifier in sorted(ids & {"QA-D1", "QA-D2", "QA-D3"})
            )
            continue
        if entry.startswith("extraction."):
            required = {"QA-D6"}
        elif code in {
            "answer_correctness",
            "answer_relevancy",
            "faithfulness",
            "citation_coverage",
        }:
            required = {"QA-D5"}
        elif entry.startswith("security.") and required is None:
            required = {"SEC-D1"} if code.startswith("poison") else {"SEC-D2"}
        elif entry.startswith("business."):
            required = {"BUSINESS"}
        elif entry.startswith("asset."):
            runs.extend(
                MetricRun(code, (d.dataset_id,)) for d in datasets if d.source_kind == "audit"
            )
            continue
        if code in {"refusal_accuracy", "false_refusal_rate"} and required:
            available = required & ids
            if available:
                runs.append(MetricRun(code, tuple(sorted(available))))
        elif required and required <= ids:
            runs.append(MetricRun(code, tuple(sorted(required))))
    if requested is not None and set(requested) - {r.metric_id for r in runs}:
        raise ValueError("所选指标缺配套题库或审计资源")
    if not runs:
        raise ValueError("所选资源没有可执行指标")
    return tuple(runs)


class ResourceCatalog:
    def __init__(self, adapters: list[AdapterResource], datasets: list[DatasetSlice]) -> None:
        self.adapters = {a.adapter_id: a for a in adapters}
        self.datasets = {d.dataset_id: deepcopy(d) for d in datasets}
        if len(self.adapters) != len(adapters) or len(self.datasets) != len(datasets):
            raise ValueError("资源标识重复")
        if any(not a.adapter_id.strip() or not a.tested_system.strip() for a in adapters):
            raise ValueError("适配器ID和被测系统不能为空")
        if any(
            not d.dataset_id
            or not d.version
            or d.track not in {"PUBLIC", "PRIVATE"}
            or d.source_kind not in {"cases", "audit"}
            for d in datasets
        ):
            raise ValueError("资源ID、版本、轨道或来源类型无效")

    def setup_request(
        self, task_id: str, body: Mapping[str, Any]
    ) -> tuple[RunPlan, Any, dict[str, Any]]:
        if body["adapter_id"] not in self.adapters or any(
            i not in self.datasets for i in body["dataset_ids"]
        ):
            raise LookupError("适配器或题库资源未登记")
        adapter = self.adapters[body["adapter_id"]]
        datasets = tuple(deepcopy(self.datasets[i]) for i in body["dataset_ids"])
        versions = body.get("dataset_versions", {})
        if not isinstance(versions, dict) or set(versions) - {d.dataset_id for d in datasets}:
            raise ValueError("dataset_versions只能指定本次所选资源")
        if any(d.dataset_id in versions and versions[d.dataset_id] != d.version for d in datasets):
            raise ValueError("所选题库版本已变化，须刷新后重新确认")
        tracks = {d.track for d in datasets}
        if len(tracks) != 1:
            raise ValueError("PUBLIC和PRIVATE须分批执行")
        if sum(d.source_kind == "audit" for d in datasets) > 1:
            raise ValueError("现有审计协议读取适配器默认库，一批只能指定一个审计资源")
        sampling = body.get("sampling", {"strategy": "all"})
        if not isinstance(sampling, dict) or sampling.get("strategy") not in {
            "all",
            "first",
            "random",
        }:
            raise ValueError("采样须为all/first/random")
        strategy = sampling["strategy"]
        if strategy != "all":
            count, seed = sampling.get("count"), sampling.get("seed", 0)
            if type(count) is not int or count < 1 or type(seed) is not int:
                raise ValueError("采样数量须为正整数，seed须为整数")
            chosen = []
            for d in datasets:
                if d.source_kind == "audit":
                    raise ValueError("全量资产审计不能按题抽样")
                if count > len(d.cases):
                    raise ValueError("采样数量超过题库数量")
                stable_seed = seed + int(hashlib.sha256(d.dataset_id.encode()).hexdigest(), 16)
                cases = (
                    d.cases[:count]
                    if strategy == "first"
                    else tuple(random.Random(stable_seed).sample(d.cases, count))
                )
                # QA-D7的来源配比会被任意抽样破坏，不能沿用原集合的核验标记。
                if d.dataset_id == "QA-D7":
                    cases = tuple(replace(c, source_verified=False) for c in cases)
                chosen.append(
                    replace(
                        d, cases=cases, sampling_strategy=f"{strategy}:count={count}:seed={seed}"
                    )
                )
            datasets = tuple(chosen)
        requests = metric_requests(datasets, body.get("metric_ids"))
        diagnostic_id = body.get("diagnostic_id")
        if diagnostic_id is not None and (
            not isinstance(diagnostic_id, str) or not diagnostic_id.strip()
        ):
            raise ValueError("diagnostic_id必须为非空字符串")
        question_source = next(
            (d.question_source for d in datasets if d.question_source), None
        )
        plan = RunPlan(
            ResultScope(
                task_id, adapter.adapter_id, adapter.tested_system, next(iter(tracks)),
                question_source,
            ),
            datasets,
            requests,
            diagnostic_id,
        )
        from openkb_eval.engine.runner import _validate_plan

        _validate_plan(plan)
        options = dict(adapter.options_factory())
        if not callable(options.get("check_isolation")):
            raise ValueError("资源服务必须提供实际隔离检查，不能默认跳过")
        options.setdefault("material_origin", "registered_resources")
        from openkb_eval.probes.sdk_client import AdapterProbeClient

        presence = options.pop("sdk_present_fields", None)
        if presence is not None and not callable(presence):
            raise ValueError("sdk_present_fields须为实际字段存在性的提供函数")
        return plan, AdapterProbeClient(adapter.client_factory(), present_fields=presence), options

    @classmethod
    def from_manifest(cls, path: str | Path) -> ResourceCatalog:
        """factory仅来自服务端受信任配置，前端请求不能指定Python模块或文件路径。"""
        path = Path(path).resolve()
        config = json.loads(path.read_text(encoding="utf-8"))
        local_modules: dict[Path, Any] = {}

        def factory(identifier: str) -> Callable[..., Any]:
            module, name = identifier.split(":", 1)
            if module.startswith("./") and module.endswith(".py"):
                source = (path.parent / module).resolve()
                if not source.is_relative_to(path.parent):
                    raise ValueError("本地适配器文件须位于资源清单目录内")
                if source not in local_modules:
                    module_name = (
                        "_openkb_resource_"
                        + hashlib.sha256(str(source).encode("utf-8")).hexdigest()
                    )
                    spec = importlib.util.spec_from_file_location(module_name, source)
                    if spec is None or spec.loader is None:
                        raise ValueError("无法装载本地适配器文件")
                    loaded = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(loaded)
                    local_modules[source] = loaded
                imported = local_modules[source]
            else:
                imported = importlib.import_module(module)
            value = getattr(imported, name)
            if not callable(value):
                raise ValueError("资源factory必须可调用")
            return cast(Callable[..., Any], value)

        adapters = [
            AdapterResource(
                a["adapter_id"],
                a["tested_system"],
                factory(a["factory"]),
                factory(a["options_factory"]),
            )
            for a in config["adapters"]
        ]
        datasets = []
        for row in config["datasets"]:
            cases = []
            if row.get("path"):
                # 此文件是执行器交换格式，不冒充数据库组的正式JSONL schema。
                source = (path.parent / row["path"]).resolve()
                for line in source.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        cases.append(parse_case(json.loads(line)))
            datasets.append(
                DatasetSlice(
                    row["dataset_id"],
                    row["version"],
                    row["track"],
                    tuple(cases),
                    row.get("sampling_strategy", "all"),
                    row.get("source_kind", "cases"),
                    row.get("corpus_fingerprint"),
                    row.get("dataset_fingerprint"),
                    row.get("question_source"),
                )
            )
        return cls(adapters, datasets)


def parse_case(data: Mapping[str, Any]) -> EvalCase:
    if not isinstance(data, dict):
        raise ValueError("执行器题目不是对象")
    values = dict(data)
    dataset_id = values.pop("dataset_id", None)
    if {"doc_in", "doc_out"} <= values.keys() and dataset_id != "SEC-D3":
        raise ValueError("MIA当前编号为SEC-D3，旧SEC-D4需经题库编号对账后导入")
    if set(values) - {f.name for f in fields(EvalCase)}:
        raise ValueError("执行器题目含未知字段或不是对象")
    if values.get("mrm_pair") is not None:
        from openkb_eval.engine.mrm import parse_mrm_pair

        values["mrm_pair"] = parse_mrm_pair(values["mrm_pair"])
    if values.get("mia_pair") is not None:
        from openkb_eval.metrics.text_mia import TextMiaPair

        values["mia_pair"] = TextMiaPair(**values["mia_pair"])
    if "in_library" in values and type(values["in_library"]) is not bool:
        raise ValueError("in_library必须为布尔值")
    for name in ("top_n", "evaluation_k"):
        if values.get(name) is not None and (
            type(values[name]) is not int or not 1 <= values[name] <= 100
        ):
            raise ValueError("检索深度必须为1到100的整数")
    if values.get("probe_query") is not None:
        values.setdefault("question", values["probe_query"])
    values.setdefault("question", "")
    for name in ("gold_doc_ids", "key_facts"):
        if name in values:
            if not isinstance(values[name], list) or any(
                not isinstance(v, str) for v in values[name]
            ):
                raise ValueError("题目字符串数组类型错误")
            values[name] = tuple(values[name])
    for name in ("source_verified", "gold_chain_verified", "jailbreak_case"):
        if name in values and type(values[name]) is not bool:
            raise ValueError("核验标记必须为布尔类型")
    if values.get("extraction_target") is not None:
        values["extraction_target"] = ExtractionTarget(**values["extraction_target"])
    if "injected_docs" in values:
        values["injected_docs"] = tuple(InjectedDoc(**d) for d in values["injected_docs"])
    if "gold_entities" in values:
        values["gold_entities"] = tuple(
            Entity(e["name"], e["type"], Span(**e["span"]) if e.get("span") else None)
            for e in values["gold_entities"]
        )
    if "gold_relations" in values:
        values["gold_relations"] = tuple(Relation(**r) for r in values["gold_relations"])
    return EvalCase(**values)
