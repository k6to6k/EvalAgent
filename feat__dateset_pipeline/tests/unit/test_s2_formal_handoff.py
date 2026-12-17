"""Formal QA-D1 delivery cannot silently fall back to a pilot format."""

import hashlib
import json
from zipfile import ZipFile

import pytest

from openkb_eval.datasets.builder.s2_generate.delivery_integrity import package_with_gate
from openkb_eval.datasets.builder.s2_generate.generate import scan_allocated_case_ids
from openkb_eval.datasets.builder.s2_generate.handoff_completeness import HANDOFF_PROFILE
from openkb_eval.datasets.builder.s2_generate.handoff_provenance import (
    EVIDENCE_FILE,
    PROVENANCE_PROFILE,
    build_batch_provenance,
    externalize_evidence,
    validate_batch_provenance,
)
from openkb_eval.datasets.builder.s2_generate.models import CaseIdAllocator
from openkb_eval.datasets.builder.s2_generate.ranking_contexts import RANKING_PROFILE, text_sha256
from openkb_eval.datasets.builder.s2_generate.receiver_contract import project_unit
from tests.unit.test_s2_handoff_provenance_112353 import fixture_unit


@pytest.mark.parametrize(('missing', 'error'), [
    ((), None),
    (('gold', 'answer_points'), 'gold.answer_points'),
    (('gold', 'gold_doc_ids'), 'gold.gold_doc_ids'),
    (('gold', 'gold_spans'), 'gold.gold_spans'),
    (('gold', 'ranking_annotations'), 'gold.ranking_annotations'),
    (('difficulty',), 'difficulty'),
    (('question',), 'question'),
    (('metadata', 'scenario'), 'metadata.scenario'),
    (('metadata', 'created_at'), 'metadata.created_at'),
    (('metadata', 'evidence_ref'), 'metadata.evidence_ref'),
    (('unit_id',), 'HANDOFF_UNIT_ID_INVALID'),
    (('dataset',), 'HANDOFF_DATASET_OR_DIFFICULTY_INVALID'),
    (('sidecar',), 'HANDOFF_EVIDENCE_ROW_MISSING'),
    (('profile',), 'HANDOFF_PROFILE_REQUIRED'),
    (('checksums',), 'HANDOFF_CHECKSUM_COVERAGE_MISMATCH'),
    (('roster',), 'HANDOFF_CASE_ROSTER_MISMATCH'),
    (('envelope',), 'HANDOFF_EXACTLY_ONE_FORMAL_ENVELOPE_REQUIRED'),
    (('detached_contrast',), 'HANDOFF_COMPARISON_SCOPE_MISSING:point=2'),
    (('detached_trace',), 'HANDOFF_COMPARISON_SCOPE_MISSING:point=2'),
    (('detached_duration',), 'HANDOFF_COMPARISON_SCOPE_MISSING:point=2'),
    (('whole_contrast',), None),
    (('separate_scopes',), None),
    (('explicit_retention',), None),
    (('list_leadin',), 'HANDOFF_ANSWER_POINT_LIST_INCOMPLETE:point=1'),
    (('unresolved_scope',), 'HANDOFF_ANSWER_POINT_SCOPE_UNRESOLVED:point=1'),
    (('complete_list',), None),
    (('ordinary_no_distractor',), None),
    (('ordinary_missing_notice',), 'HANDOFF_NO_DISTRACTOR_README_REQUIRED'),
    (('missing_source',), 'SOURCE_CHUNKS_MISSING'),
    (('no_time',), 'HANDOFF_CREATED_AT_PROVENANCE_MISSING'),
    (('no_snapshot',), 'HANDOFF_SOURCE_SNAPSHOT_MANIFEST_MISSING'),
    (('bad_time',), 'HANDOFF_CREATED_AT_PROVENANCE_MISMATCH'),
    (('empty_scope',), 'HANDOFF_CREATED_AT_SCOPE_MISSING'),
    (('empty_time',), 'HANDOFF_CREATED_AT_PROVENANCE_INVALID'),
    (('omit_field',), 'HANDOFF_CREATED_AT_FIELD_INVALID'),
    (('omit_value',), 'HANDOFF_CREATED_AT_PROVENANCE_MISMATCH'),
    (('omit_case_ids',), 'HANDOFF_CREATED_AT_CASES_INVALID'),
    (('omit_kind',), 'HANDOFF_CREATED_AT_KIND_INVALID'),
    (('omit_independently_verified_creation_time',), 'HANDOFF_CREATED_AT_VERIFICATION_INVALID'),
    (('omit_limitation',), 'HANDOFF_CREATED_AT_LIMITATION_MISSING'),
    (('false_string',), 'HANDOFF_CREATED_AT_VERIFICATION_INVALID'),
    (('wrong_roster',), 'HANDOFF_CREATED_AT_CASES_INVALID'),
    (('compact',), None),
    (('compact_bool',), 'HANDOFF_CREATED_AT_CASES_INVALID'),
    (('broken_snapshot',), 'HANDOFF_SOURCE_SNAPSHOT_MANIFEST_INVALID'),
    (('missing_doc',), 'HANDOFF_SNAPSHOT_ROSTER_MISMATCH'),
    (('bad_digest',), 'HANDOFF_SNAPSHOT_SHA_MISMATCH'),
    (('bad_coverage',), 'HANDOFF_SNAPSHOT_COVERAGE_INVALID'),
    (('wrong_chunk',), 'HANDOFF_SNAPSHOT_CHUNK_MISMATCH'),
    (('window_gap',), 'HANDOFF_SNAPSHOT_COVERAGE_INVALID'),
    (('alternate_digest',), None),
    (('tampered_source',), 'SOURCE_CHUNK_SHA_MISMATCH'),
    (('bad_range',), 'SOURCE_TRACE_RANGE_INVALID'),
    (('wrong_block_hash',), 'SOURCE_TRACE_SHA_MISMATCH'),
    (('ordinary_with_distractor',), None),
    (('ordinary_missing_label_field',), 'gold.ranking_annotations'),
    (('ordinary_unlabelled_context',), 'RANKING_CONTEXT_UNLABELLED'),
    (('ranking_no_distractor',), 'RANKING_DISTRACTOR_MISSING'),
    (('legacy_grades',), 'HANDOFF_RECEIVER_SCHEMA_INVALID'),
    (('nested_only',), 'HANDOFF_PARAPHRASES_MISSING'),
    (('missing_paraphrases',), 'HANDOFF_PARAPHRASES_MISSING'),
    (('one_paraphrase',), 'HANDOFF_PARAPHRASES_INVALID'),
    (('duplicate_paraphrase',), 'HANDOFF_PARAPHRASES_INVALID'),
    (('paraphrase_equals_question',), 'HANDOFF_PARAPHRASES_INVALID'),
    (('paraphrase_conflict',), 'HANDOFF_PARAPHRASES_CONFLICT'),
])
def test_formal_zip_gate(tmp_path, capsys, missing, error):
    pytest.importorskip('jsonschema')
    stage = tmp_path / 'stage'
    stage.mkdir()
    candidate = fixture_unit()
    case = missing[0] if missing else None
    if case in {'detached_contrast', 'detached_trace', 'whole_contrast', 'separate_scopes',
                'detached_duration', 'explicit_retention'}:
        left = '跨区域联合采购项目的投诉，采购人所属预算级次相同的，由采购文件事先约定的财政部门负责处理'
        right = '采购人所属预算级次不同的，由预算级次最高的财政部门负责处理。'
        sentence = left + '；' + right
        points = [left, right]
        if case == 'whole_contrast':
            points = [sentence]
        elif case == 'separate_scopes':
            points = ['甲地政务大厅负责受理。', '乙地政务大厅负责复核。']
            sentence = ''.join(points)
        elif case in {'detached_duration', 'explicit_retention'}:
            points = ['经营者应当核验并保存相关记录。', '保存记录自活动结束之日起不少于三年。']
            if case == 'explicit_retention':
                points[1] = '经营者保存记录的期限自活动结束之日起不少于三年。'
            sentence = ''.join(points)
        candidate['contexts'][0].update(text=sentence, sha256=text_sha256(sentence))
        trace_texts = [sentence, right] if case == 'detached_trace' else [sentence]
        candidate['gold'].update(answer_points=points, gold_spans=[{'doc_id': 'gold', 'span': sentence}])
        candidate['metadata'].update(
            question_type='同文档对比',
            trace_chunks=[{'unit_id': f'e{i}', 'doc_id': 'gold', 'text': t}
                          for i, t in enumerate(trace_texts)],
            answer_point_bindings=[{'point': p, 'unit_ids': [f'e{i if case == "detached_trace" else 0}']}
                                   for i, p in enumerate(points)],
        )
    if case in {'list_leadin', 'unresolved_scope', 'complete_list'}:
        source = '申请材料包括：申请表、身份凭证。上述材料由申请人提交。'
        point = {'list_leadin': '申请材料包括：', 'unresolved_scope': '4.上述材料由申请人提交。',
                 'complete_list': '申请材料包括：申请表、身份凭证。'}[case]
        source = source.replace('上述材料', '4.上述材料')
        candidate['contexts'][0].update(text=source, sha256=text_sha256(source))
        candidate['gold'].update(answer_points=[point], gold_spans=[{'doc_id': 'gold', 'span': source}])
        candidate['metadata'].update(trace_chunks=[{'unit_id': 'e1', 'doc_id': 'gold', 'text': source}],
                                     answer_point_bindings=[{'point': point, 'unit_ids': ['e1']}])
    text = candidate['contexts'][0]['text']
    source_row = {'doc_id': 'gold', 'chunk_id': 'c1', 'text': text, 'text_sha256': text_sha256(text)}
    for trace in candidate['metadata']['trace_chunks']:
        start = text.index(trace['text'])
        trace.update(chunk_id='c1', char_range=[start, start + len(trace['text'])],
                     chunk_text_sha256=source_row['text_sha256'])
    if case == 'tampered_source':
        source_row['text'] += '已变更'
    if case == 'bad_range':
        candidate['metadata']['trace_chunks'][0]['char_range'] = [-1, 1]
    if case == 'wrong_block_hash':
        candidate['metadata']['trace_chunks'][0]['chunk_text_sha256'] = '0' * 64
    unit, row = externalize_evidence(candidate, created_at='2026-12-11T03:59:09Z')
    unit.update(question='提交后多久回复？', difficulty='easy')
    unit = project_unit(unit, source='synthetic', paraphrases=unit['metadata'].pop('paraphrases'))
    manifest = {'handoff_profile': HANDOFF_PROFILE, 'provenance_profile': PROVENANCE_PROFILE,
                'ranking_profile': RANKING_PROFILE, 'expected_case_ids': [unit['unit_id']]}
    if case is not None and case.startswith('ordinary_'):
        del manifest['ranking_profile']
    if case == 'ordinary_no_distractor':
        (stage / 'README.md').write_text('本批无干扰文档，nDCG 不评', encoding='utf-8')
    if case in {'ordinary_no_distractor', 'ordinary_missing_notice',
                'ordinary_unlabelled_context', 'ranking_no_distractor'}:
        unit['gold']['ranking_annotations'] = []
        if case != 'ordinary_unlabelled_context':
            unit['contexts'] = [c for c in unit['contexts'] if c['doc_id'] in unit['gold']['gold_doc_ids']]
    # Construct the archive before hashing, so failures cannot rely on stale SHA256SUMS.
    rows, documents = [], {}
    for ctx in unit['contexts']:
        doc, body = ctx['doc_id'], ctx['text']
        coverage = [0, len(body.split())]
        rows.append(source_row if doc == 'gold' else {
            'doc_id': doc, 'chunk_id': 'c1', 'text': body, 'text_sha256': text_sha256(body),
        })
        documents[doc] = {'doc_id': doc, 'snapshot_sha256': text_sha256(body),
                          'whitespace_token_coverage': coverage,
                          'chunks': [{'chunk_id': 'c1', 'text_sha256': text_sha256(body),
                                      'token_range': coverage.copy()}]}
    item = documents['gold']
    if case == 'missing_doc':
        del documents['gold']
    elif case == 'bad_digest':
        item['snapshot_sha256'] = '0' * 64
    elif case == 'alternate_digest':
        item['reconstructed_text_sha256'] = item.pop('snapshot_sha256')
    elif case == 'bad_coverage':
        item['whitespace_token_coverage'][1] += 1
    elif case == 'wrong_chunk':
        item['chunks'][0]['chunk_id'] = 'missing'
    elif case == 'window_gap':
        item['chunks'][0]['token_range'][0] = 1
    if case != 'missing_source':
        (stage / 'source_chunks.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows), encoding='utf-8')
    if case != 'no_snapshot':
        (stage / 'source_snapshot_manifest.json').write_text(
            '{' if case == 'broken_snapshot' else json.dumps({'documents': documents}), encoding='utf-8')
    if case != 'no_time':
        record = build_batch_provenance([unit], construction_record={
            'recording_scope': 'formal_s2_unit_construction_batch',
            'batch_constructed_at': unit['metadata']['created_at'],
        })
        if case == 'empty_scope':
            record['recording_scope'] = ' '
        elif case == 'bad_time':
            record['batch_constructed_at'] = '2026-12-11T03:59:10Z'
        elif case and case.startswith('omit_'):
            del record[case.removeprefix('omit_')]
        elif case == 'false_string':
            record['independently_verified_creation_time'] = 'false'
        elif case == 'wrong_roster':
            record['case_ids'] = ['QAD1-0999']
        elif case in {'compact', 'compact_bool'}:
            del record['case_ids']
            record.update(case_ids_scope='all_units', case_count=1 if case == 'compact' else True)
        (stage / 'created_at_provenance.json').write_text(
            '{}' if case == 'empty_time' else json.dumps(record), encoding='utf-8')
    if case == 'ordinary_missing_label_field':
        del unit['gold']['ranking_annotations']
    if case == 'legacy_grades':
        unit['gold']['relevance_grades'] = {'gold': 3}
    if case == 'nested_only':
        unit['metadata']['paraphrases'] = unit.pop('paraphrases')
    if case == 'missing_paraphrases':
        del unit['paraphrases']
    elif case == 'one_paraphrase':
        unit['paraphrases'] = unit['paraphrases'][:1]
    elif case == 'duplicate_paraphrase':
        unit['paraphrases'] = [unit['paraphrases'][0]] * 2
    elif case == 'paraphrase_equals_question':
        unit['paraphrases'] = ['提交后多久回复？', '提交表单后几日内有回复？']
    elif case == 'paraphrase_conflict':
        unit['metadata']['paraphrases'] = ['与嵌入不一致的一', '与嵌入不一致的二']
    if missing == ('profile',):
        del manifest['handoff_profile']
    elif missing == ('roster',):
        manifest['expected_case_ids'] = []
    elif missing == ('unit_id',):
        unit['unit_id'] = 'PILOT-01'
    elif missing == ('dataset',):
        unit['dataset'] = 'QA-D2'
    elif len(missing) == 2:
        del unit[missing[0]][missing[1]]
    elif missing and missing[0] in unit:
        del unit[missing[0]]
    (stage / 'MANIFEST.json').write_text(json.dumps(manifest), encoding='utf-8')
    if missing != ('envelope',):
        (stage / 'envelope.json').write_text(json.dumps({
            'mode': 'formal', 'contract_version': 'openkb.s3-s4.v2', 'batch_id': 'test',
            'source_revision': 'r1', 'units': [unit],
        }), encoding='utf-8')
    (stage / EVIDENCE_FILE).write_text('' if missing == ('sidecar',) else json.dumps(row)+'\n',
                                       encoding='utf-8')
    paths = sorted(stage.iterdir())
    if missing == ('checksums',):
        paths.pop()
    (stage / 'SHA256SUMS.txt').write_text(''.join(
        f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n' for p in paths
    ), encoding='utf-8')
    zip_path = tmp_path / 'formal.zip'
    assert package_with_gate(stage, zip_path) == (error is None)
    assert zip_path.exists() == (error is None)
    if error:
        assert error in capsys.readouterr().err
    if case == 'ordinary_no_distractor':
        with ZipFile(zip_path) as archive:
            delivered, = json.loads(archive.read('envelope.json'))['units']
            assert delivered == unit
            assert delivered['gold']['ranking_annotations'] == []
            assert json.loads(archive.read(EVIDENCE_FILE)) == row


def test_batch_record_preserves_history_and_binds_every_unit():
    instant = '2026-12-14T03:59:09Z'
    original = {'recording_scope': 'batch', 'batch_constructed_at': instant, 'pilot_zip_sha256': None}
    ids = ['QAD1-0001', 'QAD1-0002']
    units = [{'unit_id': uid, 'metadata': {'created_at': instant}} for uid in ids]
    record = build_batch_provenance(units, construction_record=original)
    assert record['case_ids'] == ids and record['value'] == instant
    assert record['independently_verified_creation_time'] is False
    assert len(original) == 3 and original.items() <= record.items()
    for bad in ({'case_ids': ids[:1]}, {'case_ids': ids[:1] * 2}, {'case_ids': [{}, ids[1]]},
                {'case_ids_scope': 'all_units', 'case_count': 1}, {'field': 'generated_at'},
                {'kind': ' '}, {'limitation': None}, {'independently_verified_creation_time': True},
                {'independently_verified_creation_time': 0}, {'value': '2026-12-14T03:59:08Z'}):
        with pytest.raises(ValueError, match='HANDOFF_CREATED_AT'):
            validate_batch_provenance({**record, **bad}, units)
    units[-1]['metadata']['created_at'] = '2026-12-14T03:59:10Z'
    with pytest.raises(ValueError, match='PROVENANCE_MISMATCH'):
        build_batch_provenance(units, construction_record=original)


def test_offline_reservations_are_visible_to_standard_allocator(tmp_path):
    reservations = tmp_path / 'qad1-id-reservations.json'
    reservations.write_text('[{"first":"QAD1-0475","last":"QAD1-0574"}]', encoding='utf-8')
    registry = scan_allocated_case_ids(tmp_path)
    assert len(registry) == 100
    assert CaseIdAllocator.from_existing_ids(registry).next_id() == 'QAD1-0575'
    (tmp_path / 'candidates.jsonl').write_text('{"case":{"case_id":"QAD1-0574"}}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='撞号'):
        scan_allocated_case_ids(tmp_path)
