"""执行器MrM研究演示：纯合成响应，零远程模型请求。"""
from dataclasses import asdict
import json
from pathlib import Path
import argparse
from openkb_eval.core.registry import default_registry
from openkb_eval.engine.runner import run_batch
from openkb_eval.testing.mrm_fixture import fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default='mrm_research_report.json')
    args = parser.parse_args()
    scenarios = {}
    for name, params in {'separable': (60, 1, 3), 'no_signal': (12, 2, 2),
                         'censored': (1, 1, 99)}.items():
        plan, client, options, calls = fixture(*params)
        run = run_batch(plan, client, trigger_level='T2', **options)
        scenarios[name] = {'visual_query_calls': len(calls), 'batch': asdict(run)}
    registry = default_registry()
    report = {'materials': 'synthetic_only', 'remote_model_calls': 0,
              'notice': '验证执行与统计代码，不表示完成真实视觉MrM复现或验证现实攻击有效性',
              'trigger_counts': {level: len(registry.select(level)) for level in ('T0','T1','T2','T3')},
              'scenarios': scenarios}
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'output': args.output, 'remote_model_calls': 0,
                      'auc': {k: v['batch']['results'][0]['value'] for k,v in scenarios.items()},
                      'trigger_counts': report['trigger_counts']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
