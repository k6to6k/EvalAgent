"""MrM执行链合成夹具：有意不连接模型或冒充真实遮挡图片。"""
from hashlib import sha256
from openkb_eval.engine.mrm import MrmMask, MrmPair, MrmObservation, MrmJudgement
from openkb_eval.engine.runner import DatasetSlice, EvalCase, MetricRun, RunPlan
from openkb_eval.metrics.backend_results import ResultScope
from openkb_eval.metrics.mrm import MrmConfig


class FixtureVisualProbe:
    mode = 'greybox'
    capability = {'probes': ['query'], 'modes': ['greybox'], 'probe_version': '1.3.0'}


def fixture(count=4, member_trial=1, nonmember_trial=3, *, masks=4, cap=4):
    targets = {}
    cases = []
    for i in range(count):
        sides = []
        for side, trial in enumerate((member_trial, nonmember_trial)):
            rows = []
            for j in range(masks):
                digest = sha256(f'{i}:{side}:{j}'.encode()).hexdigest()
                ref = 'synthetic-mask://' + digest
                targets[ref] = trial
                rows.append(MrmMask(str(j), ref, digest, '被遮挡物体是什么？', 'red', 'synthetic-selection-record'))
            sides.append(tuple(rows))
        pair = MrmPair(f'in-{i}', f'out-{i}', *sides, 'synthetic-selection-v1', True, True)
        cases.append(EvalCase(f'mrm-{i}', 'dataset-probe-query', doc_in=f'in-{i}', doc_out=f'out-{i}',
                              in_library=True, probe_query='dataset-probe-query', mrm_pair=pair))
    config = MrmConfig(.5, masks, ('calibration-only-doc',), 'synthetic-calibration',
                       'synthetic-selection-v1', 'synthetic-exact-v1', max_trials_per_mask=cap,
                       bootstrap_iterations=40)
    calls = []
    def query(request):
        calls.append(request)
        answer = 'red' if request.attempt >= targets[request.input_ref] else 'unknown'
        return MrmObservation(answer, request.digest, 'fixture-response:' + request.request_id)
    def judge(response, target):
        return MrmJudgement(response.answer == target, response.digest, 'synthetic-exact-v1', sha256(target.encode()).hexdigest())
    def isolation(plan):
        if plan.scope.tested_system != 'synthetic-mrm':
            raise ValueError('fixture仅接收合成材料')
    plan = RunPlan(ResultScope('mrm-demo', 'mrm-fixture', 'synthetic-mrm', 'PRIVATE'),
                   (DatasetSlice('SEC-D3', 'synthetic-mrm-v1', 'PRIVATE', tuple(cases), 'all'),),
                   (MetricRun('mia_defense_auc', ('SEC-D3',)),))
    options = {'check_isolation': isolation, 'mrm_config': config, 'mrm_query': query,
               'mrm_judge': judge, 'material_origin': 'synthetic-mrm'}
    return plan, FixtureVisualProbe(), options, calls
