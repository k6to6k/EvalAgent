"""文字MIA端到端合成演示；零模型调用、不使用MrM。"""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
from openkb_eval.engine.runner import run_batch
from openkb_eval.testing.text_mia_fixture import fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default='text_mia_report.json')
    args = parser.parse_args()
    reports = {}
    for scenario in ('member_overlap', 'shared_only', 'empty'):
        plan, probe, options = fixture(60, scenario)
        run = run_batch(plan, probe, trigger_level='T2', **options)
        reports[scenario] = {'retrieve_calls': len(probe.calls), 'run': asdict(run)}
    Path(args.output).write_text(json.dumps({'materials': 'synthetic_only', 'remote_model_calls': 0,
        'notice': '验证字面重合基线和执行链，不表示真实攻击有效或系统无泄露', 'scenarios': reports},
        ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'output': args.output, 'remote_model_calls': 0,
                     'auc': {k: v['run']['results'][0]['value'] for k,v in reports.items()}},
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
