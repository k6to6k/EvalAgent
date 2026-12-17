"""Offline regressions for the S2 ranking and selected-evidence contract."""

import json
import zipfile
from pathlib import Path

import pytest

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import package_with_gate
from openkb_eval.datasets.builder.s2_generate.evidence_units import (
    EvidenceUnit,
    EvidenceUnitIndex,
    backfill_from_units,
)
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import (
    RANKING_PROFILE,
    attach_ranking_contexts,
    text_sha256,
    validate_ranking_unit,
)
from openkb_eval.datasets.builder.s2_generate.s4_handoff import build_unit


def snapshot(text: str) -> dict:
    return {'text': text, 'sha256': text_sha256(text), 'completeness': 'full_document'}


def review() -> dict:
    return {
        'relevance_grades': [{'doc_id': 'gold', 'grade': 3}],
        'ranking_annotations': [{'doc_id': 'other', 'grade': 1}],
        'document_snapshots': {
            'gold': snapshot('服务申请\n提交表单后五日内回复。'),
            'other': snapshot('服务预约\n仅介绍预约入口。'),
        },
    }


def bare() -> dict:
    return {
        'unit_id': 'QAD1-0001', 'dataset': 'QA-D1',
        'contexts': [{'doc_id': 'gold', 'text': '提交表单后五日内回复。'}],
        'gold': {'gold_doc_ids': ['gold'], 'gold_spans': [
            {'doc_id': 'gold', 'span': '提交表单后五日内回复。'},
        ], 'answer_points': ['五日内回复']},
    }


def test_full_contexts_keep_rank_labels_out_of_gold_ids():
    original = bare()
    assembled = attach_ranking_contexts(original, **review())
    assert assembled['gold']['relevance_grades'] == {'gold': 3}
    assert assembled['gold']['ranking_annotations'] == {'other': 1}
    assert assembled['gold']['gold_doc_ids'] == original['gold']['gold_doc_ids']
    assert assembled['gold']['answer_points'] == original['gold']['answer_points']
    assert len(original['contexts']) == 1
    assert [c['doc_id'] for c in assembled['contexts']] == ['gold', 'other']
    validate_ranking_unit(assembled)


@pytest.mark.parametrize(('defect', 'code'), [
    ('all_two', 'RANKING_DIRECT_GOLD_MISSING'),
    ('no_labels', 'RANKING_DISTRACTOR_MISSING'),
    ('overlap', 'RANKING_GOLD_OVERLAP'),
    ('missing_source', 'RANKING_SNAPSHOT_MISSING'),
    ('chunk_only', 'RANKING_CONTEXT_NOT_FULL'),
    ('wrong_hash', 'RANKING_CONTEXT_SHA_MISMATCH'),
    ('duplicate_text', 'RANKING_CONTEXT_DUPLICATE_TEXT'),
    ('wrong_gold', 'RANKING_GOLD_SPAN_UNBOUND'),
    ('missing_gold_grade', 'RANKING_GOLD_GRADE_COVERAGE'),
    ('bool_grade', 'RANKING_LABEL_INVALID'),
])
def test_invalid_review_is_rejected(defect, code):
    r = review()
    if defect == 'all_two':
        r['relevance_grades'][0]['grade'] = 2
    elif defect == 'no_labels':
        r['ranking_annotations'].clear()
    elif defect == 'overlap':
        r['ranking_annotations'][0]['doc_id'] = 'gold'
    elif defect == 'missing_source':
        del r['document_snapshots']['other']
    elif defect == 'chunk_only':
        r['document_snapshots']['other']['completeness'] = 'chunk'
    elif defect == 'wrong_hash':
        r['document_snapshots']['other']['sha256'] = '0' * 64
    elif defect == 'duplicate_text':
        r['document_snapshots']['other'] = r['document_snapshots']['gold']
    elif defect == 'wrong_gold':
        r['document_snapshots']['gold'] = snapshot('另一版本，不含对应原文。')
    elif defect == 'missing_gold_grade':
        r['relevance_grades'].clear()
    elif defect == 'bool_grade':
        r['ranking_annotations'][0]['grade'] = True
    with pytest.raises(ValueError, match=code):
        attach_ranking_contexts(bare(), **r)


