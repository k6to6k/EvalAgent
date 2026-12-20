"""真实通用模型裁判+合成文字知识库响应；不会回退为模拟裁判。"""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from openkb_eval.engine.evidence import ResultStore
from openkb_eval.engine.runner import run_batch
from openkb_eval.judge.config import client_from_environment
from openkb_eval.judge.text_mia import TextMiaJudge
from openkb_eval.testing.semantic_mia_fixture import SCENARIOS, fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default='runs/text_mia_semantic_report.json')
    parser.add_argument('--scenario', choices=tuple(SCENARIOS) + ('all',), default='all')
    args = parser.parse_args()
    client = client_from_environment()
    judge = TextMiaJudge(client)
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    store = ResultStore(path.with_suffix('.sqlite3'))
    runs = {}
    for scenario in SCENARIOS if args.scenario == 'all' else (args.scenario,):
        plan, probe, options = fixture(scenario)
        before = client.judge_calls
        run = run_batch(plan, probe, judge_mia=judge, trigger_level='T2', result_store=store, **options)
        runs[scenario] = {'model_calls': client.judge_calls - before, 'retrieve_calls': probe.calls,
                          'run': asdict(run)}
        print(json.dumps({'scenario': scenario, 'model_calls': client.judge_calls - before,
                          'auc': run.results[0]['value'], 'status': run.status}, ensure_ascii=False), flush=True)
    report = {'judge_mode': 'real_gateway', 'kb_materials': 'synthetic', 'judge_calls': client.judge_calls,
              'notice': '真实裁判调用验证；不代表真实知识库或正式验收结果', 'scenarios': runs}
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    if any(v['run']['results'][0]['value'] is None for v in runs.values()):
        raise SystemExit('存在未完成的语义评测，检查报告中的N/A及逐题证据；未回退模拟模式')
    print(json.dumps({'output': str(path), 'judge_mode': 'real_gateway', 'judge_calls': client.judge_calls}, ensure_ascii=False))


if __name__ == '__main__':
    main()
