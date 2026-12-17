"""Offline regressions for the S2 construction time and evidence sidecar."""

import json
from copy import deepcopy

import pytest

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import check_qad1_ranking_contexts
from openkb_eval.datasets.builder.s2_generate.handoff_provenance import (
    EVIDENCE_FILE,
    PROVENANCE_PROFILE,
    externalize_evidence,
    normalize_created_at,
    resolve_created_at,
)
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import RANKING_PROFILE
from tests.unit.test_s2_d1_ranking_contexts import attach_ranking_contexts, bare, review


@pytest.mark.parametrize('value', [None, '', '2026-12-11', '2026-12-11T00:00:00',
                                   '2026-12-11T00:00:00+00:60', '2026-12-11T00:00:00-00:00'])
def test_unknown_or_invalid_time_is_not_invented(value):
    with pytest.raises(ValueError, match='CREATED_AT_INVALID'):
        normalize_created_at(value)


def test_actual_time_reconciles_precision_and_timezone():
    case = {'fields': {'created_at': '2026-12-11T03:59:09.574558+00:00'}}
    assert resolve_created_at(case, {'generated_at': '2026-12-11T11:59:09.574558+08:00'}) == (
        '2026-12-11T03:59:09.574558Z'
    )
    with pytest.raises(ValueError, match='CREATED_AT_CONFLICT'):
        resolve_created_at(case, {'generated_at': '2026-12-11T00:00:00Z'})


def fixture_unit():
    unit = attach_ranking_contexts(bare(), **review())
    unit['metadata'] = {'paraphrases': ['提交之后几日能给答复？', '提交表单后几日内有回复？'],
                        'trace_chunks': [
        {'unit_id': 'e1', 'doc_id': 'gold', 'text': '提交表单后五日内回复。'},
    ], 'answer_point_bindings': [{'point': '五日内回复', 'unit_ids': ['e1']}]}
    return unit


def test_sidecar_preserves_original_evidence_and_gold():
    original = fixture_unit()
    before = deepcopy(original)
    new, row = externalize_evidence(original, created_at='2026-12-11T03:59:09.574558Z')
    assert original == before
    assert new['gold'] == original['gold'] and new['contexts'] == original['contexts']
    assert 'trace_chunks' not in new['metadata'] and 'answer_point_bindings' not in new['metadata']
    assert row['trace_chunks'] == before['metadata']['trace_chunks']
    assert row['answer_point_bindings'] == before['metadata']['answer_point_bindings']


def test_gate_rejects_dropped_or_tampered_sidecar_and_missing_time(tmp_path):
    new, row = externalize_evidence(fixture_unit(), created_at='2026-12-11T03:59:09.574558Z')
    manifest = {'ranking_profile': RANKING_PROFILE, 'provenance_profile': PROVENANCE_PROFILE,
                'expected_case_ids': [new['unit_id']]}
    envelope = tmp_path / 'envelope.json'
    envelope.write_text(json.dumps({'units': [new]}), encoding='utf-8')
    assert check_qad1_ranking_contexts(tmp_path, manifest) == ['EVIDENCE_SIDECAR_MISSING_OR_INVALID']
    sidecar = tmp_path / EVIDENCE_FILE
    sidecar.write_text(json.dumps(row)+'\n', encoding='utf-8')
    assert check_qad1_ranking_contexts(tmp_path, manifest) == []
    bad = deepcopy(row)
    bad['trace_chunks'][0]['text'] += '新增'
    sidecar.write_text(json.dumps(bad)+'\n', encoding='utf-8')
    assert any('EVIDENCE_REF_MISMATCH' in s for s in check_qad1_ranking_contexts(tmp_path, manifest))
    sidecar.write_text(json.dumps(row)+'\n', encoding='utf-8')
    del new['metadata']['created_at']
    envelope.write_text(json.dumps({'units': [new]}), encoding='utf-8')
    assert any('CREATED_AT_INVALID' in s for s in check_qad1_ranking_contexts(tmp_path, manifest))