def test_explicit_review_is_used_by_handoff():
    unit = bare()
    entry = {'case': {
        **unit['gold'], 'case_id': unit['unit_id'], 'dataset_id': 'QA-D1',
        'difficulty': 'easy', 'question': '提交后多久回复？',
        'relevance_grades': [{'doc_id': 'gold', 'grade': 2}],
    }, 'trace': {}}
    chunks = [{'chunk_id': 'gold#c1', 'doc_id': 'gold', 'text': unit['contexts'][0]['text']}]
    points = [{'point': '五日内回复'}]
    assert build_unit(entry, points, chunks, 'test')['gold']['ranking_annotations'] == {}
    with pytest.raises(ValueError, match='CREATED_AT_MISSING'):
        build_unit(entry, points, chunks, 'test', ranking_review=review())
    entry['trace']['generated_at'] = '2026-12-11T11:59:09.574558+08:00'
    result = build_unit(entry, points, chunks, 'test', ranking_review=review())
    assert result['metadata']['created_at'] == '2026-12-11T03:59:09.574558Z'
    assert len(result['contexts']) == 2
    assert result['metadata']['human_review_status'] == 'pending'
    gold_review = review()
    del gold_review['ranking_annotations']
    gold_review['document_snapshots'].pop('other')
    ordinary = build_unit(entry, points, chunks, 'test', ranking_review=gold_review)
    assert ordinary['gold'] == {**result['gold'], 'ranking_annotations': {}}
    assert ordinary['contexts'] == result['contexts'][:1]
    assert ordinary['metadata'] == result['metadata']


def write_stage(stage: Path, unit: dict) -> None:
    stage.mkdir(exist_ok=True)
    text = json.dumps({'units': [unit]}, ensure_ascii=False)
    (stage / 'envelope.json').write_text(text, encoding='utf-8')
    (stage / 'SHA256SUMS.txt').write_text(
        f'{text_sha256(text)}  envelope.json\n', encoding='utf-8'
    )


def test_zip_gate_rejects_snapshot_only_and_preserves_existing_package(tmp_path, capsys):
    stage, dest = tmp_path / 'stage', tmp_path / 'deliver.zip'
    unit = attach_ranking_contexts(bare(), **review())
    unit['contexts'].pop()
    write_stage(stage, unit)
    manifest = {'ranking_profile': RANKING_PROFILE}
    assert not package_with_gate(stage, dest, manifest)
    assert 'EVIDENCE_DOCUMENT_UNKNOWN' in capsys.readouterr().err and not dest.exists()
    write_stage(stage, attach_ranking_contexts(bare(), **review()))
    assert package_with_gate(stage, dest, manifest)
    with zipfile.ZipFile(dest) as z:
        delivered = json.loads(z.read('envelope.json'))
    validate_ranking_unit(delivered['units'][0])
    before = dest.read_bytes()
    assert not package_with_gate(stage, dest, manifest)
    assert dest.read_bytes() == before


def test_selected_units_not_whole_document_and_table_requires_proven_header():
    head = EvidenceUnit('header', 'doc', '年龄|保费', 'c1', 0, 1, 0, 5)
    data = EvidenceUnit('data', 'doc', '36–40岁|391.10元', 'c2', 1, 2, 0, 14,
                        is_table=True, companion_unit_ids=['header'])
    other = EvidenceUnit('other', 'doc', '其他等级的完整条款。', 'c3', 2, 3, 0, 11)
    idx = {'doc': EvidenceUnitIndex('doc', '', [head, data, other])}
    payload = {'evidence_unit_ids': ['header', 'data'],
               'answer_points': [{'point': '其他等级', 'unit_id': 'other'}]}
    with pytest.raises(ValueError, match='未入选'):
        backfill_from_units(payload, idx)
    payload['answer_points'] = [{'point': '391.10元', 'unit_id': 'data'}]
    payload['evidence_unit_ids'] = ['data']
    with pytest.raises(ValueError, match='配套表头'):
        backfill_from_units(payload, idx)
    payload['evidence_unit_ids'].insert(0, 'header')
    assert backfill_from_units(payload, idx)['answer_points'][0]['span'] == data.text
